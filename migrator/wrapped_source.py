import copy
import time
from datetime import datetime, timezone

import click
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from converter.release_chart import PREVENT_DELETION_LABEL
from converter.wrapped_source import pinned_tag_filter

from . import (
    _HR_GROUP,
    _HR_PLURAL,
    _HR_VERSION,
    _POLL_INTERVAL_S,
    _POLL_TIMEOUT_S,
    MigrationStep,
    MigratorError,
    RevertBlocked,
    _api_message,
)
from .apply_flux_resources import _SOURCE_META, _UNPROTECT

# A disabled ResourceSet is deleted without garbage collection, so the OCIRepository it
# rendered stays for the HelmRelease (flux-operator removes only the finalizer).
_DISABLE_AND_UNPROTECT = {"metadata": {
    "labels": {PREVENT_DELETION_LABEL: None},
    "annotations": {"fluxcd.controlplane.io/reconcile": "disabled"},
}}


_NO_EXPORT_REQUEST = {"metadata": {"annotations": {
    "reconcile.fluxcd.io/requestedAt": None, "reconcile.fluxcd.io/forceAt": None,
}}}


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


_RSIP_FINALIZER = "fluxcd.controlplane.io/finalizer"


def _request_first_export(api: client.CustomObjectsApi, rsip: dict) -> None:
    """Forces the first export, also outside a schedule window. flux-operator marks a request
    that is already there as handled in its finalizer pass, so the request comes after it."""
    kind, group, version, plural, ns, name = _ref(rsip)
    for _ in range(int(_POLL_TIMEOUT_S / _POLL_INTERVAL_S)):
        try:
            obj = api.get_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
            )
        except ApiException as e:
            raise MigratorError(f"failed to get {kind} {ns}/{name}: {_api_message(e)}") from e
        if _RSIP_FINALIZER in ((obj.get("metadata") or {}).get("finalizers") or []):
            token = datetime.now(timezone.utc).isoformat()
            try:
                api.patch_namespaced_custom_object(
                    group=group, version=version, namespace=ns, plural=plural, name=name,
                    body={"metadata": {"annotations": {
                        "reconcile.fluxcd.io/requestedAt": token, "reconcile.fluxcd.io/forceAt": token,
                    }}},
                )
            except ApiException as e:
                raise MigratorError(
                    f"failed to request the first export from {kind} {ns}/{name}: {_api_message(e)}"
                ) from e
            return
        time.sleep(_POLL_INTERVAL_S)
    raise MigratorError(f"timed out waiting for flux-operator to take over {kind} {ns}/{name}")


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


class ApplyWrappedSource(MigrationStep):
    """Creates the RSIP and, once it exports the served tag, the ResourceSet that adopts
    the live OCIRepository: a range that selects another tag stops here, before any version change."""

    def __init__(self, api: client.CustomObjectsApi, wrapped: list, tag: str,
                 original_source: dict | None = None):
        self._api = api
        self._original_source = original_source
        self._rsip, self._rset = wrapped
        self._tag = tag

    def _create(self, doc: dict) -> str:
        # A conflicting wrapper belongs to someone else. Never adopt it during rollback.
        kind, group, version, plural, ns, name = _ref(doc)
        try:
            created = self._api.create_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, body=doc,
            )
        except ApiException as e:
            raise MigratorError(f"failed to create {kind} {ns}/{name}: {_api_message(e)}") from e
        return created["metadata"]["uid"]

    def apply(self) -> None:
        # The forced first export ignores the schedule: it may only select the served tag.
        # MonitorWrappedSource restores the range after the adoption.
        pinned = copy.deepcopy(self._rsip)
        pinned["spec"]["filter"] = dict(pinned_tag_filter(self._tag))
        self._rsip_uid = self._create(pinned)
        try:
            _request_first_export(self._api, self._rsip)
            _wait_for(self._api, self._rsip, lambda obj: _exports_tag(self._tag, obj))
            self._rset_uid = self._create(self._rset)
        except MigratorError as e:
            # Only the provider was created. The runner stacks completed steps only.
            try:
                self._remove_provider()
            except MigratorError as revert_err:
                raise MigratorError(f"{e}; removing the provider also failed: {revert_err}") from e
            raise

    def _remove_provider(self) -> None:
        kind, group, version, plural, ns, name = _ref(self._rsip)
        try:
            self._api.patch_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
                body={"metadata": {**_UNPROTECT["metadata"], "uid": self._rsip_uid}},
            )
            self._api.delete_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
                body={"preconditions": {"uid": self._rsip_uid}},
            )
        except ApiException as e:
            if e.status != 404:
                raise MigratorError(f"failed to delete {kind} {ns}/{name}: {_api_message(e)}") from e

    @property
    def description(self) -> str:
        return "Apply ResourceSetInputProvider and ResourceSet"

    def revert(self) -> None:
        errors: list[str] = []
        kind, group, version, plural, ns, name = _ref(self._rset)
        gone = False
        try:
            self._api.patch_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
                body={"metadata": {**_DISABLE_AND_UNPROTECT["metadata"], "uid": self._rset_uid}},
            )
            self._api.delete_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name,
                body={"preconditions": {"uid": self._rset_uid}},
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
        if not gone:
            # The ResourceSet still applies the OCIRepository: deleting it in an earlier step only starts a fight.
            raise RevertBlocked("; ".join(errors))
        source = self._original_source
        if source and "semver" in source["spec"]["ref"]:
            kind, group, version, plural, ns, name = _ref(source)
            try:
                self._api.patch_namespaced_custom_object(
                    group=group, version=version, namespace=ns, plural=plural, name=name,
                    body={
                        "metadata": {"uid": source["metadata"]["uid"]},
                        "spec": {"ref": {"tag": None, **source["spec"]["ref"]}},
                    },
                )
            except ApiException as e:
                errors.append(f"failed to restore {kind} {ns}/{name} ref: {_api_message(e)}")
        try:
            self._remove_provider()
        except MigratorError as e:
            errors.append(str(e))
        if errors:
            raise MigratorError("; ".join(errors))


_RSET_OWNER = "resourceset.fluxcd.controlplane.io"


def _refs(rset: dict, oci_repository: dict) -> tuple:
    r, o = rset["metadata"], oci_repository["metadata"]
    return r, o, f"ResourceSet {r['namespace']}/{r['name']}", f"OCIRepository {o['namespace']}/{o['name']}"


def inventory_problem(rset: dict, oci_repository: dict, live_rset: dict) -> str | None:
    """The live ResourceSet must list the OCIRepository in its inventory."""
    _, o, rset_ref, src_ref = _refs(rset, oci_repository)
    entry = f"{o['namespace']}_{o['name']}_source.toolkit.fluxcd.io_OCIRepository"
    entries = ((live_rset.get("status") or {}).get("inventory") or {}).get("entries") or []
    return None if any(e.get("id") == entry for e in entries) else f"{rset_ref} does not manage {src_ref}"


def owner_problem(rset: dict, oci_repository: dict, live_source: dict) -> str | None:
    """flux-operator labels every object it applies with the ResourceSet that owns it."""
    r, _, rset_ref, src_ref = _refs(rset, oci_repository)
    labels = (live_source.get("metadata") or {}).get("labels") or {}
    owner = (labels.get(f"{_RSET_OWNER}/name"), labels.get(f"{_RSET_OWNER}/namespace"))
    return None if owner == (r["name"], r["namespace"]) else f"{src_ref} is not adopted by {rset_ref}"


class MonitorWrappedSource(MigrationStep):
    """Waits for RSIP -> ResourceSet -> OCIRepository -> HelmReleases, all at the served tag."""

    def __init__(self, api: client.CustomObjectsApi, wrapped: list, oci_repository: dict,
                 helm_releases: list, tag: str, console=None):
        self._api = api
        self._tag = tag
        self._console = console
        rsip, rset = wrapped
        self._rsip = rsip
        self._oci_repository = oci_repository
        self._chain = [
            (rsip, lambda obj: _exports_tag(tag, obj)),
            (rset, lambda obj: inventory_problem(rset, oci_repository, obj)),
            (oci_repository, lambda obj: owner_problem(rset, oci_repository, obj) or self._serves_tag(obj)),
            *[(hr, self._not_upgraded(hr)) for hr in helm_releases],
        ]

    @property
    def description(self) -> str:
        return f"Monitor the wrapped source at {self._tag}"

    def _not_upgraded(self, hr: dict):
        """The chart the HelmRelease ran before the wrap; a fresh one from convert() runs the tag."""
        meta = hr.get("metadata", {})
        expected = (hr.get("status") or {}).get("lastAttemptedRevision") or self._tag.replace("_", "+")

        def check(obj: dict) -> None:
            attempted = (obj.get("status") or {}).get("lastAttemptedRevision")
            # helm-controller replaces the build metadata with the OCI digest: compare the core version.
            if (attempted or "").split("+", 1)[0] != expected.split("+", 1)[0]:
                # An upgrade never goes back by itself: fail now, not at the timeout.
                raise MigratorError(
                    f"HelmRelease {meta.get('namespace')}/{meta.get('name')}: "
                    f"attempted chart {attempted}, expected {expected}"
                )
        return check

    def _serves_tag(self, obj: dict) -> str | None:
        revision = ((obj.get("status") or {}).get("artifact") or {}).get("revision", "")
        if revision.startswith(f"{self._tag}@"):
            return None
        return f"serves revision {revision or 'none'}, expected {self._tag}"

    def apply(self) -> None:
        for doc, check in self._chain:
            _wait_for(self._api, doc, check)
        # The source is only an output now: the ResourceSet must be able to delete it.
        self._tidy(self._oci_repository, _UNPROTECT, f"the {PREVENT_DELETION_LABEL} label")
        # The pinned tag is adopted: a pending export request is no longer needed.
        body, what = copy.deepcopy(_NO_EXPORT_REQUEST), "the export request annotations"
        final = dict(self._rsip["spec"]["filter"])
        pinned = dict(pinned_tag_filter(self._tag))
        if final != pinned:
            # One patch: a pending force request must never see the range, as it bypasses the schedule.
            # A spec change is no force request: outside a window, the range waits for the next one.
            # None deletes a pinned key that the range does not have (JSON merge patch).
            body["spec"] = {"filter": {**dict.fromkeys(pinned), **final}}
            what = f"the export pin and {what}; set spec.filter as in the generated YAML"
        self._tidy(self._rsip, body, what)

    def _tidy(self, doc: dict, body: dict, what: str) -> None:
        kind, group, version, plural, ns, name = _ref(doc)
        try:
            self._api.patch_namespaced_custom_object(
                group=group, version=version, namespace=ns, plural=plural, name=name, body=body,
            )
        except ApiException as e:
            # The migration works without it: do not revert it for this.
            click.echo(f"⚠️  could not remove {what} from {kind} {ns}/{name}: {_api_message(e)}", err=True)

    def revert(self) -> None:
        pass
