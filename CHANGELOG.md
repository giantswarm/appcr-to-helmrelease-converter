# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-21

### Added

- Add `migrate --schedule 'CRON;WINDOW[;TZ]'`: it writes a wrapped source (a ResourceSetInputProvider and a ResourceSet that render the OCIRepository) for git, so version changes apply only inside the schedule windows.
- A live `migrate --schedule` applies and monitors the wrapped source, and reverts it when a later step fails.
- Add the `wrap-source` command, which wraps the OCIRepository of HelmReleases that are already migrated, without a change to the version that runs.

### Changed

- `migrate` refuses an App CR with an active `app-operator.giantswarm.io/cordon-until`; a wrapped source replaces the cordon.
- `migrate` always wraps the source of a cluster chart app, and `cleanup` checks its wrapped source.
- A live wrap of a `ref.semver` source first exports only the served tag, and sets the range after the monitor, so a tag pushed during the wrap is not installed outside the schedule.

### Fixed

- Block migration when the cordon expiry is not an RFC3339 timestamp.
- Recognize schedule support in Flux Operator CRDs returned by Kubernetes.
- Preserve existing wrappers and restore the original version range on rollback.

[Unreleased]: https://github.com/giantswarm/appcr-to-helmrelease-converter/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/giantswarm/appcr-to-helmrelease-converter/releases/tag/v0.1.0
