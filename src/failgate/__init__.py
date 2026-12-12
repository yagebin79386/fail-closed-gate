#!/usr/bin/env python3
"""fail-closed-gate — human approval gates where a timeout never reads as consent.

An autonomous system that can publish, spend, or delete needs a place where it
stops and asks. This module is that place: a file-backed approval gate with an
append-only decision ledger, built around one rule that most ad-hoc approval
flows get wrong:

    **Expiry is not approval. Silence is not consent. An unanswered request
    fails closed.**

The failure this prevents is quiet and common: an approval message goes out, a
human is busy, a timeout fires, and the code path treats "no answer" as "no
objection". The action runs. Nobody decided it. With this gate, an expired
request produces an `expired` decision record that deliberately carries **no
decider** — downstream code asking "may I proceed?" gets a hard no, and the
audit trail shows that nobody said yes.

Design points, each earned in production:

* **Files, not memory.** A gate routinely outlives the process that raised it.
  Requests are JSON files; decisions are an append-only JSONL ledger, one file
  per day. `grep` is the query language.
* **Deterministic request ids.** The id is a hash of (pipeline, subject,
  subject_ref, title), so a re-run of the same pipeline re-raises the *same*
  gate instead of stacking duplicate cards nobody remembers.
* **One decision per request.** A double-click, a race between two approvers,
  or a replayed webhook cannot append a second record; the loser receives the
  winning record in an `AlreadyResolved` exception.
* **Expiry is not a decision either.** Because nobody decided an expired gate,
  it does not outrank someone who later does: a late, real decision replaces
  the expiry (whose archive is renamed, not deleted). Expiry alone still never
  becomes approval — it just stops meaning "undecidable".
* **Superseding is explicit and auditable.** Re-raising a gate that was
  already decided requires retiring the old archive by renaming — never
  deleting — it. (The bug that taught us: a re-raised card silently bounced
  every new decision against the *old* archive, and three approvals were lost
  before anyone noticed.)
* **Transport-agnostic.** The core knows nothing about chat platforms. A
  `route` field carries opaque delivery hints; a transport reads pending
  requests, shows them to humans however it likes, and calls `decide`.

Stdlib only, one file. `pip install fail-closed-gate`, or copy this file into
your project as `failgate.py`; it imports nothing from its own package.

Freeze this file in whatever tier of your system humans control. If an agent
can edit the gate, it can decide that silence means yes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable

__version__ = "0.1.0"

SCHEMA_VERSION = "approval-request.v1"
DECISION_SCHEMA_VERSION = "approval-decision.v1"
REQUEST_ID_LEN = 12
DEFAULT_EXPIRY_HOURS = 72.0
DEFAULT_ROOT = Path(os.environ.get("FAILGATE_ROOT", "./approvals"))

#: The JSON Schemas for requests and decision records ship next to this module.
SCHEMA_DIR = Path(__file__).resolve().parent / "schema"

#: Every way a request can end. Nothing here means "still open".
TERMINAL_DECISIONS = frozenset(
    {"approved", "rejected", "revise_requested", "deferred", "expired"})

#: The only decision that lets the gated action proceed.
PROCEED_DECISIONS = frozenset({"approved"})

#: Outcomes a later, real decision may replace. Only expiry qualifies: nobody
#: decided it (it never carries a `decided_by`), so it must not outrank someone
#: who then does decide. Every other outcome stays final — a double-click or a
#: replayed webhook must never append a second record.
SUPERSEDABLE_DECISIONS = frozenset({"expired"})

#: How many failed attempts to show a decision in the transport are tracked
#: before `needing_sync` stops offering that request for another try. The
#: decision record is authoritative either way; this only bounds retries of
#: the *display*.
SYNC_MAX_ATTEMPTS = 12

#: Keys an archive adds on top of the request it closed.
_ARCHIVE_KEYS = ("decision", "decision_record", "transport_sync")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def make_request_id(pipeline_id: str, subject: str, subject_ref: str,
                    title: str) -> str:
    """Deterministic id: a pipeline re-run re-raises the same gate, not a new card."""
    seed = "|".join([pipeline_id or "", subject or "", subject_ref or "", title or ""])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:REQUEST_ID_LEN]


class AlreadyResolved(Exception):
    """A second decision arrived. Carries the record that won."""

    def __init__(self, record: dict[str, Any]):
        super().__init__(record.get("decision", "resolved"))
        self.record = record


def build_request(
    *,
    pipeline_id: str,
    subject: str,
    title: str,
    subject_ref: str = "",
    body: str = "",
    context: dict[str, str] | None = None,
    artifact_ref: str = "",
    approvers: Iterable[str] | None = None,
    route: dict[str, str] | None = None,
    options: Iterable[str] | None = None,
    expires_in_hours: float | None = DEFAULT_EXPIRY_HOURS,
    created_by: str = "",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Assemble a request document. Raising it is `ApprovalStore.save_pending`.

    `route` is opaque to the core: put whatever your transport needs there
    (a chat id, an email address, a webhook URL). `expires_in_hours=None`
    disables expiry — reserve that for gates a sweep should never close.

    `options` turns the gate into "approve one of these": an approval must
    then name which option it approves (`choice`, 1-based), and nothing else
    counts as one.
    """
    if not pipeline_id or not subject or not title:
        raise ValueError("pipeline_id, subject and title are required")
    labels = [str(option).strip() for option in (options or [])]
    if not all(labels):
        raise ValueError("an option needs a non-empty label")
    moment = now or utc_now()
    request: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "request_id": make_request_id(pipeline_id, subject, subject_ref, title),
        "pipeline_id": pipeline_id,
        "subject": subject,
        "title": title,
        "created_at": iso(moment),
    }
    if subject_ref:
        request["subject_ref"] = subject_ref
    if body:
        request["body"] = body
    if context:
        request["context"] = {str(k): str(v) for k, v in context.items()}
    if artifact_ref:
        request["artifact_ref"] = artifact_ref
    if approvers:
        request["approvers"] = [str(a) for a in approvers]
    if route:
        request["route"] = {str(k): str(v) for k, v in route.items()}
    if labels:
        request["options"] = labels
    if created_by:
        request["created_by"] = created_by
    if expires_in_hours:
        request["expires_at"] = iso(moment + dt.timedelta(hours=float(expires_in_hours)))
    return request


def _check_choice(request: dict[str, Any], decision: str, choice: int | None) -> None:
    """Refuse, before anything is written, a choice the request never offered.

    An approval of a request with options must say which option it approves;
    a choice on any other decision, or on a request with no options, decides
    nothing.
    """
    options = request.get("options") or []
    if choice is None:
        if decision in PROCEED_DECISIONS and options:
            raise ValueError(f"this request offers {len(options)} options; an "
                             f"approval must say which one (choice=1..{len(options)})")
        return
    if isinstance(choice, bool) or not isinstance(choice, int):
        raise ValueError(f"choice must be an option number, not {choice!r}")
    if decision not in PROCEED_DECISIONS:
        raise ValueError(f"only an approval picks an option, not {decision!r}")
    if not options:
        raise ValueError("this request offers no options to choose from")
    if not 1 <= choice <= len(options):
        raise ValueError(f"choice {choice} is not an option here (1..{len(options)})")


class ApprovalStore:
    """Files, not memory: a gate routinely outlives the daemon that raised it."""

    def __init__(self, root: Path | str = DEFAULT_ROOT):
        self.root = Path(root)

    # -- paths -----------------------------------------------------------
    @property
    def pending_dir(self) -> Path:
        return self.root / "pending"

    @property
    def resolved_dir(self) -> Path:
        return self.root / "resolved"

    @property
    def decisions_dir(self) -> Path:
        return self.root / "decisions"

    def _pending_path(self, request_id: str) -> Path:
        return self.pending_dir / f"{request_id}.json"

    def _resolved_path(self, request_id: str) -> Path:
        return self.resolved_dir / f"{request_id}.json"

    # -- requests --------------------------------------------------------
    def save_pending(self, request: dict[str, Any]) -> Path:
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        path = self._pending_path(str(request["request_id"]))
        _write_json(path, request)
        return path

    def load_pending(self, request_id: str) -> dict[str, Any] | None:
        return _read_json(self._pending_path(request_id))

    def load_resolved(self, request_id: str) -> dict[str, Any] | None:
        return _read_json(self._resolved_path(request_id))

    def load_any(self, request_id: str) -> dict[str, Any] | None:
        return self.load_pending(request_id) or self.load_resolved(request_id)

    def list_pending(self) -> list[dict[str, Any]]:
        if not self.pending_dir.is_dir():
            return []
        found = [_read_json(p) for p in sorted(self.pending_dir.glob("*.json"))]
        return [item for item in found if item]

    def due_for_expiry(self, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        moment = now or utc_now()
        due = []
        for request in self.list_pending():
            deadline = parse_iso(request.get("expires_at"))
            if deadline and deadline <= moment:
                due.append(request)
        return due

    # -- decisions -------------------------------------------------------
    def supersede_resolved(self, request_id: str) -> Path | None:
        """Retire a stale resolved archive so a revived gate can be decided.

        Deterministic ids mean a re-raised gate reuses its id — but `resolve`
        treats a decided archive as final, so without this step every
        decision on the revived gate bounces with the OLD outcome while the
        new decision is silently dropped. (Production lesson: three approvals
        lost that way before anyone noticed.) The archive is renamed, never
        deleted: the old outcome stays auditable, it just stops speaking for
        a request it no longer describes.
        """
        path = self._resolved_path(request_id)
        if not path.exists():
            return None
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        retired = path.with_name(f"{request_id}.superseded-{stamp}.json")
        n = 1
        while retired.exists():  # never rename over an earlier retired archive
            retired = path.with_name(f"{request_id}.superseded-{stamp}-{n}.json")
            n += 1
        path.rename(retired)
        return retired

    def resolve(
        self,
        request_id: str,
        decision: str,
        *,
        source: str,
        actor_id: str | None = None,
        actor_name: str | None = None,
        instructions: str = "",
        choice: int | None = None,
        now: dt.datetime | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Append one decision record and retire the request. Idempotent.

        Raises AlreadyResolved (carrying the winning record) on a second
        decision — a double-click, a race, or a replayed webhook must not
        append a second record.

        The one exception is expiry, which is the absence of a decision: a
        later real decision on an expired request is recorded, and the expiry
        archive is renamed (never deleted) so the trail shows both. A second
        expiry never replaces the first.

        `choice` is the 1-based option an approval picks, and is required
        exactly when the request offers `options`.
        """
        if decision not in TERMINAL_DECISIONS:
            raise ValueError(f"unknown decision {decision!r}; "
                             f"pick from {sorted(TERMINAL_DECISIONS)}")

        request = self.load_pending(request_id)
        late_after: str | None = None
        existing = self.load_resolved(request_id)
        if existing:
            prior = str(existing.get("decision") or "")
            if (prior not in SUPERSEDABLE_DECISIONS
                    or decision in SUPERSEDABLE_DECISIONS):
                raise AlreadyResolved(existing.get("decision_record")
                                      or {"decision": prior})
            # A late answer to an expired gate. Decide the request as it was
            # raised, unless it has since been re-raised (then the pending
            # copy is the one being answered).
            late_after = prior
            if request is None:
                request = {k: v for k, v in existing.items() if k not in _ARCHIVE_KEYS}

        if not request:
            raise KeyError(f"no pending approval {request_id!r}")
        _check_choice(request, decision, choice)

        supersedes: dict[str, str] | None = None
        if late_after:
            retired = self.supersede_resolved(request_id)
            supersedes = {"decision": late_after,
                          "archived_as": retired.name if retired else ""}

        moment = now or utc_now()
        record: dict[str, Any] = {
            "schema_version": DECISION_SCHEMA_VERSION,
            "request_id": request_id,
            "pipeline_id": request.get("pipeline_id", ""),
            "subject": request.get("subject", ""),
            "subject_ref": request.get("subject_ref", ""),
            "title": request.get("title", ""),
            "decision": decision,
            "decided_at": iso(moment),
            "source": source,
        }
        if choice is not None:
            record["choice"] = choice
            record["choice_label"] = str(request["options"][choice - 1])
        if instructions.strip():
            record["instructions"] = instructions.strip()
        # `expired` deliberately carries no decided_by: nobody decided it, and
        # a downstream check may refuse any approval with no recorded approver.
        if decision != "expired" and (actor_id or actor_name):
            record["decided_by"] = {
                k: v for k, v in (("actor_id", str(actor_id or "")),
                                  ("display_name", str(actor_name or "")))
                if v
            }
        if supersedes:
            record["supersedes"] = supersedes

        self.decisions_dir.mkdir(parents=True, exist_ok=True)
        ledger = self.decisions_dir / f"approval-{moment.date().isoformat()}.jsonl"
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.resolved_dir.mkdir(parents=True, exist_ok=True)
        archived = {**request, "decision": decision, "decision_record": record}
        _write_json(self._resolved_path(request_id), archived)
        self._pending_path(request_id).unlink(missing_ok=True)
        return request, record

    # -- transport sync --------------------------------------------------
    def mark_synced(self, request_id: str, synced: bool, *,
                    now: dt.datetime | None = None) -> dict[str, Any] | None:
        """Record whether the transport now shows this request's decision.

        The decision is never in doubt — it is on disk before this runs. This
        tracks only the *display*: a decided gate whose message still reads
        "pending" with live buttons is the worst state an approval system can
        be in, because the approver keeps answering a gate that has already
        closed. A transport calls this after each attempt to show a decision;
        `needing_sync` lists the ones worth another try.
        """
        archive = self.load_resolved(request_id)
        if not archive:
            return None
        state = dict(archive.get("transport_sync") or {})
        state["synced"] = bool(synced)
        state["last_attempt_at"] = iso(now or utc_now())
        if synced:
            state.pop("attempts", None)
        else:
            state["attempts"] = int(state.get("attempts", 0)) + 1
        archive["transport_sync"] = state
        _write_json(self._resolved_path(request_id), archive)
        return state

    def needing_sync(self, *, max_attempts: int = SYNC_MAX_ATTEMPTS
                     ) -> list[dict[str, Any]]:
        """Resolved requests whose decision the transport failed to show.

        Only requests a transport has reported on are listed: an archive with
        no `transport_sync` marker is left alone, so adopting this later does
        not re-send history. Retired archives and requests past
        `max_attempts` are skipped.
        """
        if not self.resolved_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(self.resolved_dir.glob("*.json")):
            if ".superseded-" in path.name:
                continue
            archive = _read_json(path)
            state = (archive or {}).get("transport_sync") or {}
            if not state or state.get("synced"):
                continue
            if int(state.get("attempts", 0)) >= max_attempts:
                continue
            out.append(archive)
        return out


def record_decision(
    store: ApprovalStore,
    request: dict[str, Any],
    decision: str,
    *,
    source: str,
    actor_id: str | None = None,
    actor_name: str | None = None,
    instructions: str = "",
    choice: int | None = None,
    now: dt.datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Raise and resolve a gate in one step, for a decision made elsewhere.

    Some decisions never pass through your transport: a human says yes in a
    meeting, or an automated reviewer decides under a policy (say, a veto
    window) that you enforce outside this module. They belong in the same
    ledger, so downstream code reads one source — but raising a card for a
    decision nobody is being asked to make trains approvers to ignore cards.

    Same rules as `resolve`: an already-decided gate raises AlreadyResolved
    (and nothing is written), an expired one accepts the decision, and an
    already-pending one is resolved as it stands. A recorded decision must
    name who made it, and expiry is the sweep's to write, never recorded.
    """
    if decision not in TERMINAL_DECISIONS - SUPERSEDABLE_DECISIONS:
        raise ValueError(f"cannot record {decision!r}; pick from "
                         f"{sorted(TERMINAL_DECISIONS - SUPERSEDABLE_DECISIONS)}")
    if not (actor_id or actor_name):
        raise ValueError("a recorded decision must name who made it")
    request_id = str(request["request_id"])
    pending = store.load_pending(request_id)
    if pending is None:
        existing = store.load_resolved(request_id)
        if existing and existing.get("decision") not in SUPERSEDABLE_DECISIONS:
            raise AlreadyResolved(existing.get("decision_record")
                                  or {"decision": existing.get("decision")})
        _check_choice(request, decision, choice)
        store.save_pending(request)
    return store.resolve(request_id, decision, source=source, actor_id=actor_id,
                         actor_name=actor_name, instructions=instructions,
                         choice=choice, now=now)


def sweep_expired(store: ApprovalStore,
                  now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Close every overdue request as `expired`. Never to `approved` —
    silence is not consent. Idempotent: a second sweep finds nothing."""
    out = []
    for request in store.due_for_expiry(now=now):
        try:
            _, record = store.resolve(str(request["request_id"]), "expired",
                                      source="expiry", now=now)
        except (AlreadyResolved, KeyError):
            continue
        out.append(record)
    return out


def gate_state(store: ApprovalStore, request_id: str,
               now: dt.datetime | None = None) -> str:
    """'proceed' | 'pending' | 'blocked' — the caller's one question answered.

    Fail-closed on every edge: unknown request, overdue-but-unswept request,
    and every non-approved outcome all read as blocked or pending, never as
    proceed.
    """
    resolved = store.load_resolved(request_id)
    if resolved:
        decision = str(resolved.get("decision") or "")
        return "proceed" if decision in PROCEED_DECISIONS else "blocked"
    pending = store.load_pending(request_id)
    if not pending:
        return "blocked"  # never raised, or archive missing: no yes on file
    deadline = parse_iso(pending.get("expires_at"))
    if deadline and deadline <= (now or utc_now()):
        return "blocked"  # overdue: the sweep hasn't run yet, but time has
    return "pending"


# ── files ──────────────────────────────────────────────────────────────────

def _write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── CLI ────────────────────────────────────────────────────────────────────

def _parse_context(pairs: Iterable[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        key, sep, value = str(pair).partition("=")
        if sep:
            out[key] = value
    return out


def _add_request_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--pipeline", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--subject-ref", default="")
    p.add_argument("--body", default="")
    p.add_argument("--context", action="append", default=[], metavar="K=V")
    p.add_argument("--artifact-ref", default="")
    p.add_argument("--option", action="append", default=[], metavar="LABEL",
                   help="An option the approver picks from (repeatable). "
                        "An approval must then name one with --choice.")


def _request_from_args(args: argparse.Namespace, **extra: Any) -> dict[str, Any]:
    return build_request(
        pipeline_id=args.pipeline, subject=args.subject, title=args.title,
        subject_ref=args.subject_ref, body=args.body,
        context=_parse_context(args.context), artifact_ref=args.artifact_ref,
        options=args.option, **extra)


def _print_already_resolved(exc: AlreadyResolved) -> int:
    print(json.dumps(exc.record, ensure_ascii=False, indent=2))
    print("already resolved; the record above won", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="failgate",
        description="Human approval gates where a timeout never reads as consent.")
    ap.add_argument("--version", action="version",
                    version=f"fail-closed-gate {__version__}")
    ap.add_argument("--root", default=str(DEFAULT_ROOT),
                    help="Approvals directory (default ./approvals or $FAILGATE_ROOT).")
    sub = ap.add_subparsers(dest="command", required=True)
    human_decisions = sorted(TERMINAL_DECISIONS - SUPERSEDABLE_DECISIONS)

    p = sub.add_parser("request", help="Raise (or re-raise) an approval gate.")
    _add_request_args(p)
    p.add_argument("--approver", action="append", default=[])
    p.add_argument("--route", action="append", default=[], metavar="K=V",
                   help="Opaque delivery hints for your transport.")
    p.add_argument("--expires-in-hours", type=float, default=DEFAULT_EXPIRY_HOURS)
    p.add_argument("--created-by", default="")
    p.add_argument("--supersede", action="store_true",
                   help="Retire a previous resolved outcome for this same gate "
                        "(renamed, never deleted) so the revived gate can be decided.")

    p = sub.add_parser("list", help="List pending requests.")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--due", action="store_true", help="Only overdue ones.")
    group.add_argument("--unsynced", action="store_true",
                       help="Instead: decided requests your transport failed to show.")

    p = sub.add_parser("show", help="Print one request (pending or resolved).")
    p.add_argument("request_id")

    p = sub.add_parser("decide", help="Record a human decision.")
    p.add_argument("request_id")
    p.add_argument("decision", choices=human_decisions)
    p.add_argument("--by", required=True, help="Display name of the decider.")
    p.add_argument("--actor-id", default="")
    p.add_argument("--choice", type=int, default=None, metavar="N",
                   help="The option an approval picks (1-based), when the request offers options.")
    p.add_argument("--instructions", default="")
    p.add_argument("--source", default="cli")

    p = sub.add_parser("record", help="Raise and decide a gate in one step, for a "
                                      "decision made outside your transport.")
    _add_request_args(p)
    p.add_argument("--decision", required=True, choices=human_decisions)
    p.add_argument("--by", required=True, help="Who decided: a person or an automated lane.")
    p.add_argument("--actor-id", default="")
    p.add_argument("--choice", type=int, default=None, metavar="N")
    p.add_argument("--instructions", default="")
    p.add_argument("--source", default="record",
                   help="How the decision arrived, e.g. meeting, agent-lane.")
    p.add_argument("--created-by", default="")

    p = sub.add_parser("synced", help="Report whether your transport now shows a "
                                      "request's decision.")
    p.add_argument("request_id")
    p.add_argument("--failed", action="store_true",
                   help="The attempt failed; keep it in `list --unsynced` for a retry.")

    sub.add_parser("sweep", help="Expire overdue requests. Silence is not consent.")

    p = sub.add_parser("gate", help="Ask: may the gated action proceed? "
                                    "Exit 0 proceed, 1 pending, 2 blocked.")
    p.add_argument("request_id")

    args = ap.parse_args(argv)
    store = ApprovalStore(Path(args.root))

    if args.command == "request":
        try:
            request = _request_from_args(
                args, approvers=args.approver, route=_parse_context(args.route),
                expires_in_hours=args.expires_in_hours or None,
                created_by=args.created_by)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        rid = str(request["request_id"])
        if args.supersede:
            retired = store.supersede_resolved(rid)
            if retired:
                print(f"superseded: {retired.name}", file=sys.stderr)
        elif store.load_resolved(rid):
            print(f"already decided: {rid} — pass --supersede to re-raise "
                  f"this gate (the old outcome is archived, not erased)",
                  file=sys.stderr)
            return 2
        store.save_pending(request)
        print(json.dumps(request, ensure_ascii=False, indent=2))
        return 0

    if args.command == "list":
        if args.unsynced:
            for item in store.needing_sync():
                attempts = (item.get("transport_sync") or {}).get("attempts", 0)
                print(f"{item['request_id']}\t{item.get('decision', '')}\t"
                      f"{attempts}\t{item.get('title', '')}")
            return 0
        items = store.due_for_expiry() if args.due else store.list_pending()
        for item in items:
            print(f"{item['request_id']}\t{item.get('expires_at', '-')}\t"
                  f"{item.get('pipeline_id', '')}\t{item.get('title', '')}")
        return 0

    if args.command == "show":
        item = store.load_any(args.request_id)
        if not item:
            print(f"no such request: {args.request_id}", file=sys.stderr)
            return 2
        print(json.dumps(item, ensure_ascii=False, indent=2))
        return 0

    if args.command == "decide":
        try:
            _, record = store.resolve(
                args.request_id, args.decision, source=args.source,
                actor_id=args.actor_id, actor_name=args.by,
                instructions=args.instructions, choice=args.choice)
        except AlreadyResolved as exc:
            return _print_already_resolved(exc)
        except (KeyError, ValueError) as exc:
            print(exc.args[0] if exc.args else str(exc), file=sys.stderr)
            return 2
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    if args.command == "record":
        try:
            request = _request_from_args(args, created_by=args.created_by)
            _, record = record_decision(
                store, request, args.decision, source=args.source,
                actor_id=args.actor_id, actor_name=args.by,
                instructions=args.instructions, choice=args.choice)
        except AlreadyResolved as exc:
            return _print_already_resolved(exc)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    if args.command == "synced":
        state = store.mark_synced(args.request_id, not args.failed)
        if state is None:
            print(f"not decided: {args.request_id}", file=sys.stderr)
            return 2
        print(json.dumps(state, ensure_ascii=False))
        return 0

    if args.command == "sweep":
        for record in sweep_expired(store):
            print(json.dumps(record, ensure_ascii=False))
        return 0

    if args.command == "gate":
        state = gate_state(store, args.request_id)
        print(state)
        return {"proceed": 0, "pending": 1}.get(state, 2)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
