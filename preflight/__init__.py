import re
from datetime import datetime, timezone

from converter import catalog_has_oci
from converter.release_chart import (
    RELEASE_CHART_REGISTRY_HOST,
    RELEASE_CHART_REPOSITORY_PREFIX,
    RELEASE_VERSION_LABEL,
    cluster_chart_name,
    pinned_cluster_chart_version,
    release_chart_name,
    release_cr_name,
)
from converter.resources import helm_url_from_catalog, oci_url_from_catalog, release_name
from converter.values_from import is_psp_removal_patch


class PreflightIssue(Exception):
    pass


class PreflightWarning(PreflightIssue):
    def display(self) -> str:
        return f"⚠️  {self}"


class PreflightError(PreflightIssue):
    def display(self) -> str:
        return f"❌ {self}"


def check_kube_config(app: dict, catalog: dict) -> list[PreflightIssue]:
    kube_config = app.get("spec", {}).get("kubeConfig", {})
    if not kube_config or kube_config.get("inCluster"):
        return []
    secret_ns = kube_config.get("secret", {}).get("namespace")
    app_ns = app["metadata"]["namespace"]
    if secret_ns and secret_ns != app_ns:
        return [PreflightError(
            f'spec.kubeConfig.secret.namespace "{secret_ns}" does not match app namespace "{app_ns}";'
            " Flux requires the kubeconfig Secret to be in the same namespace as the HelmRelease"
        )]
    return []


def check_namespace_config(app: dict, catalog: dict) -> list[PreflightIssue]:
    if app.get("spec", {}).get("namespaceConfig"):
        return [PreflightWarning(
            "spec.namespaceConfig dropped (no HelmRelease equivalent; target namespace already exists)"
        )]
    return []


def check_empty_values_from_names(app: dict, catalog: dict) -> list[PreflightIssue]:
    issues = []
    spec = app.get("spec", {})
    _FIELDS = [
        ("config", "configMap", "spec.config.configMap"),
        ("config", "secret", "spec.config.secret"),
        ("userConfig", "configMap", "spec.userConfig.configMap"),
        ("userConfig", "secret", "spec.userConfig.secret"),
    ]
    for section, key, path in _FIELDS:
        ref = spec.get(section, {}).get(key, {})
        if ref and not ref.get("name"):
            issues.append(PreflightWarning(f"{path}.name is empty; skipping valuesFrom entry"))
    return issues


def check_oci_fallback(app: dict, catalog: dict) -> list[PreflightIssue]:
    if not catalog_has_oci(catalog):
        return [PreflightWarning(
            "catalog has no OCI repository; conversion will use HelmRepository (deprecated by Flux — "
            "no new features; OCI is the preferred source type)"
        )]
    return []


def check_flux_managed(app: dict, catalog: dict) -> list[PreflightIssue]:
    labels = (app.get("metadata") or {}).get("labels") or {}
    if "kustomize.toolkit.fluxcd.io/name" in labels and "kustomize.toolkit.fluxcd.io/namespace" in labels:
        return [PreflightWarning(
            "App CR is managed by Flux; after migration add the converted HelmRelease and source resource "
            "to your gitops repository and remove the App CR from it. "
            "Remove finalizer operatorkit.giantswarm.io/app-operator-app from the App CR "
            "and operatorkit.giantswarm.io/chart-operator-chart from the Chart CR manually."
        )]
    return []


def check_psp_removal_patch(app: dict, catalog: dict) -> list[PreflightIssue]:
    app_namespace = app.get("metadata", {}).get("namespace", "")
    extra_configs = app.get("spec", {}).get("extraConfigs", [])
    for entry in extra_configs:
        kind = entry.get("kind", "ConfigMap")
        if is_psp_removal_patch(entry, kind, app_namespace):
            name = entry["name"]
            return [PreflightWarning(
                f'extraConfigs contains "{name}" (ConfigMap); this legacy PodSecurityPolicy '
                "patch is always dropped — PodSecurityPolicies were removed in Kubernetes 1.25. If the chart "
                "still errors without it, upgrade the chart instead of restoring this entry."
            )]
    return []


def check_multiple_helm_repos(app: dict, catalog: dict) -> list[PreflightIssue]:
    count = sum(
        1 for repo in (catalog.get("spec") or {}).get("repositories") or []
        if repo.get("type") == "helm"
    )
    if count > 1:
        return [PreflightWarning("catalog has multiple helm repositories; using the first")]
    return []


def check_dependency_helm_releases(app: dict, catalog: dict, dependency_helm_releases: dict) -> list[PreflightIssue]:
    ns = app.get("metadata", {}).get("namespace", "")
    return [
        PreflightError(
            f'HelmRelease "{name}" not found in namespace "{ns}"; '
            "ensure all dependencies are migrated before migrating this app"
        )
        for name, hr in dependency_helm_releases.items()
        if hr is None
    ]


def check_missing_referenced_configs(app: dict, catalog: dict, referenced_configs: dict) -> list[PreflightIssue]:
    return [
        PreflightError(f"{kind} \"{name}\" not found in namespace \"{ns}\"")
        for (kind, name, ns), resource in referenced_configs.items()
        if resource is None
    ]


def check_empty_referenced_configs(app: dict, catalog: dict, referenced_configs: dict) -> list[PreflightIssue]:
    return [
        PreflightWarning(f"{kind} \"{name}\" has no data keys; valuesFrom entry will be marked optional: true")
        for (kind, name, ns), resource in referenced_configs.items()
        if resource is not None and not (resource.get("data") or {})
    ]


def check_cross_namespace_refs(app: dict, catalog: dict, referenced_configs: dict) -> list[PreflightIssue]:
    app_ns = app.get("metadata", {}).get("namespace", "")
    return [
        PreflightError(
            f"{kind} \"{name}\" is in namespace \"{ns}\" but app is in \"{app_ns}\"; "
            "Flux does not support cross-namespace valuesFrom references"
        )
        for (kind, name, ns), resource in referenced_configs.items()
        if ns != app_ns and resource is not None
    ]


_DOCKER_SECRET_TYPES = {"kubernetes.io/dockerconfigjson", "kubernetes.io/dockercfg"}


def check_pull_secret(
    app: dict, catalog: dict, pull_secret_name: str | None, pull_secret: dict | None
) -> list[PreflightIssue]:
    if not pull_secret_name:
        return []
    app_ns = app.get("metadata", {}).get("namespace", "")
    if pull_secret is None:
        return [PreflightError(
            f'Secret "{pull_secret_name}" not found in namespace "{app_ns}"; '
            "Flux requires the pull secret to be in the same namespace as the source resource"
        )]
    if catalog_has_oci(catalog):
        secret_type = pull_secret.get("type")
        if secret_type not in _DOCKER_SECRET_TYPES:
            return [PreflightWarning(
                f'Secret "{pull_secret_name}" has type "{secret_type}"; an OCIRepository expects a '
                "kubernetes.io/dockerconfigjson or kubernetes.io/dockercfg Secret "
                "(kubectl create secret docker-registry). Authentication may fail at reconcile time"
            )]
        return []
    missing = [k for k in ("username", "password") if k not in (pull_secret.get("data") or {})]
    if missing:
        return [PreflightWarning(
            f'Secret "{pull_secret_name}" is missing data key(s) {", ".join(missing)}; '
            "a HelmRepository expects basic-auth credentials in username and password. "
            "Authentication may fail at reconcile time"
        )]
    return []


def check_registry_override(app: dict, catalog: dict, registry_override: str | None) -> list[PreflightIssue]:
    if not registry_override or "://" not in registry_override:
        return []
    scheme = registry_override.split("://", 1)[0].lower()
    if catalog_has_oci(catalog):
        if scheme != "oci":
            return [PreflightError(
                f'--override-registry-url "{registry_override}" has a scheme; an OCIRepository is always '
                'oci://. The flag never sets a scheme, and this value contradicts the conversion path'
            )]
        return []
    try:
        helm_url = helm_url_from_catalog(catalog)
    except ValueError:
        return []
    helm_scheme = (helm_url.split("://", 1)[0] if "://" in helm_url else helm_url).lower()
    if scheme != helm_scheme:
        return [PreflightError(
            f'--override-registry-url "{registry_override}" has scheme "{scheme}" but the catalog\'s '
            f'HelmRepository uses scheme "{helm_scheme}"; the flag never sets a scheme, and a mismatching '
            "one contradicts the conversion path"
        )]
    return []


_CORDON_UNTIL = "app-operator.giantswarm.io/cordon-until"


def check_cordon(app: dict, catalog: dict) -> list[PreflightIssue]:
    until = ((app.get("metadata") or {}).get("annotations") or {}).get(_CORDON_UNTIL)
    if until is None:
        return []
    try:
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", until,
        ):
            raise ValueError
        expiry = datetime.fromisoformat(until.upper())
    except ValueError:
        expiry = None
    if expiry is None or expiry.tzinfo is None:
        return [PreflightError(
            f'{_CORDON_UNTIL} is "{until}", which is not an RFC3339 time: fix or remove the annotation first'
        )]
    if expiry <= datetime.now(timezone.utc):
        return []
    return [PreflightError(
        f'{_CORDON_UNTIL} is "{until}": someone froze this app on purpose. Migrate it after the cordon '
        "expires, or remove the annotation first"
    )]


_RSIP_CRD = "resourcesetinputproviders.fluxcd.controlplane.io"
_RSET_CRD = "resourcesets.fluxcd.controlplane.io"


def _crd_spec_fields(crd: dict, version: str) -> dict:
    for v in crd.get("spec", {}).get("versions") or []:
        if v.get("name") == version:
            schema = (v.get("schema") or {}).get("openAPIV3Schema") or {}
            return schema.get("properties", {}).get("spec", {}).get("properties") or {}
    return {}


def check_schedules(
    app: dict, catalog: dict, schedules: list, crds: dict, cluster_chart: bool = False,
) -> list[PreflightIssue]:
    if not (schedules or cluster_chart):
        return []
    if schedules and not catalog_has_oci(catalog):
        return [PreflightError(
            "--schedule needs an OCI catalog: only an OCIRepository can be wrapped in a ResourceSet, "
            "and this catalog has no OCI repository"
        )]
    return check_flux_operator_crds(crds)


def check_flux_operator_crds(crds: dict) -> list[PreflightIssue]:
    issues: list[PreflightIssue] = [
        PreflightError(f"CRD {name} not found: install Flux Operator on this cluster, a wrapped source needs it")
        for name in (_RSIP_CRD, _RSET_CRD) if name not in crds
    ]
    if _RSIP_CRD in crds and "schedule" not in _crd_spec_fields(crds[_RSIP_CRD], "v1"):
        issues.append(PreflightError(
            f"CRD {_RSIP_CRD} has no spec.schedule in version v1: upgrade Flux Operator, a wrapped source needs it"
        ))
    return issues


def check_wrappable(oci_repository: dict, helm_releases: list) -> list[PreflightIssue]:
    """An OCIRepository that a wrapped source can adopt without a version change (ADR 0040)."""
    meta, spec = oci_repository["metadata"], oci_repository.get("spec") or {}
    source = f"OCIRepository {meta['namespace']}/{meta['name']}"
    ref = spec.get("ref") or {}
    issues: list[PreflightIssue] = []
    if "digest" in ref or not ("tag" in ref or "semver" in ref):
        issues.append(PreflightError(
            f"{source} has no ref.tag or ref.semver (ref.digest is not supported): "
            "a ResourceSetInputProvider selects tags only"
        ))
    # The RSIP lists tags with spec.secretRef only; a cloud provider identity would not reach it.
    if spec.get("provider", "generic") != "generic":
        issues.append(PreflightError(
            f'{source} uses provider "{spec["provider"]}": only provider generic can be wrapped'
        ))
    if not helm_releases:
        issues.append(PreflightError(
            f"no HelmRelease in {meta['namespace']} references {source} in spec.chartRef: nothing to wrap"
        ))
    accounts = {(hr.get("spec") or {}).get("serviceAccountName") for hr in helm_releases}
    if len(accounts) > 1:
        names = ", ".join(sorted(hr["metadata"]["name"] for hr in helm_releases))
        issues.append(PreflightError(
            f"the HelmReleases that reference {source} ({names}) use different serviceAccountName values: "
            "the ResourceSet can use only one"
        ))
    status = oci_repository.get("status") or {}
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])
    if not ready or "@" not in (status.get("artifact") or {}).get("revision", ""):
        issues.append(PreflightError(
            f"{source} has no ready artifact: the wrap pins the tag it serves now, fix the source first"
        ))
    return issues


def check_app_status(app: dict, ignore_app_status: bool = False) -> list[PreflightIssue]:
    status = app.get("status") or {}
    release_status = (status.get("release") or {}).get("status")
    deployed_version = status.get("version")
    wanted_version = (app.get("spec") or {}).get("version")
    if release_status == "deployed" and deployed_version == wanted_version:
        return []
    detail = (
        f'release status "{release_status or "<unset>"}", '
        f'status.version "{deployed_version or "<unset>"}", spec.version "{wanted_version or "<unset>"}"'
    )
    if ignore_app_status:
        return [PreflightWarning(f"App CR is not deployed ({detail}); migrating anyway (--ignore-app-status)")]
    return [PreflightError(
        f"App CR is not deployed ({detail}); only an App CR whose release status is deployed and whose "
        "status.version equals spec.version can be migrated. Fix the app first, or pass "
        "--ignore-app-status to migrate it regardless"
    )]


def check_release_chart(app: dict, catalog: dict, release_chart) -> list[PreflightIssue]:
    if release_chart is None:
        return []
    provider = release_chart.provider
    chart = cluster_chart_name(provider)
    issues = []
    catalog_name = (catalog.get("metadata") or {}).get("name", "")
    if not catalog_has_oci(catalog):
        issues.append(PreflightError(
            f'{chart} is a Cluster chart and is only migrated as {release_chart_name(provider)} from an '
            f'OCI repository, but Catalog "{catalog_name}" has none'
        ))
    elif _registry_location(oci_url_from_catalog(catalog)) != _CHECKED_REGISTRY:
        issues.append(PreflightError(
            f'Catalog "{catalog_name}" points at {oci_url_from_catalog(catalog)}, but the Release chart is '
            f"only checked in {_CHECKED_REGISTRY}; the generated OCIRepository would point at a chart this "
            "tool never verified. Use --override-registry-url for a mirror of that registry instead"
        ))
    issues += _release_chart_resolution_errors(app, release_chart)
    return issues


_CHECKED_REGISTRY = f"{RELEASE_CHART_REGISTRY_HOST}/{RELEASE_CHART_REPOSITORY_PREFIX}"


def _registry_location(url: str) -> str:
    rest = url.split("://", 1)[-1]
    return rest.strip("/").lower()


def _release_chart_resolution_errors(app: dict, release_chart) -> list[PreflightIssue]:
    provider = release_chart.provider
    target_ns = app["spec"]["namespace"]
    selector = f"app.kubernetes.io/instance={release_name(app)}"
    if not release_chart.clusters:
        return [PreflightError(
            f'no Cluster labelled {selector} found in namespace "{target_ns}"; '
            "cannot determine the release version for the Release chart"
        )]
    if len(release_chart.clusters) > 1:
        names = ", ".join(sorted(c["metadata"]["name"] for c in release_chart.clusters))
        return [PreflightError(
            f'{len(release_chart.clusters)} Clusters labelled {selector} found in namespace "{target_ns}" '
            f"({names}); expected exactly one"
        )]
    cluster_name = release_chart.clusters[0]["metadata"]["name"]
    if not release_chart.release_version:
        return [PreflightError(
            f'Cluster "{cluster_name}" has no {RELEASE_VERSION_LABEL} label; '
            "cannot determine the release version for the Release chart"
        )]
    release = release_cr_name(provider, release_chart.release_version)
    if release_chart.release_cr is None:
        return [PreflightError(f'Release CR "{release}" not found (named by Cluster "{cluster_name}")')]
    chart = cluster_chart_name(provider)
    pinned = pinned_cluster_chart_version(release_chart.release_cr, provider)
    wanted = app["spec"].get("version")
    if pinned != wanted:
        return [PreflightError(
            f'Release CR "{release}" pins {chart} {pinned or "<none>"} but the App CR\'s spec.version is '
            f"{wanted}; this needs an operator to reconcile by hand before migrating"
        )]
    if release_chart.registry_error:
        return [PreflightError(
            f"could not verify that {release_chart_name(provider)}:{release_chart.release_version} is "
            f"published: {release_chart.registry_error}"
        )]
    if not release_chart.published:
        return [PreflightError(
            f"{release_chart_name(provider)}:{release_chart.release_version} not found in "
            f"{RELEASE_CHART_REGISTRY_HOST}/{RELEASE_CHART_REPOSITORY_PREFIX}; "
            f"there is no Release chart for Release CR \"{release}\""
        )]
    return []


_CHECKS = [
    check_kube_config,
    check_namespace_config,
    check_empty_values_from_names,
    check_psp_removal_patch,
    check_multiple_helm_repos,
    check_oci_fallback,
    check_flux_managed,
    check_cordon,
]

_REFS_CHECKS = [
    check_cross_namespace_refs,
    check_missing_referenced_configs,
    check_empty_referenced_configs,
]


def run_preflight(
    app: dict,
    catalog: dict,
    referenced_configs: dict | None = None,
    dependency_helm_releases: dict | None = None,
    pull_secret_name: str | None = None,
    pull_secret: dict | None = None,
    registry_override: str | None = None,
    ignore_app_status: bool = False,
    release_chart=None,
    schedules: list | None = None,
    flux_operator_crds: dict | None = None,
) -> list[PreflightIssue]:
    refs = referenced_configs or {}
    deps = dependency_helm_releases or {}
    return (
        check_app_status(app, ignore_app_status)
        + [issue for check in _CHECKS for issue in check(app, catalog)]
        + [issue for check in _REFS_CHECKS for issue in check(app, catalog, refs)]
        + check_dependency_helm_releases(app, catalog, deps)
        + check_pull_secret(app, catalog, pull_secret_name, pull_secret)
        + check_registry_override(app, catalog, registry_override)
        + check_release_chart(app, catalog, release_chart)
        + check_schedules(app, catalog, schedules or [], flux_operator_crds or {}, release_chart is not None)
    )
