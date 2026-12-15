# 37. `--schedule` flag and the wrapped source output

Date: 2026-12-14

## Status

Accepted

## Context

After the migration, a version change in git reaches the cluster within one
OCIRepository interval. Teams that used `cordon-until` (ADR 0036) to hold
upgrades need recurring upgrade windows instead. Flux Operator gives them: a
ResourceSetInputProvider (RSIP) with `spec.schedule` exports a new tag only
inside a window, and a ResourceSet renders the OCIRepository from that tag
(the wrapped source, built by `wrap_source`).

## Decision

`migrate` takes a repeatable `--schedule 'CRON;WINDOW[;TZ]'`. The click
callback parses it into RSIP `spec.schedule` entries and refuses at parse time:

- an entry without 2 or 3 parts;
- a cron expression without 5 fields (flux-operator checks the field values);
- a window that is not a Go duration of at least `4m` (flux-operator refuses a
  non-zero window under twice the 2m RSIP timeout);
- a time zone that is not an IANA name. The default is `UTC`.

`preflight.check_schedules` is a `PreflightError` when the catalog has no OCI
repository: only an OCIRepository can be wrapped.

With `--schedule`, the printed and `--output` YAML is the RSIP, the
ResourceSet and the HelmRelease, without a top-level OCIRepository. This is the
shape for git. The RSIP `filter.includeTag` matches only the exact App CR
version (`^1\.2\.3$`), so the migration never changes the version.
`filter.semver: ">=0.0.0"` selects nothing; it only makes flux-operator sort
tags by version, not alphabetically. To allow upgrades later, change
`includeTag` in git to a wider regex, for example `^1\.2\.\d+$`.

A live run with `--schedule` stops with an error after the dry-run exit and
before any change. The live wrap steps come in a later change.

## Consequences

- An operator can review and commit the wrapped source YAML now.
- `--schedule` without `--dry-run` fails until the live wrap steps exist.
