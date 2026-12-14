import copy
from unittest.mock import MagicMock, patch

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
    "status": {"conditions": _READY},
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
    oci=None, helm_releases=None, exported="1.2.3", rset_exists=True, kustomization=None
):
    api = MagicMock()
    oci = _OCI if oci is None else oci
    objects = {
        "ocirepositories": oci,
        "helmreleases": _HR,
        "resourcesetinputproviders": {
            "metadata": {"labels": _FLUX_LABELS},
            "status": {
                "conditions": _READY,
                "exportedInputs": [{"id": "1", "tag": exported}],
            },
        },
        "resourcesets": {
            "metadata": {"labels": _FLUX_LABELS},
            "status": {"conditions": _READY},
        },
        "kustomizations": kustomization or {"status": {"inventory": {"entries": []}}},
    }

    def get(group, version, namespace, plural, name):
        if plural == "resourcesets" and not rset_exists:
            raise _not_found()
        if objects[plural] is None:
            raise _not_found()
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
        patch("migrator.apply_flux_resources.DynamicClient") as dyn,
        patch("migrator.wrapped_source.time.sleep"),
    ):
        result = CliRunner().invoke(
            cli,
            ["wrap-source", "--name", "my-app", "--namespace", "org-acme", *args],
            input=input_text,
        )
    return result, dyn


def _applied_kinds(dyn):
    return [c.kwargs["body"]["kind"] for c in dyn.return_value.request.call_args_list]


class TestWrapSourceOutput:
    def test_tag_source_is_pinned_exactly(self, tmp_path):
        out = tmp_path / "out.yaml"
        api = _api()
        result, dyn = _run(api, ["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        rsip, rset = yaml.safe_load_all(out.read_text())
        assert rsip["kind"] == "ResourceSetInputProvider"
        assert rsip["spec"]["url"] == "oci://gsoci.azurecr.io/charts/giantswarm/my-app"
        assert rsip["spec"]["filter"] == {"semver": "1.2.3", "limit": 1}
        assert rsip["spec"]["secretRef"] == {"name": "pull-secret"}
        assert "schedule" not in rsip["spec"]
        assert rset["spec"]["serviceAccountName"] == "automation"
        rendered = rset["spec"]["resources"][0]
        assert rendered["spec"]["ref"] == {"tag": "<< inputs.tag | quote >>"}
        assert rendered["metadata"] == {
            "name": "my-app",
            "namespace": "org-acme",
            "labels": {"giantswarm.io/prevent-deletion": "true"},
        }
        assert "status" not in rendered
        for obj in (rsip, rset):
            assert obj["metadata"]["labels"] == {
                "giantswarm.io/prevent-deletion": "true"
            }
        assert dyn.return_value.request.call_count == 0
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
        result, dyn = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        api.patch_namespaced_custom_object.assert_called_once_with(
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
        assert _applied_kinds(dyn) == ["ResourceSetInputProvider", "ResourceSet"]
        assert "Monitor the wrapped source at 1.2.3" in result.output
        assert "wrap-source --name my-app --namespace org-acme --check" in result.output

    def test_declined_prompt_changes_nothing(self):
        api = _api()
        result, dyn = _run(api, input_text="n\n")
        assert result.exit_code == 0, result.output
        assert dyn.return_value.request.call_count == 0
        api.patch_namespaced_custom_object.assert_not_called()

    def test_accepted_prompt_wraps(self):
        result, dyn = _run(_api(), input_text="y\n")
        assert result.exit_code == 0, result.output
        assert _applied_kinds(dyn) == ["ResourceSetInputProvider", "ResourceSet"]

    def test_next_steps_keep_the_context(self):
        result, _ = _run(_api(), ["-y", "--context", "my-mc"])
        assert result.exit_code == 0, result.output
        assert (
            "wrap-source --name my-app --namespace org-acme --check --context my-mc"
            in result.output
        )

    def test_other_export_stops_before_the_resource_set_and_reverts(self):
        api = _api(_oci(ref={"semver": "1.x"}), exported="1.3.0", rset_exists=False)
        result, dyn = _run(api, ["-y"])
        assert result.exit_code == 1, result.output
        assert "exports ['1.3.0'], expected [1.2.3]" in result.output
        assert _applied_kinds(dyn) == ["ResourceSetInputProvider"]
        deleted = [
            c.kwargs["plural"]
            for c in api.delete_namespaced_custom_object.call_args_list
        ]
        assert deleted == ["resourcesets", "resourcesetinputproviders"]
        reenabled = api.patch_namespaced_custom_object.call_args_list[-1].kwargs
        assert reenabled["plural"] == "ocirepositories"
        assert reenabled["body"] == {
            "metadata": {"labels": {"kustomize.toolkit.fluxcd.io/reconcile": None}}
        }

    def test_source_outside_gitops_skips_the_reconcile_label(self):
        oci = _oci()
        oci["metadata"]["labels"] = {}
        api = _api(oci)
        result, dyn = _run(api, ["-y"])
        assert result.exit_code == 0, result.output
        api.patch_namespaced_custom_object.assert_not_called()
        assert _applied_kinds(dyn) == ["ResourceSetInputProvider", "ResourceSet"]
        assert "--check" not in result.output


class TestWrapSourceCheck:
    def test_passes_when_git_no_longer_has_the_source(self):
        result, dyn = _run(_api(), ["--check"])
        assert result.exit_code == 0, result.output
        assert "Wrapped source verified" in result.output
        assert dyn.return_value.request.call_count == 0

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
        result, _ = _run(_api(kustomization=inventory), ["--check"])
        assert result.exit_code == 1
        assert (
            "still in the inventory of Kustomization flux-giantswarm/flux"
            in result.output
        )

    def test_source_outside_gitops_skips_the_inventory(self):
        oci = _oci()
        oci["metadata"]["labels"] = {}
        api = _api(oci)
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 0, result.output
        plurals = [
            c.kwargs["plural"] for c in api.get_namespaced_custom_object.call_args_list
        ]
        assert "kustomizations" not in plurals

    def test_missing_kustomization_is_no_inventory(self):
        api = _api()
        get = api.get_namespaced_custom_object.side_effect

        def no_kustomization(**kwargs):
            if kwargs["plural"] == "kustomizations":
                raise _not_found()
            return get(**kwargs)

        api.get_namespaced_custom_object.side_effect = no_kustomization
        result, _ = _run(api, ["--check"])
        assert result.exit_code == 0, result.output

    def test_kustomization_read_error_fails(self):
        api = _api()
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
        result, _ = _run(_api(rset_exists=False), ["--check"])
        assert result.exit_code == 1
        assert "ResourceSet org-acme/my-app not found" in result.output
