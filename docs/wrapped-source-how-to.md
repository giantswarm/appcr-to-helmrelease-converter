# How to change the version or the schedule of a wrapped source

A wrapped source is an RSIP and a ResourceSet, both named like the app. The
RSIP selects the chart version, and the ResourceSet renders the OCIRepository
at that version. Both commands check that the RSIP initially exports the
running tag before the ResourceSet takes over (ADRs 0037–0040).

- `migrate` and `wrap-source` with a `ref.tag` source lock the RSIP to the
  running version with `spec.filter.includeTag`, for example `^1\.2\.3$`.
  `spec.filter.semver: ">=0.0.0"` selects nothing: it only makes the RSIP sort
  tags by version, not alphabetically. A pre-release tag gets `">=0.0.0-0"`.
  A tag that is not a semantic version, for example `latest`, gets no
  `semver`: a range would drop it.
- `wrap-source` preserves an existing `ref.semver` range and its tag filter.
  The live wrap first creates the RSIP pinned to the tag that the source
  serves, because the forced first export ignores the schedule. After the
  monitor, it sets the range on the RSIP. Outside a schedule window, the new
  range waits for the next window. Inside a window, or without a schedule,
  the RSIP can export a newer matching tag at once.
  If the converter cannot set the range, it shows a warning and the RSIP stays
  pinned: set `spec.filter` as in the generated YAML.
  With `1.x` and no schedule, the source continues to follow new matching
  releases. To pin it, set `spec.filter.includeTag` on the RSIP in your GitOps
  repository to the exact running version, for example `^1\.2\.3$`.

## Allow automatic upgrades

The RSIP exports the highest version that matches both `spec.filter.includeTag`
(an RE2 regex) and `spec.filter.semver` (a Masterminds range).
`spec.filter.limit` stays `1`: the ResourceSet renders one tag.

For a migrated cluster chart, run `cleanup` first, and check that the user
ConfigMap no longer sets `global.release.version`. While that value is there,
the HelmRelease upgrades to the new chart, but the Cluster keeps the old release
version.

1. Find the RSIP of the app in your gitops repository.
2. Change `spec.filter.includeTag`. Examples:
   - `^1\.2\.3$`: the exact version (the migration default).
   - `^1\.2\.\d+$`: patch releases of 1.2.
   - `^1\.\d+\.\d+$`: minor and patch releases of 1.
3. Keep `spec.filter.semver: ">=0.0.0"`. Change it only to add a lower or upper
   bound, for example `>=1.2.3 <2.0.0`. Without `semver`, the RSIP sorts tags
   alphabetically and `1.9.0` is above `1.10.0`.
4. Commit the change.

Anchor the regex with `^` and `$`. The range `>=0.0.0` drops pre-release tags
such as `1.2.4-abc123` even when the regex matches them. Without a schedule window,
the RSIP exports the new version at the next reconcile, at most
`fluxcd.controlplane.io/reconcileEvery` later (10m by default). With schedule
windows, it does this in the next window.

The `semver` and `semverFilter` fields of a wrapped `ref.semver` source map to
the RSIP like this:

| OCIRepository field | RSIP field |
| --- | --- |
| `spec.ref.semver` | `spec.filter.semver` |
| `spec.ref.semverFilter` | `spec.filter.includeTag` |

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
the RSIP. After the monitor, the converter removes the two annotations from the
live RSIP again.

## Remove the cordon

A wrapped source replaces the App CR cordon
(`app-operator.giantswarm.io/cordon-until`). `migrate` stops when an App CR
has an active cordon. Wait until it expires, or remove it, then migrate.
To pause upgrades after the migration, keep the exact version in
`spec.filter.includeTag`.

## Remove a wrapped source

The RSIP and the ResourceSet carry `giantswarm.io/prevent-deletion`. The
rendered OCIRepository does not: it is only an output of the ResourceSet.
Remove the label from the RSIP and the ResourceSet, then delete them. The
ResourceSet then deletes the OCIRepository. Until a new source exists, the
HelmRelease has no chart source, but Helm does not uninstall the release.
