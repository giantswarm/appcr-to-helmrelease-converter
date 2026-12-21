import copy
import re
from unittest.mock import MagicMock, call, patch

import pytest
import yaml
from click.testing import CliRunner
from kubernetes.client.exceptions import ApiException

from fetcher import FetchError
from main import cli
from tests.test_main import _FLUX_OPERATOR_CRDS

_READY = [{"type": "Ready", "status": "True", "reason": "Succeeded"}]
_FLUX_LABELS = {
    "kustomize.toolkit.fluxcd.io/name": "flux",
    "kustomize.toolkit.fluxcd.io/namespace": "flux-giantswarm",
}

_OCI = {
    "apiVersion": "source.toolkit.fluxcd.io/v1",
    "kind": "OCIRepository",
    "metadata": {
        "name": "my-app",
        "namespace": "org-acme",
        "uid": "1234",
        "resourceVersion": "42",
        "labels": {**_FLUX_LABELS, "giantswarm.io/prevent-deletion": "true"},
    },
    "spec": {
        "interval": "10m",
        "url": "oci://gsoci.azurecr.io/charts/giantswarm/my-app",
        "ref": {"tag": "1.2.3"},
        "secretRef": {"name": "pull-secret"},
        "provider": "generic",
    },
    "status": {"conditions": _READY, "artifact": {"revision": "1.2.3@sha256:abc"}},
}

_HR = {
    "apiVersion": "helm.toolkit.fluxcd.io/v2",
    "kind": "HelmRelease",
    "metadata": {"name": "my-app", "namespace": "org-acme"},
    "spec": {
        "serviceAccountName": "automation",
        "chartRef": {"kind": "OCIRepository", "name": "my-app"},
    },
    "status": {"conditions": _READY, "lastAttemptedRevision": "1.2.3"},
}

_OTHER_HR = {
    "metadata": {"name": "other", "namespace": "org-acme"},
    "spec": {"chartRef": {"kind": "OCIRepository", "name": "other-source"}},
}


def _oci(ref=None, **spec):
    oci = copy.deepcopy(_OCI)
    if ref is not None:
        oci["spec"]["ref"] = ref
    oci["spec"].update(spec)
    return oci


def _not_found():
    return ApiException(status=404, reason="Not Found")


def _api(
    oci=None, helm_releases=None, exported="1.2.3", rset_exists=True, kustomization=None, adopted=False,
    newer=None,
):
    api = MagicMock()
    oci = _OCI if oci is None else oci
    objects = {
        "ocirepositories": oci,
        "helmreleases": _HR,
        "resourcesetinputproviders": {
            "metadata": {"labels": _FLUX_LABELS, "finalizers": ["fluxcd.controlplane.io/finalizer"]},
            "status": {
                "conditions": _READY,
                "exportedInputs": [{"id": "1", "tag": exported}],
            },
        },
        "resourcesets": {
            "metadata": {"labels": _FLUX_LABELS},
            "status": {
                "conditions": _READY,
                "inventory": {"entries": [{"id": "org-acme_my-app_source.toolkit.fluxcd.io_OCIRepository"}]},
            },
        },
        "kustomizations": kustomization or {"status": {"inventory": {"entries": []}}},
    }

    def get(group, version, namespace, plural, name):
        if plural == "resourcesets" and not rset_exists:
            raise _not_found()
        if objects[plural] is None:
            raise _not_found()
        if plural == "resourcesetinputproviders" and newer and api.create_namespaced_custom_object.called:
            # The registry got a newer tag after preflight: the RSIP exports it when its filter admits it.
            created = api.create_namespaced_custom_object.call_args_list[0].kwargs["body"]["spec"]["filter"]
            if re.search(created.get("includeTag", ""), newer):
                rsip = copy.deepcopy(objects[plural])
                rsip["status"]["exportedInputs"] = [{"id": "1", "tag": newer}]
                return rsip
        if plural == "ocirepositories" and (adopted or api.create_namespaced_custom_object.called):
            # After the wrap, flux-operator labels the OCIRepository it adopted.
            source = copy.deepcopy(objects[plural])
            source["metadata"].setdefault("labels", {}).update({
                "resourceset.fluxcd.controlplane.io/name": "my-app",
                "resourceset.fluxcd.controlplane.io/namespace": "org-acme",
            })
            return source
        return objects[plural]

    api.get_namespaced_custom_object.side_effect = get
    api.list_namespaced_custom_object.return_value = {
        "items": [_HR, _OTHER_HR] if helm_releases is None else helm_releases,
    }
    return api


def _run(api, args=(), crds=_FLUX_OPERATOR_CRDS, input_text=None):
    with (
        patch("migrator.load_client", return_value=api),
        patch("fetcher._fetch_flux_operator_crds", return_value=crds),
        patch("migrator.wrapped_source.time.sleep"),
    ):
        result = CliRunner().invoke(
            cli,
            ["wrap-source", "--name", "my-app", "--namespace", "org-acme", *args],
            input=input_text,
        )
    return result, api.create_namespaced_custom_object


def _is_export_request(c) -> bool:
    return bool(c.kwargs["body"]["metadata"].get("annotations", {}).get("reconcile.fluxcd.io/forceAt"))


def _state_patches(api):
    """Patches that change state; the export request of the RSIP and its removal are not."""
    return [c for c in api.patch_namespaced_custom_object.call_args_list
            if "reconcile.fluxcd.io/forceAt" not in c.kwargs["body"].get("metadata", {}).get("annotations", {})]


def _applied_kinds(create):
    return [c.kwargs["body"]["kind"] for c in create.call_args_list]


class TestWrapSourceOutput:
    def test_tag_source_is_pinned_exactly(self, tmp_path):
        out = tmp_path / "out.yaml"
        api = _api()
        result, create = _run(api, ["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        rsip, rset = yaml.safe_load_all(out.read_text())
        assert rsip["kind"] == "ResourceSetInputProvider"
        assert rsip["spec"]["url"] == "oci://gsoci.azurecr.io/charts/giantswarm/my-app"
        assert rsip["spec"]["filter"] == {
            "semver": ">=0.0.0",
            "includeTag": "^1\\.2\\.3$",
            "limit": 1,
        }
        assert rsip["spec"]["secretRef"] == {"name": "pull-secret"}
        assert "schedule" not in rsip["spec"]
        assert rset["spec"]["serviceAccountName"] == "automation"
        rendered = rset["spec"]["resources"][0]
        assert rendered["spec"]["ref"] == {"tag": "<< inputs.tag | quote >>"}
        # The rendered source is an output: the protection stays on the RSIP and ResourceSet.
        assert rendered["metadata"] == {"name": "my-app", "namespace": "org-acme"}
        assert "status" not in rendered
        for obj in (rsip, rset):
            assert obj["metadata"]["labels"] == {
                "giantswarm.io/prevent-deletion": "true"
            }
        assert create.call_count == 0
        api.patch_namespaced_custom_object.assert_not_called()

    def test_semver_source_keeps_its_range(self, tmp_path):
        out = tmp_path / "out.yaml"
        oci = _oci(ref={"semver": "1.x", "semverFilter": ".*-rc.*"})
        result, _ = _run(_api(oci), ["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        rsip, _ = yaml.safe_load_all(out.read_text())
        assert rsip["spec"]["filter"] == {
            "semver": "1.x",
            "includeTag": ".*-rc.*",
            "limit": 1,
        }

    def test_schedule_goes_to_the_input_provider(self, tmp_path):
        out = tmp_path / "out.yaml"
        result, _ = _run(
            _api(), ["--dry-run", "--output", str(out), "--schedule", "0 8 * * 1-5;8h"]
        )
        assert result.exit_code == 0, result.output
        rsip, _ = yaml.safe_load_all(out.read_text())
        assert rsip["spec"]["schedule"] == [
            {"cron": "0 8 * * 1-5", "window": "8h", "timeZone": "UTC"}
        ]

    def test_prints_the_gitops_change(self):
        result, _ = _run(_api(), ["--dry-run"])
        assert result.exit_code == 0, result.output
        assert "remove OCIRepository org-acme/my-app" in result.output
        assert "kind: ResourceSet" in result.output

    def test_no_service_account_when_the_referrers_have_none(self, tmp_path):
        out = tmp_path / "out.yaml"
        hr = copy.deepcopy(_HR)
        del hr["spec"]["serviceAccountName"]
        result, _ = _run(_api(helm_releases=[hr]), ["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        _, rset = yaml.safe_load_all(out.read_text())
        assert "serviceAccountName" not in rset["spec"]


class TestWrapSourcePreflight:
    def _fails(self, api, message, crds=_FLUX_OPERATOR_CRDS):
        result, _ = _run(api, ["--dry-run"], crds=crds)
        assert result.exit_code == 1, result.output
        assert message in result.output
        assert "Generated Flux resources" not in result.output

    def test_missing_source(self):
        api = _api()
        api.get_namespaced_custom_object.side_effect = _not_found()
        self._fails(api, "OCIRepository org-acme/my-app not found")

    def test_digest_source(self):
        self._fails(_api(_oci(ref={"digest": "sha256:abc"})), "ref.digest")

    def test_cloud_provider(self):
        self._fails(_api(_oci(provider="aws")), 'provider "aws"')

    def test_no_referrer(self):
        self._fails(
            _api(helm_releases=[_OTHER_HR]), "no HelmRelease in org-acme references"
        )

    def test_mixed_service_accounts(self):
        hr = copy.deepcopy(_HR)
        hr["metadata"]["name"] = "second"
        hr["spec"]["serviceAccountName"] = "other"
        self._fails(_api(helm_releases=[_HR, hr]), "different serviceAccountName")

    def test_source_not_ready(self):
        oci = _oci()
        oci["status"] = {"conditions": [{"type": "Ready", "status": "False"}]}
        self._fails(_api(oci), "has no ready artifact")

    def test_helm_release_list_error(self):
        api = _api()
        api.list_namespaced_custom_object.side_effect = ApiException(
            status=403, reason="Forbidden"
        )
        self._fails(api, "failed to list HelmReleases in org-acme")

    def test_crd_read_error(self):
        with (
            patch("migrator.load_client", return_value=_api()),
            patch(
                "fetcher._fetch_flux_operator_crds",
                side_effect=FetchError("failed to fetch CRD x"),
            ),
        ):
            result = CliRunner().invoke(
                cli, ["wrap-source", "--name", "my-app", "--namespace", "org-acme"]
            )
        assert result.exit_code == 1
        assert "failed to fetch CRD x" in result.output

    def test_missing_flux_operator(self):
        self._fails(
            _api(), "CRD resourcesets.fluxcd.controlplane.io not found", crds={}
        )


class TestWrapSourceLive:
    def test_disables_reconcile_then_applies_and_monitors(self):
        api = _api()
        result, create = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        [export] = [c for c in api.patch_namespaced_custom_object.call_args_list if _is_export_request(c)]
        assert export.kwargs["plural"] == "resourcesetinputproviders"
        patch_, unprotect = _state_patches(api)
        assert unprotect.kwargs["plural"] == "ocirepositories"
        assert unprotect.kwargs["body"] == {"metadata": {"labels": {"giantswarm.io/prevent-deletion": None}}}
        assert patch_ == call(
            group="source.toolkit.fluxcd.io",
            version="v1",
            namespace="org-acme",
            plural="ocirepositories",
            name="my-app",
            body={
                "metadata": {
                    "labels": {"kustomize.toolkit.fluxcd.io/reconcile": "disabled"}
                }
            },
        )
        assert _applied_kinds(create) == ["ResourceSetInputProvider", "ResourceSet"]
        assert "Monitor the wrapped source at 1.2.3" in result.output
        assert "wrap-source --name my-app --namespace org-acme --check" in result.output
        assert api.patch_namespaced_custom_object.call_args_list[-1].kwargs["body"] == {"metadata": {"annotations": {
            "reconcile.fluxcd.io/requestedAt": None, "reconcile.fluxcd.io/forceAt": None}}}

    def test_declined_prompt_changes_nothing(self):
        api = _api()
        result, create = _run(api, input_text="n\n")
        assert result.exit_code == 0, result.output
        assert create.call_count == 0
        api.patch_namespaced_custom_object.assert_not_called()

    def test_accepted_prompt_wraps(self):
        result, create = _run(_api(), input_text="y\n")
        assert result.exit_code == 0, result.output
        assert _applied_kinds(create) == ["ResourceSetInputProvider", "ResourceSet"]

    def test_next_steps_keep_the_context(self):
        result, _ = _run(_api(), ["-y", "--context", "my-mc"])
        assert result.exit_code == 0, result.output
        assert (
            "wrap-source --name my-app --namespace org-acme --check --context my-mc"
            in result.output
        )

    def test_other_export_stops_before_the_resource_set_and_reverts(self):
        api = _api(_oci(ref={"semver": "1.x"}), exported="1.3.0", rset_exists=True)
        result, create = _run(api, ["-y"])
        assert result.exit_code == 1, result.output
        assert "exports ['1.3.0'], expected [1.2.3]" in result.output
        assert _applied_kinds(create) == ["ResourceSetInputProvider"]
        deleted = [
            c.kwargs["plural"]
            for c in api.delete_namespaced_custom_object.call_args_list
        ]
        assert deleted == ["resourcesetinputproviders"]
        reenabled = api.patch_namespaced_custom_object.call_args_list[-1].kwargs
        assert reenabled["plural"] == "ocirepositories"
        assert reenabled["body"] == {
            "metadata": {"labels": {"kustomize.toolkit.fluxcd.io/reconcile": None}}
        }

    def test_existing_provider_is_untouched(self) -> None:
        api = _api()
        api.create_namespaced_custom_object.side_effect = ApiException(status=409)
        result, _ = _run(api, ["-y"])
        assert "failed to create ResourceSetInputProvider" in result.output
        api.delete_namespaced_custom_object.assert_not_called()

    def test_existing_set_is_untouched(self) -> None:
        api = _api()
        api.create_namespaced_custom_object.side_effect = [
            {"metadata": {"uid": "created"}}, ApiException(status=409)
        ]
        result, _ = _run(api, ["-y"])
        assert "failed to create ResourceSet " in result.output
        delete = api.delete_namespaced_custom_object
        assert delete.call_count == 1
        assert delete.call_args.kwargs["plural"] == "resourcesetinputproviders"
        assert delete.call_args.kwargs["body"] == {"preconditions": {"uid": "created"}}

    def test_already_removed_provider_is_harmless(self) -> None:
        api = _api(exported="1.3.0")
        api.delete_namespaced_custom_object.side_effect = _not_found()
        result, _ = _run(api, ["-y"])
        assert "exports ['1.3.0']" in result.output
        assert "failed to delete" not in result.output

    @pytest.mark.parametrize("failure", [None, "ocirepositories", "resourcesetinputproviders"])
    def test_monitor_failure_restores_range_after_set_deletion(self, failure: str | None) -> None:
        ref = {"semver": "1.x", "semverFilter": "^1"}
        oci = _oci(ref=ref)
        oci["metadata"]["labels"] = {}
        api = _api(oci)
        get = api.get_namespaced_custom_object.side_effect
        deleted: list[str] = []

        def read(**kw: str) -> dict:
            if kw["plural"] in deleted:
                raise _not_found()
            if kw["plural"] == "helmreleases":
                return {"status": {"conditions": []}}
            return get(**kw)

        def patch_object(**kw: object) -> None:
            if kw["plural"] == failure and "annotations" not in kw["body"]["metadata"]:
                raise ApiException(status=403)

        api.get_namespaced_custom_object.side_effect = read
        api.patch_namespaced_custom_object.side_effect = patch_object
        api.delete_namespaced_custom_object.side_effect = lambda **kw: deleted.append(kw["plural"])
        result, _ = _run(api, ["-y"])
        assert result.exit_code == 1, result.output
        assert "timed out waiting for HelmRelease" in result.output
        patches = _state_patches(api)
        assert [c.kwargs["plural"] for c in patches] == [
            "resourcesets", "ocirepositories", "resourcesetinputproviders"
        ]
        assert patches[1].kwargs["body"] == {
            "metadata": {"uid": "1234"},
            "spec": {"ref": {"tag": None, **ref}},
        }
        if failure == "ocirepositories":
            assert "failed to restore OCIRepository" in result.output
        elif failure:
            assert "failed to delete ResourceSetInputProvider" in result.output

    @pytest.mark.parametrize("ref, restored", [
        ({"semver": "1.x", "semverFilter": "^1"}, {"semver": "1.x", "includeTag": "^1", "limit": 1}),
        ({"semver": "1.x"}, {"semver": "1.x", "includeTag": None, "limit": 1}),
    ])
    def test_semver_source_exports_the_served_tag_first(self, ref, restored):
        # A tag pushed after preflight must not reach the cluster through the forced first export.
        api = _api(_oci(ref=ref), newer="1.3.0")
        result, create = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        assert create.call_args_list[0].kwargs["body"]["spec"]["filter"] == {
            "semver": ">=0.0.0", "includeTag": "^1\\.2\\.3$", "limit": 1,
        }
        [restore] = [c.kwargs for c in api.patch_namespaced_custom_object.call_args_list
                     if "spec" in c.kwargs["body"] and c.kwargs["plural"] == "resourcesetinputproviders"]
        # One merge patch: no state combines the range with a pending force request.
        assert restore["body"] == {
            "metadata": {"annotations": {
                "reconcile.fluxcd.io/requestedAt": None, "reconcile.fluxcd.io/forceAt": None}},
            "spec": {"filter": restored},
        }

    def test_failed_restore_keeps_the_pin_and_warns(self):
        api = _api(_oci(ref={"semver": "1.x"}))

        def patch_object(**kw):
            if "spec" in kw["body"]:
                raise ApiException(status=403)

        api.patch_namespaced_custom_object.side_effect = patch_object
        result, _ = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        assert "could not remove the export pin and the export request annotations" in result.output
        assert "set spec.filter as in the generated YAML" in result.output
        assert not api.delete_namespaced_custom_object.called

    def test_tag_source_needs_no_restore(self):
        api = _api()
        result, _ = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        assert not [c for c in api.patch_namespaced_custom_object.call_args_list if "spec" in c.kwargs["body"]]

    def test_source_outside_gitops_skips_the_reconcile_label(self):
        oci = _oci()
        oci["metadata"]["labels"] = {}
        api = _api(oci)
        result, create = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        # Only the label removal after the monitor: no reconcile label.
        [unprotect] = _state_patches(api)
        assert unprotect.kwargs["body"] == {"metadata": {"labels": {"giantswarm.io/prevent-deletion": None}}}
        assert _applied_kinds(create) == ["ResourceSetInputProvider", "ResourceSet"]
        assert "--check" not in result.output


class TestWrapSourceCheck:
    def test_passes_when_git_no_longer_has_the_source(self):
        result, create = _run(_api(adopted=True), ["--check"])
        assert result.exit_code == 0, result.output
        assert "Wrapped source verified" in result.output
        assert create.call_count == 0

    def test_fails_while_the_kustomization_still_has_the_source(self):
        inventory = {
            "status": {
                "inventory": {
                    "entries": [
                        {
                            "id": "org-acme_my-app_source.toolkit.fluxcd.io_OCIRepository",
                            "v": "v1",
                        },
                    ]
                }
            }
        }
        result, _ = _run(_api(kustomization=inventory, adopted=True), ["--check"])
        assert result.exit_code == 1
        assert (
            "still in the inventory of Kustomization flux-giantswarm/flux"
            in result.output
        )

    def test_source_outside_gitops_skips_the_inventory(self):
        oci = _oci()
        oci["metadata"]["labels"] = {}
        api = _api(oci, adopted=True)
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 0, result.output
        plurals = [
            c.kwargs["plural"] for c in api.get_namespaced_custom_object.call_args_list
        ]
        assert "kustomizations" not in plurals

    def test_missing_kustomization_is_no_inventory(self):
        api = _api(adopted=True)
        get = api.get_namespaced_custom_object.side_effect

        def no_kustomization(**kwargs):
            if kwargs["plural"] == "kustomizations":
                raise _not_found()
            return get(**kwargs)

        api.get_namespaced_custom_object.side_effect = no_kustomization
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 0, result.output

    def test_kustomization_read_error_fails(self):
        api = _api(adopted=True)
        get = api.get_namespaced_custom_object.side_effect

        def broken_kustomization(**kwargs):
            if kwargs["plural"] == "kustomizations":
                raise ApiException(status=500, reason="boom")
            return get(**kwargs)

        api.get_namespaced_custom_object.side_effect = broken_kustomization
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 1
        assert "failed to fetch Kustomization flux-giantswarm/flux" in result.output

    def test_fails_without_the_resource_set(self):
        result, _ = _run(_api(rset_exists=False, adopted=True), ["--check"])
        assert result.exit_code == 1
        assert "ResourceSet org-acme/my-app not found" in result.output

    def test_fails_when_the_resource_set_did_not_adopt_the_source(self):
        result, _ = _run(_api(), ["--check"])
        assert result.exit_code == 1
        assert "❌ OCIRepository org-acme/my-app is not adopted by ResourceSet org-acme/my-app" in result.output

    def test_fails_when_the_resource_set_does_not_manage_the_source(self):
        api = _api(adopted=True)
        get = api.get_namespaced_custom_object.side_effect

        def empty_inventory(**kwargs):
            obj = get(**kwargs)
            if kwargs["plural"] == "resourcesets":
                obj = copy.deepcopy(obj)
                obj["status"]["inventory"]["entries"] = []
            return obj

        api.get_namespaced_custom_object.side_effect = empty_inventory
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 1
        assert "❌ ResourceSet org-acme/my-app does not manage OCIRepository org-acme/my-app" in result.output
