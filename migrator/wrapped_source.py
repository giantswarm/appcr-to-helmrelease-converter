import time

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from converter.release_chart import PREVENT_DELETION_LABEL

from . import (
    _HR_GROUP,
    _HR_PLURAL,
    _HR_VERSION,
    _POLL_INTERVAL_S,
    _POLL_TIMEOUT_S,
    MigrationStep,
    MigratorError,
    _api_message,
)
from .apply_flux_resources import _SOURCE_META, _UNPROTECT, ApplyFluxResources

# A disabled ResourceSet is deleted without garbage collection, so the OCIRepository it
# rendered stays for the HelmRelease (flux-operator removes only the finalizer).
_DISABLE_AND_UNPROTECT = {"metadata": {
    "labels": {PREVENT_DELETION_LABEL: None},
    "annotations": {"fluxcd.controlplane.io/reconcile": "disabled"},
}}


def _ref(doc: dict) -> tuple[str, str, str, str, str, str]:
    meta = doc.get("metadata", {})
    kind = doc.get("kind", "")
    group, version, plural = _SOURCE_META.get(kind, (_HR_GROUP, _HR_VERSION, _HR_PLURAL))
    return kind, group, version, plural, meta.get("namespace", ""), meta.get("name", "")


def _condition(obj: dict, ctype: str) -> dict:
    for c in (obj.get("status") or {}).get("conditions") or []:
        if c.get("type") == ctype:
            return c
    return {}


def _exports_tag(tag: str, obj: dict) -> str | None:
    exported = [i.get("tag") for i in (obj.get("status") or {}).get("exportedInputs") or []]
    if exported == [tag]:
        return None
    return f"exports {exported or 'nothing'}, expected [{tag}]"


def _wait_for(api: client.CustomObjectsApi, doc: dict, check) -> None:
    kind, group, version, plural, ns, name = _ref(doc)
    problem = "not checked"
    for _ in range(int(_POLL_TIMEOUT_S / _POLL_INTERVAL_S)):
        try:
            obj = api.get_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
            )
        except ApiException as e:
            raise MigratorError(f"failed to get {kind} {ns}/{name}: {_api_message(e)}") from e
        stalled = _condition(obj, "Stalled")
        if stalled.get("status") == "True":
            raise MigratorError(f"{kind} {ns}/{name} stalled: {stalled.get('message', stalled.get('reason', 'unknown'))}")
        ready = _condition(obj, "Ready")
        problem = check(obj) if ready.get("status") == "True" else ready.get("message", "not ready")
        if problem is None:
            return
        time.sleep(_POLL_INTERVAL_S)
    raise MigratorError(f"timed out waiting for {kind} {ns}/{name}: {problem}")


class ApplyWrappedSource(ApplyFluxResources):
    """Server-side applies the RSIP and, once it exports the served tag, the ResourceSet that adopts
    the live OCIRepository: a range that selects another tag stops here, before any version change."""

    def __init__(self, api: client.CustomObjectsApi, wrapped: list, tag: str):
        super().__init__(api, wrapped)
        self._rsip, self._rset = wrapped
        self._tag = tag

    def apply(self) -> None:
        self._apply_resource(self._rsip)
        try:
            _wait_for(self._api, self._rsip, lambda obj: _exports_tag(self._tag, obj))
            self._apply_resource(self._rset)
        except MigratorError as e:
            # The runner stacks only a step that succeeded, so this step removes what it applied.
            try:
                self.revert()
            except MigratorError as revert_err:
                raise MigratorError(f"{e}; removing the applied objects also failed: {revert_err}") from e
            raise

    @property
    def description(self) -> str:
        return "Apply ResourceSetInputProvider and ResourceSet"

    def revert(self) -> None:
        errors: list[str] = []
        kind, group, version, plural, ns, name = _ref(self._rset)
        gone = False
        try:
            self._api.patch_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name, body=_DISABLE_AND_UNPROTECT,
            )
            self._api.delete_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
            )
            for _ in range(int(_POLL_TIMEOUT_S / _POLL_INTERVAL_S)):
                self._api.get_namespaced_custom_object(
                    group=group, version=version, namespace=ns, plural=plural, name=name,
                )
                time.sleep(_POLL_INTERVAL_S)
            errors.append(f"timed out waiting for {kind} {ns}/{name} to be deleted; check finalizers or delete manually")
        except ApiException as e:
            gone = e.status == 404
            if not gone:
                errors.append(f"failed to disable and delete {kind} {ns}/{name}: {_api_message(e)}")
        if gone:
            kind, group, version, plural, ns, name = _ref(self._rsip)
            try:
                self._api.patch_namespaced_custom_object(
                    group=group, version=version, namespace=ns, plural=plural, name=name, body=_UNPROTECT,
                )
                self._api.delete_namespaced_custom_object(
                    group=group, version=version, namespace=ns, plural=plural, name=name,
                )
            except ApiException as e:
                errors.append(f"failed to delete {kind} {ns}/{name}: {_api_message(e)}")
        if errors:
            raise MigratorError("; ".join(errors))


class MonitorWrappedSource(MigrationStep):
    """Waits for RSIP -> ResourceSet -> OCIRepository -> HelmReleases, all at the served tag."""

    def __init__(self, api: client.CustomObjectsApi, wrapped: list, oci_repository: dict,
                 helm_releases: list, tag: str, console=None):
        self._api = api
        self._tag = tag
        self._console = console
        rsip, rset = wrapped
        self._chain = [
            (rsip, lambda obj: _exports_tag(tag, obj)),
            (rset, lambda obj: None),
            (oci_repository, self._serves_tag),
            *[(hr, lambda obj: None) for hr in helm_releases],
        ]

    @property
    def description(self) -> str:
        return f"Monitor the wrapped source at {self._tag}"

    def _serves_tag(self, obj: dict) -> str | None:
        revision = ((obj.get("status") or {}).get("artifact") or {}).get("revision", "")
        if revision.startswith(f"{self._tag}@"):
            return None
        return f"serves revision {revision or 'none'}, expected {self._tag}"

    def apply(self) -> None:
        for doc, check in self._chain:
            _wait_for(self._api, doc, check)

    def revert(self) -> None:
        pass
