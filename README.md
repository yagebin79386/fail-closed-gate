# fail-closed-gate

A **human-in-the-loop approval gate for AI agents** is the point where an agent that is about to do
something consequential — publish, spend, delete, deploy — stops, asks a person, and does not act
until that person answers. fail-closed-gate is that gate for autonomous systems, built so that a
timeout never reads as consent: a file-backed approval store, an append-only decision ledger, and
one enforced rule:

> **Expiry is not approval. Silence is not consent. An unanswered request fails closed.**

Stdlib Python, no dependencies, transport-agnostic. `grep` is the query language.

## Install

```bash
pip install fail-closed-gate
```

Python 3.9+, nothing else. You get the `failgate` module and the `failgate` command (also installed
as `fail-closed-gate`). Would rather vendor it? [`src/failgate/__init__.py`](https://github.com/yagebin79386/fail-closed-gate/blob/main/src/failgate/__init__.py)
is one stdlib-only file; copy it into your project as `failgate.py`.

---

## The failure this prevents

Most ad-hoc approval flows have the same quiet bug. An approval message goes out. A human is busy.
A timeout fires. And somewhere, a code path treats "no answer" as "no objection" — the action runs,
and **nobody decided it**.

That default is exactly backwards for agents. An autonomous system that can publish, spend, or
delete needs the opposite default: when the gate is unanswered, the action does not happen, and the
record shows that nobody said yes.

Here, an overdue request is closed by a sweep as `expired`, and the expired record deliberately
carries **no decider** — so a downstream check that requires a named approver refuses it
mechanically, not by convention.

## How it works

```
approvals/
  pending/    one JSON file per open request
  resolved/   one JSON file per closed request (archive, never deleted)
  decisions/  approval-YYYY-MM-DD.jsonl — the append-only ledger
```

Your pipeline raises a gate; your transport (chat bot, email, a human with a terminal) shows it and
records the decision; your pipeline asks one question — *may I proceed?* — and gets a fail-closed
answer.

```bash
# 1. the pipeline raises a gate (idempotent: same gate → same id)
failgate request --pipeline content --subject publish \
  --title "Publish: weekly digest" --subject-ref post-42 \
  --expires-in-hours 72 --route channel=#approvals

# 2. a human decides (via whatever transport you wired — or directly)
failgate decide 1a2b3c4d5e6f approved --by "Reviewer" --actor-id r1

# 3. a cron closes whatever nobody answered — silence is not consent
failgate sweep

# 4. the pipeline gates on the outcome: exit 0 proceed, 1 pending, 2 blocked
failgate gate 1a2b3c4d5e6f && publish.sh post-42
```

`gate` is fail-closed on every edge: unknown id → blocked; request overdue but the sweep hasn't run
yet → blocked; every outcome except `approved` → blocked.

The same calls from Python:

```python
import failgate

store = failgate.ApprovalStore("approvals")
request = failgate.build_request(pipeline_id="content", subject="publish",
                                 title="Publish: weekly digest", subject_ref="post-42")
store.save_pending(request)
# ... later, from your transport:
store.resolve(request["request_id"], "approved", source="button", actor_name="Reviewer")
assert failgate.gate_state(store, request["request_id"]) == "proceed"
```

Two more shapes a gate can take:

```bash
# ask which, not just whether: an approval must name one option
failgate request --pipeline calls --subject schedule --title "Pick a call time" \
  --option "Tue 16:00 UTC" --option "Wed 10:00 UTC"
failgate decide 9f8e7d6c5b4a approved --choice 2 --by "Reviewer"

# file a decision made outside the transport (a meeting, an automated reviewer)
failgate record --pipeline content --subject publish --title "Publish: weekly digest" \
  --subject-ref post-42 --decision approved --by "policy-reviewer" --source agent-lane
```

## Semantics worth stealing

Each of these was earned in production, and each is pinned by a test:

**Deterministic request ids.** The id is a hash of `(pipeline, subject, subject_ref, title)`. A
pipeline re-run re-raises the *same* gate instead of stacking a second card nobody remembers — and
dedup costs nothing because it is the id.

**One decision per request.** A double-click, a race between two approvers, or a replayed webhook
raises `AlreadyResolved` carrying the record that won. The losing decision appends nothing.

**Superseding is explicit, renaming, and auditable.** Re-raising an already-decided gate requires
retiring the old archive first — it is renamed with a timestamp, never deleted. The bug that taught
us: a revived card silently bounced every new decision against the *old* archive, and three
approvals were lost before anyone noticed. `request --supersede` exists so that can never be silent
again.

**Expired records name no decider.** `decided_by` is forbidden on `expired` (the schema enforces
it). Nobody decided; the record must not be able to impersonate consent.

**Expiry is not a decision either.** An expired gate is closed, not decided, so someone who answers
after the deadline is not turned away: their decision is recorded, the expiry archive is renamed
(never deleted), and the new record says what it `supersedes`. Only an expiry can be replaced, and
never by another expiry; an approval or a rejection stays final. The lesson: an approval given
after its card aged out bounced as "already resolved", and the only way to file it was to fake a
new gate. Expiry alone still never becomes approval. From the late answer on, `gate` reads the new
outcome; a pipeline that already saw `blocked` and gave up is not re-run for you.

**Approve one of several.** A request can carry `options` (`request --option … --option …`). An
approval must then say which one (`decide … approved --choice 2`), and the record keeps both the
number and the label. An approval that does not say which, or that picks an option the request
never offered, decides nothing and writes nothing.

**Decisions made elsewhere go in the same ledger.** A yes given in a meeting, or by an automated
reviewer working under a rule you enforce elsewhere (a veto window, say), is filed with `record`:
raised and decided in one step, no card shown, the same one-decision rule, and it must name who
decided. Downstream code reads one ledger, not two.

**A decided gate must not keep looking open.** The decision on disk is authoritative; the message
your transport showed is not. When updating that message fails, the approver keeps pressing buttons
on a gate that has already closed, which looks exactly like being ignored. Transports report each
attempt with `synced` (or `synced --failed`), and `list --unsynced` hands back the ones to retry.
Archives no transport ever reported on are left alone, so adopting this later re-sends nothing.

**Files, not memory.** A gate routinely outlives the process — often the *machine* — that raised
it. Everything is plain JSON on disk; the daily ledger is JSONL you can grep, ship, and diff.

**The transport is not the protocol.** The core knows nothing about chat platforms. `route` carries
opaque hints; any transport that can read a JSON file and run `decide` is complete. A Telegram bot,
a Slack app, an email loop, and a human with a terminal are all equivalent citizens.

## Wiring a transport

A complete transport is three responsibilities:

1. render pending requests to humans (`list` → your channel of choice),
2. translate their responses into `decide` calls,
3. run `sweep` on a schedule, and reflect `expired` outcomes back to the channel.

That's it. The reference implementation this was extracted from is a Telegram bot with inline
buttons; nothing about the protocol requires one.

Two habits keep a transport honest when the network is not:

- Acknowledge an answer to your platform (mark the webhook handled, advance the polling offset)
  only after `decide` has returned. A redelivered answer is harmless, because the second decision
  is refused; an acknowledged-then-lost one is a click that never happened.
- After each attempt to show a decision, run `failgate synced <id>` (with `--failed` if it did not
  go through), and retry whatever `failgate list --unsynced` returns on the next pass.

## Schemas

[`approval-request.schema.json`](https://github.com/yagebin79386/fail-closed-gate/blob/main/src/failgate/schema/approval-request.schema.json) and
[`approval-decision.schema.json`](https://github.com/yagebin79386/fail-closed-gate/blob/main/src/failgate/schema/approval-decision.schema.json) — the decision
schema mechanically enforces "expired names no decider" via `if/then`, along with "only an
approval carries a `choice`" and "an expiry never replaces an expiry". Both ship inside the
package; `failgate.SCHEMA_DIR` is their directory.

## Tests

```bash
pip install -e ".[dev]" && pytest
```

49 tests, leaning on the edges where approval flows quietly go permissive: expiry, double
decisions, revived gates, missing archives, the unswept-but-overdue window, late answers to
expired gates, and options nobody offered.

## Related

- [schedule-sentinel](https://github.com/yagebin79386/schedule-sentinel) — the other half of
  running agents unattended: proving the scheduled machinery (including the sweep this tool
  depends on) is still alive.
- [awesome-governed-agents](https://github.com/yagebin79386/awesome-governed-agents) — curated
  tools and prior art for governed agents.

## Provenance

Extracted by [Ruiqi Tan](https://siliconawakening.tech/ruiqi-tan) from the approval layer of
[Silicon Awakening](https://siliconawakening.tech)'s agent operating system, where every outward-facing action — publishing, config changes, upgrades — passes
a gate with these semantics. Generalised for release: the Telegram transport stayed home; the
protocol is what travels.

MIT licensed.
