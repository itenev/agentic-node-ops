"""Alert processor: reads jsonl, drains to SQLite, and dispatches.

This is the main loop that processes alerts queued by the webhook receiver.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from prometheus_client import Gauge, start_http_server

from .approval import (
    check_timeout_escalation,
    group_pending_proposals,
    propose_action,
    resolve_proposal,
)
from .context import build_hermes_context
from .database import Database
from .dispatcher import NotificationDispatcher
from .executor import _parse_timeout, execute_action, run_diagnostics
from .runbooks import Runbook, RunbookAction, load_runbooks, match_runbook
from .types import NotificationPayload, Severity

log = logging.getLogger(__name__)

PENDING_PROPOSAL_SCAN_WINDOW_SECONDS = (
    86400  # 24h: catch proposals nearing long approval timeouts
)

ALERTS_JSONL_PATH = os.environ.get("ALERTS_JSONL_PATH", "/var/hermes/alerts.jsonl")
ALERT_OFFSET_PATH = os.environ.get(
    "ALERT_OFFSET_PATH", "/var/hermes/alerts.jsonl.offset"
)
METRICS_PORT = int(os.environ.get("METRICS_PORT", "8091"))
RUNBOOKS_DIR = os.environ.get(
    "RUNBOOKS_DIR",
    "/runbooks" if os.path.isdir("/runbooks") else "runbooks",
)

# Prometheus metrics
HERMES_ALIVE = Gauge("hermes_alive", "Hermes agent heartbeat (1 = alive, 0 = silent)")


def _start_metrics_server() -> None:
    """Start Prometheus metrics HTTP server in a background thread."""
    try:
        start_http_server(METRICS_PORT)
        log.info("Prometheus metrics server started on port %d", METRICS_PORT)
    except Exception as e:
        log.error("Failed to start metrics server: %s", e)


def read_offset(path: str) -> int:
    """Read current offset (0 if file absent — start from beginning)."""
    try:
        return int(Path(path).read_text().strip())
    except (FileNotFoundError, ValueError):
        return 0


def write_offset(path: str, offset: int) -> None:
    """Write new offset atomically via tempfile + rename."""
    tmp_path = path + ".tmp"
    Path(tmp_path).write_text(str(offset))
    os.replace(tmp_path, path)  # atomic on POSIX


def _load_runbooks() -> list[Runbook]:
    """Load runbooks from RUNBOOKS_DIR; return [] (with a warning) if unusable."""
    directory = Path(RUNBOOKS_DIR)
    if not directory.is_dir():
        log.warning(
            "Runbooks directory %s not found; runbook matching disabled", directory
        )
        return []
    try:
        return load_runbooks(directory)
    except Exception as e:
        log.error("Failed to load runbooks from %s: %s", directory, e)
        return []


def _find_action(
    runbooks: list[Runbook], action_id: str
) -> tuple[Optional[Runbook], Optional[RunbookAction]]:
    """Find the runbook and action definition for an action_id."""
    for runbook in runbooks:
        for action in list(runbook.suggested_actions) + list(
            runbook.privileged_actions
        ):
            if action.id == action_id:
                return runbook, action
    return None, None


def _attach_diagnostics(payload: NotificationPayload, results: list[dict]) -> None:
    """Attach TIER 1 diagnostic results to the payload in place."""
    lines = ["", "DIAGNOSTICS:"]
    for res in results:
        diag_id = res.get("id", "unknown")
        ok = bool(res.get("success"))
        output = (res.get("stdout") or res.get("stderr") or "").strip()
        payload.diagnostics[f"diagnostic.{diag_id}"] = (
            output if output else ("ok" if ok else "failed")
        )[:500]
        lines.append(f"- {diag_id}: {'ok' if ok else 'FAILED'} — {output[:200]}")
    payload.summary += "\n".join(lines)


def _escalation_notify(message: str) -> None:
    """Synchronous notify callback for the approval escalation fatigue rule.

    The durable record is the DB suppression written by check_timeout_escalation;
    this logs at error level so the escalation is visible in the agent logs.
    """
    log.error("APPROVAL ESCALATION: %s", message)


def _propose_remedy(db: Database, alert: dict, runbook: Runbook) -> None:
    """Record the match and propose TIER 2/3 actions for an alert (post-offset)."""
    incident_id = alert["id"]
    severity = str(alert.get("severity", "low")).lower()

    db.update_incident(incident_id=incident_id, runbook_used=runbook.id)

    proposed: list[str] = []
    for action in list(runbook.suggested_actions) + list(runbook.privileged_actions):
        if not action.requires_approval:
            continue
        proposal_id = propose_action(action.id, incident_id, severity, db)
        if proposal_id:
            proposed.append(action.id)

    if proposed:
        db.update_incident(incident_id=incident_id, actions_proposed=proposed)
        log.info(
            "Proposed %d approval-gated action(s) for incident %s: %s",
            len(proposed),
            incident_id,
            ", ".join(proposed),
        )


def _execute_approved_proposal(
    db: Database, runbooks: list[Runbook], proposal: dict
) -> None:
    """Execute a proposal resolved as approved and record the outcome."""
    runbook, action = _find_action(runbooks, proposal["action_id"])
    if action is None:
        log.error(
            "Approved proposal %s references unknown action %s; leaving it approved for operator review",
            proposal["id"],
            proposal["action_id"],
        )
        return

    if action.requires_explicit_unlock:
        log.info(
            "Executing proposal %s for privileged action %s (explicit unlock enforced by executor)",
            proposal["id"],
            action.id,
        )

    result = execute_action(action)
    succeeded = bool(result.get("success"))
    resolve_proposal(proposal["id"], "success" if succeeded else "failed", db)

    try:
        time_to_resolve = int(
            (
                datetime.now() - datetime.fromisoformat(proposal["proposed_at"])
            ).total_seconds()
        )
    except ValueError:
        time_to_resolve = None

    db.insert_runbook_outcome(
        runbook_id=runbook.id if runbook else "unknown",
        host=proposal.get("host", "unknown"),
        action_taken=action.id,
        outcome="resolved" if succeeded else "did_not_help",
        time_to_resolve=time_to_resolve,
    )
    log.info(
        "Executed approved action %s (proposal %s, incident %s) -> %s",
        action.id,
        proposal["id"],
        proposal["incident_id"],
        "success" if succeeded else "failed",
    )


def _scan_proposals(db: Database, runbooks: list[Runbook]) -> None:
    """Per-iteration scan of the approval plane.

    1. Proposals resolved as 'approved' -> execute + record outcome.
    2. Pending proposals past their approval_timeout -> mark 'timeout' and
       escalate per the fatigue rules. Never auto-execute.
    3. Fresh pending proposals for the same host -> grouped approval cadence.
    """
    for proposal in db.get_approved_proposals():
        try:
            _execute_approved_proposal(db, runbooks, proposal)
        except Exception as e:
            log.error(
                "Failed to execute approved proposal %s: %s",
                proposal.get("id"),
                e,
                exc_info=True,
            )

    now = datetime.now()
    pending = db.get_pending_proposals(
        host=None, within_seconds=PENDING_PROPOSAL_SCAN_WINDOW_SECONDS
    )
    for proposal in pending:
        match = _find_action(runbooks, proposal["action_id"])
        action = match[1]
        if action is None:
            continue
        try:
            proposed_at = datetime.fromisoformat(proposal["proposed_at"])
        except (ValueError, TypeError):
            log.warning(
                "Pending proposal %s has unparseable proposed_at %r; skipping timeout check",
                proposal["id"],
                proposal.get("proposed_at"),
            )
            continue
        timeout_seconds = max(_parse_timeout(action.approval_timeout), 1)
        if (now - proposed_at).total_seconds() >= timeout_seconds:
            resolve_proposal(proposal["id"], "timeout", db)
            log.info(
                "Pending proposal %s for action %s timed out after %ss",
                proposal["id"],
                action.id,
                timeout_seconds,
            )
            check_timeout_escalation(
                action.id,
                proposal["incident_id"],
                db,
                notify_callback=_escalation_notify,
            )

    fresh = db.get_pending_proposals(host=None, within_seconds=300)
    hosts = {p.get("host") for p in fresh if p.get("host")}
    for host in hosts:
        for group in group_pending_proposals(host, db, within_minutes=5):
            if group.grouped:
                log.info(
                    "Bundling %d pending proposal(s) for host %s into a single approval message",
                    len(group.proposals),
                    host,
                )


def _build_payload(alert: dict) -> NotificationPayload:
    """Convert a raw alert dict into a NotificationPayload."""
    severity_str = alert.get("severity", "medium").lower()
    try:
        severity = Severity(severity_str)
    except ValueError:
        severity = Severity.MEDIUM

    return NotificationPayload(
        incident_id=alert.get("id", "unknown"),
        alert_type=alert.get("alert_type", "unknown"),
        severity=severity,
        host=alert.get("host", "unknown"),
        title=f"{alert.get('alert_type', 'Alert')} on {alert.get('host', 'host')}",
        summary="Alert received. Hermes analysis pending.",
        diagnostics=alert.get("context_snapshot", {}),
        runbook_id=alert.get("runbook_hint"),
    )


async def process_alerts_async(
    db: Optional[Database] = None,
    dispatcher: Optional[NotificationDispatcher] = None,
    limit: int = 100,
) -> int:
    """
    Process up to `limit` alerts from the jsonl queue asynchronously.

    Returns the number of alerts successfully processed.
    """
    db = db or Database()
    dispatcher = dispatcher or NotificationDispatcher()
    runbooks = _load_runbooks()
    jsonl_path = Path(ALERTS_JSONL_PATH)

    processed_count = 0
    remediations: list[dict] = []

    if not jsonl_path.exists():
        log.debug("No alerts.jsonl found at %s", jsonl_path)
    else:
        current_offset = read_offset(ALERT_OFFSET_PATH)

        with open(jsonl_path, "r") as f:
            f.seek(current_offset)

            for _ in range(limit):
                line = f.readline()
                if not line:
                    break  # EOF

                line = line.strip()
                if not line:
                    continue

                try:
                    alert = json.loads(line)
                except json.JSONDecodeError as e:
                    log.error("Failed to parse JSON line at offset %d: %s", f.tell(), e)
                    # Skip malformed line by advancing offset
                    current_offset = f.tell()
                    write_offset(ALERT_OFFSET_PATH, current_offset)
                    continue

                try:
                    # 1. Build payload and enrich with Hermes context (query history *before* insert)
                    payload = _build_payload(alert)
                    payload.summary = build_hermes_context(payload, db)

                    # 1b. Runbook match + TIER 1 diagnostics (always run, never gated).
                    # Diagnostics attach to the payload so the notification carries them.
                    matched = None
                    if runbooks:
                        matched = match_runbook(
                            runbooks,
                            str(alert.get("alert_type", "")),
                            str(alert.get("severity", "low")).lower(),
                        )
                    if matched is not None:
                        payload.runbook_id = matched.id
                        try:
                            diag_results = run_diagnostics(matched)
                        except Exception as e:
                            log.error(
                                "Diagnostics failed for runbook %s: %s",
                                matched.id,
                                e,
                                exc_info=True,
                            )
                        else:
                            _attach_diagnostics(payload, diag_results)
                        approvable = [
                            a
                            for a in list(matched.suggested_actions)
                            + list(matched.privileged_actions)
                            if a.requires_approval
                        ]
                        if approvable:
                            payload.approval_required = True
                            payload.proposed_action = approvable[0].description

                    # 2. Write to SQLite (sole writer)
                    db.insert_incident(alert)

                    # 3. Dispatch to notifications
                    await dispatcher.dispatch(payload)

                    # 4. Update offset AFTER successful processing
                    current_offset = f.tell()
                    write_offset(ALERT_OFFSET_PATH, current_offset)
                    processed_count += 1
                    # Remediation is queued for AFTER the offset commit so a
                    # proposal failure can never re-process the alert.
                    if matched is not None:
                        remediations.append({"alert": alert, "runbook": matched})

                    log.info(
                        "Processed alert id=%s type=%s host=%s (offset=%d)",
                        alert.get("id"),
                        alert.get("alert_type"),
                        alert.get("host"),
                        current_offset,
                    )
                except sqlite3.IntegrityError as e:
                    log.warning(
                        "Duplicate incident id=%s (UNIQUE constraint violation), advancing offset to prevent infinite retry: %s",
                        alert.get("id", "unknown"),
                        e,
                    )
                    current_offset = f.tell()
                    write_offset(ALERT_OFFSET_PATH, current_offset)
                    continue
                except Exception as e:
                    log.error(
                        "Failed to process alert id=%s: %s",
                        alert.get("id", "unknown"),
                        e,
                        exc_info=True,
                    )
                    # Offset is NOT advanced on SQLite write failure — alert will be retried.
                    # Note: notification dispatch failures are captured in NotificationResult,
                    # not raised as exceptions, so they do not trigger this path.
                    break

    # Remediation plane: runs AFTER the offset commit so failures here never
    # re-process an alert. Never raises.
    for item in remediations:
        try:
            _propose_remedy(db, item["alert"], item["runbook"])
        except Exception as e:
            log.error(
                "Remediation failed for incident %s: %s",
                item["alert"].get("id", "unknown"),
                e,
                exc_info=True,
            )

    # Per-iteration scan of the approval plane (approved -> execute,
    # expired pending -> timeout/escalation, grouping cadence).
    try:
        _scan_proposals(db, runbooks)
    except Exception as e:
        log.error("Proposal scan failed: %s", e, exc_info=True)

    if processed_count > 0:
        log.info("Processed %d alert(s) from queue", processed_count)

    return processed_count


async def _run_loop_async(
    db: Optional[Database],
    dispatcher: Optional[NotificationDispatcher],
    poll_interval: float,
) -> None:
    """Internal async loop that processes alerts continuously."""
    while True:
        try:
            # Periodic heartbeat to prove event loop is alive and not deadlocked
            HERMES_ALIVE.set(1)

            count = await process_alerts_async(db=db, dispatcher=dispatcher)
            if count == 0:
                await asyncio.sleep(poll_interval)
        except KeyboardInterrupt:
            log.info("Processor loop interrupted, shutting down")
            break
        except Exception as e:
            log.error("Unexpected error in processor loop: %s", e, exc_info=True)
            await asyncio.sleep(poll_interval)


def run_processor_loop(
    db: Optional[Database] = None,
    dispatcher: Optional[NotificationDispatcher] = None,
    poll_interval: float = 5.0,
) -> None:
    """
    Run the processor in a continuous loop.

    Args:
        db: Database instance (optional, creates default if None)
        dispatcher: NotificationDispatcher instance (optional, creates default if None)
        poll_interval: Seconds to wait between polling cycles when queue is empty
    """
    log.info("Starting alert processor loop (poll interval: %ss)", poll_interval)

    # Start Prometheus metrics server and set initial heartbeat
    _start_metrics_server()
    HERMES_ALIVE.set(1)

    asyncio.run(_run_loop_async(db, dispatcher, poll_interval))

    # Clear heartbeat on shutdown
    HERMES_ALIVE.set(0)


if __name__ == "__main__":
    run_processor_loop()
