# 38. Live wrap steps in `migrate --schedule`

Date: 2026-12-14

## Status

Accepted

## Context

ADR 0037 added `--schedule` for the YAML output only. A live run must also
leave the cluster in the wrapped source shape, in one run for the operator.
The wrap must not change the version and must not touch the HelmRelease.

## Decision

A live `migrate --schedule` runs today's steps, then two more steps on the
same `MigrationRunner` stack:

1. `ApplyWrappedSource` server-side applies the RSIP, then the ResourceSet.
   The ResourceSet renders an OCIRepository with the name of the live one, so
   flux-operator adopts it in place. The HelmRelease keeps its source.
2. `MonitorWrappedSource` waits, in this order, for: the RSIP to be Ready and
   to export exactly the App CR version; the ResourceSet to be Ready; the
   OCIRepository to be Ready and to serve that version; the HelmRelease to be
   Ready with `status.lastAttemptedRevision` still at that chart version. A
   `Stalled=True` condition, another attempted chart version or an API error
   fails at once. Then it removes `giantswarm.io/prevent-deletion` from the
   adopted OCIRepository and the first export request from the RSIP. A
   failure there only prints a warning.

The rendered OCIRepository is only an output of the ResourceSet: the
deletion protection stays on the RSIP and the ResourceSet. Thus deleting
them also deletes the OCIRepository. With the label, Kyverno refuses that
delete, and the OCIRepository stays as an orphan.

The revert of `ApplyWrappedSource` sets `fluxcd.controlplane.io/reconcile:
disabled` on the ResourceSet, removes its prevent-deletion label, deletes it
and waits until it is gone. flux-operator deletes a disabled ResourceSet
without garbage collection, so the OCIRepository stays for the HelmRelease
revert that follows. Only then is the RSIP deleted. If the ResourceSet does
not go, the RSIP stays, so the ResourceSet does not lose its inputs.

The fetcher reads the RSIP and ResourceSet CRDs only with `--schedule`.
`preflight.check_schedules` is a `PreflightError` when one of them is missing,
or when the RSIP CRD has no `spec.schedule` in version `v1`.

## Consequences

- `--schedule` works in live runs.
- An operator without read access to CRDs cannot use `--schedule`.
