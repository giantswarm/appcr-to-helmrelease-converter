import pytest

from converter.wrapped_source import wrap_source


def _oci_repo(
    *,
    name="release-aws",
    namespace="org-acme",
    ref=None,
    secret_ref=None,
    labels=None,
    annotations=None,
    provider="generic",
):
    meta = {"name": name, "namespace": namespace}
    if labels:
        meta["labels"] = labels
    if annotations:
        meta["annotations"] = annotations
    spec = {
        "interval": "10m",
        "provider": provider,
        "ref": ref or {"tag": "31.1.2"},
        "url": "oci://gsoci.azurecr.io/charts/giantswarm/release-aws",
    }
    if secret_ref:
        spec["secretRef"] = {"name": secret_ref}
    return {
        "apiVersion": "source.toolkit.fluxcd.io/v1",
        "kind": "OCIRepository",
        "metadata": meta,
        "spec": spec,
    }


def _rsip(docs):
    return next(d for d in docs if d["kind"] == "ResourceSetInputProvider")


class TestInputProvider:
    def test_pins_exact_tag(self):
        rsip = _rsip(wrap_source(_oci_repo(ref={"tag": "31.1.2"})))
        assert rsip["apiVersion"] == "fluxcd.controlplane.io/v1"
        assert rsip["metadata"]["name"] == "release-aws"
        assert rsip["metadata"]["namespace"] == "org-acme"
        assert rsip["spec"]["type"] == "OCIArtifactTag"
        assert (
            rsip["spec"]["url"]
            == "oci://gsoci.azurecr.io/charts/giantswarm/release-aws"
        )
        # includeTag locks the version; semver only sorts, so a wider includeTag picks the highest.
        assert rsip["spec"]["filter"] == {
            "semver": ">=0.0.0",
            "includeTag": "^31\\.1\\.2$",
            "limit": 1,
        }

    def test_pins_a_pre_release_tag(self):
        rsip = _rsip(wrap_source(_oci_repo(ref={"tag": "1.2.3-rc.1+build"})))
        # A range without a pre-release part never matches a pre-release tag.
        assert rsip["spec"]["filter"] == {
            "semver": ">=0.0.0-0",
            "includeTag": "^1\\.2\\.3-rc\\.1\\+build$",
            "limit": 1,
        }

    @pytest.mark.parametrize("tag", ["latest", "1.2", "main-0a1b2c3", "1.02.3"])
    def test_pins_a_tag_that_is_not_semver_without_a_range(self, tag):
        # flux-operator drops a tag it cannot parse as a version when a range is set.
        rsip = _rsip(wrap_source(_oci_repo(ref={"tag": tag})))
        assert "semver" not in rsip["spec"]["filter"]
        assert rsip["spec"]["filter"]["limit"] == 1

    def test_pins_a_v_prefixed_tag_with_a_range(self):
        rsip = _rsip(wrap_source(_oci_repo(ref={"tag": "v1.2.3"})))
        assert rsip["spec"]["filter"] == {"semver": ">=0.0.0", "includeTag": "^v1\\.2\\.3$", "limit": 1}

    def test_keeps_the_semver_range_of_the_source(self):
        rsip = _rsip(
            wrap_source(
                _oci_repo(ref={"semver": "31.1.x", "semverFilter": "^31\\.1\\.[0-9]+$"})
            )
        )
        assert rsip["spec"]["filter"] == {
            "semver": "31.1.x",
            "includeTag": "^31\\.1\\.[0-9]+$",
            "limit": 1,
        }

    def test_keeps_a_semver_range_without_a_tag_filter(self):
        rsip = _rsip(wrap_source(_oci_repo(ref={"semver": "31.x"})))
        assert rsip["spec"]["filter"] == {"semver": "31.x", "limit": 1}

    def test_lists_tags_with_the_source_pull_secret(self):
        assert _rsip(wrap_source(_oci_repo(secret_ref="gsoci-pull")))["spec"][
            "secretRef"
        ] == {"name": "gsoci-pull"}

    def test_no_pull_secret_no_secret_ref(self):
        assert "secretRef" not in _rsip(wrap_source(_oci_repo()))["spec"]

    def test_polls_like_the_source_without_a_force_request(self):
        annotations = _rsip(wrap_source(_oci_repo()))["metadata"]["annotations"]
        assert annotations["fluxcd.controlplane.io/reconcileEvery"] == "10m"
        # flux-operator marks a request that is in the creation manifest as handled
        # before it can force an export, so the live migration requests it later.
        assert not [k for k in annotations if k.startswith("reconcile.fluxcd.io/")]


def _rset(docs):
    return next(d for d in docs if d["kind"] == "ResourceSet")


class TestResourceSet:
    def test_reads_inputs_from_the_provider_and_waits_for_an_export(self):
        rset = _rset(wrap_source(_oci_repo()))
        assert rset["apiVersion"] == "fluxcd.controlplane.io/v1"
        assert rset["metadata"] == {"name": "release-aws", "namespace": "org-acme"}
        assert rset["spec"]["inputsFrom"] == [
            {
                "apiVersion": "fluxcd.controlplane.io/v1",
                "kind": "ResourceSetInputProvider",
                "name": "release-aws",
            }
        ]
        # An empty export renders nothing and the ResourceSet would garbage-collect the source.
        assert rset["spec"]["dependsOn"] == [
            {
                "apiVersion": "fluxcd.controlplane.io/v1",
                "kind": "ResourceSetInputProvider",
                "name": "release-aws",
                "namespace": "org-acme",
                "ready": True,
                "readyExpr": "has(status.exportedInputs) && size(status.exportedInputs) > 0",
            }
        ]

    def test_renders_the_same_source_with_the_exported_tag(self):
        repo = _oci_repo(secret_ref="gsoci-pull")
        [rendered] = _rset(wrap_source(repo))["spec"]["resources"]
        assert rendered["apiVersion"] == "source.toolkit.fluxcd.io/v1"
        assert rendered["kind"] == "OCIRepository"
        assert rendered["metadata"] == {"name": "release-aws", "namespace": "org-acme"}
        assert rendered["spec"] == {
            "interval": "10m",
            "provider": "generic",
            "ref": {"tag": "<< inputs.tag | quote >>"},
            "secretRef": {"name": "gsoci-pull"},
            "url": "oci://gsoci.azurecr.io/charts/giantswarm/release-aws",
        }

    def test_runs_as_the_helm_release_service_account(self):
        assert (
            _rset(wrap_source(_oci_repo(), service_account="automation"))["spec"][
                "serviceAccountName"
            ]
            == "automation"
        )

    def test_no_service_account_for_giantswarm_namespaces(self):
        assert (
            "serviceAccountName"
            not in _rset(wrap_source(_oci_repo(namespace="giantswarm")))["spec"]
        )


class TestSchedule:
    def test_no_schedule_by_default(self):
        assert "schedule" not in _rsip(wrap_source(_oci_repo()))["spec"]

    def test_schedules_go_on_the_input_provider(self):
        schedules = [
            {"cron": "0 8 * * 1-4", "window": "8h", "timeZone": "Europe/Berlin"},
            {"cron": "0 8 * * 5", "window": "4h", "timeZone": "UTC"},
        ]
        assert (
            _rsip(wrap_source(_oci_repo(), schedules=schedules))["spec"]["schedule"]
            == schedules
        )


class TestMetadata:
    def test_source_labels_and_annotations_go_on_every_object(self):
        labels = {
            "giantswarm.io/prevent-deletion": "true",
            "giantswarm.io/cluster": "acme01",
        }
        annotations = {"giantswarm.io/docs": "https://docs.giantswarm.io"}
        rsip, rset = wrap_source(_oci_repo(labels=labels, annotations=annotations))
        [rendered] = rset["spec"]["resources"]
        for obj in (rsip, rset):
            assert obj["metadata"]["labels"] == labels
        # The rendered source is an output: the ResourceSet must be able to delete it.
        assert rendered["metadata"]["labels"] == {"giantswarm.io/cluster": "acme01"}
        for obj in (rsip, rset, rendered):
            assert (
                obj["metadata"]["annotations"]["giantswarm.io/docs"]
                == "https://docs.giantswarm.io"
            )
        assert (
            rsip["metadata"]["annotations"]["fluxcd.controlplane.io/reconcileEvery"]
            == "10m"
        )


class TestWrapsConvertOutput:
    def test_wraps_the_source_convert_makes_for_a_cluster_chart(self):
        from converter import convert
        from converter.release_chart import protect_from_deletion

        app = protect_from_deletion(
            {
                "metadata": {"name": "acme01", "namespace": "org-acme"},
                "spec": {
                    "name": "release-aws",
                    "namespace": "org-acme",
                    "version": "31.1.2",
                },
            }
        )
        catalog = {
            "spec": {
                "repositories": [
                    {"type": "oci", "URL": "oci://gsoci.azurecr.io/charts/giantswarm"}
                ]
            }
        }
        source, release = convert(app, catalog, pull_secret="gsoci-pull")
        rsip, rset = wrap_source(
            source, service_account=release["spec"]["serviceAccountName"]
        )
        assert (
            rsip["metadata"]["name"]
            == rset["metadata"]["name"]
            == release["spec"]["chartRef"]["name"]
        )
        assert (
            rsip["spec"]["url"]
            == "oci://gsoci.azurecr.io/charts/giantswarm/release-aws"
        )
        assert rsip["spec"]["filter"]["includeTag"] == "^31\\.1\\.2$"
        assert rsip["spec"]["secretRef"] == {"name": "gsoci-pull"}
        assert rset["spec"]["serviceAccountName"] == "automation"
        [rendered] = rset["spec"]["resources"]
        assert rset["metadata"]["labels"]["giantswarm.io/prevent-deletion"] == "true"
        assert "giantswarm.io/prevent-deletion" not in rendered["metadata"].get("labels", {})
        assert {k: v for k, v in rendered["spec"].items() if k != "ref"} == {
            k: v for k, v in source["spec"].items() if k != "ref"
        }


def test_kubectl_last_applied_configuration_is_not_copied():
    docs = wrap_source(
        _oci_repo(annotations={
            "kubectl.kubernetes.io/last-applied-configuration": '{"kind":"OCIRepository"}',
            "custom.io/key": "value",
        }),
        None,
        [],
    )
    assert "last-applied-configuration" not in str(docs)
    assert all(d["metadata"]["annotations"].get("custom.io/key") == "value" for d in docs)


def test_rendered_source_without_other_labels_has_no_labels():
    rsip, rset = wrap_source(_oci_repo(labels={"giantswarm.io/prevent-deletion": "true"}))
    [rendered] = rset["spec"]["resources"]
    assert "labels" not in rendered["metadata"]
    assert rsip["metadata"]["labels"] == {"giantswarm.io/prevent-deletion": "true"}
