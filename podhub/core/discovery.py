from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from podhub.config import Config
from podhub.core.attempts import finish_attempt, interrupt_attempt
from podhub.core.notifications import Notifier, Transition
from podhub.db.connection import Database, get_meta, set_meta
from podhub.db.repositories import (
    HISTORY_PRIORITY, activate_video, is_placeholder_title, policy_for, start_attempt, upsert_video,
)
from podhub.domain.enums import Category, Scope, SourceKind
from podhub.domain.models import SourceIdentity, parse_date, stamp, utc_now
from podhub.domain.policy import SourcePolicy
from podhub.errors.breaker import Breakers
from podhub.errors.taxonomy import Classification, classify, has_cookie_invalidation
from podhub.storage.cookies import copy_cookie
from podhub.storage.paths import VIDEO_ID, YOUTUBE_HOSTS
from podhub.ytdlp.rss import AtomRateLimitError, AtomResult, fetch_atom
from podhub.ytdlp.runner import RunResult, Runner, redact
from podhub.ytdlp.shim import CHANNEL_ID, PLAYLIST_ID, version_parts

log = logging.getLogger(__name__)
RESTRICTED_AVAILABILITIES = ("private", "needs_auth", "subscriber_only", "premium_only")


class SourceError(ValueError):
    pass


@dataclass(frozen=True)
class Preview:
    identity: SourceIdentity
    entries: list[dict[str, Any]]


def normalize_source(value: str, kind: SourceKind | None = None) -> tuple[SourceKind, str]:
    value = value.strip()
    if kind == SourceKind.MANUAL:
        raise ValueError("manual sources do not use YouTube discovery")
    if not value:
        raise ValueError("enter a YouTube channel or playlist")
    if value.startswith("@") and len(value) > 1 and not any(char in value for char in "/?#"):
        if kind == SourceKind.PLAYLIST:
            raise ValueError("enter a YouTube playlist")
        return SourceKind.CHANNEL, f"https://www.youtube.com/{value}"
    if CHANNEL_ID.fullmatch(value) and kind != SourceKind.PLAYLIST:
        return SourceKind.CHANNEL, f"https://www.youtube.com/channel/{value}"
    if PLAYLIST_ID.fullmatch(value) and (kind == SourceKind.PLAYLIST or value.startswith(("PL", "UU", "UULF", "OLAK", "RD"))):
        return SourceKind.PLAYLIST, f"https://www.youtube.com/playlist?list={value}"
    url = urlsplit(value if "://" in value else f"https://{value}")
    if url.scheme not in ("https", "http") or url.hostname not in YOUTUBE_HOSTS or url.username or url.password:
        raise ValueError("enter a YouTube channel or playlist URL")
    parts = url.path.strip("/").split("/")
    playlist = parse_qs(url.query).get("list", [""])[0]
    if playlist and kind != SourceKind.CHANNEL and PLAYLIST_ID.fullmatch(playlist):
        return SourceKind.PLAYLIST, f"https://www.youtube.com/playlist?list={playlist}"
    if kind != SourceKind.PLAYLIST:
        if parts[0].startswith("@") and len(parts[0]) > 1:
            return SourceKind.CHANNEL, f"https://www.youtube.com/{parts[0]}"
        if len(parts) >= 2 and parts[0] in ("channel", "user", "c") and parts[1]:
            return SourceKind.CHANNEL, f"https://www.youtube.com/{parts[0]}/{parts[1]}"
    raise ValueError("enter a YouTube channel or playlist URL")


def listing_url(kind: str, external_id: str, url: str) -> str:
    if kind == "channel" and CHANNEL_ID.fullmatch(external_id):
        return f"https://www.youtube.com/playlist?list=UU{external_id[2:]}"
    return url


def cookie_for(conn: sqlite3.Connection, cookie_id: int | None) -> sqlite3.Row | None:
    if cookie_id is None:
        return None
    return conn.execute("SELECT * FROM cookie_profiles WHERE id=?", (cookie_id,)).fetchone()


def list_entries(
    conn: sqlite3.Connection, config: Config, source: sqlite3.Row, entries: list[dict[str, Any]],
    *, history_scan: bool = False, has_active_cookie: bool = False,
) -> int:
    policy = policy_for(source)
    seen = set()
    initial = source["last_ok_at"] is None
    latest_known = None
    if history_scan and not initial:
        latest_known = conn.execute(
            """SELECT max(v.published_at) FROM source_entries e JOIN videos v USING(video_id)
               WHERE e.source_id=?""", (source["id"],),
        ).fetchone()[0]
    dated = [(parse_date(item.get("timestamp")) or parse_date(item.get("upload_date")), item) for item in entries]
    if initial or history_scan:
        # Order newest first so discovery timestamps and queue insertion follow newest -> oldest.
        dated.sort(key=lambda entry: (entry[1].get("sort_key") is None, entry[1].get("sort_key") or 0))
        dated.sort(key=lambda entry: entry[0] or "", reverse=True)
    added = 0
    for published, item in dated:
        vid = item.get("id")
        if not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid) or vid in seen:
            continue
        seen.add(vid)
        has_status_fields = "title" in item or "availability" in item
        now_placeholder = (
            is_placeholder_title(item.get("title"), vid)
            or item.get("availability") in RESTRICTED_AVAILABILITIES
        )
        previous = conn.execute(
            "SELECT title,state,last_category,meta_json FROM videos WHERE video_id=?", (vid,),
        ).fetchone() if has_status_fields else None
        upsert_video(conn, {**item, "_flat_placeholder": now_placeholder} if has_status_fields else item)
        existing = conn.execute(
            "SELECT state FROM source_entries WHERE source_id=? AND video_id=?", (source["id"], vid),
        ).fetchone()
        if existing:
            if item.get("sort_key") is not None:
                conn.execute(
                    "UPDATE source_entries SET sort_key=? WHERE source_id=? AND video_id=?",
                    (item["sort_key"], source["id"], vid),
                )
            if (
                has_status_fields and not now_placeholder and existing["state"] == "wanted"
                and previous and previous["state"] == "unavailable"
                and previous["last_category"] == "soft_unavailable"
            ):
                prev_meta = json.loads(previous["meta_json"] or "{}")
                was_placeholder = bool(prev_meta.get("_flat_placeholder")) or is_placeholder_title(previous["title"], vid)
                if was_placeholder:
                    now = utc_now()
                    conn.execute(
                        """UPDATE videos SET state='pending',next_attempt_at=NULL,give_up_at=?,
                           attempt_count=0,category_attempts_json='{}',unclassified=0,
                           last_category=NULL,last_scope=NULL,last_error=NULL,updated_at=?
                           WHERE video_id=? AND state='unavailable'""",
                        (stamp(now, seconds=config.retry.give_up_after_days * 86400), stamp(now), vid),
                    )
            continue
        reason = policy.rejection(item)
        historical = initial or (history_scan and not (latest_known and published and published > latest_known))
        if reason:
            state = "filtered"
        elif historical and not policy.fetch_history:
            state = "candidate"
        else:
            state = "wanted"
            added += 1
        conn.execute(
            """INSERT INTO source_entries(source_id,video_id,state,filter_reason,evaluated_rev,sort_key,discovered_at,is_history)
               VALUES (?,?,?,?,?,?,?,?)""",
            (source["id"], vid, state, reason, source["policy_rev"], item.get("sort_key"), stamp(), int(historical)),
        )
        if state == "wanted":
            activate_video(conn, config, vid, HISTORY_PRIORITY if historical else 50, allow_auth_recovery=has_active_cookie)
    return added


class Discovery:
    def __init__(self, config: Config, db: Database, runner: Runner, breakers: Breakers, notifier: Notifier):
        self.config = config
        self.db = db
        self.runner = runner
        self.breakers = breakers
        self.notifier = notifier

    def check_version(self, run: RunResult) -> None:
        minimum = self.config.toolchain.min_ytdlp_version
        if run.version and version_parts(run.version) < version_parts(minimum):
            run.error = {"exc_class": "ToolchainError", "msg": f"yt-dlp {run.version} is older than {minimum}"}

    def scan_failure(self, run: RunResult, used_cookie: bool) -> Classification | None:
        if not run.error and not (used_cookie and has_cookie_invalidation(run)):
            return None
        return classify(run, used_cookie=used_cookie, minimum=self.config.toolchain.min_ytdlp_version)

    async def preview(self, value: str, kind: SourceKind | None, cookie_id: int | None) -> Preview:
        selected_kind, url = normalize_source(value, kind)
        gates = ("local", f"cookie:{cookie_id}") if cookie_id is not None else ("local",)
        with self.db.transaction() as conn:
            cookie = cookie_for(conn, cookie_id)
            if cookie_id is not None and (not cookie or cookie["status"] not in ("active", "suspect")):
                raise SourceError("cookie profile needs validation")
            self.breakers.refresh(conn)
            if not self.breakers.allowed(conn, gates):
                raise SourceError("discovery is blocked by an open circuit breaker")
            attempt = start_attempt(conn, "discovery", cookie_id=cookie_id)
            self.breakers.reserve(conn, gates, attempt)
        run = RunResult()
        entries: list[dict[str, Any]] = []
        identity = None
        try:
            with TemporaryDirectory(dir=self.config.paths.state_dir / "tmp") as work:
                extras = {"cookiefile": copy_cookie(self.config.paths.state_dir / "cookies", cookie["file_path"], Path(work))} if cookie else {}
                run = await self.runner.run("resolve", url=url, kind=selected_kind, limit=1, **extras)
                self.check_version(run)
                if not run.error and run.result:
                    identity = SourceIdentity(**{key: run.result.get(key) for key in SourceIdentity.__dataclass_fields__})
                    warnings = run.warnings
                    run = await self.runner.run(
                        "list", url=listing_url(identity.kind, identity.external_id, identity.normalized_url),
                        limit=20, on_entry=lambda item: entries.append(item) is None, **extras,
                    )
                    run.warnings[:0] = warnings
                    self.check_version(run)
                if identity is None and not run.error:
                    run.error = {"msg": "could not resolve the source"}
        except asyncio.CancelledError:
            with self.db.transaction() as conn:
                interrupt_attempt(conn, self.breakers, attempt, "Preview interrupted")
            raise
        except Exception as exc:
            run.error = {"exc_class": type(exc).__name__, "msg": redact(str(exc))}
        failure = self.scan_failure(run, bool(cookie))
        if failure and failure.category == Category.RATE_LIMIT_OR_BOT:
            failure = replace(failure, scope=Scope.REQUEST)
        with self.db.transaction() as conn:
            _, events = finish_attempt(
                conn, self.breakers, attempt, run, "error" if failure else "ok",
                failure, cookie_id,
                cookie_updated_at=cookie["updated_at"] if cookie else None,
            )
        await self.notifier.send(events)
        if failure or identity is None:
            raise SourceError((failure.reason if failure else "could not resolve the source"))
        return Preview(identity, entries)

    async def atom(self, source: sqlite3.Row, policy: SourcePolicy) -> tuple[AtomResult, str]:
        cached_hint = source["http_etag"]
        # Validators are only valid for the same URL.
        with self.db.connect() as conn:
            cached_kind = get_meta(conn, f"atom_variant:{source['id']}")
        proxy = self.config.toolchain.ytdlp_proxy or None
        async with httpx.AsyncClient(timeout=20, proxy=proxy, follow_redirects=True) as client:
            for long_form in ([True, False] if not policy.include_shorts else [False]):
                kind = "long" if long_form else "channel"
                try:
                    result = await fetch_atom(
                        client, source["external_id"], long_form=long_form,
                        etag=cached_hint if kind == cached_kind else None,
                        last_modified=source["http_last_modified"] if kind == cached_kind else None,
                    )
                except (httpx.HTTPError, ET.ParseError) as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                        raise
                    if long_form:
                        continue
                    raise
                return result, kind
        raise RuntimeError("none of the Atom endpoints were available")

    async def sync(self, source: sqlite3.Row, attempt: int) -> None:
        policy = policy_for(source)
        run = RunResult()
        entries: list[dict[str, Any]] = []
        atom = None
        atom_kind = None
        deep = False
        history_scan = False
        history_start = 1
        history_gen = ""
        scan_limit = policy.max_scan_items
        network_started = False
        resume_history = False
        bounded_head = False
        lightweight_only = False
        cookie_id = source["cookie_profile_id"]
        cookie_updated_at: str | None = None
        try:
            with self.db.connect() as conn:
                cookie = cookie_for(conn, cookie_id)
                cookie_updated_at = cookie["updated_at"] if cookie else None
                known = {row[0] for row in conn.execute("SELECT video_id FROM source_entries WHERE source_id=?", (source["id"],))}
                breaker = conn.execute("SELECT state FROM circuit_breakers WHERE key='global'").fetchone()
                lightweight_only = breaker is not None and breaker["state"] != "closed"
                last_head = get_meta(conn, f"last_head_check:{source['id']}")
                resume_key = f"resume_history:{source['id']}"
                resume_at = get_meta(conn, resume_key)
                last_deep = get_meta(conn, f"last_deep:{source['id']}")
                history_flag = get_meta(conn, f"history_scan:{source['id']}")
                history_gen = get_meta(conn, f"history_gen:{source['id']}")
                if policy.fetch_history and (source["last_ok_at"] is None or history_flag == "1"):
                    history_scan = True
                    history_start = max(1, int(get_meta(conn, f"history_cursor:{source['id']}") or "1"))
            if source["last_ok_at"]:
                resume_history = (
                    # A short check interval can elapse during the five-minute page delay.
                    # Give a successful intervening head check one guaranteed continuation.
                    not lightweight_only and history_start > 1 and resume_at != source["last_ok_at"]
                    and last_head <= stamp(seconds=-source["check_interval_s"])
                )
                bounded_head = lightweight_only or resume_history
                if bounded_head:
                    history_scan = False
                    history_start = 1
            elif lightweight_only:
                history_start = 1
            quick = (source["kind"] == "channel" and not cookie and source["last_ok_at"]
                     and not history_scan and not resume_history)
            rss_fallback = False
            weekly = bool(not bounded_head and last_deep and last_deep <= stamp(seconds=-7 * 86400))
            if quick and not weekly:
                try:
                    network_started = True
                    atom, atom_kind = await self.atom(source, policy)
                    entries = atom.entries[:min(30, scan_limit)] if bounded_head else atom.entries
                except AtomRateLimitError as exc:
                    run.error = {"msg": f"YouTube Atom rate-limited: {exc}"}
                except (httpx.HTTPError, ET.ParseError, ImportError) as exc:
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    if status == 429:
                        run.error = {"http_status": 429, "msg": "YouTube Atom rate limited"}
                    else:
                        rss_fallback = True
                        run.warnings.append("YouTube Atom failed; using a bounded flat listing")
                        detail = (
                            f"HTTP {status}"
                            if status is not None
                            else f"{type(exc).__name__}: {redact(str(exc), (self.config.toolchain.ytdlp_proxy,))}"
                        )
                        log.warning("Atom fallback for source %s (%s)", source["id"], detail)
            if atom is None and not run.error:
                early = bounded_head or bool(source["last_ok_at"] and not weekly and not history_scan and (
                    source["kind"] == "channel" or policy.playlist_scan_mode == "head_early_stop"
                ))
                consecutive = 0

                def collect(item: dict[str, Any]) -> bool:
                    nonlocal consecutive
                    entries.append({**item, '_flat_listing': True})
                    consecutive = consecutive + 1 if item.get("id") in known else 0
                    return not early or consecutive < policy.early_stop_known

                bounded = rss_fallback or lightweight_only or bounded_head
                if bounded:
                    scan_limit = min(30, scan_limit)
                with TemporaryDirectory(dir=self.config.paths.state_dir / "tmp") as work:
                    extras = {"cookiefile": copy_cookie(self.config.paths.state_dir / "cookies", cookie["file_path"], Path(work))} if cookie else {}
                    warnings = run.warnings
                    network_started = True
                    run = await self.runner.run(
                        "list", url=listing_url(source["kind"], source["external_id"], source["url"]),
                        start=history_start, limit=scan_limit, on_entry=collect, **extras,
                    )
                    run.warnings[:0] = warnings
                    self.check_version(run)
                deep = not bounded and not early
        except asyncio.CancelledError:
            if network_started:
                with self.db.transaction() as conn:
                    interrupt_attempt(conn, self.breakers, attempt, "Discovery interrupted")
                    set_meta(conn, "discovery_after", stamp(seconds=15))
            raise
        except Exception as exc:
            run.error = {"exc_class": type(exc).__name__, "msg": redact(str(exc))}
        failure = self.scan_failure(run, bool(cookie_id))
        if failure and failure.category == Category.RATE_LIMIT_OR_BOT:
            failure = replace(failure, scope=Scope.SOURCE)
        source_event = None
        now = utc_now()
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM sources WHERE id=?", (source["id"],)).fetchone()
            if network_started:
                set_meta(conn, "discovery_after", stamp(now, seconds=15))
            c_row = cookie_for(conn, cookie_id)
            cookie_current = cookie_id is None or (c_row and c_row["updated_at"] == cookie_updated_at)
            if current and current["enabled"] and current["cookie_profile_id"] == cookie_id and cookie_current:
                current_policy = policy_for(current)
                next_check = stamp(now, seconds=current["check_interval_s"] * random.uniform(0.85, 1.15))
                next_check_overridden = current["next_check_at"] != source["next_check_at"]
                if failure:
                    failures = current["consecutive_failures"]
                    if failure.scope not in (Scope.LOCAL, Scope.GLOBAL):
                        if run.error and failures == 0:
                            source_event = Transition(
                                f"source:{current['id']}", "failed", failure.category, failure.reason,
                                subject=current["title"],
                            )
                        failures += 1
                        interval = current["check_interval_s"]
                        next_check = stamp(now, seconds=min(max(21600, interval), interval * 2 ** min(failures, 6)))
                    conn.execute(
                        """UPDATE sources SET last_checked_at=?,next_check_at=?,consecutive_failures=?,
                           last_error_category=?,last_error_message=?,updated_at=? WHERE id=?""",
                        (stamp(now), current["next_check_at"] if next_check_overridden else next_check, failures,
                         failure.category, failure.reason, stamp(now), current["id"]),
                    )
                else:
                    active_cookie = bool(
                        cookie_id and c_row
                        and c_row["status"] in ("active", "suspect")
                        and self.breakers.allowed(conn, (f"cookie:{cookie_id}",))
                    )
                    list_entries(conn, self.config, current, entries, history_scan=history_scan, has_active_cookie=active_cookie)
                    if history_start == 1:
                        set_meta(conn, f"last_head_check:{source['id']}", stamp(now))
                    more_history = resume_history
                    gen_current = get_meta(conn, f"history_gen:{source['id']}") == history_gen
                    if resume_history and current_policy.fetch_history and gen_current:
                        set_meta(conn, resume_key, stamp(now))
                    elif history_scan and current_policy.fetch_history and gen_current:
                        conn.execute("DELETE FROM meta WHERE key=?", (resume_key,))
                        exhausted = len(entries) < scan_limit
                        if not exhausted:
                            next_offset = history_start + len(entries)
                            set_meta(conn, f"history_scan:{source['id']}", "1")
                            set_meta(conn, f"history_cursor:{source['id']}", str(next_offset))
                            more_history = True
                        else:
                            conn.execute("DELETE FROM meta WHERE key IN (?,?)",
                                         (f"history_scan:{source['id']}", f"history_cursor:{source['id']}"))
                    elif not bounded_head and not current_policy.fetch_history and gen_current:
                        conn.execute("DELETE FROM meta WHERE key IN (?,?)",
                                     (f"history_scan:{source['id']}", f"history_cursor:{source['id']}"))
                    if more_history and not next_check_overridden:
                        next_check = stamp(now, seconds=300)
                    conn.execute(
                        """UPDATE sources SET last_checked_at=?,last_ok_at=?,next_check_at=?,consecutive_failures=0,
                           last_error_category=NULL,last_error_message=NULL,http_etag=?,http_last_modified=?,updated_at=? WHERE id=?""",
                        (stamp(now), stamp(now),
                         current["next_check_at"] if next_check_overridden else next_check,
                         atom.etag if atom else current["http_etag"],
                         atom.last_modified if atom else current["http_last_modified"], stamp(now), current["id"]),
                    )
                    if atom_kind:
                        set_meta(conn, f"atom_variant:{source['id']}", atom_kind)
                    if deep:
                        set_meta(conn, f"last_deep:{source['id']}", stamp(now))
            _, events = finish_attempt(
                conn, self.breakers, attempt, run, "error" if failure else "ok",
                failure, cookie_id, cookie_updated_at=cookie_updated_at,
            )
            if source_event:
                events.append(source_event)
        await self.notifier.send(events)


def due_source(conn: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM sources WHERE enabled=1 AND kind!='manual' AND (next_check_at IS NULL OR next_check_at<=?)
           AND (cookie_profile_id IS NULL OR EXISTS (
             SELECT 1 FROM cookie_profiles c WHERE c.id=sources.cookie_profile_id AND c.status IN ('active','suspect')
           )) ORDER BY next_check_at,id""", (stamp(now),),
    ).fetchall()
