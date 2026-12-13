from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from podhub.config import Breaker
from podhub.core.notifications import Transition
from podhub.domain.models import stamp, utc_now
from podhub.errors.taxonomy import Classification


class Breakers:
    def __init__(self, settings: Breaker):
        self.settings = settings

    def trip(
        self, conn: sqlite3.Connection, key: str, failure: Classification,
    ) -> Transition | None:
        now = utc_now()
        row = conn.execute("SELECT * FROM circuit_breakers WHERE key=?", (key,)).fetchone()
        previous = row["state"] if row else "closed"
        if previous == "open" and key == "local":
            conn.execute(
                "UPDATE circuit_breakers SET reason_category=?,reason_message=?,updated_at=? WHERE key='local'",
                (failure.category, failure.reason, stamp(now)),
            )
        if previous in ("open", "manual_hold"):
            return None
        context = json.loads(row["context_json"]) if row else {}
        history = [tick for tick in context.get("trips", []) if tick >= stamp(now, seconds=-86400)]
        history.append(stamp(now))
        context["trips"] = history
        context.pop("probe_attempt", None)
        count = len(history)
        steps = self.settings.cooldown_steps_s
        state = "open"
        until = stamp(now, seconds=steps[min(count - 1, len(steps) - 1)]) if key == "global" else None
        conn.execute(
            """INSERT INTO circuit_breakers VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET state=excluded.state,open_until=excluded.open_until,
                 trip_count=excluded.trip_count,reason_category=excluded.reason_category,
                 reason_message=excluded.reason_message,opened_at=excluded.opened_at,
                 context_json=excluded.context_json,updated_at=excluded.updated_at""",
            (key, state, until, count, failure.category, failure.reason, stamp(now), json.dumps(context), stamp(now)),
        )
        subject = None
        if key.startswith("cookie:"):
            profile = conn.execute(
                "UPDATE cookie_profiles SET status='expired',last_fail_at=?,updated_at=? WHERE id=? RETURNING name",
                (stamp(now), stamp(now), int(key.split(":")[1])),
            ).fetchone()
            subject = profile["name"] if profile else None
        if previous == "closed":
            return Transition(key, state, failure.category, failure.reason, subject=subject)
        return None

    def refresh(self, conn: sqlite3.Connection) -> None:
        now = stamp()
        conn.execute(
            """UPDATE circuit_breakers SET state='half_open',open_until=NULL,updated_at=?
               WHERE state='open' AND open_until<=?""", (now, now),
        )

    @staticmethod
    def blocks_dispatch(row: sqlite3.Row) -> bool:
        return row["state"] in ("open", "manual_hold") or (
            row["state"] == "half_open" and bool(json.loads(row["context_json"]).get("probe_attempt"))
        )

    def allowed(self, conn: sqlite3.Connection, keys: Iterable[str]) -> bool:
        for key in keys:
            row = conn.execute("SELECT state,context_json FROM circuit_breakers WHERE key=?", (key,)).fetchone()
            if row and self.blocks_dispatch(row):
                return False
        return True

    def reserve(self, conn: sqlite3.Connection, keys: Iterable[str], attempt: int) -> None:
        for key in keys:
            conn.execute(
                """UPDATE circuit_breakers SET context_json=json_set(context_json,'$.probe_attempt',?)
                   WHERE key=? AND state='half_open'""", (attempt, key),
            )

    def clear_reservations(self, conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE circuit_breakers SET context_json=json_remove(context_json,'$.probe_attempt')")

    def reset(self, conn: sqlite3.Connection, key: str, *, manual: bool = True) -> Transition | None:
        row = conn.execute("SELECT * FROM circuit_breakers WHERE key=?", (key,)).fetchone()
        if row is None or row["state"] == "closed":
            return None
        context = {} if manual else json.loads(row["context_json"])
        context.pop("probe_attempt", None)
        conn.execute(
            """UPDATE circuit_breakers SET state='closed',open_until=NULL,trip_count=?,reason_category=NULL,
               reason_message=NULL,context_json=?,updated_at=? WHERE key=?""",
            (len(context.get("trips", [])), json.dumps(context), stamp(), key),
        )
        return Transition(key, "closed", row["reason_category"], row["reason_message"])

    def complete_probe(
        self, conn: sqlite3.Connection, attempt: int, failed_key: str | None,
    ) -> list[Transition]:
        events = []
        for row in conn.execute(
            """SELECT key FROM circuit_breakers WHERE state='half_open'
               AND json_extract(context_json,'$.probe_attempt')=?""", (attempt,),
        ).fetchall():
            if row["key"] != failed_key and (event := self.reset(conn, row["key"], manual=False)):
                events.append(event)
        return events

    def release(self, conn: sqlite3.Connection, attempt: int) -> None:
        conn.execute(
            """UPDATE circuit_breakers SET context_json=json_remove(context_json,'$.probe_attempt')
               WHERE json_extract(context_json,'$.probe_attempt')=?""", (attempt,),
        )
