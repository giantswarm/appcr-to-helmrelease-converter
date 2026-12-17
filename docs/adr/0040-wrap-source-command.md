# 40. `wrap-source` wraps an existing OCIRepository

Date: 2026-12-14

## Status

Accepted

## Context

ADRs 0037–0039 give a wrapped source to the apps that `migrate` converts.
Many apps already run as a plain HelmRelease and OCIRepository. They need a
wrapped source too, without a new migration and without a change to the
HelmRelease.

A wrapped source must not change the version that runs. A source with
`ref.semver` can match a newer tag than the one it serves now, and the RSIP
always exports the highest match.

## Decision

A new `wrap-source --name --namespace` command takes the name of an
OCIRepository. It runs the same wrap steps as `migrate`:

1. Preflight (`check_wrappable` and the Flux Operator CRD checks). The source
   needs `ref.tag` or `ref.semver` (not `ref.digest`), provider `generic` and
   a ready artifact. At least one HelmRelease in the namespace must reference
   it in `spec.chartRef`, and all of them must use the same
   `serviceAccountName`. The ResourceSet gets that service account.
2. `wrap_source` takes the live OCIRepository without server fields, status
   and Flux bookkeeping labels. A `ref.semver` source keeps its range
   (`semverFilter` becomes `includeTag`). `--schedule` is optional.
3. `DisableFluxReconcileSource` labels a Flux-managed OCIRepository
   `kustomize.toolkit.fluxcd.io/reconcile: disabled`, so that the gitops
   change cannot delete it during the swap.
4. `ApplyWrappedSource` creates the RSIP and waits until it exports exactly
   the tag that the source serves now. Only then it creates the ResourceSet,
   which adopts the live OCIRepository by server-side apply. If the RSIP
   exports another tag, the step removes the RSIP and fails. Thus no version
   changes, and the converter needs no registry client. `migrate` uses the
   same wait. Both commands require create permission for both objects.
   A name conflict stops the operation and leaves the existing object alone.
5. `MonitorWrappedSource` checks the chain for every HelmRelease that
   references the source.

The output shows the gitops change: remove the OCIRepository, add the RSIP and
the ResourceSet. `wrap-source --check` changes nothing. It checks that the
RSIP and the ResourceSet are `Ready`, carry the kustomize labels of a
Flux-managed source, and that the OCIRepository is no longer in the inventory
of its Kustomization.

## Consequences

- A failed live wrap reverts in LIFO order. The OCIRepository and the
  HelmReleases stay as they were. After the ResourceSet disappears, the
  converter restores the original semver range and tag filter.
- A source with provider `aws`, `azure` or `gcp` cannot be wrapped: an
  `OCIArtifactTag` RSIP has no such provider.
