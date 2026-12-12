"""Tests for the remediation (approval/execution) plane wired into the processor.

Mock-first: executor/DB seams are mocked like test_processor.py does; the
suite runs without Docker.
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from agentic_node_ops.database import Database
from agentic_node_ops.dispatcher import NotificationDispatcher
from agentic_node_ops.processor import (
    process_alerts_async,
    read_offset,
)

REPO_RUNBOOKS = os.path.join(os.path.dirname(__file__), "..", "runbooks")


def _write_jsonl(path, alerts):
    with open(path, "w") as f:
        for alert in alerts:
            f.write(json.dumps(alert) + "\n")


def _make_alert(
    alert_id, alert_type="client_crash", severity="high", host="validator-01"
):
    return {
        "id": alert_id,
        "alert_type": alert_type,
        "severity": severity,
        "host": host,
        "fired_at": "2026-01-01T00:00:00Z",
        "context_snapshot": {},
        "runbook_hint": alert_type,
    }


def _patch_paths(tmpdir):
    return (
        patch(
            "agentic_node_ops.processor.ALERTS_JSONL_PATH",
            os.path.join(tmpdir, "alerts.jsonl"),
        ),
        patch(
            "agentic_node_ops.processor.ALERT_OFFSET_PATH",
            os.path.join(tmpdir, "offset.txt"),
        ),
        patch("agentic_node_ops.processor.RUNBOOKS_DIR", REPO_RUNBOOKS),
    )


def _mock_dispatcher(captured):
    mock = MagicMock(spec=NotificationDispatcher)

    async def capture(payload):
        captured.append(payload)
        return []

    mock.dispatch = capture
    return mock


def _diag_results():
    return [
        {
            "id": "check_container_status",
            "cmd": "docker inspect execution",
            "description": "Verify current container state",
            "success": True,
            "stdout": "running",
            "stderr": "",
            "returncode": 0,
        }
    ]


@pytest.mark.asyncio
async def test_matched_runbook_creates_proposal(tmp_path):
    """Matched runbook -> TIER 1 diagnostics run, pending proposal row created."""
    jsonl_path = tmp_path / "alerts.jsonl"
    db_path = tmp_path / "incidents.db"
    _write_jsonl(jsonl_path, [_make_alert("evt_rb_match")])
    captured = []

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch(
            "agentic_node_ops.processor.run_diagnostics", return_value=_diag_results()
        ),
    ):
        db = Database(db_path=str(db_path))
        dispatcher = _mock_dispatcher(captured)

        count = await process_alerts_async(db=db, dispatcher=dispatcher)

    assert count == 1
    # TIER 1 diagnostics attached to the dispatched payload
    assert len(captured) == 1
    assert captured[0].diagnostics["diagnostic.check_container_status"] == "running"
    assert "DIAGNOSTICS:" in captured[0].summary
    assert captured[0].runbook_id == "client_crash"
    assert captured[0].approval_required is True

    # Pending proposal row (outcome NULL) created for restart_client
    pending = db.get_pending_proposals(host="validator-01", within_seconds=86400)
    assert [p["action_id"] for p in pending] == ["restart_client"]

    # incidents row records runbook_used and actions_proposed
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT runbook_used, actions_proposed FROM incidents WHERE id = ?",
            ("evt_rb_match",),
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "client_crash"
    assert "restart_client" in json.loads(row[1])


@pytest.mark.asyncio
async def test_unmatched_runbook_creates_no_proposal(tmp_path):
    """Unmatched alert type -> no proposal, runbook_used stays NULL."""
    jsonl_path = tmp_path / "alerts.jsonl"
    _write_jsonl(
        jsonl_path, [_make_alert("evt_rb_none", alert_type="totally_unknown_type")]
    )
    captured = []

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch("agentic_node_ops.processor.run_diagnostics") as mock_diag,
    ):
        db = Database(db_path=str(tmp_path / "incidents.db"))
        dispatcher = _mock_dispatcher(captured)

        count = await process_alerts_async(db=db, dispatcher=dispatcher)

    assert count == 1
    mock_diag.assert_not_called()
    assert db.get_pending_proposals(host="validator-01", within_seconds=86400) == []

    conn = sqlite3.connect(str(tmp_path / "incidents.db"))
    try:
        row = conn.execute(
            "SELECT runbook_used FROM incidents WHERE id = ?", ("evt_rb_none",)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] is None


@pytest.mark.asyncio
async def test_approved_proposal_executes_and_records_outcome(tmp_path):
    """Approved proposal -> execute_action called + outcome recorded."""
    jsonl_path = tmp_path / "alerts.jsonl"
    _write_jsonl(jsonl_path, [_make_alert("evt_rb_exec")])
    db_path = tmp_path / "incidents.db"
    captured = []

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch(
            "agentic_node_ops.processor.run_diagnostics", return_value=_diag_results()
        ),
    ):
        db = Database(db_path=str(db_path))
        dispatcher = _mock_dispatcher(captured)
        assert await process_alerts_async(db=db, dispatcher=dispatcher) == 1

        proposal = db.get_last_proposal("restart_client", "evt_rb_exec")
        assert proposal is not None
        # Simulate the operator resolving the proposal as approved (UI/DB update)
        db.update_proposal_outcome(
            proposal["id"], "approved", datetime.now().isoformat()
        )

        fake_result = {
            "id": "restart_client",
            "cmd": "docker restart execution",
            "success": True,
            "stdout": "execution",
            "stderr": "",
            "returncode": 0,
        }
        with patch(
            "agentic_node_ops.processor.execute_action", return_value=fake_result
        ) as mock_execute:
            # No new alerts — the scan still runs each iteration
            count = await process_alerts_async(db=db, dispatcher=dispatcher)

    assert count == 0
    mock_execute.assert_called_once()
    assert mock_execute.call_args[0][0].id == "restart_client"

    assert db.get_last_proposal("restart_client", "evt_rb_exec")["outcome"] == "success"

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT runbook_id, host, action_taken, outcome FROM runbook_outcomes"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("client_crash", "validator-01", "restart_client", "resolved")]


@pytest.mark.asyncio
async def test_privileged_approved_proposal_blocked_by_unlock(tmp_path):
    """Approved TIER 3 privileged action -> executor unlock check blocks it, never executed raw."""
    jsonl_path = tmp_path / "alerts.jsonl"
    _write_jsonl(
        jsonl_path,
        [_make_alert("evt_rb_priv", alert_type="consensus_desync", severity="high")],
    )
    db_path = tmp_path / "incidents.db"
    captured = []

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch("agentic_node_ops.processor.run_diagnostics", return_value=[]),
    ):
        db = Database(db_path=str(db_path))
        dispatcher = _mock_dispatcher(captured)
        assert await process_alerts_async(db=db, dispatcher=dispatcher) == 1

        # consensus_desync has two approvable actions; both become proposals
        pending = db.get_pending_proposals(host="validator-01", within_seconds=86400)
        action_ids = {p["action_id"] for p in pending}
        assert {"restart_consensus_client", "restore_from_checkpoint"} <= action_ids

        # Approve the PRIVILEGED action; executor must block it (explicit unlock)
        priv = next(p for p in pending if p["action_id"] == "restore_from_checkpoint")
        db.update_proposal_outcome(priv["id"], "approved", datetime.now().isoformat())

        count = await process_alerts_async(db=db, dispatcher=dispatcher)

    assert count == 0
    assert (
        db.get_last_proposal("restore_from_checkpoint", "evt_rb_priv")["outcome"]
        == "failed"
    )

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT action_taken, outcome FROM runbook_outcomes WHERE action_taken = 'restore_from_checkpoint'"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("restore_from_checkpoint", "did_not_help")]


@pytest.mark.asyncio
async def test_timed_out_proposal_escalates_never_executes(tmp_path):
    """Pending proposal past approval_timeout -> 'timeout' + escalation, not execution."""
    jsonl_path = tmp_path / "alerts.jsonl"
    jsonl_path.write_text("")  # no alerts; scan still runs each iteration
    db_path = tmp_path / "incidents.db"
    captured = []

    # Seed an incident and two already-timed-out proposals, plus one aged pending
    old = (datetime.now() - timedelta(hours=3)).isoformat()
    db = Database(db_path=str(db_path))
    db.insert_incident(
        {
            "id": "inc_timeout",
            "alert_type": "client_crash",
            "host": "validator-01",
            "severity": "high",
            "fired_at": old,
            "context_snapshot": {},
        }
    )
    for _ in range(2):
        pid = db.insert_action_proposal("inc_timeout", "restart_client", "high", old)
        db.update_proposal_outcome(pid, "timeout", old)
    db.insert_action_proposal("inc_timeout", "restart_client", "high", old)

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch("agentic_node_ops.processor.execute_action") as mock_execute,
    ):
        dispatcher = _mock_dispatcher(captured)
        count = await process_alerts_async(db=db, dispatcher=dispatcher)

    assert count == 0
    mock_execute.assert_not_called()
    # Third timeout reaches the >=2 threshold -> fatigue rule suppresses the latest
    assert (
        db.get_last_proposal("restart_client", "inc_timeout")["outcome"] == "suppressed"
    )


@pytest.mark.asyncio
async def test_remediation_failure_does_not_reprocess_alert(tmp_path):
    """Proposal-path failure after the offset commit never re-processes the alert."""
    jsonl_path = tmp_path / "alerts.jsonl"
    offset_path = tmp_path / "offset.txt"
    _write_jsonl(jsonl_path, [_make_alert("evt_rb_fail")])
    captured = []

    p_jsonl, p_offset, p_runbooks = _patch_paths(str(tmp_path))
    with (
        p_jsonl,
        p_offset,
        p_runbooks,
        patch(
            "agentic_node_ops.processor.run_diagnostics", return_value=_diag_results()
        ),
        patch(
            "agentic_node_ops.processor.propose_action",
            side_effect=RuntimeError("db gone"),
        ),
    ):
        db = Database(db_path=str(tmp_path / "incidents.db"))
        dispatcher = _mock_dispatcher(captured)

        count = await process_alerts_async(db=db, dispatcher=dispatcher)

    # Alert is processed and offset committed despite the remediation failure
    assert count == 1
    assert read_offset(str(offset_path)) > 0
    conn = sqlite3.connect(str(tmp_path / "incidents.db"))
    try:
        row = conn.execute(
            "SELECT runbook_used FROM incidents WHERE id = ?", ("evt_rb_fail",)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "client_crash"
