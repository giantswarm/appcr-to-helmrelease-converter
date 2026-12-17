# Example: migrate a Cluster chart app

This page shows a complete migration of a Cluster chart App CR, from the input
to the objects that run after `cleanup`. The data comes from an end-to-end test
on a test management cluster: App CR `cvt03` in `org-piontec`, chart
`cluster-aws` 11.4.0, Release `aws-36.2.1`. Use it to know what to expect
before you run the converter on a real cluster.

The test App CR was applied with `kubectl`, not through git, so Flux does not
manage it. For a Flux-managed App CR, the generated objects and the output are
the same; only the last step changes (see [Cleanup](#5-cleanup)).

The commands use `--context teleport.giantswarm.io-graveler`. Change it to the
context of your management cluster.

## 1. Input

The App CR and its user values, as they are in git:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: cvt03-userconfig
  namespace: org-piontec
  labels:
    giantswarm.io/cluster: cvt03
data:
  values: |
    global:
      metadata:
        name: cvt03
        organization: piontec
        description: converter wrapped source test
      release:
        version: 36.2.1
      connectivity:
        availabilityZoneUsageLimit: 3
      controlPlane:
        oidc:
          clientId: dex-k8s-authenticator
          groupsClaim: groups
          issuerUrl: https://dex.graveler.gaws2.gigantic.io
          usernameClaim: email
      nodePools:
        nodepool0:
          instanceType: m5.xlarge
          minSize: 2
          maxSize: 3
---
apiVersion: application.giantswarm.io/v1alpha1
kind: App
metadata:
  name: cvt03
  namespace: org-piontec
  labels:
    app-operator.giantswarm.io/version: 0.0.0
spec:
  catalog: cluster
  name: cluster-aws
  version: 11.4.0
  namespace: org-piontec
  kubeConfig:
    inCluster: true
  userConfig:
    configMap:
      name: cvt03-userconfig
      namespace: org-piontec
```

On the cluster, the App CR also has the label
`app.kubernetes.io/name: cluster-aws`, which the platform adds when the App CR
is created.

## 2. Dry run

```bash
uv run python main.py migrate --name cvt03 --namespace org-piontec \
  --context teleport.giantswarm.io-graveler \
  --schedule '0 3 * * 6;4h;Europe/Berlin' \
  --dry-run --output cvt03-flux.yaml
```

The console shows the fetched App CR, then the preflight result and the
`valuesKey` resolution:

```text
▌ Preflight checks ─────────────────────────────────────────────────────────────
ℹ️  Release chart substitution: cluster-aws@11.4.0 → release-aws@36.2.1 (Release CR aws-36.2.1)
No issues found

▌ Resolve ──────────────────────────────────────────────────────────────────────
ConfigMap "cvt03-userconfig" → values (auto)

▌ Generated Flux resources ─────────────────────────────────────────────────────
...

✅ Conversion result saved to cvt03-flux.yaml!

✅ Dry run complete — halting before live migration.
```

`cvt03-flux.yaml` holds the objects for git. Commit them in place of the App
CR:

```yaml
---
apiVersion: fluxcd.controlplane.io/v1
kind: ResourceSetInputProvider
metadata:
  name: cvt03
  namespace: org-piontec
  labels:
    app.kubernetes.io/name: release-aws
    giantswarm.io/prevent-deletion: 'true'
  annotations:
    fluxcd.controlplane.io/reconcileEvery: 10m
spec:
  type: OCIArtifactTag
  url: oci://gsoci.azurecr.io/charts/giantswarm/release-aws
  filter:
    semver: '>=0.0.0'
    includeTag: ^36\.2\.1$
    limit: 1
  schedule:
  - cron: 0 3 * * 6
    window: 4h
    timeZone: Europe/Berlin
---
apiVersion: fluxcd.controlplane.io/v1
kind: ResourceSet
metadata:
  name: cvt03
  namespace: org-piontec
  labels:
    app.kubernetes.io/name: release-aws
    giantswarm.io/prevent-deletion: 'true'
spec:
  inputsFrom:
  - apiVersion: fluxcd.controlplane.io/v1
    kind: ResourceSetInputProvider
    name: cvt03
  dependsOn:
  - apiVersion: fluxcd.controlplane.io/v1
    kind: ResourceSetInputProvider
    name: cvt03
    namespace: org-piontec
    ready: true
    readyExpr: has(status.exportedInputs) && size(status.exportedInputs) > 0
  resources:
  - apiVersion: source.toolkit.fluxcd.io/v1
    kind: OCIRepository
    metadata:
      name: cvt03
      namespace: org-piontec
      labels:
        app.kubernetes.io/name: release-aws
    spec:
      interval: 10m
      provider: generic
      ref:
        tag: << inputs.tag | quote >>
      url: oci://gsoci.azurecr.io/charts/giantswarm/release-aws
  serviceAccountName: automation
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: cvt03
  namespace: org-piontec
  labels:
    app.kubernetes.io/name: release-aws
    giantswarm.io/prevent-deletion: 'true'
spec:
  install:
    remediation:
      remediateLastFailure: false
  interval: 5m
  releaseName: cvt03
  storageNamespace: org-piontec
  targetNamespace: org-piontec
  timeout: 10m
  upgrade:
    remediation:
      remediateLastFailure: true
      retries: 10
      strategy: rollback
  serviceAccountName: automation
  valuesFrom:
  - kind: ConfigMap
    name: cvt03-userconfig
    valuesKey: values
  chartRef:
    kind: OCIRepository
    name: cvt03
    namespace: org-piontec
```

Notes on the output:

- The chart is `release-aws` at the Release version `36.2.1`, not
  `cluster-aws` 11.4.0 ([Cluster chart apps](../../README.md#cluster-chart-apps)).
- The RSIP `filter.includeTag` pins the exact version the App CR runs. To allow
  automatic upgrades later, change only `includeTag`
  ([how-to](../wrapped-source-how-to.md#allow-automatic-upgrades)).
- The HelmRelease, the RSIP and the ResourceSet have
  `giantswarm.io/prevent-deletion`. The OCIRepository in the ResourceSet
  template does not: the ResourceSet owns it.
- The output has no OCIRepository at the top level. The ResourceSet renders
  it. In a live run, the converter first applies a plain OCIRepository with the
  same name, and then the ResourceSet adopts it, so the HelmRelease always has
  a source.

## 3. Live migration

Run the same command without `--dry-run`:

```bash
uv run python main.py migrate --name cvt03 --namespace org-piontec \
  --context teleport.giantswarm.io-graveler \
  --schedule '0 3 * * 6;4h;Europe/Berlin'
```

The steps (the converter asks for confirmation before it changes the cluster):

```text
✅ Annotate App CR org-piontec/cvt03 with app-operator.giantswarm.io/paused: "true"
✅ Annotate Chart CR giantswarm/cvt03 with chart-operator.giantswarm.io/paused: "true"
✅ Apply OCIRepository and HelmRelease
✅ Monitor HelmRelease org-piontec/cvt03
✅ Apply ResourceSetInputProvider and ResourceSet
✅ Monitor the wrapped source at 36.2.1
```

Helm upgrades the existing release (revision 1 to revision 2) at the same
chart version. It does not install the release again. The machines and the
control plane of the workload cluster do not change.

After the last step, `migrate` asks if it can delete the App CR and the Chart
CR. You can answer `N` and run `cleanup` later.

## 4. State after the migration

Fields from `kubectl get -o yaml`, without `managedFields`, timestamps and
conditions.

ResourceSetInputProvider:

```yaml
metadata:
  annotations:
    fluxcd.controlplane.io/reconcileEvery: 10m
  finalizers:
  - fluxcd.controlplane.io/finalizer
  labels:
    app.kubernetes.io/name: release-aws
    giantswarm.io/prevent-deletion: "true"
status:
  exportedInputs:
  - digest: sha256:324d32c2769a502798f650479ca05c7aba719fd9527f119b81a68bc51fdbadd2
    id: "69271849"
    tag: 36.2.1
  nextSchedule:
    when: "2026-12-19T02:00:00Z"
    window: 4h0m0s
```

The converter sets `reconcile.fluxcd.io/requestedAt` and `forceAt` on the RSIP
to get the first export outside a window. It removes them after the export.

ResourceSet:

```yaml
status:
  inventory:
    entries:
    - id: org-piontec_cvt03_source.toolkit.fluxcd.io_OCIRepository
      v: v1
```

OCIRepository, rendered by the ResourceSet:

```yaml
metadata:
  labels:
    app.kubernetes.io/name: release-aws
    resourceset.fluxcd.controlplane.io/name: cvt03
    resourceset.fluxcd.controlplane.io/namespace: org-piontec
spec:
  interval: 10m
  provider: generic
  ref:
    tag: 36.2.1
  timeout: 60s
  url: oci://gsoci.azurecr.io/charts/giantswarm/release-aws
status:
  artifact:
    revision: 36.2.1@sha256:324d32c2769a502798f650479ca05c7aba719fd9527f119b81a68bc51fdbadd2
```

HelmRelease:

```yaml
spec:
  valuesFrom:
  - kind: ConfigMap
    name: cluster-app-installation-values
  - kind: ConfigMap
    name: cvt03-userconfig
    valuesKey: values
status:
  history:
  - chartName: release-aws
    chartVersion: 36.2.1+324d32c2769a
    status: deployed
    version: 2
```

Kyverno adds the `cluster-app-installation-values` entry when the HelmRelease
is created (ADR 0032).

## 5. Cleanup

Run `cleanup` when the HelmRelease runs correctly. For a Flux-managed App CR,
first commit the generated objects and remove the App CR from git.

```bash
uv run python main.py cleanup --name cvt03 --namespace org-piontec \
  --context teleport.giantswarm.io-graveler
```

```text
✅ Migration verified — HelmRelease is ready and adopted.
Will delete Chart giantswarm/cvt03 and App org-piontec/cvt03.
...
✅ Removed global.release.version from ConfigMap org-piontec/cvt03-userconfig (key values).
✅ App CR and Chart CR deleted.
```

The Release chart sets the Release version, so `cleanup` removes
`global.release.version` from the user values:

```yaml
data:
  values: |
    global:
      metadata:
        name: cvt03
        organization: piontec
        description: converter wrapped source test
      connectivity:
        availabilityZoneUsageLimit: 3
      controlPlane:
        oidc:
          clientId: dex-k8s-authenticator
          groupsClaim: groups
          issuerUrl: https://dex.graveler.gaws2.gigantic.io
          usernameClaim: email
      nodePools:
        nodepool0:
          instanceType: m5.xlarge
          minSize: 2
          maxSize: 3
```

For a Flux-managed App CR, `cleanup` does not change the values. Remove
`global.release.version` from the values in git: `cleanup` checks that the
live values do not have it.
