# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — 2026-12-08

First release on PyPI, as `fail-closed-gate`. Until now the project was a single file you copied
in; that still works, and nothing about the request or decision formats changed in packaging it.

### Added

- Packaging: `pip install fail-closed-gate` installs the `failgate` module (stdlib only, no
  dependencies, typed) and two equivalent commands, `failgate` and `fail-closed-gate`.
  `python -m failgate` runs the same CLI, and `failgate --version` reports the version.
- The two JSON Schemas ship inside the package, at `failgate.SCHEMA_DIR`. They moved from
  `schema/` to `src/failgate/schema/`; there is one copy, not two.
- Tests that pin the schemas to the code (version strings and the decision vocabulary) and the
  version to `pyproject.toml` and this changelog.
- CI on Python 3.9–3.13, a job that builds the wheel and uses it in a clean environment, and a
  release workflow that publishes to PyPI through Trusted Publishing after testing the built wheel.

### Changed

- The module lives at `src/failgate/__init__.py` instead of `failgate.py` at the repository root.
  Usage examples call the `failgate` command instead of `./failgate.py`.
