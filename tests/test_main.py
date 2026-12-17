from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner
from kubernetes.client.exceptions import ApiException

from fetcher import FetchError, FetchResult
from migrator import MigratorError
from main import cli


def _crd(*spec_fields):
    """A CustomResourceDefinition whose v1 schema has the given spec fields."""
    return {"spec": {"versions": [{"name": "v1", "schema": {"openAPIV3Schema": {"properties": {
        "spec": {"properties": {f: {} for f in spec_fields}}}}}}]}}


_FLUX_OPERATOR_CRDS = {
    "resourcesetinputproviders.fluxcd.controlplane.io": _crd("type", "url", "filter", "schedule"),
    "resourcesets.fluxcd.controlplane.io": _crd("inputsFrom", "resources", "dependsOn"),
}


def _fetch_result(app=None, catalog=None, referenced_configs=None, dependency_helm_releases=None,
                  pull_secret=None):
    return FetchResult(
        app=app or _APP_DICT,
        catalog=catalog or _CATALOG_DICT,
        referenced_configs=referenced_configs or {},
        dependency_helm_releases=dependency_helm_releases or {},
        pull_secret=pull_secret,
        flux_operator_crds=_FLUX_OPERATOR_CRDS,
    )


_APP_DICT = {
    "apiVersion": "application.giantswarm.io/v1alpha1",
    "kind": "App",
    "metadata": {"name": "my-app", "namespace": "giantswarm"},
    "spec": {
        "name": "my-app",
        "namespace": "monitoring",
        "version": "1.2.3",
        "catalog": "giantswarm",
        "catalogNamespace": "giantswarm",
    },
    "status": {"release": {"status": "deployed"}, "version": "1.2.3"},
}

_CATALOG_DICT = {
    "apiVersion": "application.giantswarm.io/v1alpha1",
    "kind": "Catalog",
    "metadata": {"name": "giantswarm", "namespace": "giantswarm"},
    "spec": {
        "repositories": [{"type": "oci", "URL": "oci://gsoci.azurecr.io/charts/giantswarm"}],
    },
}

_APP_DICT_WITH_SERVER_FIELDS = {
    **_APP_DICT,
    "metadata": {
        "name": "my-app",
        "namespace": "giantswarm",
        "uid": "abc-123",
        "resourceVersion": "99999",
        "generation": 3,
        "creationTimestamp": "2024-01-01T00:00:00Z",
        "selfLink": "/apis/application.giantswarm.io/v1alpha1/namespaces/giantswarm/apps/my-app",
        "managedFields": [{"manager": "app-operator", "operation": "Apply"}],
        "labels": {"app": "my-app"},
        "annotations": {
            "kubectl.kubernetes.io/last-applied-configuration": '{"apiVersion":"..."}',
            "some-annotation": "keep-me",
        },
    },
}


_APP_DICT_FLUX = {
    **_APP_DICT,
    "metadata": {
        **_APP_DICT["metadata"],
        "labels": {
            "kustomize.toolkit.fluxcd.io/name": "my-app",
            "kustomize.toolkit.fluxcd.io/namespace": "flux-system",
        },
    },
}

_APP_WITH_NAMESPACE_CONFIG = {
    **_APP_DICT,
    "spec": {**_APP_DICT["spec"], "namespaceConfig": {"annotations": {"linkerd.io/inject": "enabled"}}},
}

_APP_WITH_KUBECONFIG_MISMATCH = {
    "apiVersion": "application.giantswarm.io/v1alpha1",
    "kind": "App",
    "metadata": {"name": "my-app", "namespace": "org-giantswarm"},
    "spec": {
        "name": "my-app",
        "namespace": "monitoring",
        "version": "1.2.3",
        "catalog": "giantswarm",
        "kubeConfig": {"inCluster": False, "secret": {"name": "example-kubeconfig", "namespace": "other-ns"}},
    },
}




class TestMigrateCommand:
    def _run(self, args=None, input_text=None):
        runner = CliRunner()
        return runner.invoke(cli, ["migrate"] + (args or []), input=input_text)

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    def test_fetch_error_exits_nonzero(self):
        with patch("fetcher.fetch", side_effect=FetchError("App giantswarm/my-app not found")):
            result = self._run(self._args())
        assert result.exit_code != 0

    def test_fetch_error_message_printed(self):
        with patch("fetcher.fetch", side_effect=FetchError("App giantswarm/my-app not found")):
            result = self._run(self._args())
        assert "❌" in result.output

    def test_preflight_error_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_WITH_KUBECONFIG_MISMATCH)):
            result = self._run(self._args())
        assert result.exit_code != 0

    def test_preflight_warning_continues(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_WITH_NAMESPACE_CONFIG)):
            result = self._run(self._args(), input_text="n\n")
        assert "⚠️" in result.output

    def test_flux_yaml_printed_to_stdout(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "---" in result.output

    def test_flux_yaml_contains_helm_release(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "kind: HelmRelease" in result.output

    def test_user_declines_exits_zero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert result.exit_code == 0

    def _mock_api(self):
        return MagicMock()

    def test_confirms_exits_zero(self):
        mock_api = self._mock_api()
        mock_api.get_namespaced_custom_object.return_value = {
            "status": {"conditions": [{"type": "Ready", "status": "True", "reason": "InstallSucceeded"}]},
        }
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"):
            result = self._run(self._args(), input_text="y\nN\n")  # y=migrate, N=skip cleanup
        assert result.exit_code == 0

    def test_suspend_section_shown(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._mock_api()):
            result = self._run(self._args(), input_text="y\n")
        assert "Suspend giantswarm/my-app" in result.output

    def test_step_description_shown_with_checkmark_on_success(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._mock_api()):
            result = self._run(self._args(), input_text="y\n")
        assert "✅" in result.output
        assert "app-operator.giantswarm.io/paused" in result.output

    def test_skipped_flux_step_shows_info_message(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._mock_api()):
            result = self._run(self._args(), input_text="y\n")
        assert "kustomize.toolkit.fluxcd.io/name" in result.output
        assert "not detected" in result.output

    def test_load_client_error_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", side_effect=MigratorError("bad context")):
            result = self._run(self._args(), input_text="y\n")
        assert result.exit_code != 0

    def test_load_client_error_message_printed(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", side_effect=MigratorError("bad context")):
            result = self._run(self._args(), input_text="y\n")
        assert "bad context" in result.output

    def test_step_failure_exits_nonzero(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\ny\n")
        assert result.exit_code != 0

    def test_step_failure_message_printed(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\ny\n")
        assert "failed to patch App" in result.output

    def test_missing_chart_cr_hard_fails_instead_of_proceeding_to_apply(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api), \
             patch("migrator.apply_flux_resources.DynamicClient") as mock_dynamic:
            result = self._run(self._args(), input_text="y\nn\n")
        assert result.exit_code != 0
        assert "failed to fetch Chart" in result.output
        mock_dynamic.assert_not_called()

    def test_step_failure_asks_to_revert(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\ny\n")
        assert "Revert changes?" in result.output

    def test_step_failure_reverts_when_confirmed(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\ny\n")
        assert "Reverting" in result.output

    def test_step_failure_skips_revert_when_declined(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\nn\n")
        assert "Skipping revert" in result.output

    def test_revert_notes_printed_when_revert_declined(self):
        already_paused_app = {
            **_APP_DICT,
            "metadata": {
                **_APP_DICT["metadata"],
                "annotations": {"app-operator.giantswarm.io/paused": "true"},
            },
        }
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = {}
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result(app=already_paused_app)), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\nn\n")
        assert "was already paused" in result.output
        assert "kubectl annotate app" in result.output

    def test_revert_notes_printed_after_revert(self):
        # App already paused: SuspendApp skips (no patch), SuspendChart fails → revert prints note
        already_paused_app = {
            **_APP_DICT,
            "metadata": {
                **_APP_DICT["metadata"],
                "annotations": {"app-operator.giantswarm.io/paused": "true"},
            },
        }
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = {}  # SuspendChart GET succeeds
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)  # SuspendChart PATCH fails
        with patch("fetcher.fetch", return_value=_fetch_result(app=already_paused_app)), \
             patch("migrator.load_client", return_value=api):
            result = self._run(self._args(), input_text="y\ny\n")
        assert "was already paused" in result.output
        assert "kubectl annotate app" in result.output

    def test_revert_failure_message_printed(self):
        api = MagicMock()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403)
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api), \
             patch("migrator.MigrationRunner.revert_all", side_effect=MigratorError("revert boom")):
            result = self._run(self._args(), input_text="y\ny\n")
        assert "revert failed" in result.output

    def test_context_forwarded_to_fetcher(self):
        with patch("fetcher.fetch", return_value=_fetch_result()) as mock_fetch:
            self._run(self._args() + ["--context", "my-context"], input_text="n\n")
        mock_fetch.assert_called_once_with("my-app", "giantswarm", "my-context", None, flux_operator_crds=False)

    def test_no_context_passes_none_to_fetcher(self):
        with patch("fetcher.fetch", return_value=_fetch_result()) as mock_fetch:
            self._run(self._args(), input_text="n\n")
        mock_fetch.assert_called_once_with("my-app", "giantswarm", None, None, flux_operator_crds=False)

    def test_section_headers_appear_in_output(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "Fetch" in result.output
        assert "Preflight" in result.output
        assert "Resolve" in result.output
        assert "Generated Flux resources" in result.output
        assert "Confirm" in result.output

    def test_resolve_section_shows_auto_resolved_key(self):
        refs = {("ConfigMap", "my-cm", "giantswarm"): {"data": {"configmap-values.yaml": "x"}}}
        app = {**_APP_DICT, "spec": {**_APP_DICT["spec"],
               "config": {"configMap": {"name": "my-cm", "namespace": "giantswarm"}}}}
        with patch("fetcher.fetch", return_value=_fetch_result(app=app, referenced_configs=refs)):
            result = self._run(self._args(), input_text="n\n")
        assert "my-cm" in result.output
        assert "configmap-values.yaml" in result.output

    def test_fetch_step_shows_app_name_and_version(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "my-app" in result.output
        assert "1.2.3" in result.output

    def test_fetch_step_displays_app_cr_yaml(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "kind: App" in result.output

    def test_fetch_step_strips_server_fields_from_app_cr(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_DICT_WITH_SERVER_FIELDS)):
            result = self._run(self._args(), input_text="n\n")
        assert "abc-123" not in result.output
        assert "resourceVersion" not in result.output

    def test_suspend_chart_cr_step_shown_on_success(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._mock_api()):
            result = self._run(self._args(), input_text="y\n")
        assert "chart-operator.giantswarm.io/paused" in result.output

    def test_in_cluster_app_does_not_call_load_wc_client(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._mock_api()), \
             patch("migrator.load_wc_client") as mock_load_wc:
            self._run(self._args(), input_text="y\n")
        mock_load_wc.assert_not_called()

    def _remote_app(self):
        return {
            **_APP_DICT,
            "spec": {
                **_APP_DICT["spec"],
                "kubeConfig": {
                    "inCluster": False,
                    "secret": {"name": "my-cluster-kubeconfig", "namespace": "giantswarm"},
                },
            },
        }

    def test_remote_cluster_app_calls_load_wc_client(self):
        mock_wc_api = MagicMock()
        with patch("fetcher.fetch", return_value=_fetch_result(app=self._remote_app())), \
             patch("migrator.load_client", return_value=self._mock_api()), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", return_value=mock_wc_api) as mock_load_wc:
            self._run(self._args(), input_text="y\n")
        mock_load_wc.assert_called_once()

    def test_load_wc_client_error_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=self._remote_app())), \
             patch("migrator.load_client", return_value=self._mock_api()), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", side_effect=MigratorError("bad kubeconfig secret")):
            result = self._run(self._args(), input_text="y\n")
        assert result.exit_code != 0

    def test_load_wc_client_error_message_printed(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=self._remote_app())), \
             patch("migrator.load_client", return_value=self._mock_api()), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", side_effect=MigratorError("bad kubeconfig secret")):
            result = self._run(self._args(), input_text="y\n")
        assert "bad kubeconfig secret" in result.output

    def test_fetch_step_shows_catalog_type(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "oci" in result.output

    def test_no_issues_message_when_preflight_clean(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args(), input_text="n\n")
        assert "No issues found" in result.output

    def test_preflight_summary_shown_when_warnings(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_WITH_NAMESPACE_CONFIG)):
            result = self._run(self._args(), input_text="n\n")
        assert "warning" in result.output.lower()

    def test_dep_helmrelease_missing_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result(dependency_helm_releases={"coredns": None})):
            result = self._run(self._args())
        assert result.exit_code != 0

    def test_dep_helmrelease_missing_shows_error(self):
        with patch("fetcher.fetch", return_value=_fetch_result(dependency_helm_releases={"coredns": None})):
            result = self._run(self._args())
        assert "coredns" in result.output

    def test_dep_info_note_shown_when_deps_present(self):
        hr = {"metadata": {"name": "coredns"}}
        with patch("fetcher.fetch", return_value=_fetch_result(dependency_helm_releases={"coredns": hr})):
            result = self._run(self._args(), input_text="n\n")
        assert "existence only" in result.output
        assert "giantswarm/coredns" in result.output

    def _apply_failing_api(self):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = {}  # SuspendChart GET
        return api

    def test_apply_step_failure_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._apply_failing_api()), \
             patch("migrator.apply_flux_resources.DynamicClient") as mock_dyn_cls:
            mock_dyn_cls.return_value.request.side_effect = ApiException(status=500)
            result = self._run(self._args(), input_text="y\ny\n")
        assert result.exit_code != 0

    def test_apply_step_failure_asks_to_revert(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._apply_failing_api()), \
             patch("migrator.apply_flux_resources.DynamicClient") as mock_dyn_cls:
            mock_dyn_cls.return_value.request.side_effect = ApiException(status=500)
            result = self._run(self._args(), input_text="y\ny\n")
        assert "Revert changes?" in result.output

    def test_apply_step_failure_skips_revert_when_declined(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._apply_failing_api()), \
             patch("migrator.apply_flux_resources.DynamicClient") as mock_dyn_cls:
            mock_dyn_cls.return_value.request.side_effect = ApiException(status=500)
            result = self._run(self._args(), input_text="y\nn\n")
        assert "Skipping revert" in result.output

    def test_dry_run_exits_zero_without_input(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run"])
        assert result.exit_code == 0

    def test_dry_run_does_not_show_confirm_section(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run"])
        assert "Confirm" not in result.output

    def test_dry_run_shows_halt_message(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run"])
        assert "✅ Dry run complete" in result.output

    def test_dry_run_does_not_call_load_client(self):
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client") as mock_load:
            self._run(self._args() + ["--dry-run"])
        mock_load.assert_not_called()

    def test_dry_run_still_displays_generated_flux_resources(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run"])
        assert "kind: HelmRelease" in result.output

    def test_dry_run_preflight_error_still_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_WITH_KUBECONFIG_MISMATCH)):
            result = self._run(self._args() + ["--dry-run"])
        assert result.exit_code != 0

    def test_output_file_contains_helm_release(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            with patch("fetcher.fetch", return_value=_fetch_result()):
                runner.invoke(cli, ["migrate"] + self._args() + ["--output", "out.yaml"], input="n\n")
            with open("out.yaml") as f:
                docs = list(yaml.safe_load_all(f))
        assert any(d.get("kind") == "HelmRelease" for d in docs if d)

    def test_output_file_save_message_shown(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            with patch("fetcher.fetch", return_value=_fetch_result()):
                result = runner.invoke(cli, ["migrate"] + self._args() + ["--output", "out.yaml"], input="n\n")
        assert "✅ Conversion result saved to out.yaml!" in result.output

    def test_dry_run_with_output_writes_file(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            with patch("fetcher.fetch", return_value=_fetch_result()):
                result = runner.invoke(cli, ["migrate"] + self._args() + ["--dry-run", "--output", "out.yaml"])
            assert result.exit_code == 0
            with open("out.yaml") as f:
                docs = list(yaml.safe_load_all(f))
        assert any(d.get("kind") == "HelmRelease" for d in docs if d)

    def test_output_bad_path_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--output", "/"])
        assert result.exit_code != 0

    def _successful_migration_mocks(self, app=None):
        mock_api = MagicMock()
        mock_api.get_namespaced_custom_object.return_value = {
            "metadata": {"annotations": {}, "finalizers": []},
            "status": {"conditions": [{"type": "Ready", "status": "True", "reason": "InstallSucceeded"}]},
        }
        fetch_result = _fetch_result(app=app or _APP_DICT)
        return mock_api, fetch_result

    def test_cleanup_section_shown_after_successful_migration(self):
        mock_api, fetch_result = self._successful_migration_mocks()
        with patch("fetcher.fetch", return_value=fetch_result), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"):
            result = self._run(self._args(), input_text="y\n")
        assert "Clean-up" in result.output

    def test_flux_managed_app_prints_cleanup_instructions(self):
        mock_api, fetch_result = self._successful_migration_mocks(app=_APP_DICT_FLUX)
        with patch("fetcher.fetch", return_value=fetch_result), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"):
            result = self._run(self._args(), input_text="y\n")
        assert "python main.py cleanup --name my-app --namespace giantswarm" in result.output
        assert "operatorkit.giantswarm.io/app-operator-app" in result.output
        assert "operatorkit.giantswarm.io/chart-operator-chart" in result.output

    def test_non_flux_cleanup_confirmed_deletes_and_shows_success(self):
        mock_api, fetch_result = self._successful_migration_mocks()
        with patch("fetcher.fetch", return_value=fetch_result), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("main.delete_app_and_chart", return_value=[]) as mock_delete:
            result = self._run(self._args(), input_text="y\ny\n")
        mock_delete.assert_called_once_with(mock_api, mock_api, fetch_result.app)
        assert "✅ App CR and Chart CR deleted." in result.output

    def test_non_flux_cleanup_prints_notes_from_delete(self):
        mock_api, fetch_result = self._successful_migration_mocks()
        note = "Chart giantswarm/my-app not found — skipped, nothing to delete."
        with patch("fetcher.fetch", return_value=fetch_result), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("main.delete_app_and_chart", return_value=[note]):
            result = self._run(self._args(), input_text="y\ny\n")
        assert note in result.output
        assert "✅ App CR and Chart CR deleted." not in result.output
        assert "✅ App CR deleted." in result.output

    def test_non_flux_cleanup_failure_exits_nonzero(self):
        mock_api, fetch_result = self._successful_migration_mocks()
        with patch("fetcher.fetch", return_value=fetch_result), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("main.delete_app_and_chart", side_effect=MigratorError("delete failed"), return_value=[]):
            result = self._run(self._args(), input_text="y\ny\n")
        assert result.exit_code != 0
        assert "delete failed" in result.output


class TestStripServerFields:
    def setup_method(self):
        from main import _strip_server_fields
        self.strip = _strip_server_fields

    def test_doc_without_metadata_returned_unchanged(self):
        doc = {"kind": "Unknown", "spec": {}}
        assert self.strip(doc) is doc

    def test_annotations_key_removed_when_only_server_annotation_present(self):
        doc = {
            "kind": "App",
            "metadata": {
                "name": "x",
                "annotations": {
                    "kubectl.kubernetes.io/last-applied-configuration": "...",
                },
            },
        }
        result = self.strip(doc)
        assert "annotations" not in result["metadata"]


_APP_WITH_MULTIKEY_CONFIG = {
    **_APP_DICT,
    "spec": {**_APP_DICT["spec"],
             "config": {"configMap": {"name": "my-cm", "namespace": "giantswarm"}}},
}

_MULTIKEY_REFS = {("ConfigMap", "my-cm", "giantswarm"): {"data": {"values.yaml": "x", "alt.yaml": "y"}}}


class TestNonInteractiveFlags:
    def _run(self, args=None, input_text=None):
        return CliRunner().invoke(cli, ["migrate"] + (args or []), input=input_text)

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    def _ready_api(self):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = {
            "status": {"conditions": [{"type": "Ready", "status": "True", "reason": "InstallSucceeded"}]},
        }
        return api

    def test_malformed_values_key_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run", "--values-key", "garbage"])
        assert result.exit_code != 0

    def test_malformed_values_key_shows_format_hint(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run", "--values-key", "garbage"])
        assert "KIND/NAME=KEY" in result.output

    def test_values_key_pre_answers_prompt_in_dry_run(self):
        with patch("fetcher.fetch",
                   return_value=_fetch_result(app=_APP_WITH_MULTIKEY_CONFIG, referenced_configs=_MULTIKEY_REFS)), \
             patch("click.prompt") as mock_prompt:
            result = self._run(self._args() + ["--dry-run", "--values-key", "ConfigMap/my-cm=alt.yaml"])
        mock_prompt.assert_not_called()
        assert result.exit_code == 0
        assert "(--values-key)" in result.output

    def test_assume_yes_without_values_key_errors_on_multikey(self):
        with patch("fetcher.fetch",
                   return_value=_fetch_result(app=_APP_WITH_MULTIKEY_CONFIG, referenced_configs=_MULTIKEY_REFS)):
            result = self._run(self._args() + ["--dry-run", "--assume-yes"])
        assert result.exit_code != 0
        assert "multiple keys" in result.output

    def test_assume_yes_skips_proceed_prompt(self):
        with patch("fetcher.fetch", return_value=_fetch_result(app=_APP_DICT_FLUX)), \
             patch("migrator.load_client", return_value=self._ready_api()), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"):
            result = self._run(self._args() + ["--assume-yes"])  # no input supplied
        assert result.exit_code == 0
        assert "--assume-yes" in result.output

    def test_assume_yes_does_not_auto_confirm_cr_deletion(self):
        # Non-Flux app reaches the destructive delete prompt; --assume-yes must NOT auto-confirm it.
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=self._ready_api()), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("main.delete_app_and_chart", return_value=[]) as mock_delete:
            self._run(self._args() + ["--assume-yes"], input_text="n\n")
        mock_delete.assert_not_called()


class TestCleanupCommand:
    def _run(self, args=None, input_text=None):
        return CliRunner().invoke(cli, ["cleanup"] + (args or []), input=input_text)

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    def _mock_api(self, app=None):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = app or _APP_DICT
        return api

    def test_app_not_found_exits_zero(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0

    def test_app_not_found_prints_info_and_skips_delete(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        with patch("migrator.load_client", return_value=api), \
             patch("main.delete_app_and_chart") as mock_delete:
            result = self._run(self._args())
        assert "ℹ️" in result.output
        mock_delete.assert_not_called()

    def test_app_fetch_other_error_exits_nonzero(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=500, reason="boom")
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "❌" in result.output
        assert "boom" in result.output

    def test_load_client_failure_exits_nonzero(self):
        with patch("migrator.load_client", side_effect=MigratorError("bad context")):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "bad context" in result.output

    def test_verification_failure_exits_nonzero_and_prints_all_failures(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=["failure one", "failure two"]), \
             patch("main.delete_app_and_chart") as mock_delete:
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "failure one" in result.output
        assert "failure two" in result.output
        mock_delete.assert_not_called()

    def test_verification_success_prints_checkmark(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[]):
            result = self._run(self._args() + ["--dry-run"])
        assert "✅" in result.output

    def test_dry_run_exits_zero_without_deleting(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart") as mock_delete:
            result = self._run(self._args() + ["--dry-run"])
        assert result.exit_code == 0
        assert "Dry run complete" in result.output
        mock_delete.assert_not_called()

    def test_dry_run_shows_what_will_be_deleted(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]):
            result = self._run(self._args() + ["--dry-run"])
        assert "Chart giantswarm/my-app" in result.output
        assert "App giantswarm/my-app" in result.output

    def test_flux_managed_app_shows_gitops_warning(self):
        api = self._mock_api(app=_APP_DICT_FLUX)
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]):
            result = self._run(self._args() + ["--dry-run"])
        assert "gitops" in result.output.lower()

    def test_non_flux_app_shows_no_gitops_warning(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]):
            result = self._run(self._args() + ["--dry-run"])
        assert "gitops" not in result.output.lower()

    def test_prompt_declined_exits_zero_without_deleting(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart") as mock_delete:
            result = self._run(self._args(), input_text="n\n")
        assert result.exit_code == 0
        mock_delete.assert_not_called()

    def test_prompt_confirmed_deletes(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[]) as mock_delete:
            result = self._run(self._args(), input_text="y\n")
        assert result.exit_code == 0
        mock_delete.assert_called_once_with(api, api, _APP_DICT)

    def test_assume_yes_deletes_without_prompting(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[]) as mock_delete:
            result = self._run(self._args() + ["--assume-yes"])  # no input supplied
        assert result.exit_code == 0
        mock_delete.assert_called_once()

    def _remote_app(self):
        return {
            **_APP_DICT,
            "spec": {
                **_APP_DICT["spec"],
                "kubeConfig": {
                    "inCluster": False,
                    "secret": {"name": "my-cluster-kubeconfig", "namespace": "giantswarm"},
                },
            },
        }

    def test_remote_cluster_app_calls_load_wc_client(self):
        api = self._mock_api(app=self._remote_app())
        mock_wc_api = MagicMock()
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", return_value=mock_wc_api) as mock_load_wc, \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[]) as mock_delete:
            result = self._run(self._args() + ["--assume-yes"])
        mock_load_wc.assert_called_once()
        mock_delete.assert_called_once_with(api, mock_wc_api, self._remote_app())
        assert result.exit_code == 0

    def test_load_wc_client_failure_exits_nonzero_before_delete(self):
        api = self._mock_api(app=self._remote_app())
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", side_effect=MigratorError("bad kubeconfig secret")), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart") as mock_delete:
            result = self._run(self._args() + ["--assume-yes"])
        assert result.exit_code != 0
        assert "bad kubeconfig secret" in result.output
        mock_delete.assert_not_called()

    def test_delete_failure_exits_nonzero(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", side_effect=MigratorError("delete failed")):
            result = self._run(self._args() + ["--assume-yes"])
        assert result.exit_code != 0
        assert "delete failed" in result.output

    def test_notes_from_delete_are_printed(self):
        api = self._mock_api()
        note = "Chart giantswarm/my-app not found — skipped, nothing to delete."
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[note]):
            result = self._run(self._args() + ["--assume-yes"])
        assert note in result.output
        assert "✅ App CR and Chart CR deleted." not in result.output
        assert "✅ App CR deleted." in result.output

    def test_happy_path_prints_success(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api), \
             patch("main.verify_migration", return_value=[]), \
             patch("main.delete_app_and_chart", return_value=[]):
            result = self._run(self._args() + ["--assume-yes"])
        assert result.exit_code == 0
        assert "✅ App CR and Chart CR deleted." in result.output


class TestPullSecretFlag:
    def _run(self, args=None, input_text=None):
        runner = CliRunner()
        return runner.invoke(cli, ["migrate"] + (args or []), input=input_text)

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    _DOCKER_SECRET = {"type": "kubernetes.io/dockerconfigjson", "data": {".dockerconfigjson": "e30="}}

    def test_name_forwarded_to_fetcher(self):
        with patch("fetcher.fetch", return_value=_fetch_result(pull_secret=self._DOCKER_SECRET)) as mock_fetch:
            self._run(self._args() + ["--pull-secret", "regcred", "--dry-run"])
        mock_fetch.assert_called_once_with("my-app", "giantswarm", None, "regcred", flux_operator_crds=False)

    def test_secret_ref_appears_in_generated_source(self):
        with patch("fetcher.fetch", return_value=_fetch_result(pull_secret=self._DOCKER_SECRET)):
            result = self._run(self._args() + ["--pull-secret", "regcred", "--dry-run"])
        assert "secretRef" in result.output

    def test_missing_secret_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result(pull_secret=None)):
            result = self._run(self._args() + ["--pull-secret", "regcred", "--dry-run"])
        assert result.exit_code == 1

    def test_missing_secret_message_shown(self):
        with patch("fetcher.fetch", return_value=_fetch_result(pull_secret=None)):
            result = self._run(self._args() + ["--pull-secret", "regcred", "--dry-run"])
        assert "regcred" in result.output and "not found" in result.output

    def test_wrong_shape_warns_but_continues(self):
        wrong = {"type": "Opaque", "data": {"username": "dXNlcg=="}}
        with patch("fetcher.fetch", return_value=_fetch_result(pull_secret=wrong)):
            result = self._run(self._args() + ["--pull-secret", "regcred", "--dry-run"])
        assert result.exit_code == 0
        assert "Dry run complete" in result.output

    def test_no_flag_leaves_source_unauthenticated(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--dry-run"])
        assert "secretRef" not in result.output


class TestSuspendCommand:
    def _run(self, args=None):
        return CliRunner().invoke(cli, ["suspend"] + (args or []))

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    def _mock_api(self, app=None, chart_cr=None):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = [
            app or _APP_DICT,
            chart_cr if chart_cr is not None else {"metadata": {"name": "my-app", "namespace": "giantswarm"}},
        ]
        return api

    def test_app_not_found_exits_zero(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "ℹ️" in result.output

    def test_happy_path_pauses_app_and_chart_and_exits_zero(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "✅" in result.output
        annotate_calls = [
            c.kwargs["body"]["metadata"]["annotations"]
            for c in api.patch_namespaced_custom_object.call_args_list
        ]
        assert {"app-operator.giantswarm.io/paused": "true"} in annotate_calls
        assert {"chart-operator.giantswarm.io/paused": "true"} in annotate_calls

    def test_already_paused_app_shows_already_set_not_checkmark(self):
        app = {
            **_APP_DICT,
            "metadata": {**_APP_DICT["metadata"], "annotations": {"app-operator.giantswarm.io/paused": "true"}},
        }
        api = self._mock_api(app=app)
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "already set, nothing to do" in result.output

    def test_chart_not_found_shows_skip_message(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = [_APP_DICT, ApiException(status=404)]
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "Chart CR giantswarm/my-app not found — skipped" in result.output

    def test_step_failure_exits_nonzero(self):
        api = self._mock_api()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403, reason="forbidden")
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "❌" in result.output

    def test_load_client_failure_exits_nonzero(self):
        with patch("migrator.load_client", side_effect=MigratorError("bad context")):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "bad context" in result.output

    def _remote_app(self):
        return {
            **_APP_DICT,
            "spec": {
                **_APP_DICT["spec"],
                "kubeConfig": {
                    "inCluster": False,
                    "secret": {"name": "my-cluster-kubeconfig", "namespace": "giantswarm"},
                },
            },
        }

    def test_remote_cluster_app_calls_load_wc_client(self):
        api = self._mock_api(app=self._remote_app())
        mock_wc_api = MagicMock()
        mock_wc_api.get_namespaced_custom_object.return_value = {
            "metadata": {"name": "my-app", "namespace": "giantswarm"}
        }
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", return_value=mock_wc_api) as mock_load_wc:
            result = self._run(self._args())
        mock_load_wc.assert_called_once()
        assert result.exit_code == 0

    def test_load_wc_client_failure_exits_nonzero(self):
        api = self._mock_api(app=self._remote_app())
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", side_effect=MigratorError("bad kubeconfig secret")):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "bad kubeconfig secret" in result.output


class TestResumeCommand:
    def _run(self, args=None):
        return CliRunner().invoke(cli, ["resume"] + (args or []))

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm"]

    def _mock_api(self, app=None):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = app or _APP_DICT
        return api

    def test_happy_path_unpauses_app_and_chart_and_exits_zero(self):
        api = self._mock_api()
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "✅" in result.output
        annotate_calls = [
            c.kwargs["body"]["metadata"]["annotations"]
            for c in api.patch_namespaced_custom_object.call_args_list
        ]
        assert {"app-operator.giantswarm.io/paused": None} in annotate_calls
        assert {"chart-operator.giantswarm.io/paused": None} in annotate_calls

    def test_app_not_found_exits_zero(self):
        api = MagicMock()
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "ℹ️" in result.output

    def test_chart_not_found_shows_skip_note_and_app_only_message(self):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = _APP_DICT
        api.patch_namespaced_custom_object.side_effect = [None, ApiException(status=404)]
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code == 0
        assert "Chart giantswarm/my-app not found — skipped, nothing to resume." in result.output
        assert "✅ App CR unpaused." in result.output
        assert "✅ App CR and Chart CR unpaused." not in result.output

    def test_step_failure_exits_nonzero(self):
        api = self._mock_api()
        api.patch_namespaced_custom_object.side_effect = ApiException(status=403, reason="forbidden")
        with patch("migrator.load_client", return_value=api):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "❌" in result.output

    def test_load_client_failure_exits_nonzero(self):
        with patch("migrator.load_client", side_effect=MigratorError("bad context")):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "bad context" in result.output

    def _remote_app(self):
        return {
            **_APP_DICT,
            "spec": {
                **_APP_DICT["spec"],
                "kubeConfig": {
                    "inCluster": False,
                    "secret": {"name": "my-cluster-kubeconfig", "namespace": "giantswarm"},
                },
            },
        }

    def test_remote_cluster_app_calls_load_wc_client(self):
        api = self._mock_api(app=self._remote_app())
        mock_wc_api = MagicMock()
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", return_value=mock_wc_api) as mock_load_wc:
            result = self._run(self._args())
        mock_load_wc.assert_called_once()
        assert result.exit_code == 0

    def test_load_wc_client_failure_exits_nonzero(self):
        api = self._mock_api(app=self._remote_app())
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client", return_value=MagicMock()), \
             patch("migrator.load_wc_client", side_effect=MigratorError("bad kubeconfig secret")):
            result = self._run(self._args())
        assert result.exit_code != 0
        assert "bad kubeconfig secret" in result.output


class TestOverrideRegistryUrlFlag:
    def _run(self, args=None):
        runner = CliRunner()
        return runner.invoke(cli, ["migrate"] + (args or []))

    def _args(self):
        return ["--name", "my-app", "--namespace", "giantswarm", "--dry-run"]

    def test_host_replaced_in_generated_url(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "gsociprivate.azurecr.io"])
        assert "oci://gsociprivate.azurecr.io/charts/giantswarm/my-app" in result.output

    def test_info_line_printed(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "gsociprivate.azurecr.io"])
        assert "Registry host overridden to gsociprivate.azurecr.io." in result.output

    def test_scheme_stripped_from_info_line(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "oci://gsociprivate.azurecr.io"])
        assert "Registry host overridden to gsociprivate.azurecr.io." in result.output

    def test_trailing_slash_accepted(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "gsociprivate.azurecr.io/"])
        assert result.exit_code == 0
        assert "oci://gsociprivate.azurecr.io/charts/giantswarm/my-app" in result.output

    def test_port_kept(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "registry.local:5000"])
        assert "oci://registry.local:5000/charts/giantswarm/my-app" in result.output

    def test_path_in_value_rejected(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "mirror.local/charts"])
        assert result.exit_code == 2
        assert "host" in result.output

    def test_query_in_value_rejected(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "oci://host?foo=bar"])
        assert result.exit_code == 2
        assert "host" in result.output

    def test_fragment_in_value_rejected(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "host#frag"])
        assert result.exit_code == 2
        assert "host" in result.output

    def test_empty_value_rejected(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", ""])
        assert result.exit_code == 2

    def test_contradicting_scheme_exits_nonzero(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args() + ["--override-registry-url", "https://mirror.local"])
        assert result.exit_code == 1

    def test_no_flag_keeps_catalog_host(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = self._run(self._args())
        assert "oci://gsoci.azurecr.io/charts/giantswarm/my-app" in result.output
        assert "Registry host overridden" not in result.output


_CLUSTER_APP = {
    "apiVersion": "application.giantswarm.io/v1alpha1",
    "kind": "App",
    "metadata": {"name": "mycluster", "namespace": "org-acme"},
    "spec": {
        "name": "cluster-aws",
        "namespace": "org-acme",
        "version": "7.2.5",
        "catalog": "cluster",
        "kubeConfig": {"inCluster": True},
    },
    "status": {"release": {"status": "deployed"}, "version": "7.2.5"},
}

_CLUSTER_APP_FLUX = {
    **_CLUSTER_APP,
    "metadata": {**_CLUSTER_APP["metadata"], "labels": {
        "kustomize.toolkit.fluxcd.io/name": "flux",
        "kustomize.toolkit.fluxcd.io/namespace": "flux-giantswarm",
    }},
}

_CLUSTER_CATALOG = {
    "metadata": {"name": "cluster", "namespace": "giantswarm"},
    "spec": {"repositories": [{"type": "oci", "URL": "oci://gsoci.azurecr.io/charts/giantswarm/"}]},
}


def _release_facts(**overrides):
    from fetcher import ReleaseChartFacts
    values = dict(
        provider="aws",
        clusters=[{"metadata": {"name": "mycluster",
                                "labels": {"release.giantswarm.io/version": "34.0.0"}}}],
        release_version="34.0.0",
        release_cr={"spec": {"components": [{"name": "cluster-aws", "version": "7.2.5"}]}},
        published=True,
    )
    values.update(overrides)
    return ReleaseChartFacts(**values)


def _cluster_fetch_result(app=_CLUSTER_APP, crds=_FLUX_OPERATOR_CRDS, **facts):
    return FetchResult(app=app, catalog=_CLUSTER_CATALOG, release_chart=_release_facts(**facts),
                       flux_operator_crds=crds)



_RSIP_FINALIZER = "fluxcd.controlplane.io/finalizer"

# One status that every kind of a wrapped cluster chart reports when it is Ready at 34.0.0.
_WRAPPED_CLUSTER_STATUS = {
    "conditions": [{"type": "Ready", "status": "True", "reason": "InstallSucceeded"}],
    "exportedInputs": [{"id": "1", "tag": "34.0.0"}],
    "artifact": {"revision": "34.0.0@sha256:abc"},
    "lastAttemptedRevision": "34.0.0",
    "inventory": {"entries": [{"id": "org-acme_mycluster_source.toolkit.fluxcd.io_OCIRepository", "v": "v1"}]},
}
# flux-operator labels the OCIRepository it adopted with its ResourceSet.
_WRAPPED_CLUSTER_META = {
    "annotations": {}, "finalizers": [_RSIP_FINALIZER],
    "labels": {"resourceset.fluxcd.controlplane.io/name": "mycluster",
               "resourceset.fluxcd.controlplane.io/namespace": "org-acme"},
}


def _leftover():
    from migrator.release_values import ValuesSource
    return ValuesSource("ConfigMap", "mycluster-userconfig", "org-acme", "values")


class TestReleaseChartSubstitution:
    def _run(self, args=None, input_text=None):
        return CliRunner().invoke(cli, ["migrate", "--name", "mycluster", "--namespace", "org-acme"]
                                  + (args or []), input=input_text)

    def test_notice_printed(self):
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()):
            result = self._run(["--dry-run"])
        assert result.exit_code == 0
        assert ("ℹ️  Release chart substitution: cluster-aws@7.2.5 → release-aws@34.0.0 "
                "(Release CR aws-34.0.0)") in result.output

    def test_generated_resources_use_release_chart(self):
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()):
            result = self._run(["--dry-run"])
        assert "url: oci://gsoci.azurecr.io/charts/giantswarm/release-aws" in result.output
        assert "includeTag: ^34\\.0\\.0$" in result.output
        assert "cluster-aws" not in result.output.split("Generated Flux resources")[1]

    def test_names_are_untouched(self):
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()):
            result = self._run(["--dry-run"])
        generated = result.output.split("Generated Flux resources")[1]
        assert "name: mycluster" in generated
        assert "releaseName: mycluster" in generated

    def test_generated_resources_carry_prevent_deletion_label(self, tmp_path):
        out = tmp_path / "out.yaml"
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()):
            result = self._run(["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        rsip, rset, hr = yaml.safe_load_all(out.read_text())
        rendered = rset["spec"]["resources"][0]
        for obj in (rsip, rset, hr):
            assert obj["metadata"]["labels"]["giantswarm.io/prevent-deletion"] == "true"
        # The rendered source is an output: deleting the RSIP and ResourceSet deletes it.
        assert "giantswarm.io/prevent-deletion" not in rendered["metadata"].get("labels", {})

    def test_cluster_chart_always_gets_a_wrapped_source(self, tmp_path):
        out = tmp_path / "out.yaml"
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()):
            result = self._run(["--dry-run", "--output", str(out)])
        assert result.exit_code == 0, result.output
        rsip, rset, hr = yaml.safe_load_all(out.read_text())
        assert [rsip["kind"], rset["kind"], hr["kind"]] == ["ResourceSetInputProvider", "ResourceSet", "HelmRelease"]
        assert rsip["spec"]["filter"]["includeTag"] == "^34\\.0\\.0$"
        assert "schedule" not in rsip["spec"]

    def test_cluster_chart_needs_the_flux_operator_crds(self):
        with patch("fetcher.fetch", return_value=_cluster_fetch_result(crds={})):
            result = self._run(["--dry-run"])
        assert result.exit_code == 1
        assert "CRD resourcesetinputproviders.fluxcd.controlplane.io not found" in result.output

    def test_ordinary_app_has_no_prevent_deletion_label(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = CliRunner().invoke(cli, ["migrate", "--name", "my-app", "--namespace", "giantswarm",
                                              "--dry-run"])
        assert result.exit_code == 0
        assert "prevent-deletion" not in result.output

    def test_ordinary_app_has_no_notice(self):
        with patch("fetcher.fetch", return_value=_fetch_result()):
            result = CliRunner().invoke(cli, ["migrate", "--name", "my-app", "--namespace", "giantswarm",
                                              "--dry-run"])
        assert "Release chart substitution" not in result.output

    def test_release_chart_error_stops_before_conversion(self):
        with patch("fetcher.fetch", return_value=_cluster_fetch_result(published=False)):
            result = self._run(["--dry-run"])
        assert result.exit_code == 1
        assert "release-aws:34.0.0 not found" in result.output
        assert "Generated Flux resources" not in result.output

    def test_flux_managed_cleanup_message_mentions_release_version(self):
        mock_api = MagicMock()
        mock_api.get_namespaced_custom_object.return_value = {
            "metadata": _WRAPPED_CLUSTER_META,
            "status": _WRAPPED_CLUSTER_STATUS,
        }
        with patch("fetcher.fetch", return_value=_cluster_fetch_result(app=_CLUSTER_APP_FLUX)), \
             patch("migrator.wrapped_source.time.sleep"), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"):
            result = self._run(input_text="y\n")
        assert result.exit_code == 0
        assert "also remove global.release.version" in result.output

    def _non_flux_run(self, input_text, leftovers=None, find_error=None, remove_error=None):
        mock_api = MagicMock()
        mock_api.get_namespaced_custom_object.return_value = {
            "metadata": _WRAPPED_CLUSTER_META,
            "status": _WRAPPED_CLUSTER_STATUS,
        }
        find = MagicMock(side_effect=find_error, return_value=[_leftover()] if leftovers is None else leftovers)
        with patch("fetcher.fetch", return_value=_cluster_fetch_result()), \
             patch("migrator.load_client", return_value=mock_api), \
             patch("migrator.core_client") as core_client, \
             patch("migrator.apply_flux_resources.DynamicClient"), \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("migrator.wrapped_source.time.sleep"), \
             patch("main.find_release_version_sources", find), \
             patch("main.remove_release_version", side_effect=remove_error) as remove, \
             patch("main.delete_app_and_chart", return_value=[]) as delete:
            result = self._run(input_text=input_text)
        return result, find, remove, delete, core_client

    def test_non_flux_offers_removal_and_deletes(self):
        result, find, remove, delete, core_client = self._non_flux_run("y\ny\n")
        assert result.exit_code == 0
        assert "Will remove global.release.version from ConfigMap org-acme/mycluster-userconfig" in result.output
        assert "Remove global.release.version and delete App CR and Chart CR?" in result.output
        assert find.call_args.args[1]["kind"] == "HelmRelease"
        remove.assert_called_once_with(core_client.return_value, _leftover())
        assert "✅ Removed global.release.version from ConfigMap org-acme/mycluster-userconfig" in result.output
        delete.assert_called_once()

    def test_non_flux_decline_removes_nothing(self):
        result, _, remove, delete, _ = self._non_flux_run("y\nn\n")
        assert result.exit_code == 0
        remove.assert_not_called()
        delete.assert_not_called()

    def test_non_flux_without_leftovers_uses_plain_prompt(self):
        result, _, remove, delete, _ = self._non_flux_run("y\ny\n", leftovers=[])
        assert "Delete App CR and Chart CR?" in result.output
        assert "Will remove" not in result.output
        remove.assert_not_called()
        delete.assert_called_once()

    def test_non_flux_find_error_exits_nonzero(self):
        result, _, _, delete, _ = self._non_flux_run("y\n", find_error=MigratorError("cannot read cm"))
        assert result.exit_code == 1
        assert "❌ cannot read cm" in result.output
        delete.assert_not_called()

    def test_non_flux_remove_error_exits_before_delete(self):
        result, _, _, delete, _ = self._non_flux_run("y\ny\n", remove_error=MigratorError("patch failed"))
        assert result.exit_code == 1
        assert "❌ patch failed" in result.output
        delete.assert_not_called()


class TestIgnoreAppStatusFlag:
    _FAILED_APP = {**_APP_DICT, "status": {"release": {"status": "failed"}, "version": "1.2.3"}}

    def _run(self, extra=()):
        with patch("fetcher.fetch", return_value=_fetch_result(app=self._FAILED_APP)):
            return CliRunner().invoke(cli, ["migrate", "--name", "my-app", "--namespace", "giantswarm",
                                            "--dry-run", *extra])

    def test_undeployed_app_is_rejected(self):
        result = self._run()
        assert result.exit_code == 1
        assert '❌ App CR is not deployed (release status "failed"' in result.output
        assert "Generated Flux resources" not in result.output

    def test_flag_migrates_with_warning(self):
        result = self._run(["--ignore-app-status"])
        assert result.exit_code == 0
        assert "⚠️  App CR is not deployed" in result.output
        assert "Generated Flux resources" in result.output


class TestCleanupReleaseVersion:
    def _run(self, app, args=(), input_text=None, leftovers=None, find_error=None, helm_release=None):
        api = MagicMock()
        api.get_namespaced_custom_object.return_value = app
        find = MagicMock(side_effect=find_error, return_value=[_leftover()] if leftovers is None else leftovers)
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client") as core_client, \
             patch("main.verify_migration", return_value=[]), \
             patch("main.get_helm_release", return_value=helm_release or {"kind": "HelmRelease"}) as get_hr, \
             patch("main.find_release_version_sources", find), \
             patch("main.remove_release_version") as remove, \
             patch("main.delete_app_and_chart", return_value=[]) as delete:
            result = CliRunner().invoke(
                cli, ["cleanup", "--name", "mycluster", "--namespace", "org-acme", *args], input=input_text)
        return result, find, remove, delete, get_hr, core_client

    def test_ordinary_app_is_not_checked(self):
        result, find, _, _, _, _ = self._run(_APP_DICT, ["--dry-run"])
        assert result.exit_code == 0
        find.assert_not_called()

    def test_flux_managed_leftover_fails_verification(self):
        result, _, remove, delete, _, _ = self._run(_CLUSTER_APP_FLUX, ["-y"])
        assert result.exit_code == 1
        assert ("❌ ConfigMap org-acme/mycluster-userconfig (key values) still sets global.release.version — "
                "remove it from your gitops repository") in result.output
        remove.assert_not_called()
        delete.assert_not_called()

    def test_flux_managed_without_leftovers_proceeds(self):
        result, find, remove, delete, get_hr, core_client = self._run(_CLUSTER_APP_FLUX, ["-y"], leftovers=[])
        assert result.exit_code == 0
        find.assert_called_once_with(core_client.return_value, get_hr.return_value)
        remove.assert_not_called()
        delete.assert_called_once()

    def test_find_error_fails_verification(self):
        result, _, _, delete, _, _ = self._run(_CLUSTER_APP, ["-y"], find_error=MigratorError("forbidden"))
        assert result.exit_code == 1
        assert "❌ forbidden" in result.output
        delete.assert_not_called()

    def test_non_flux_dry_run_announces_without_removing(self):
        result, _, remove, delete, _, _ = self._run(_CLUSTER_APP, ["--dry-run"])
        assert result.exit_code == 0
        assert "Will remove global.release.version from ConfigMap org-acme/mycluster-userconfig" in result.output
        remove.assert_not_called()
        delete.assert_not_called()

    def test_non_flux_assume_yes_removes_then_deletes(self):
        result, _, remove, delete, _, core_client = self._run(_CLUSTER_APP, ["-y"])
        assert result.exit_code == 0
        remove.assert_called_once_with(core_client.return_value, _leftover())
        delete.assert_called_once()

    def test_value_set_on_helm_release_fails_for_any_app(self):
        hr = {"metadata": {"name": "mycluster", "namespace": "org-acme"},
              "spec": {"values": {"global": {"release": {"version": "34.0.0"}}}}}
        for app in (_CLUSTER_APP, _CLUSTER_APP_FLUX):
            result, _, remove, delete, _, _ = self._run(app, ["-y"], leftovers=[], helm_release=hr)
            assert result.exit_code == 1
            assert ("❌ HelmRelease org-acme/mycluster: spec.values sets global.release.version — "
                    "remove it from the HelmRelease") in result.output
            remove.assert_not_called()
            delete.assert_not_called()

    def test_non_flux_prompt_mentions_removal(self):
        result, _, remove, delete, _, _ = self._run(_CLUSTER_APP, input_text="n\n")
        assert "Remove global.release.version and delete App CR and Chart CR?" in result.output
        remove.assert_not_called()
        delete.assert_not_called()


class TestInstallationValuesLocalized:
    _ENTRY = {"kind": "configMap", "name": "cluster-app-installation-values", "namespace": "giantswarm",
              "priority": 10}

    def _run(self, app, refs):
        result = FetchResult(app=app, catalog=_CLUSTER_CATALOG, referenced_configs=refs,
                             release_chart=_release_facts(), flux_operator_crds=_FLUX_OPERATOR_CRDS)
        with patch("fetcher.fetch", return_value=result):
            return CliRunner().invoke(cli, ["migrate", "--name", "mycluster", "--namespace", "org-acme",
                                            "--dry-run"])

    def _app(self):
        return {**_CLUSTER_APP, "spec": {**_CLUSTER_APP["spec"], "extraConfigs": [self._ENTRY]}}

    def test_org_copy_is_used(self):
        refs = {("ConfigMap", "cluster-app-installation-values", "org-acme"): {"data": {"values.yaml": "a: b"}}}
        result = self._run(self._app(), refs)
        assert result.exit_code == 0
        assert "ℹ️  cluster-app-installation-values read from its copy in org-acme" in result.output
        generated = yaml.safe_load_all(result.output.split("Generated Flux resources")[1]
                                       .split("✅")[0].split("\n", 1)[1])
        hr = [d for d in generated if d and d.get("kind") == "HelmRelease"][0]
        assert hr["spec"]["valuesFrom"] == [{"kind": "ConfigMap", "name": "cluster-app-installation-values"}]

    def test_org_copy_with_other_key_keeps_that_key(self):
        refs = {("ConfigMap", "cluster-app-installation-values", "org-acme"): {"data": {"values": "a: b"}}}
        result = self._run(self._app(), refs)
        generated = yaml.safe_load_all(result.output.split("Generated Flux resources")[1]
                                       .split("✅")[0].split("\n", 1)[1])
        hr = [d for d in generated if d and d.get("kind") == "HelmRelease"][0]
        assert hr["spec"]["valuesFrom"] == [
            {"kind": "ConfigMap", "name": "cluster-app-installation-values", "valuesKey": "values"}
        ]

    def test_missing_org_copy_is_preflight_error(self):
        refs = {("ConfigMap", "cluster-app-installation-values", "org-acme"): None}
        result = self._run(self._app(), refs)
        assert result.exit_code == 1
        assert 'ConfigMap "cluster-app-installation-values" not found in namespace "org-acme"' in result.output

    def test_app_display_shows_original_namespace(self):
        refs = {("ConfigMap", "cluster-app-installation-values", "org-acme"): {"data": {"values.yaml": "a: b"}}}
        result = self._run(self._app(), refs)
        assert "namespace: giantswarm" in result.output.split("Preflight checks")[0]

    def test_no_notice_without_entry(self):
        result = self._run(_CLUSTER_APP, {})
        assert "read from its copy" not in result.output


def _cordoned_app(until):
    meta = {**_APP_DICT["metadata"], "annotations": {"app-operator.giantswarm.io/cordon-until": until}}
    return {**_APP_DICT, "metadata": meta}


class TestCordonPreflight:
    def _run(self, app):
        with patch("fetcher.fetch", return_value=_fetch_result(app=app)):
            return CliRunner().invoke(cli, ["migrate", "--name", "my-app", "--namespace", "giantswarm", "--dry-run"])

    def test_active_cordon_is_an_error(self):
        result = self._run(_cordoned_app("2999-01-01T00:00:00Z"))
        assert result.exit_code == 1
        assert "cordon-until" in result.output

    def test_expired_cordon_migrates(self):
        result = self._run(_cordoned_app("2020-01-01T00:00:00Z"))
        assert result.exit_code == 0
        assert "No issues found" in result.output

    def test_non_rfc3339_cordon_blocks_migration(self) -> None:
        until = "20200101T010000+0000"
        result = self._run(_cordoned_app(until))
        assert result.exit_code == 1
        assert "not an RFC3339 time" in result.output

    def test_unparseable_cordon_is_an_error(self):
        result = self._run(_cordoned_app("next tuesday"))
        assert result.exit_code == 1
        assert 'cordon-until is "next tuesday"' in result.output


class TestScheduleFlag:
    def _run(self, *extra, app=None, catalog=None, crds=_FLUX_OPERATOR_CRDS):
        args = ["migrate", "--name", "my-app", "--namespace", "giantswarm", *extra]
        fetched = _fetch_result(app=app, catalog=catalog)
        fetched.flux_operator_crds = crds
        with patch("fetcher.fetch", return_value=fetched):
            return CliRunner().invoke(cli, args)

    @pytest.mark.parametrize("crds, error", [
        ({"resourcesets.fluxcd.controlplane.io": _FLUX_OPERATOR_CRDS["resourcesets.fluxcd.controlplane.io"]},
         "CRD resourcesetinputproviders.fluxcd.controlplane.io not found"),
        ({"resourcesetinputproviders.fluxcd.controlplane.io": _crd("type", "url", "filter", "schedule")},
         "CRD resourcesets.fluxcd.controlplane.io not found"),
        ({**_FLUX_OPERATOR_CRDS, "resourcesetinputproviders.fluxcd.controlplane.io": _crd("type", "url")},
         "has no spec.schedule in version v1"),
        ({**_FLUX_OPERATOR_CRDS, "resourcesetinputproviders.fluxcd.controlplane.io": {"spec": {"versions": [
            {"name": "v1beta1", "schema": {}}]}}},
         "has no spec.schedule in version v1"),
    ])
    def test_schedule_needs_the_flux_operator_crds(self, crds, error):
        result = self._run("--dry-run", "--schedule", "0 8 * * 1-5;8h", crds=crds)
        assert result.exit_code == 1
        assert error in result.output

    def _gitops_docs(self, tmp_path, *schedules):
        out = tmp_path / "out.yaml"
        args = ["--dry-run", "--output", str(out)]
        for schedule in schedules:
            args += ["--schedule", schedule]
        result = self._run(*args)
        assert result.exit_code == 0, result.output
        return list(yaml.safe_load_all(out.read_text()))

    def test_schedule_writes_the_wrapped_source_for_git(self, tmp_path):
        docs = self._gitops_docs(tmp_path, "0 8 * * 1-5;8h;Europe/Berlin")
        assert [d["kind"] for d in docs] == ["ResourceSetInputProvider", "ResourceSet", "HelmRelease"]
        assert docs[0]["spec"]["schedule"] == [{"cron": "0 8 * * 1-5", "window": "8h", "timeZone": "Europe/Berlin"}]
        assert docs[0]["spec"]["filter"]["includeTag"] == "^1\\.2\\.3$"

    def test_schedule_time_zone_defaults_to_utc(self, tmp_path):
        docs = self._gitops_docs(tmp_path, "0 2 * * 6;4h", "0 2 * * 0;4h")
        assert docs[0]["spec"]["schedule"] == [
            {"cron": "0 2 * * 6", "window": "4h", "timeZone": "UTC"},
            {"cron": "0 2 * * 0", "window": "4h", "timeZone": "UTC"},
        ]

    @pytest.mark.parametrize("schedule", [
        "0 8 * * 1-5",
        "0 8 * * 1-5;8h;UTC;extra",
        "0 8 * *;8h",
        "0 8 * * 1-5;3m59s",
        "0 8 * * 1-5;8 hours",
        "0 8 * * 1-5;8h;Mars/Olympus",
        "60 8 * * 1-5;8h",
        "0 24 * * 1-5;8h",
        "0 8 0 * *;8h",
        "0 8 * 13 *;8h",
        "0 8 * * 8;8h",
        "*/0 8 * * *;8h",
        "0 17-8 * * *;8h",
        "0 8 * * FOO;8h",
        "*/ 8 * * *;8h",
        "0 8- * * *;8h",
        "0 8 * * 1-5/;8h",
    ])
    def test_bad_schedule_is_a_usage_error(self, schedule):
        result = self._run("--dry-run", "--schedule", schedule)
        assert result.exit_code == 2
        assert "--schedule" in result.output
        assert schedule in result.output

    def test_schedule_accepts_ranges_lists_steps_and_names(self, tmp_path):
        result = self._run("--dry-run", "--schedule", "*/15 8-17/2 1,15 JAN-DEC MON-FRI;8h")
        assert result.exit_code == 0, result.output

    def test_schedule_on_a_helm_repository_app_is_an_error(self):
        helm_catalog = {**_CATALOG_DICT, "spec": {"repositories": [{"type": "helm", "URL": "https://charts.example.io"}]}}
        result = self._run("--dry-run", "--schedule", "0 8 * * 1-5;8h", catalog=helm_catalog)
        assert result.exit_code == 1
        assert "--schedule needs an OCI catalog" in result.output



_READY = [{"type": "Ready", "status": "True", "reason": "Succeeded"}]


def _live_objects(exported_tag="1.2.3", rset_ready=True):
    """Live objects the mocked API serves by plural, as the controllers report them."""
    return {
        "resourcesetinputproviders": {
            "metadata": {"finalizers": ["fluxcd.controlplane.io/finalizer"]},
            "status": {"conditions": _READY, "exportedInputs": [
                {"id": "48955639", "tag": exported_tag, "digest": "sha256:abc"}]}},
        "resourcesets": {"status": {"conditions": _READY if rset_ready else [
            {"type": "Ready", "status": "False", "reason": "Progressing"}], "inventory": {"entries": [
                {"id": "giantswarm_my-app_source.toolkit.fluxcd.io_OCIRepository", "v": "v1"}]}}},
        "ocirepositories": {
            "metadata": {"labels": {"resourceset.fluxcd.controlplane.io/name": "my-app",
                                    "resourceset.fluxcd.controlplane.io/namespace": "giantswarm"}},
            "status": {"conditions": _READY, "artifact": {"revision": "1.2.3@sha256:abc"}}},
        # helm-controller sets the OCI digest as build metadata of the chart version.
        "helmreleases": {"status": {"conditions": _READY, "lastAttemptedRevision": "1.2.3+0ffc5f492198"}},
    }


class TestLiveWrappedSource:
    def _run(self, api, *extra, input_text="N\n"):
        args = ["migrate", "--name", "my-app", "--namespace", "giantswarm", "--assume-yes",
                "--schedule", "0 8 * * 1-5;8h", *extra]
        with patch("fetcher.fetch", return_value=_fetch_result()), \
             patch("migrator.load_client", return_value=api), \
             patch("migrator.apply_flux_resources.DynamicClient") as dyn_cls, \
             patch("migrator.monitor_helm_release.time.sleep"), \
             patch("migrator.wrapped_source.time.sleep"):
            result = CliRunner().invoke(cli, args, input=input_text)
        return result, [c.args[1] for c in dyn_cls.return_value.request.call_args_list]

    def _api(self, objects):
        """A cluster that serves objects by plural; a delete removes them."""
        api = MagicMock()
        chart = {"metadata": {"name": "my-app", "annotations": {}}, "spec": {}}

        def get(**kw):
            if kw["plural"] == "charts":
                return chart
            if kw["plural"] not in objects:
                raise ApiException(status=404)
            return objects[kw["plural"]]
        api.get_namespaced_custom_object.side_effect = get
        api.delete_namespaced_custom_object.side_effect = lambda **kw: objects.pop(kw["plural"], None)
        return api

    def test_wrong_exported_tag_removes_only_the_provider(self):
        api = self._api(_live_objects(exported_tag="1.2.4"))
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "exports ['1.2.4'], expected [1.2.3]" in result.output
        deleted = [c.kwargs["plural"] for c in api.delete_namespaced_custom_object.call_args_list]
        assert "resourcesets" not in deleted
        assert "resourcesetinputproviders" in deleted

    def test_monitor_failure_reverts_resourceset_before_rsip(self) -> None:
        api = self._api(_live_objects(rset_ready=False))
        result, _ = self._run(api)
        assert result.exit_code == 1
        mc = api.mock_calls
        deletes = [c.kwargs["plural"] for c in api.delete_namespaced_custom_object.call_args_list]
        assert deletes[:2] == ["resourcesets", "resourcesetinputproviders"]
        disable = api.patch_namespaced_custom_object.call_args_list
        rset_patch = next(c.kwargs["body"] for c in disable if c.kwargs["plural"] == "resourcesets")
        assert rset_patch["metadata"]["annotations"] == {"fluxcd.controlplane.io/reconcile": "disabled"}
        assert rset_patch["metadata"]["labels"] == {"giantswarm.io/prevent-deletion": None}
        assert mc.index(next(c for c in mc if c[0] == "delete_namespaced_custom_object"
                             and c.kwargs["plural"] == "resourcesets")) < \
            mc.index(next(c for c in mc if c[0] == "patch_namespaced_custom_object"
                          and c.kwargs["plural"] == "resourcesetinputproviders"
                          and "labels" in c.kwargs["body"]["metadata"]))

    def test_stalled_resourceset_fails_fast(self):
        objects = _live_objects()
        objects["resourcesets"] = {"status": {"conditions": [
            {"type": "Ready", "status": "False"}, {"type": "Stalled", "status": "True", "message": "denied by policy"}]}}
        result, _ = self._run(self._api(objects))
        assert result.exit_code == 1
        assert "ResourceSet giantswarm/my-app stalled: denied by policy" in result.output

    def test_ocirepository_at_another_revision_fails(self):
        objects = _live_objects()
        objects["ocirepositories"]["status"]["artifact"]["revision"] = "1.2.4@sha256:def"
        result, _ = self._run(self._api(objects))
        assert result.exit_code == 1
        assert "serves revision 1.2.4@sha256:def, expected 1.2.3" in result.output

    def test_resourceset_without_the_ocirepository_in_its_inventory_fails(self):
        objects = _live_objects()
        objects["resourcesets"]["status"]["inventory"]["entries"] = []
        result, _ = self._run(self._api(objects))
        assert result.exit_code == 1
        assert "does not manage OCIRepository giantswarm/my-app" in result.output

    def test_ocirepository_without_the_resourceset_labels_fails(self):
        objects = _live_objects()
        del objects["ocirepositories"]["metadata"]
        result, _ = self._run(self._api(objects))
        assert result.exit_code == 1
        assert "is not adopted by ResourceSet giantswarm/my-app" in result.output

    def test_upgraded_helm_release_fails(self):
        objects = _live_objects()
        objects["helmreleases"]["status"]["lastAttemptedRevision"] = "1.2.4+1a2b3c4d5e6f"
        result, _ = self._run(self._api(objects))
        assert result.exit_code == 1
        assert "HelmRelease giantswarm/my-app: attempted chart 1.2.4+1a2b3c4d5e6f, expected 1.2.3" in result.output

    def test_applies_rsip_then_resourceset_after_the_helm_release(self):
        api = self._api(_live_objects())
        result, paths = self._run(api)
        assert result.exit_code == 0, result.output
        assert [p.rsplit("/", 2)[1] for p in paths] == [
            "ocirepositories", "helmreleases"]
        assert [c.kwargs["plural"] for c in api.create_namespaced_custom_object.call_args_list] == [
            "resourcesetinputproviders", "resourcesets"]

    def _export_requests(self, api):
        return [c.kwargs["body"]["metadata"]["annotations"]
                for c in api.patch_namespaced_custom_object.call_args_list
                if c.kwargs["plural"] == "resourcesetinputproviders"
                and c.kwargs["body"]["metadata"].get("annotations", {}).get("reconcile.fluxcd.io/forceAt")]

    def test_forces_the_first_export_after_the_rsip_finalizer(self):
        api = self._api(_live_objects())
        result, _ = self._run(api)
        assert result.exit_code == 0, result.output
        [request] = self._export_requests(api)
        # flux-operator forces a reconcile only when both carry the same new value.
        assert request["reconcile.fluxcd.io/requestedAt"] == request["reconcile.fluxcd.io/forceAt"]
        assert request["reconcile.fluxcd.io/forceAt"]

    def test_removes_the_export_request_after_the_monitor(self):
        api = self._api(_live_objects())
        result, _ = self._run(api)
        assert result.exit_code == 0, result.output
        last = api.patch_namespaced_custom_object.call_args_list[-1].kwargs
        assert last["plural"] == "resourcesetinputproviders"
        # A merge patch removes a key whose value is null.
        assert last["body"] == {"metadata": {"annotations": {
            "reconcile.fluxcd.io/requestedAt": None, "reconcile.fluxcd.io/forceAt": None}}}

    def test_unprotects_the_adopted_source_after_the_monitor(self):
        api = self._api(_live_objects())
        result, _ = self._run(api)
        assert result.exit_code == 0, result.output
        # The converter's own field manager set the label; the ResourceSet's apply keeps it.
        [unprotect] = [
            c.kwargs for c in api.patch_namespaced_custom_object.call_args_list
            if c.kwargs["plural"] == "ocirepositories"
            and c.kwargs["body"] == {"metadata": {"labels": {"giantswarm.io/prevent-deletion": None}}}
        ]
        assert unprotect["name"] == "my-app"
        assert not api.delete_namespaced_custom_object.called

    def test_failed_unprotect_only_warns(self):
        api = self._api(_live_objects())
        patch = api.patch_namespaced_custom_object.side_effect

        def patch_(**kw):
            if kw["plural"] == "ocirepositories" and kw["body"] == {
                    "metadata": {"labels": {"giantswarm.io/prevent-deletion": None}}}:
                raise ApiException(status=403, reason="Forbidden")
            return patch(**kw) if patch else None
        api.patch_namespaced_custom_object.side_effect = patch_
        result, _ = self._run(api)
        assert result.exit_code == 0, result.output
        assert ("could not remove the giantswarm.io/prevent-deletion label from "
                "OCIRepository giantswarm/my-app") in result.output
        assert not api.delete_namespaced_custom_object.called

    def test_failed_request_removal_only_warns(self):
        api = self._api(_live_objects())
        patch = api.patch_namespaced_custom_object.side_effect

        def patch_(**kw):
            if kw["body"]["metadata"].get("annotations", {}).get("reconcile.fluxcd.io/forceAt", "") is None:
                raise ApiException(status=403, reason="Forbidden")
            return patch(**kw) if patch else None
        api.patch_namespaced_custom_object.side_effect = patch_
        result, _ = self._run(api)
        assert result.exit_code == 0, result.output
        assert ("could not remove the export request annotations from "
                "ResourceSetInputProvider giantswarm/my-app") in result.output
        assert not api.delete_namespaced_custom_object.called

    def test_rsip_without_finalizer_times_out_and_reverts(self):
        objects = _live_objects()
        del objects["resourcesetinputproviders"]["metadata"]
        api = self._api(objects)
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "timed out waiting for flux-operator to take over ResourceSetInputProvider giantswarm/my-app" in result.output
        assert not self._export_requests(api)
        deleted = [c.kwargs["plural"] for c in api.delete_namespaced_custom_object.call_args_list]
        assert deleted[0] == "resourcesetinputproviders"
        assert "resourcesets" not in deleted

    def test_export_request_error_fails(self):
        api = self._api(_live_objects())

        def patch_(**kw):
            if "reconcile.fluxcd.io/forceAt" in kw["body"]["metadata"].get("annotations", {}):
                raise ApiException(status=403, reason="Forbidden")
        api.patch_namespaced_custom_object.side_effect = patch_
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to request the first export from ResourceSetInputProvider giantswarm/my-app" in result.output

    def test_export_request_error_with_a_failed_revert_reports_both(self):
        api = self._api(_live_objects())

        def patch_(**kw):
            if "reconcile.fluxcd.io/forceAt" in kw["body"]["metadata"].get("annotations", {}):
                raise ApiException(status=403, reason="Forbidden")
        api.patch_namespaced_custom_object.side_effect = patch_
        api.delete_namespaced_custom_object.side_effect = ApiException(status=500, reason="Internal Server Error")
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to request the first export" in result.output
        assert ("removing the provider also failed: failed to delete ResourceSetInputProvider giantswarm/my-app"
                in result.output)

    def test_get_error_before_the_export_request_fails(self):
        api = self._api(_live_objects())
        get = api.get_namespaced_custom_object.side_effect

        def get_(**kw):
            if kw["plural"] == "resourcesetinputproviders":
                raise ApiException(status=500, reason="Internal Server Error")
            return get(**kw)
        api.get_namespaced_custom_object.side_effect = get_
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to get ResourceSetInputProvider giantswarm/my-app" in result.output

    def test_stuck_resourceset_keeps_the_rsip(self):
        api = self._api(_live_objects(rset_ready=False))
        api.delete_namespaced_custom_object.side_effect = None  # a finalizer holds every object
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "timed out waiting for ResourceSet giantswarm/my-app to be deleted" in result.output
        deleted = [c.kwargs["plural"] for c in api.delete_namespaced_custom_object.call_args_list]
        assert deleted == ["resourcesets"]

    def test_resourceset_delete_error_keeps_the_rsip(self):
        api = self._api(_live_objects(rset_ready=False))

        def delete(**kw):
            if kw["plural"] == "resourcesets":
                raise ApiException(status=403, reason="Forbidden")
        api.delete_namespaced_custom_object.side_effect = delete
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to disable and delete ResourceSet giantswarm/my-app" in result.output
        deleted = [c.kwargs["plural"] for c in api.delete_namespaced_custom_object.call_args_list]
        assert deleted == ["resourcesets"]
        # A live ResourceSet applies the OCIRepository again: the earlier steps stay as they are.
        not_reverted = result.output.split("the revert stopped; not reverted:")[1]
        assert "Apply OCIRepository and HelmRelease" in not_reverted
        assert "Annotate App CR giantswarm/my-app" in not_reverted

    def test_rsip_delete_error_is_reported(self):
        objects = _live_objects(exported_tag="1.2.4")
        api = self._api(objects)

        def delete(**kw):
            if kw["plural"] == "resourcesetinputproviders":
                raise ApiException(status=500, reason="Internal Server Error")
            objects.pop(kw["plural"], None)
        api.delete_namespaced_custom_object.side_effect = delete
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to delete ResourceSetInputProvider giantswarm/my-app" in result.output

    def test_get_error_while_waiting_fails(self):
        objects = _live_objects()
        api = self._api(objects)
        get = api.get_namespaced_custom_object.side_effect

        def failing_get(**kw):
            if kw["plural"] == "resourcesetinputproviders" and self._export_requests(api):
                raise ApiException(status=403, reason="Forbidden")
            return get(**kw)
        api.get_namespaced_custom_object.side_effect = failing_get
        result, _ = self._run(api)
        assert result.exit_code == 1
        assert "failed to get ResourceSetInputProvider giantswarm/my-app" in result.output


_FLUX_LABELS = {"kustomize.toolkit.fluxcd.io/name": "flux", "kustomize.toolkit.fluxcd.io/namespace": "flux-giantswarm"}


class TestCleanupWrappedSource:
    def _objects(self, app, labels=None):
        meta = {"labels": labels} if labels else {}
        return {
            "apps": app,
            "helmreleases": {"metadata": dict(meta), "spec": {}, "status": {"conditions": _READY}},
            "resourcesetinputproviders": {"metadata": {**meta, "finalizers": [_RSIP_FINALIZER]}, "status": {
                "conditions": _READY, "exportedInputs": [{"id": "48955639", "tag": "1.2.3"}]}},
            "resourcesets": {"metadata": dict(meta), "status": {"conditions": _READY}},
            "ocirepositories": {"status": {"conditions": _READY, "artifact": {"revision": "1.2.3@sha256:abc"}}},
        }

    def _run(self, app, objects, forbidden=None):
        api = MagicMock()

        def get(**kw):
            if kw["plural"] == forbidden:
                raise ApiException(status=403, reason="Forbidden")
            if kw["plural"] not in objects:
                raise ApiException(status=404)
            return objects[kw["plural"]]
        api.get_namespaced_custom_object.side_effect = get
        meta = app["metadata"]
        with patch("migrator.load_client", return_value=api), \
             patch("migrator.core_client"), \
             patch("main.get_helm_release", return_value={"kind": "HelmRelease"}), \
             patch("main.find_release_version_sources", return_value=[]):
            return CliRunner().invoke(
                cli, ["cleanup", "--name", meta["name"], "--namespace", meta["namespace"], "--dry-run"])

    def test_cluster_chart_with_a_ready_wrapped_source_passes(self):
        result = self._run(_CLUSTER_APP, self._objects(_CLUSTER_APP))
        assert result.exit_code == 0, result.output
        assert "Migration verified" in result.output

    @pytest.mark.parametrize("plural, kind", [
        ("resourcesetinputproviders", "ResourceSetInputProvider"), ("resourcesets", "ResourceSet")])
    def test_cluster_chart_without_a_wrapped_source_fails(self, plural, kind):
        objects = self._objects(_CLUSTER_APP)
        del objects[plural]
        result = self._run(_CLUSTER_APP, objects)
        assert result.exit_code == 1
        assert f"❌ {kind} org-acme/mycluster not found" in result.output

    def test_resourceset_not_ready_fails(self):
        objects = self._objects(_CLUSTER_APP)
        objects["resourcesets"]["status"]["conditions"] = [
            {"type": "Ready", "status": "False", "reason": "ReconciliationFailed", "message": "denied"}]
        result = self._run(_CLUSTER_APP, objects)
        assert result.exit_code == 1
        assert "❌ ResourceSet org-acme/mycluster: Ready condition is not True (ReconciliationFailed; denied)" \
            in result.output

    def test_rsip_that_exports_another_tag_than_the_source_serves_fails(self):
        objects = self._objects(_CLUSTER_APP)
        objects["resourcesetinputproviders"]["status"]["exportedInputs"] = [{"id": "1", "tag": "1.2.4"}]
        result = self._run(_CLUSTER_APP, objects)
        assert result.exit_code == 1
        assert "❌ ResourceSetInputProvider org-acme/mycluster exports ['1.2.4'], " \
            "but OCIRepository org-acme/mycluster serves 1.2.3" in result.output

    def test_missing_ocirepository_fails(self):
        objects = self._objects(_CLUSTER_APP)
        del objects["ocirepositories"]
        result = self._run(_CLUSTER_APP, objects)
        assert result.exit_code == 1
        assert "❌ OCIRepository org-acme/mycluster not found" in result.output

    def test_ocirepository_read_error_fails(self):
        objects = self._objects(_CLUSTER_APP)
        objects["ocirepositories"] = None
        result = self._run(_CLUSTER_APP, objects, forbidden="ocirepositories")
        assert result.exit_code == 1
        assert "❌ failed to fetch OCIRepository org-acme/mycluster: Forbidden" in result.output

    def test_flux_managed_wrapped_source_must_be_adopted_by_gitops(self):
        objects = self._objects(_CLUSTER_APP_FLUX, labels=_FLUX_LABELS)
        objects["resourcesets"]["metadata"] = {}
        result = self._run(_CLUSTER_APP_FLUX, objects)
        assert result.exit_code == 1
        assert "❌ ResourceSet org-acme/mycluster: missing kustomize.toolkit.fluxcd.io/name" in result.output
        assert "ResourceSetInputProvider org-acme/mycluster: missing" not in result.output

    def test_ordinary_app_without_a_wrapped_source_passes(self):
        objects = self._objects(_APP_DICT)
        del objects["resourcesetinputproviders"], objects["resourcesets"]
        result = self._run(_APP_DICT, objects)
        assert result.exit_code == 0, result.output

    def test_ordinary_app_with_a_wrapped_source_checks_it(self):
        objects = self._objects(_APP_DICT)
        objects["helmreleases"]["spec"]["chartRef"] = {"kind": "OCIRepository", "name": "my-app"}
        objects["ocirepositories"]["metadata"] = {"labels": {"resourceset.fluxcd.controlplane.io/name": "my-app"}}
        objects["resourcesetinputproviders"]["status"]["conditions"] = []
        result = self._run(_APP_DICT, objects)
        assert result.exit_code == 1
        assert "❌ ResourceSetInputProvider giantswarm/my-app: no Ready condition present" in result.output
