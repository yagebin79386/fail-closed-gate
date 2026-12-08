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
