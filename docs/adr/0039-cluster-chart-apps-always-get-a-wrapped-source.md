# 39. Cluster chart apps always get a wrapped source

Date: 2026-12-14

## Status

Accepted

## Context

ADRs 0037 and 0038 added the wrapped source behind `--schedule`. A Cluster
chart app must always get one, so that an operator can schedule its upgrades
later without a second migration. The schedule itself stays optional.

## Decision

`migrate` wraps the OCIRepository of every Cluster chart app, with or without
`--schedule`. Without `--schedule`, the RSIP has no schedule and the version
stays pinned to the release version of the App CR. Other apps get a wrapped
source only with `--schedule`.

For a Cluster chart app, the fetcher reads the RSIP and ResourceSet CRDs, and
preflight runs the same CRD checks as for `--schedule`.

The `giantswarm.io/prevent-deletion` label of ADR 0034 goes on the source app
before the conversion. Thus the RSIP, the ResourceSet and the HelmRelease
carry it. The rendered OCIRepository does not: it is only an output of the
ResourceSet, which deletes it when the RSIP and the ResourceSet are deleted
(ADR 0038).

`cleanup` also reads the RSIP and the ResourceSet named like the app:

- For a Cluster chart app, a missing RSIP or ResourceSet is a failure.
- For other apps, a missing one is not checked.
- An RSIP or a ResourceSet that exists must be `Ready`.
- For a Flux-managed app, both must carry Flux's kustomize labels.
- The RSIP must export exactly the tag that the OCIRepository named like the
  app serves. Otherwise the next schedule window changes the version.

## Consequences

- Each Cluster chart app needs Flux Operator with RSIP `spec.schedule`.
- An upgrade of a Cluster chart is a change of the RSIP `filter.includeTag` in git.
