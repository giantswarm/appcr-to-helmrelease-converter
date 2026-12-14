# Changelog

## [Unreleased]

### Fixed

- Block migration when the cordon expiry is not an RFC3339 timestamp.
- Recognize schedule support in Flux Operator CRDs returned by Kubernetes.
- Preserve existing wrappers and restore the original version range on rollback.
