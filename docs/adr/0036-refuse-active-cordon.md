# 36. Refuse an App CR with an active cordon

Date: 2026-12-14

## Status

Accepted

## Context

app-operator skips an App CR while `app-operator.giantswarm.io/cordon-until`
holds an RFC3339 time in the future (`cordon-reason` explains why). Someone set
it on purpose to freeze the app, often a Cluster chart app before an upgrade
window. `spec.version` can then differ from what that person wants deployed.
Flux has no equivalent of this annotation: a HelmRelease that carries it is
reconciled at once, and the freeze is gone without notice.

## Decision

Preflight `check_cordon` is a `PreflightError` when `cordon-until` is in the
future, and also when it does not parse as an RFC3339 time with a time zone. An
expired cordon passes. There is no flag to skip the check: the operator waits
for the cordon to expire, or removes the annotation.

Both `cordon-until` and `cordon-reason` join `_ANNOTATION_BLOCKLIST`, so they
never reach the HelmRelease or its source, also when the cordon is expired.

Recurring upgrade windows after the migration come from a Flux Operator
ResourceSetInputProvider schedule that wraps the OCIRepository (the wrapped
source, later ADRs), not from this annotation.

## Consequences

- A cordoned app stops before any mutation, under `--dry-run` too.
- A migrated app never carries a dead cordon annotation that suggests a freeze
  Flux does not honour.
