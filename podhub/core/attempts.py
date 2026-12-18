from __future__ import annotations

import json
import sqlite3

from podhub.core.notifications import Transition
from podhub.domain.enums import Category, Scope
from podhub.domain.models import stamp
from podhub.errors.breaker import Breakers
from podhub.errors.taxonomy import Classification, cookie_failure, has_cookie_invalidation, has_explicit_429
from podhub.ytdlp.runner import RunResult


def interrupt_attempt(conn: sqlite3.Connection, breakers: Breakers, attempt: int, reason: str) -> None:
    conn.execute(
        """UPDATE attempts SET outcome='skipped',ended_at=?,error_excerpt=?
           WHERE id=? AND outcome='running'""", (stamp(), reason, attempt),
    )
    breakers.release(conn, attempt)


def finish_attempt(
    conn: sqlite3.Connection, breakers: Breakers, attempt: int, run: RunResult, outcome: str,
    failure: Classification | None = None, cookie_id: int | None = None,
    cookie_updated_at: str | None = None,
) -> tuple[Classification | None, list[Transition]]:
    ended = stamp()
    status = run.error.get("http_status")
    if status is None and has_explicit_429(run):
        status = 429
    conn.execute(
        """UPDATE attempts SET ended_at=?,phase_reached=?,outcome=?,category=?,scope=?,confidence=?,
           exit_code=?,http_status=?,error_excerpt=?,warnings_json=?,ytdlp_version=?,bytes_downloaded=?,avg_bps=?
           WHERE id=?""",
        (ended, run.phase, outcome, failure.category if failure else None,
         failure.scope if failure else None, failure.confidence if failure else None, run.exit_code,
         status, failure.reason if failure else None, json.dumps(run.warnings),
         run.version, run.bytes_downloaded, run.avg_bps, attempt),
    )
    cookie_stale = False
    if cookie_id is not None and cookie_updated_at is not None:
        row = conn.execute("SELECT updated_at FROM cookie_profiles WHERE id=?", (cookie_id,)).fetchone()
        cookie_stale = row is None or row["updated_at"] != cookie_updated_at
    transitions = []
    key = None
    gate_failure = failure if outcome != "ok" else None
    if cookie_id and outcome == "ok" and not cookie_stale and has_cookie_invalidation(run):
        gate_failure = cookie_failure()
    if gate_failure:
        if gate_failure.scope == Scope.COOKIE and cookie_id and not cookie_stale:
            key = f"cookie:{cookie_id}"
        elif gate_failure.scope in (Scope.GLOBAL, Scope.LOCAL):
            key = gate_failure.scope
        if key and (event := breakers.trip(conn, key, gate_failure)):
            transitions.append(event)
    elif cookie_id and outcome == "ok" and not cookie_stale:
        conn.execute(
            "UPDATE cookie_profiles SET last_ok_at=? WHERE id=? AND status IN ('active','suspect')",
            (ended, cookie_id),
        )
    if outcome in ("ok", "deferred") or (outcome == "skipped" and run.probe):
        transitions.extend(breakers.complete_probe(conn, attempt, key))
    elif status not in (429, 403) and failure and failure.category in (
        Category.PERMANENT_UNAVAILABLE, Category.SOFT_UNAVAILABLE, Category.AUTH_REQUIRED,
    ):
        transitions.extend(breakers.complete_probe(conn, attempt, key))
    breakers.release(conn, attempt)
    return failure, transitions
