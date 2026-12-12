# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — 2026-12-08

First release on PyPI, as `fail-closed-gate`. Until now the project was a single file you copied
in; that still works. This release also brings over the protocol changes the reference
implementation made after the code was extracted on 2026-08-21 — transport-specific changes stayed
behind.

### Added

- **Late decisions on expired gates.** `resolve()` (and `failgate decide`) now records a real
  decision that arrives after a request expired. The expiry archive is renamed, never deleted, and
  the new record carries `supersedes: {"decision": "expired", "archived_as": …}`. Only an expiry
  can be replaced (`SUPERSEDABLE_DECISIONS`), never by another expiry; every other outcome stays
  final. Expiry alone still never becomes approval.
- **Options.** `build_request(options=[…])` / `failgate request --option …` makes a gate "approve
  one of these". An approval must then pass `choice` (1-based; `--choice N`), and the decision
  record carries `choice` and `choice_label`. A missing or out-of-range choice, a choice on any
  other decision, or a choice on a request without options raises `ValueError` and writes nothing.
- **`record_decision()` / `failgate record`.** Raises and decides a gate in one step for a decision
  made outside the transport (a meeting, an automated reviewer under a policy you enforce). Same
  one-decision rule, accepts a late decision on an expired gate, must name who decided, and never
  records `expired`.
- **Transport sync tracking.** `ApprovalStore.mark_synced()` and `needing_sync()` (CLI:
  `failgate synced <id> [--failed]`, `failgate list --unsynced`) let a transport record whether
  the decision is now visible in its channel and retry the ones that are not, up to
  `SYNC_MAX_ATTEMPTS`. Archives never reported on are left alone.
- Schemas: `options` on requests; `choice`, `choice_label` and `supersedes` on decision records,
  with `if/then` rules that a choice only accompanies an approval and an expiry never supersedes.
- README: the new rules under "Semantics worth stealing", and two habits for transports
  (acknowledge an answer only after `decide` returns; report display sync).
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
- `resolve()` on an expired request no longer raises `AlreadyResolved` for a non-expiry decision;
  see "Late decisions" above.
- `supersede_resolved()` never renames over an earlier retired archive of the same request.
