"""Tests for the fail-closed approval gate.

The one property everything else serves: **an unanswered request must never
read as consent**. So the suite leans on the edges where ad-hoc approval flows
quietly go permissive — expiry, double decisions, revived gates, missing
archives — and pins each one closed. Several cases are production lessons,
noted inline.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import failgate as fg

REPO = Path(__file__).resolve().parents[1]


def raise_gate(store, *, title="Publish the weekly post", hours=72.0):
    request = fg.build_request(pipeline_id="content", subject="publish",
                               title=title, subject_ref="post-1",
                               expires_in_hours=hours)
    store.save_pending(request)
    return request


@pytest.fixture()
def store(tmp_path):
    return fg.ApprovalStore(tmp_path / "approvals")


# ── the core rule: silence is not consent ─────────────────────────────────

def test_expiry_blocks_and_names_no_decider(store):
    request = raise_gate(store)
    late = fg.utc_now() + dt.timedelta(hours=100)
    records = fg.sweep_expired(store, now=late)
    assert [r["decision"] for r in records] == ["expired"]
    assert "decided_by" not in records[0], \
        "nobody decided an expiry; recording a decider would let it impersonate consent"
    assert fg.gate_state(store, request["request_id"]) == "blocked"


def test_sweep_is_idempotent(store):
    """The ledger must not accumulate a second `expired` record per request —
    duplicate expiry lines are how a real jsonl lane grew double entries."""
    raise_gate(store)
    late = fg.utc_now() + dt.timedelta(hours=100)
    assert len(fg.sweep_expired(store, now=late)) == 1
    assert fg.sweep_expired(store, now=late) == []
    ledger = list(store.decisions_dir.glob("*.jsonl"))
    lines = [json.loads(l) for p in ledger for l in p.read_text().splitlines()]
    assert len([l for l in lines if l["decision"] == "expired"]) == 1


def test_overdue_but_unswept_is_already_blocked(store):
    """The gate must not depend on the sweep having run: overdue means no."""
    request = raise_gate(store, hours=1.0)
    late = fg.utc_now() + dt.timedelta(hours=2)
    assert fg.gate_state(store, request["request_id"], now=late) == "blocked"


def test_unknown_request_is_blocked_not_open(store):
    assert fg.gate_state(store, "000000000000") == "blocked"


def test_pending_within_deadline_is_pending(store):
    request = raise_gate(store)
    assert fg.gate_state(store, request["request_id"]) == "pending"


def test_only_approved_proceeds(store):
    for decision in sorted(fg.TERMINAL_DECISIONS - {"expired"}):
        request = raise_gate(store, title=f"gate for {decision}")
        store.resolve(request["request_id"], decision, source="test",
                      actor_name="Reviewer")
        expected = "proceed" if decision == "approved" else "blocked"
        assert fg.gate_state(store, request["request_id"]) == expected, decision


# ── one decision per request ──────────────────────────────────────────────

def test_second_decision_loses_and_sees_the_winner(store):
    request = raise_gate(store)
    rid = request["request_id"]
    store.resolve(rid, "approved", source="button", actor_name="A")
    with pytest.raises(fg.AlreadyResolved) as exc:
        store.resolve(rid, "rejected", source="button", actor_name="B")
    assert exc.value.record["decision"] == "approved"
    lines = [l for p in store.decisions_dir.glob("*.jsonl")
             for l in p.read_text().splitlines()]
    assert len(lines) == 1, "the losing decision must not append a record"


def test_unknown_decision_is_rejected_loudly(store):
    request = raise_gate(store)
    with pytest.raises(ValueError):
        store.resolve(request["request_id"], "maybe", source="test")


# ── deterministic ids and revival ─────────────────────────────────────────

def test_same_gate_reuses_the_same_id(store):
    a = fg.build_request(pipeline_id="p", subject="s", title="t", subject_ref="r")
    b = fg.build_request(pipeline_id="p", subject="s", title="t", subject_ref="r")
    assert a["request_id"] == b["request_id"]
    assert a["request_id"] != fg.build_request(
        pipeline_id="p", subject="s", title="t2", subject_ref="r")["request_id"]


def test_revived_gate_without_supersede_bounces_new_decisions(store):
    """The production bug, pinned: a re-raised card reused its id, resolve()
    saw the OLD archive as final, and three fresh approvals were silently
    dropped before anyone noticed."""
    request = raise_gate(store)
    rid = request["request_id"]
    store.resolve(rid, "rejected", source="button", actor_name="A")
    store.save_pending(request)  # re-raised, old archive still standing
    with pytest.raises(fg.AlreadyResolved) as exc:
        store.resolve(rid, "approved", source="button", actor_name="A")
    assert exc.value.record["decision"] == "rejected"


def test_supersede_retires_but_never_deletes(store):
    request = raise_gate(store)
    rid = request["request_id"]
    store.resolve(rid, "rejected", source="button", actor_name="A")
    retired = store.supersede_resolved(rid)
    assert retired is not None and retired.exists(), "old outcome stays auditable"
    store.save_pending(request)
    _, record = store.resolve(rid, "approved", source="button", actor_name="A")
    assert record["decision"] == "approved"
    assert fg.gate_state(store, rid) == "proceed"


# ── records and store shape ───────────────────────────────────────────────

def test_decision_record_shape(store):
    request = raise_gate(store)
    _, record = store.resolve(request["request_id"], "revise_requested",
                              source="reply", actor_id="42", actor_name="R",
                              instructions="  tighten the title  ")
    for field in ("schema_version", "request_id", "pipeline_id", "subject",
                  "decision", "decided_at", "source"):
        assert field in record, field
    assert record["instructions"] == "tighten the title"
    assert record["decided_by"] == {"actor_id": "42", "display_name": "R"}


def test_ledger_is_daily_append_only_jsonl(store):
    day = fg.utc_now().date().isoformat()
    for i in range(3):
        request = raise_gate(store, title=f"t{i}")
        store.resolve(request["request_id"], "approved", source="test",
                      actor_name="A")
    ledger = store.decisions_dir / f"approval-{day}.jsonl"
    assert ledger.exists()
    assert len(ledger.read_text().splitlines()) == 3


def test_request_requires_the_identity_triple(store):
    with pytest.raises(ValueError):
        fg.build_request(pipeline_id="", subject="s", title="t")


def test_no_expiry_means_no_deadline(store):
    request = fg.build_request(pipeline_id="p", subject="s", title="t",
                               expires_in_hours=None)
    assert "expires_at" not in request
    store.save_pending(request)
    assert fg.sweep_expired(store, now=fg.utc_now() + dt.timedelta(days=999)) == []


def test_route_is_opaque_and_preserved(store):
    request = fg.build_request(pipeline_id="p", subject="s", title="t",
                               route={"channel": "#approvals", "mention": "@ops"})
    store.save_pending(request)
    loaded = store.load_pending(request["request_id"])
    assert loaded["route"] == {"channel": "#approvals", "mention": "@ops"}


# ── CLI gate semantics ────────────────────────────────────────────────────

def test_cli_gate_exit_codes(store, capsys):
    request = raise_gate(store)
    rid = request["request_id"]
    root = str(store.root)
    assert fg.main(["--root", root, "gate", rid]) == 1          # pending
    store.resolve(rid, "approved", source="test", actor_name="A")
    assert fg.main(["--root", root, "gate", rid]) == 0          # proceed
    assert fg.main(["--root", root, "gate", "ffffffffffff"]) == 2  # blocked


def test_cli_request_refuses_silent_rerase_of_decided_gate(store, capsys):
    root = str(store.root)
    argv = ["--root", root, "request", "--pipeline", "p", "--subject", "s",
            "--title", "t"]
    assert fg.main(argv) == 0
    rid = json.loads(capsys.readouterr().out)["request_id"]
    store.resolve(rid, "rejected", source="test", actor_name="A")
    assert fg.main(argv) == 2, "re-raising a decided gate must be explicit"
    assert fg.main(argv + ["--supersede"]) == 0



# ── helpers for the ported rules ──────────────────────────────────────────

def ledger_lines(store):
    """Every decision record, oldest first, whichever day's file it is in."""
    lines = [json.loads(line) for path in store.decisions_dir.glob("*.jsonl")
             for line in path.read_text().splitlines() if line.strip()]
    return sorted(lines, key=lambda r: r["decided_at"])


def assert_fits_decision_schema(record):
    """No jsonschema dependency: check required fields and that every field the
    code writes is one the schema documents."""
    schema = json.loads((fg.SCHEMA_DIR / "approval-decision.schema.json")
                        .read_text(encoding="utf-8"))
    missing = set(schema["required"]) - set(record)
    unknown = set(record) - set(schema["properties"])
    assert not missing and not unknown, (missing, unknown)


def expire(store, request):
    """Sweep the gate at a simulated time past its deadline."""
    late = fg.utc_now() + dt.timedelta(hours=100)
    [record] = fg.sweep_expired(store, now=late)
    assert record["request_id"] == request["request_id"]
    return record


def after(record, hours=1):
    """A moment after the given decision — when a late answer arrives."""
    return fg.parse_iso(record["decided_at"]) + dt.timedelta(hours=hours)


# ── a late decision on an expired gate ────────────────────────────────────
# Expiry is the absence of a decision (it never names a decider), so it must
# not outrank someone who answers after the deadline. Production lesson: an
# approval given after the gate aged out bounced as "already resolved" and had
# nowhere to go. Timeout still never means consent; it stops meaning
# "undecidable".

def test_a_late_decision_on_an_expired_gate_is_recorded(store):
    request = raise_gate(store)
    rid = request["request_id"]
    expiry = expire(store, request)
    assert fg.gate_state(store, rid) == "blocked"

    _, record = store.resolve(rid, "approved", source="reply", actor_name="Reviewer",
                              now=after(expiry))
    assert record["decision"] == "approved"
    assert record["supersedes"]["decision"] == "expired"
    assert_fits_decision_schema(record)
    assert [r["decision"] for r in ledger_lines(store)] == ["expired", "approved"]
    assert fg.gate_state(store, rid) == "proceed"


def test_the_replaced_expiry_stays_auditable(store):
    request = raise_gate(store)
    rid = request["request_id"]
    expire(store, request)
    _, record = store.resolve(rid, "rejected", source="reply", actor_name="Reviewer")

    [retired] = store.resolved_dir.glob(f"{rid}.superseded-*.json")
    assert retired.name == record["supersedes"]["archived_as"]
    old = json.loads(retired.read_text(encoding="utf-8"))
    assert old["decision"] == "expired" and "decided_by" not in old["decision_record"]
    assert store.load_resolved(rid)["decision"] == "rejected"


def test_a_late_decision_is_itself_final(store):
    """Only expiry is replaceable: the answer that replaced it is not."""
    request = raise_gate(store)
    rid = request["request_id"]
    expire(store, request)
    store.resolve(rid, "approved", source="reply", actor_name="A")
    with pytest.raises(fg.AlreadyResolved) as exc:
        store.resolve(rid, "rejected", source="button", actor_name="B")
    assert exc.value.record["decision"] == "approved"
    assert len(ledger_lines(store)) == 2


def test_expiry_never_replaces_expiry_and_never_becomes_approval(store):
    assert fg.SUPERSEDABLE_DECISIONS == frozenset({"expired"})
    request = raise_gate(store)
    rid = request["request_id"]
    record = expire(store, request)
    assert "decided_by" not in record and "supersedes" not in record
    with pytest.raises(fg.AlreadyResolved):
        store.resolve(rid, "expired", source="expiry")
    assert [r["decision"] for r in ledger_lines(store)] == ["expired"]
    assert fg.gate_state(store, rid) == "blocked"


def test_a_late_decision_answers_the_re_raised_request_when_there_is_one(store):
    request = raise_gate(store)
    rid = request["request_id"]
    expire(store, request)
    store.save_pending({**request, "body": "second draft"})
    store.resolve(rid, "approved", source="reply", actor_name="A")
    assert store.load_resolved(rid)["body"] == "second draft"
    assert store.load_pending(rid) is None


def test_cli_decide_accepts_a_late_answer(store, capsys):
    request = raise_gate(store)
    rid = request["request_id"]
    expire(store, request)
    root = str(store.root)
    assert fg.main(["--root", root, "decide", rid, "approved", "--by", "R"]) == 0
    assert fg.main(["--root", root, "gate", rid]) == 0


# ── record: decisions made outside the transport ──────────────────────────

def recorded_request(**over):
    fields = dict(pipeline_id="content", subject="publish", title="Publish the weekly post",
                  subject_ref="post-1")
    fields.update(over)
    return fg.build_request(**fields)


def test_record_raises_and_decides_in_one_step(store):
    request = recorded_request()
    _, record = fg.record_decision(store, request, "approved", source="agent-lane",
                                   actor_name="policy-reviewer")
    assert record["decided_by"] == {"display_name": "policy-reviewer"}
    assert record["source"] == "agent-lane"
    assert fg.gate_state(store, request["request_id"]) == "proceed"
    assert store.list_pending() == [], "no card left open for a decision already made"
    assert len(ledger_lines(store)) == 1


def test_record_does_not_overwrite_a_real_decision(store):
    request = recorded_request()
    fg.record_decision(store, request, "approved", source="meeting", actor_name="A")
    with pytest.raises(fg.AlreadyResolved) as exc:
        fg.record_decision(store, request, "rejected", source="agent-lane",
                           actor_name="policy-reviewer")
    assert exc.value.record["decision"] == "approved"
    assert len(ledger_lines(store)) == 1
    assert store.list_pending() == [], "a refused record must not leave a stray request"


def test_record_after_expiry_is_the_late_decision(store):
    """The production case: the gate aged out, then a human approved in chat."""
    request = raise_gate(store)
    expiry = expire(store, request)
    _, record = fg.record_decision(store, recorded_request(), "approved",
                                   source="chat", actor_name="Reviewer", now=after(expiry))
    assert record["supersedes"]["decision"] == "expired"
    assert [r["decision"] for r in ledger_lines(store)] == ["expired", "approved"]


def test_record_resolves_a_gate_that_is_already_pending(store):
    raised = fg.build_request(pipeline_id="content", subject="publish",
                              title="Publish the weekly post", subject_ref="post-1",
                              route={"channel": "#approvals"})
    store.save_pending(raised)
    fg.record_decision(store, recorded_request(), "rejected", source="meeting",
                       actor_name="Reviewer")
    archived = store.load_resolved(raised["request_id"])
    assert archived["route"] == {"channel": "#approvals"}, "the raised request is the one decided"


def test_record_refuses_expiry_and_anonymous_decisions(store):
    request = recorded_request()
    with pytest.raises(ValueError):
        fg.record_decision(store, request, "expired", source="record", actor_name="A")
    with pytest.raises(ValueError):
        fg.record_decision(store, request, "approved", source="record")
    assert not store.root.exists(), "a refused record writes nothing"


def test_cli_record_exit_codes(store, capsys):
    root = str(store.root)
    argv = ["--root", root, "record", "--pipeline", "p", "--subject", "s", "--title", "t",
            "--by", "policy-reviewer", "--source", "agent-lane"]
    assert fg.main(argv + ["--decision", "approved"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "approved"
    assert fg.main(argv + ["--decision", "rejected"]) == 2


# ── approve one of several options ────────────────────────────────────────

def raise_options_gate(store):
    request = fg.build_request(pipeline_id="calls", subject="schedule",
                               title="Pick a call time", subject_ref="lead-7",
                               options=["Tue 16:00 UTC", "Wed 10:00 UTC"])
    store.save_pending(request)
    return request


def test_an_approval_of_options_records_which_one(store):
    request = raise_options_gate(store)
    _, record = store.resolve(request["request_id"], "approved", source="button",
                              actor_name="R", choice=2)
    assert record["choice"] == 2 and record["choice_label"] == "Wed 10:00 UTC"
    assert_fits_decision_schema(record)
    assert fg.gate_state(store, request["request_id"]) == "proceed"


@pytest.mark.parametrize("decision, choice", [
    ("approved", None),      # an approval that does not say which option
    ("approved", 3),         # an option the request never offered
    ("approved", 0),
    ("approved", True),      # a bool is not an option number
    ("rejected", 1),         # only an approval picks an option
])
def test_a_choice_the_request_did_not_offer_decides_nothing(store, decision, choice):
    request = raise_options_gate(store)
    with pytest.raises(ValueError):
        store.resolve(request["request_id"], decision, source="button",
                      actor_name="R", choice=choice)
    assert ledger_lines(store) == []
    assert fg.gate_state(store, request["request_id"]) == "pending"


def test_a_choice_on_a_gate_without_options_decides_nothing(store):
    request = raise_gate(store)
    with pytest.raises(ValueError):
        store.resolve(request["request_id"], "approved", source="reply",
                      actor_name="R", choice=1)
    assert ledger_lines(store) == []


def test_other_outcomes_of_an_options_gate_need_no_choice(store):
    request = raise_options_gate(store)
    _, record = store.resolve(request["request_id"], "rejected", source="button",
                              actor_name="R")
    assert "choice" not in record
    assert fg.gate_state(store, request["request_id"]) == "blocked"


def test_an_option_needs_a_label():
    with pytest.raises(ValueError):
        fg.build_request(pipeline_id="p", subject="s", title="t", options=["a", " "])


def test_cli_options_round_trip(store, capsys):
    root = str(store.root)
    assert fg.main(["--root", root, "request", "--pipeline", "p", "--subject", "s",
                    "--title", "t", "--option", "A", "--option", "B"]) == 0
    rid = json.loads(capsys.readouterr().out)["request_id"]
    assert fg.main(["--root", root, "decide", rid, "approved", "--by", "R"]) == 2
    assert fg.main(["--root", root, "decide", rid, "approved", "--by", "R",
                    "--choice", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["choice_label"] == "B"


# ── a decided gate must not keep looking open ─────────────────────────────
# Production lesson: the decision landed on disk, the network dropped the edit
# that should have shown it, and the approver kept pressing buttons on a gate
# that had already closed. The decision is authoritative; the display is
# tracked separately so a later pass can repair it.

def decided_gate(store, title="Publish the weekly post"):
    request = raise_gate(store, title=title)
    store.resolve(request["request_id"], "approved", source="button", actor_name="R")
    return request["request_id"]


def test_a_decision_the_transport_failed_to_show_is_queued(store):
    rid = decided_gate(store)
    state = store.mark_synced(rid, False)
    assert state["synced"] is False and state["attempts"] == 1
    assert [a["request_id"] for a in store.needing_sync()] == [rid]
    store.mark_synced(rid, True)
    assert store.needing_sync() == []
    assert fg.gate_state(store, rid) == "proceed", "sync bookkeeping never touches the decision"


def test_sync_retries_are_capped(store):
    rid = decided_gate(store)
    for _ in range(3):
        store.mark_synced(rid, False)
    assert store.needing_sync(max_attempts=3) == []
    assert len(store.needing_sync(max_attempts=4)) == 1


def test_archives_never_reported_on_are_left_alone(store):
    """Adopting sync tracking later must not re-send every old decision."""
    decided_gate(store)
    assert store.needing_sync() == []
    assert store.mark_synced("000000000000", True) is None


def test_a_retired_archive_is_not_queued(store):
    request = raise_gate(store)
    rid = request["request_id"]
    store.resolve(rid, "rejected", source="button", actor_name="R")
    store.mark_synced(rid, False)
    store.supersede_resolved(rid)
    assert store.needing_sync() == []


def test_cli_sync_round_trip(store, capsys):
    rid = decided_gate(store)
    root = str(store.root)
    assert fg.main(["--root", root, "synced", rid, "--failed"]) == 0
    capsys.readouterr()
    assert fg.main(["--root", root, "list", "--unsynced"]) == 0
    assert capsys.readouterr().out.startswith(rid)
    assert fg.main(["--root", root, "synced", rid]) == 0
    capsys.readouterr()
    fg.main(["--root", root, "list", "--unsynced"])
    assert capsys.readouterr().out == ""
    assert fg.main(["--root", root, "synced", "000000000000"]) == 2


# ── packaging ─────────────────────────────────────────────────────────────

def test_cli_reports_its_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        fg.main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"fail-closed-gate {fg.__version__}"


def test_python_dash_m_runs_the_same_cli(tmp_path):
    # Point the child at the same copy under test (installed or src/).
    env = {**os.environ, "PYTHONPATH": str(Path(fg.__file__).resolve().parents[1])}
    out = subprocess.run(
        [sys.executable, "-m", "failgate", "--root", str(tmp_path), "gate",
         "000000000000"], capture_output=True, text=True, env=env, cwd=tmp_path)
    assert out.returncode == 2 and out.stdout.strip() == "blocked"


def test_the_schemas_ship_with_the_package_and_match_the_code():
    """The schemas live inside the package (one copy, in the wheel). They must
    agree with the module on the version strings and the decision vocabulary,
    or a validator downstream rejects records the code writes."""
    request = json.loads((fg.SCHEMA_DIR / "approval-request.schema.json")
                         .read_text(encoding="utf-8"))
    decision = json.loads((fg.SCHEMA_DIR / "approval-decision.schema.json")
                          .read_text(encoding="utf-8"))
    assert request["properties"]["schema_version"]["const"] == fg.SCHEMA_VERSION
    assert decision["properties"]["schema_version"]["const"] == fg.DECISION_SCHEMA_VERSION
    assert set(decision["properties"]["decision"]["enum"]) == fg.TERMINAL_DECISIONS


def test_the_version_agrees_across_every_file_that_states_it():
    """pyproject feeds the wheel, __init__ feeds `--version`, the changelog
    tells people what changed. A release where they disagree publishes one
    number and claims another."""
    pyproject = REPO / "pyproject.toml"
    if not pyproject.exists():
        pytest.skip("not running from a source checkout")
    in_pyproject = re.search(r'^version = "([^"]+)"',
                             pyproject.read_text(encoding="utf-8"), re.M).group(1)
    assert in_pyproject == fg.__version__
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{fg.__version__}]" in changelog
