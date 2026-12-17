from kubernetes import client
from kubernetes.client.exceptions import ApiException

from . import (
    MigrationStep,
    MigratorError,
    _FLUX_NAME_LABEL,
    _FLUX_NS_LABEL,
    _FLUX_RECONCILE_LABEL,
    _GROUP,
    _PLURAL,
    _VERSION,
    _api_message,
    is_flux_managed,
)


class DisableFluxReconcileApp(MigrationStep):
    _KIND = "App CR"
    _KUBECTL = "app"
    _GVP = (_GROUP, _VERSION, _PLURAL)

    def __init__(self, api: client.CustomObjectsApi, app: dict):
        self._api = api
        self._app = app
        self._did_disable_reconcile = False
        self._revert_note: str | None = None
        self._is_flux_managed = is_flux_managed(app)

    @property
    def description(self) -> str:
        meta = self._app.get("metadata", {})
        name = meta.get("name", "")
        namespace = meta.get("namespace", "")
        return f'Annotate {self._KIND} {namespace}/{name} with {_FLUX_RECONCILE_LABEL}: "disabled"'

    @property
    def skipped(self) -> bool:
        return not self._is_flux_managed

    @property
    def skip_message(self) -> str:
        return (
            f"{self._KIND} labels {_FLUX_NAME_LABEL} and {_FLUX_NS_LABEL} not detected — step skipped"
        )

    def apply(self) -> None:
        if not self._is_flux_managed:
            return
        meta = self._app.get("metadata", {})
        name = meta.get("name", "")
        namespace = meta.get("namespace", "")
        labels = meta.get("labels") or {}
        if labels.get(_FLUX_RECONCILE_LABEL) == "disabled":
            self._revert_note = (
                f"ℹ️  {self._KIND} {namespace}/{name} already had Flux reconcile disabled before this run — not reverted.\n"
                f"    To re-enable:  kubectl label {self._KUBECTL} {name} -n {namespace} {_FLUX_RECONCILE_LABEL}-"
            )
            return
        self._did_disable_reconcile = True
        try:
            self._api.patch_namespaced_custom_object(
                group=self._GVP[0], version=self._GVP[1], namespace=namespace, plural=self._GVP[2],
                name=name, body={"metadata": {"labels": {_FLUX_RECONCILE_LABEL: "disabled"}}},
            )
        except ApiException as e:
            raise MigratorError(f"failed to patch {self._KIND} {namespace}/{name}: {_api_message(e)}") from e

    @property
    def revert_note(self) -> str | None:
        return self._revert_note

    def revert(self) -> None:
        if not self._did_disable_reconcile:
            return
        meta = self._app.get("metadata", {})
        name = meta.get("name", "")
        namespace = meta.get("namespace", "")
        try:
            self._api.patch_namespaced_custom_object(
                group=self._GVP[0], version=self._GVP[1], namespace=namespace, plural=self._GVP[2],
                name=name, body={"metadata": {"labels": {_FLUX_RECONCILE_LABEL: None}}},
            )
        except ApiException as e:
            raise MigratorError(f"failed to patch {self._KIND} {namespace}/{name}: {_api_message(e)}") from e


class DisableFluxReconcileSource(DisableFluxReconcileApp):
    """Keeps kustomize-controller off an OCIRepository that a ResourceSet takes over (ADR 0040)."""
    _KIND = "OCIRepository"
    _KUBECTL = "ocirepository"
    _GVP = ("source.toolkit.fluxcd.io", "v1", "ocirepositories")
