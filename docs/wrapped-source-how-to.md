# How to change the version or the schedule of a wrapped source

A wrapped source is an RSIP and a ResourceSet, both named like the app. The
RSIP selects the chart version, and the ResourceSet renders the OCIRepository
at that version. Both commands check that the RSIP initially exports the
running tag before the ResourceSet takes over (ADRs 0037–0040).

- `migrate` and `wrap-source` with a `ref.tag` source select an exact version.
- `wrap-source` preserves an existing `ref.semver` range and its tag filter.
  With `1.x` and no schedule, the source continues to follow new matching
  releases. To pin it, set `spec.filter.semver` on the RSIP in your GitOps
  repository to the exact running version, for example `1.2.3`.

## Change the version range

The RSIP follows the convention for SemVer-based automatic upgrades:

| OCIRepository field | RSIP field | Meaning |
| --- | --- | --- |
| `spec.ref.semver` | `spec.filter.semver` | SemVer range. |
| `spec.ref.semverFilter` | `spec.filter.includeTag` | Optional RE2 regex. |

`spec.filter.limit` stays `1`: the ResourceSet renders one tag.

1. Find the RSIP of the app in your gitops repository.
2. Change `spec.filter.semver`. Examples:
   - `1.2.3`: an exact version.
   - `1.2.x`: patch releases of 1.2.
   - `1.x`: minor and patch releases of 1.
   - `>=1.2.3-0 <2.0.0-0`: the same as `1.x` from 1.2.3, pre-releases included.
3. Add or change `spec.filter.includeTag` only if you need to select tags by name.
4. Commit the change.

The RSIP applies the regex before the Masterminds range and exports the
highest matching tag. Without a schedule window, it
does this at the next reconcile, at most `fluxcd.controlplane.io/reconcileEvery`
later (10m by default). With schedule windows, it does this in the next window.

## Add schedule windows

Add `spec.schedule` to the RSIP. Each entry is one window:

```yaml
spec:
  schedule:
    - cron: "0 8 * * 1-5"
      timeZone: Europe/Berlin
      window: 8h
```

- `cron` has 5 fields. It sets when a window opens.
- `timeZone` is an IANA time zone. The default is `UTC`.
- `window` is a Go duration of at least `4m`. It sets the window length.

You can add more than one entry. The converter writes the same format with
`--schedule 'CRON;WINDOW[;TZ]'`.

A window gates only the RSIP, so only the version waits for it. A change to
the ResourceSet or the HelmRelease in git, for example to the values, applies
at once.

## Apply a version now, outside a window

Set `reconcile.fluxcd.io/requestedAt` and `reconcile.fluxcd.io/forceAt` on
the RSIP to the same new value, for example the current time, and commit. The
RSIP then exports once, outside the window. The converter sends the same
request for the first export, after flux-operator takes over the new RSIP:
flux-operator ignores a request that is already in the manifest that creates
the RSIP.

## Remove the cordon

A wrapped source replaces the App CR cordon
(`app-operator.giantswarm.io/cordon-until`). `migrate` stops when an App CR
has an active cordon. Wait until it expires, or remove it, then migrate.
To pause upgrades after the migration, keep the exact version in
`spec.filter.semver`.
