# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- `migrate` refuses an App CR with an active `app-operator.giantswarm.io/cordon-until`; a wrapped source replaces the cordon.

### Fixed

- Block migration when the cordon expiry is not an RFC3339 timestamp.
