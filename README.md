# appcr-to-helmrelease-converter

A CLI tool that migrates Giant Swarm **App CRs** to **Flux CD resources** on a live cluster.

It fetches the App CR and its Catalog CR from the cluster, converts them into the equivalent Flux resources (an `OCIRepository` or `HelmRepository` plus a `HelmRelease`), applies them, and monitors the rollout — suspending the old App CR along the way so chart-operator stops managing it.

## Prerequisites

- [uv](https://docs.astral.sh/uv/getting-started/installation/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- `kubectl` access to the Management Cluster (or a valid `--context`)
- The target app must already be running (the tool reads live cluster state), and its App CR must be deployed — see `--ignore-app-status`
- For a Cluster chart app (`cluster-<provider>`): HTTPS access to `gsoci.azurecr.io` from where you run the tool

## Setup

```bash
uv sync
```

This creates a `.venv/` virtualenv and installs all dependencies. No separate Python install needed — uv manages that too.

## Usage

```bash
uv run python main.py migrate --name <app-name> --namespace <namespace>
uv run python main.py migrate --name <app-name> --namespace <namespace> --context <kubeconfig-context>
```

**Flags:**

| Flag | Description |
|------|-------------|
| `--name` | Name of the App CR (required) |
| `--namespace` | Namespace of the App CR (required) |
| `--context` | kubeconfig context to use (default: current context) |
| `--dry-run` | Stop after showing the generated Flux YAML — no cluster mutations |
| `--output FILE` | Write the generated Flux YAML to a file (independent of `--dry-run`) |
| `--assume-yes` / `-y` | Auto-confirm the proceed and revert-on-failure prompts. For `migrate`, never auto-confirms the destructive delete of App/Chart CRs — see the `cleanup` command below, where `-y` does skip that prompt. |
| `--values-key KIND/NAME=KEY` | Pre-answer the `valuesKey` prompt for a multi-key ConfigMap/Secret (e.g. `ConfigMap/my-cm=values.yaml`). Repeatable. |
| `--pull-secret NAME` | Name of an existing Secret holding catalog credentials. Emitted as `spec.secretRef` on the generated OCIRepository or HelmRepository. Must be in the App CR's namespace — Flux does not resolve it across namespaces. |
| `--ignore-app-status` | Migrate even when the App CR is not deployed — its release status isn't `deployed`, or `status.version` differs from `spec.version`. Without it that is a preflight error. Skips only this check; `--assume-yes` does not imply it. |
| `--schedule CRON;WINDOW[;TZ]` | OCI catalogs only. Wrap the OCIRepository in a Flux Operator ResourceSet and ResourceSetInputProvider, so a version change in git reaches the cluster only inside the schedule window, e.g. `'0 8 * * 1-5;8h;Europe/Berlin'`. The time zone defaults to `UTC`; the window must be a Go duration of at least `4m`. Repeatable. The output shows the objects for git (RSIP, ResourceSet, HelmRelease). A live run applies them after the HelmRelease and needs the Flux Operator CRDs. |
| `--override-registry-url HOST` | Replace the **host** of the registry URL the converter reads from the Catalog CR — for a mirrored registry the Catalog CR doesn't know about. Bare host, `host:port`, or either with a scheme; a path or empty value is a usage error. Only the host changes — the path and chart name are untouched. |

**Example — preview before committing:**

```bash
uv run python main.py migrate --name loki --namespace monitoring --dry-run --output loki-flux.yaml
```

For a complete example of a Cluster chart migration, with the input, the dry-run output and the objects after the migration, see [docs/examples/cluster-chart-migration.md](docs/examples/cluster-chart-migration.md).

**Example — live migration:**

```bash
uv run python main.py migrate --name loki --namespace monitoring
```

**Example — private catalog:**

```bash
uv run python main.py migrate --name loki --namespace monitoring --pull-secret regcred
```

The Secret must already exist in the App CR's namespace; the tool checks but never creates it. A missing Secret is a hard error. The two source kinds expect different Secret shapes — an OCIRepository wants a `kubernetes.io/dockerconfigjson` Secret (`kubectl create secret docker-registry`), a HelmRepository wants `username` and `password` data keys — and a mismatch is a warning, not an error, so you can proceed when your registry's rules differ from the check.

**Example — mirrored registry:**

```bash
uv run python main.py migrate --name test --namespace giantswarm --override-registry-url gsociprivate.azurecr.io
```

If the Catalog CR's OCI entry is `oci://gsoci.azurecr.io/charts/giantswarm` and the App CR is for chart `test`, the converter would normally emit `oci://gsoci.azurecr.io/charts/giantswarm/test`. With the flag above, it emits `oci://gsociprivate.azurecr.io/charts/giantswarm/test` instead — only the host is replaced (`gsoci.azurecr.io` → `gsociprivate.azurecr.io`); the path (`charts/giantswarm`) and the chart name (`test`) are not touched. Use this when an installation pulls from a mirror of the registry named in the Catalog CR. The scheme is not yours to set: an OCIRepository is always `oci://` and a HelmRepository always keeps the catalog's own scheme, so a scheme in the flag value is only accepted when it agrees with that — anything else is a preflight error.

**Example — unattended run** (discover the keys interactively once, then replay):

```bash
uv run python main.py migrate --name loki --namespace monitoring \
  --assume-yes --values-key ConfigMap/loki-user-values=values.yaml
```

The tool will:

1. Fetch the App CR and its Catalog CR from the cluster
2. Run preflight checks — including verifying that the App CR is deployed, that it carries no active `app-operator.giantswarm.io/cordon-until`, that any `depends-on` dependencies exist as HelmReleases, that a `--pull-secret` Secret exists in the App CR's namespace, and, for a Cluster chart app, that its Release chart can be resolved (see [Cluster chart apps](#cluster-chart-apps)) — and print any warnings
3. Resolve `valuesKey` for each ConfigMap/Secret referenced by the app — prompts you to choose when a resource has multiple data keys (or takes the value from `--values-key`; with `--assume-yes` an unresolved multi-key resource is a hard error naming the flag to pass). A resource with zero data keys is never an error: it's carried into `valuesFrom` as `optional: true` with a warning, instead
4. Show you the generated Flux YAML (and save it if `--output` is set), then ask for confirmation (skipped by `--assume-yes`)
5. Suspend the App CR (and its Chart CR on the workload cluster if applicable)
6. Apply the new Flux resources to the cluster
7. Watch the HelmRelease until it becomes ready — on failure, asks whether to roll back. If any suspend step found the App CR or Chart CR _already_ paused before this run, a note with the matching `kubectl` command is printed so you can undo that state manually if needed
8. Clean up the now-redundant App CR and Chart CR:
   - **Flux-managed app:** prints the exact `uv run python main.py cleanup ...` command to run — the recommended path, once you've committed the generated Flux resources to your gitops repo and removed the App CR from it. The kubectl commands to remove finalizers and delete both CRs (Chart CR first) are still printed underneath as a manual fallback.
   - **Non-Flux-managed app:** prompts `y/N` to delete both CRs automatically (Chart CR first, App CR second). For a Cluster chart app the same prompt also removes `global.release.version` from the live values sources.

### `cleanup`

```bash
uv run python main.py cleanup --name <app-name> --namespace <namespace>
uv run python main.py cleanup --name <app-name> --namespace <namespace> --dry-run
```

Phase two of the migration: run once the converted resources have been committed to your gitops repository and the App CR removed from it. Verifies the migration actually completed and that Flux has adopted the HelmRelease, then deletes the now-redundant App CR and Chart CR.

**Flags:**

| Flag | Description |
|------|-------------|
| `--name` | Name of the App CR (required) |
| `--namespace` | Namespace of the App CR (required) |
| `--context` | kubeconfig context to use (default: current context) |
| `--dry-run` | Run every check and stop — no deletions |
| `--assume-yes` / `-y` | Auto-confirm the deletion prompt. Never skips a check. |

**What it checks:**

1. A HelmRelease exists at the App CR's own name/namespace
2. The HelmRelease is `Ready`
3. The HelmRelease is not suspended
4. The HelmRelease's observed generation matches its current generation (not describing a stale revision)
5. _(Flux-managed App CRs only)_ The HelmRelease carries Flux's kustomize labels — proof gitops has adopted it
6. _(Flux-managed App CRs only)_ The App CR has Flux reconciliation disabled — proof Flux won't recreate it once deleted
7. The RSIP and the ResourceSet named like the app are `Ready` and, for Flux-managed App CRs, carry Flux's kustomize labels. For a Cluster chart app they must exist; for other apps the check runs only when they exist (ADR 0039)
8. _(Flux-managed Cluster chart apps only)_ No live ConfigMap or Secret behind the HelmRelease's `valuesFrom` still sets `global.release.version` — remove it from your gitops repository alongside the App CR

For a non-Flux-managed Cluster chart app, check 8 becomes an action instead: the deletion prompt also removes `global.release.version` from the live values sources, and `--dry-run` only lists them. **`-y` confirms that removal too, so `cleanup -y` writes to your ConfigMaps and Secrets without asking.** The YAML under that key is rewritten, so its comments are lost.

For every Cluster chart app, Flux-managed or not, `cleanup` also fails when the live HelmRelease itself sets `global.release.version`, either inline in `spec.values` or through a `valuesFrom` entry with `targetPath: global.release.version`. The converter never emits either, so they come from editing the HelmRelease after migrating. Remove them from the HelmRelease (in your gitops repository if Flux manages it) and re-run.

If any check fails, `cleanup` reports every failure and exits non-zero without deleting anything.

For a remote-cluster app, `cleanup` also resolves the workload-cluster kubeconfig (same as `migrate`) to delete the Chart CR there — a `--dry-run` therefore also proves that kubeconfig is reachable.

**`cleanup` never reads your gitops repository and cannot prove the App CR manifest was actually removed from it.** If it is still there, Flux re-applies the App CR after `cleanup` deletes it.

### `suspend`

```bash
uv run python main.py suspend --name <app-name> --namespace <namespace>
uv run python main.py suspend --name <app-name> --namespace <namespace> --context <kubeconfig-context>
```

Standalone utility, not a migration phase: pauses app-operator/chart-operator reconciliation on the App CR and its Chart CR — the same two paused annotations `migrate` sets as part of its own Suspend step — without running any of `migrate`'s conversion, apply, or monitor logic. Useful when you want reconciliation paused ahead of time, independent of running a full migration through this tool.

**Flags:**

| Flag | Description |
|------|-------------|
| `--name` | Name of the App CR (required) |
| `--namespace` | Namespace of the App CR (required) |
| `--context` | kubeconfig context to use (default: current context) |

No `--dry-run` or `--assume-yes`: both steps just set an annotation if it isn't already set, so there's nothing destructive to preview or confirm. A failed run can simply be re-run once the underlying issue (e.g. a permissions error) is fixed.

**What it does:**

1. Annotates the App CR with `app-operator.giantswarm.io/paused: "true"` (skipped if already set)
2. Annotates the Chart CR with `chart-operator.giantswarm.io/paused: "true"` (skipped if already set, or if the Chart CR doesn't exist — an app that was never installed has nothing to pause)

If the App CR itself isn't found, `suspend` exits cleanly with nothing to do. For a remote-cluster app, it resolves the workload-cluster kubeconfig the same way `migrate`/`cleanup` do.

### `resume`

```bash
uv run python main.py resume --name <app-name> --namespace <namespace>
uv run python main.py resume --name <app-name> --namespace <namespace> --context <kubeconfig-context>
```

The inverse of `suspend`: clears the same two paused annotations instead of setting them, so app-operator/chart-operator reconciliation resumes. Same standalone scope as `suspend` — no conversion, apply, or monitor logic runs.

**Flags:**

| Flag | Description |
|------|-------------|
| `--name` | Name of the App CR (required) |
| `--namespace` | Namespace of the App CR (required) |
| `--context` | kubeconfig context to use (default: current context) |

No `--dry-run` or `--assume-yes`, for the same reason as `suspend`: clearing an annotation is idempotent and non-destructive.

**What it does:**

1. Clears `app-operator.giantswarm.io/paused` from the App CR
2. Clears `chart-operator.giantswarm.io/paused` from the Chart CR (skipped if the Chart CR doesn't exist — nothing to resume)

Unlike `suspend`, `resume` doesn't check current annotation state before acting — clearing an annotation that's already absent is a harmless no-op — so it reports the same outcome whether or not anything was actually paused to begin with.

If the App CR itself isn't found, `resume` exits cleanly with nothing to do. For a remote-cluster app, it resolves the workload-cluster kubeconfig the same way `migrate`/`cleanup`/`suspend` do.

### `wrap-source`

```bash
uv run python main.py wrap-source --name <oci-repository> --namespace <namespace>
uv run python main.py wrap-source --name <oci-repository> --namespace <namespace> --check
```

Wraps an existing OCIRepository in a ResourceSetInputProvider and a ResourceSet, without a change to the HelmReleases that use it. The pinned version is the tag the source serves now; a `ref.semver` source keeps its range. Options: `--context`, `--dry-run`, `--output`, `-y`, `--schedule` (same format as for `migrate`).

Preflight needs `ref.tag` or `ref.semver`, provider `generic`, a ready artifact, and HelmReleases that reference the source with one shared `serviceAccountName`. The live run disables kustomize reconciliation of the OCIRepository, applies the RSIP, waits until it exports the served tag, applies the ResourceSet and monitors the chain. If the RSIP exports another tag, the run removes what it applied and stops, so no version changes.

Then remove the OCIRepository from your gitops repository and add the printed objects. After Flux reconciles, `--check` makes sure that the wrapped source is ready and that the Kustomization no longer holds the OCIRepository. See ADR 0040.

To change the version range or the schedule windows of a wrapped source later, see [docs/wrapped-source-how-to.md](docs/wrapped-source-how-to.md).

## What gets generated

Depending on the Catalog type:

- **OCI catalog** → `OCIRepository` + `HelmRelease`
- **Helm catalog** → `HelmRepository` + `HelmRelease`

Config sources (`spec.config`, `spec.userConfig`, `spec.extraConfigs`) are carried over as `valuesFrom` entries on the HelmRelease, with priorities preserved. Labels and annotations are carried over from the App CR onto every generated resource (HelmRelease and the OCIRepository/HelmRepository), filtering out Flux- and GS-specific keys.

If the App CR carries `app-operator.giantswarm.io/depends-on`, the converted HelmRelease will have a `spec.dependsOn` list. The preflight check verifies that each referenced dependency HelmRelease exists — existence only, not readiness. Flux enforces ordering and waits for dependencies to become Ready at runtime.

### Cluster chart apps

An App CR for a Cluster chart — `spec.name` of `cluster-aws`, `cluster-azure`, `cluster-vsphere`, `cluster-cloud-director`, `cluster-eks`, `cluster-proxmox` or `cluster-aks` — is always converted to its **Release chart**, `release-<provider>`, at the release version, instead of the Cluster chart itself (see [the retagging workflow](https://github.com/giantswarm/releases/blob/master/docs/workflows-retagging-cluster-charts.md) and ADR 0032). Only the chart name and the tag change; every name, namespace and values source stays as for any other app, so Flux adopts the existing Helm release. The one exception is metadata: an `app.kubernetes.io/name` or `app` label whose value is the Cluster chart name — app-admission-controller sets `app.kubernetes.io/name` to the chart name on every App CR — becomes the Release chart name on the generated resources. Any other value is kept.

Preflight resolves the Release chart and stops with an error when any step fails:

1. The workload cluster's CAPI Cluster — the one labelled `app.kubernetes.io/instance=<release name>` in the app's target namespace — gives the release version from its `release.giantswarm.io/version` label.
2. The Release CR `<provider>-<version>` must exist and pin the App CR's own `spec.version` for the Cluster chart.
3. `release-<provider>:<version>` must be published in public `gsoci.azurecr.io/charts/giantswarm` — checked there regardless of `--override-registry-url`, which still applies to the generated URL. If the registry can't be reached, that is reported as a preflight error alongside any other finding.
4. The Catalog CR must have an OCI repository, and it must be `gsoci.azurecr.io/charts/giantswarm` — the registry the check in step 3 looks at. For a mirror, use `--override-registry-url`.

A Cluster chart app always gets a wrapped source, with or without `--schedule`: an RSIP and a ResourceSet render its OCIRepository, pinned to the release version. Preflight therefore needs the Flux Operator CRDs (ADR 0039).

The generated HelmRelease, RSIP and ResourceSet carry `giantswarm.io/prevent-deletion: "true"`, so the platform refuses to delete them — a reverted gitops PR or a stray `kubectl delete` cannot uninstall the cluster. To delete one on purpose, suspend the HelmRelease and remove the label first (`kubectl label <kind> <name> giantswarm.io/prevent-deletion-`); `migrate`'s own revert does this for you (ADR 0034). The OCIRepository does not carry the label: it is only an output of the ResourceSet, which deletes it together with the RSIP and the ResourceSet (ADR 0038). The HelmRelease also has no install retries: a retried install uninstalls the release first, which would delete the cluster (ADR 0035).

`cleanup` removes the label from the App CR before deleting it, as the platform would otherwise refuse the delete. The HelmRelease, the RSIP and the ResourceSet keep theirs.

The installation-wide `cluster-app-installation-values` ConfigMap, which Cluster chart App CRs take from `giantswarm` through `extraConfigs`, is read from the copy Kyverno keeps in the app's own `org-*` namespace, and emitted as a same-namespace `valuesFrom` entry — Flux cannot read values across namespaces. The copy must exist.

On success it prints `Release chart substitution: cluster-aws@7.2.5 → release-aws@34.0.0 (Release CR aws-34.0.0)`.

`global.release.version` in the app's values is left alone during the migration — it equals the version the Release chart carries. Remove it before the first upgrade; `cleanup` checks it is gone.

## Running tests

```bash
uv run pytest
uv run pytest --cov --cov-report=term-missing
```
