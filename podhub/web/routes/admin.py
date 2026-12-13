from __future__ import annotations

import base64
import hmac
import json
import secrets
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from time import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response
from starlette.templating import Jinja2Templates

from podhub.core.services import NotFound, Services
from podhub.db.connection import get_meta
from podhub.db.repositories import policy_for
from podhub.domain.enums import SourceKind
from podhub.domain.models import SourceIdentity, utc_now
from podhub.domain.policy import SourcePolicy
from podhub.outputs.base import feed_url
from podhub.outputs.opml import render_opml
from podhub.storage.paths import youtube_cover
from podhub.version import app_version

router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=Path(__file__).parents[1] / "templates")
HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}
TABS = {
    "queue": ("Queue", "v.state IN ('running','pending','deferred')"),
    "failed": ("Failed", "v.state='failed'"),
    "unavailable": ("Unavailable", "v.state='unavailable'"),
    "ready": ("Ready", "v.state='ready'"),
}
POLICY_BOOLEAN = ("fetch_history", "include_shorts", "include_live_archives")
PREVIEW_FIELDS = (
    "min_duration_s", "max_duration_s", "title_include_regex", "title_exclude_regex",
    *POLICY_BOOLEAN,
)
POLICY_EDIT = (
    *PREVIEW_FIELDS, "keep_count", "keep_days", "feed_order",
)


def text(form: FormData, name: str, default: str = "") -> str:
    value = form.get(name, default)
    if not isinstance(value, str):
        raise ValueError(f"{name} must contain text")
    return value


def decimal(form: FormData, name: str) -> float:
    value = text(form, name).strip()
    if not value:
        raise ValueError(f"{name} is required")
    return float(value)


def number(form: FormData, name: str) -> int | None:
    value = text(form, name)
    return int(value) if value else None


def form_policy(form: FormData, default: SourcePolicy, fields: tuple[str, ...]) -> SourcePolicy:
    values = default.model_dump()
    for field in fields:
        if field in POLICY_BOOLEAN:
            values[field] = text(form, field) == "on"
        elif field in form:
            values[field] = text(form, field)
    return SourcePolicy.model_validate(values)


CSRF_COOKIE = "podhub_csrf"


def _sign_csrf(services: Services, nonce: str) -> str:
    return f"{nonce}.{hmac.digest(preview_key(services), f'csrf:{nonce}'.encode(), 'sha256').hex()}"


def _valid_csrf(services: Services, token: str) -> bool:
    nonce, sep, sig = token.partition(".")
    if not sep or len(nonce) < 16 or not token.isascii():
        return False
    expected = hmac.digest(preview_key(services), f"csrf:{nonce}".encode(), "sha256").hex()
    return hmac.compare_digest(sig, expected)


def csrf_token_for(request: Request) -> tuple[str, bool]:
    services: Services = request.app.state.services
    existing = request.cookies.get(CSRF_COOKIE, "")
    if _valid_csrf(services, existing):
        return existing, False
    return _sign_csrf(services, secrets.token_urlsafe(24)), True


def render(request: Request, filename: str, status_code: int = 200, **context: Any) -> Response:
    services: Services = request.app.state.services
    token, set_cookie = csrf_token_for(request)
    response = templates.TemplateResponse(
        request, filename,
        {"base_url": services.config.web.base_url, "app_version": app_version(), "csrf_token": token, **context},
        headers=HEADERS, status_code=status_code,
    )
    if set_cookie:
        response.set_cookie(CSRF_COOKIE, token, path="/", httponly=True, samesite="lax")
    return response


def redirect(location: str) -> Response:
    return RedirectResponse(location, status_code=303, headers=HEADERS)


def cookie_id(form: FormData) -> int | None:
    return number(form, "cookie_profile_id")


MAX_ADMIN_FORM_BYTES = 2_500_000


@asynccontextmanager
async def checked_form(request: Request) -> AsyncIterator[FormData]:
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site in ("cross-site", "same-site"):
        raise HTTPException(403, "cross-origin form submission")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_ADMIN_FORM_BYTES:
                raise HTTPException(413, "form payload too large")
        except ValueError:
            raise HTTPException(400, "invalid content-length") from None
    total = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_ADMIN_FORM_BYTES:
            raise HTTPException(413, "form payload too large")
        chunks.append(chunk)
    request._body = b"".join(chunks)
    async with request.form(max_fields=50, max_files=0, max_part_size=2_000_000) as form:
        services: Services = request.app.state.services
        cookie_token = request.cookies.get(CSRF_COOKIE, "")
        submitted = request.headers.get("x-csrf-token") or text(form, "csrf_token")
        if not cookie_token or not submitted or not _valid_csrf(services, cookie_token) or not hmac.compare_digest(cookie_token, submitted):
            raise HTTPException(403, "cross-origin or missing CSRF token; refresh the page and try again")
        yield form


def age(value: str | None) -> str:
    if not value:
        return "Never"
    seconds = max(0, int((utc_now() - datetime.fromisoformat(value)).total_seconds()))
    if seconds < 60:
        return "Less than a minute ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def fmt_bytes(value: int | None) -> str:
    if not value:
        return "0 B"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def fmt_duration(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return "—"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def fmt_time(value: str | None) -> str:
    if not value:
        return "—"
    return f"{value[:16].replace('T', ' ')} UTC"


def fmt_date(value: str | None) -> str:
    if not value:
        return "—"
    return value[:10]


def human_code(value: str | None) -> str:
    if not value:
        return "—"
    return value.replace("_", " ")


def priority_label(value: int | None) -> str:
    if value is None:
        return "—"
    if value >= 90:
        return f"High ({value})"
    if value >= 40:
        return f"Normal ({value})"
    if value >= 20:
        return f"Retry ({value})"
    return f"History ({value})"


templates.env.filters["fmt_age"] = age
templates.env.filters["fmt_bytes"] = fmt_bytes
templates.env.filters["fmt_duration"] = fmt_duration
templates.env.filters["fmt_time"] = fmt_time
templates.env.filters["fmt_date"] = fmt_date
templates.env.filters["human_code"] = human_code
templates.env.filters["priority_label"] = priority_label


def overview(request: Request, *, partial: bool = False) -> Response:
    s: Services = request.app.state.services
    with s.db.connect() as conn:
        report = json.loads(get_meta(conn, "last_doctor", "{}"))
        attempts = conn.execute("SELECT * FROM attempts ORDER BY id DESC LIMIT 20").fetchall()
        last = conn.execute("SELECT max(ended_at) FROM attempts WHERE kind='download' AND outcome='ok'").fetchone()[0]
        raw_counts = dict(conn.execute(
            """SELECT state,count(*) FROM videos v WHERE state='ready' OR EXISTS
               (SELECT 1 FROM source_entries e WHERE e.video_id=v.video_id AND e.state='wanted') GROUP BY state""",
        ).fetchall())
        counts = {
            "queue": raw_counts.get("running", 0) + raw_counts.get("pending", 0) + raw_counts.get("deferred", 0),
            "running": raw_counts.get("running", 0),
            "failed": raw_counts.get("failed", 0),
            "unavailable": raw_counts.get("unavailable", 0),
            "ready": raw_counts.get("ready", 0),
        }
        src_row = conn.execute(
            """SELECT count(*) AS total,
                      coalesce(sum(CASE WHEN enabled=1 THEN 1 ELSE 0 END), 0) AS enabled,
                      coalesce(sum(CASE WHEN enabled=0 THEN 1 ELSE 0 END), 0) AS paused,
                      coalesce(sum(CASE WHEN enabled=1 AND consecutive_failures>0 THEN 1 ELSE 0 END), 0) AS failing
               FROM sources""",
        ).fetchone()
        source_stats = dict(src_row)
        failing_sources = conn.execute(
            """SELECT id,title,consecutive_failures,last_error_category,last_error_message
               FROM sources WHERE enabled=1 AND consecutive_failures>0
               ORDER BY consecutive_failures DESC, id LIMIT 10""",
        ).fetchall()
        problem_cookies = conn.execute(
            "SELECT id,name,status FROM cookie_profiles WHERE status IN ('expired','suspect') ORDER BY id",
        ).fetchall()
        library_bytes = conn.execute(
            "SELECT coalesce(sum(media_bytes), 0) FROM videos WHERE state='ready'",
        ).fetchone()[0]
        downloading = [
            {**dict(row), "elapsed": age(row["running_since"])}
            for row in conn.execute(
                """SELECT v.video_id,v.title,v.running_since,
                          (SELECT s.title FROM source_entries e JOIN sources s ON s.id=e.source_id
                           WHERE e.video_id=v.video_id AND e.state='wanted' ORDER BY s.id LIMIT 1) AS source_title
                   FROM videos v WHERE v.state='running' ORDER BY v.running_since, v.video_id LIMIT 5""",
            ).fetchall()
        ]
        up_next = conn.execute(
            """SELECT v.video_id,v.title,v.state,v.priority,v.attempt_count,v.next_attempt_at,
                      (SELECT s.title FROM source_entries e JOIN sources s ON s.id=e.source_id
                       WHERE e.video_id=v.video_id AND e.state='wanted' AND s.enabled=1 ORDER BY s.id LIMIT 1) AS source_title
               FROM videos v
               WHERE v.state IN ('pending','deferred')
                 AND EXISTS (SELECT 1 FROM source_entries e JOIN sources s ON s.id=e.source_id
                             WHERE e.video_id=v.video_id AND e.state='wanted' AND s.enabled=1)
               ORDER BY v.priority DESC, v.published_at IS NULL, v.published_at DESC, v.created_at, v.video_id LIMIT 5""",
        ).fetchall()
        recent_ready = [
            {
                **dict(row),
                "size_label": fmt_bytes(row["media_bytes"]),
                "duration_label": fmt_duration(row["media_duration_s"]),
                "ready_ago": age(row["ready_at"]),
            }
            for row in conn.execute(
                """SELECT v.video_id,v.title,v.ready_at,v.media_bytes,v.media_duration_s,
                          (SELECT s.title FROM source_entries e JOIN sources s ON s.id=e.source_id
                           WHERE e.video_id=v.video_id AND e.state='published' ORDER BY e.published_at DESC, s.id LIMIT 1) AS source_title,
                          (SELECT s.id FROM source_entries e JOIN sources s ON s.id=e.source_id
                           WHERE e.video_id=v.video_id AND e.state='published' ORDER BY e.published_at DESC, s.id LIMIT 1) AS source_id
                   FROM videos v WHERE v.state='ready' ORDER BY v.ready_at DESC, v.video_id DESC LIMIT 8""",
            ).fetchall()
        ]
        orphans = json.loads(get_meta(conn, "orphan_audio", "[]"))
    breakers = s.list_breakers()
    open_breakers = [row for row in breakers if row["state"] != "closed"]
    disk = s.disk_space()
    return render(
        request, "overview_panel.html" if partial else "overview.html",
        nav="overview", title="Overview", dispatch_status=s.dispatch_status(),
        breakers=breakers, open_breakers=open_breakers, failing_sources=failing_sources,
        problem_cookies=problem_cookies, report=report, attempts=attempts,
        last_download=age(last), counts=counts, source_stats=source_stats,
        library_size=fmt_bytes(library_bytes), disk=disk,
        disk_state_free=fmt_bytes(disk["state"]), disk_output_free=fmt_bytes(disk["output"]),
        pacing=s.effective_pacing(), pacing_stats=s.pacing_stats(),
        downloading=downloading, up_next=up_next, recent_ready=recent_ready, orphans=orphans,
    )


@router.get("")
def overview_page(request: Request) -> Response:
    return overview(request)


@router.get("/status")
def overview_partial(request: Request) -> Response:
    return overview(request, partial=True)


@router.post("/system")
async def system_action(request: Request) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        action = text(form, "action")
        if action in ("pause", "resume"):
            s.pause(action == "pause")
        elif action == "reset":
            await s.reset_breaker(text(form, "key"))
        elif action == "doctor":
            await s.doctor()
        else:
            raise ValueError("invalid system action")
    return redirect("/admin")


def sources_page(request: Request, **extra: Any) -> Response:
    s: Services = request.app.state.services
    return render(request, "sources.html", nav="sources", title="Sources", sources=s.sources(),
                  cookies=s.cookies(), **{"policy": s.config.defaults, **extra})


@router.get("/sources")
def list_sources(request: Request) -> Response:
    return sources_page(request)


def preview_key(s: Services) -> bytes:
    with s.db.connect() as conn:
        return bytes.fromhex(get_meta(conn, "preview_key"))


def issue_preview(s: Services, payload: dict[str, Any]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps({**payload, "expires": time() + 900}).encode()).decode()
    return f"{encoded}.{hmac.digest(preview_key(s), encoded.encode(), 'sha256').hex()}"


def read_preview(s: Services, token: str) -> dict[str, Any]:
    encoded, _, signature = token.partition(".")
    expected = hmac.digest(preview_key(s), encoded.encode(), "sha256").hex()
    if not signature.isascii() or not hmac.compare_digest(signature, expected):
        raise ValueError("invalid source preview")
    payload = json.loads(base64.urlsafe_b64decode(encoded))
    if payload["expires"] < time():
        raise ValueError("source preview expired; preview the source again")
    return payload


@router.post("/sources/preview")
async def preview_source(request: Request) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        value = text(form, "source_input").strip()
        selected = text(form, "kind")
        kind = SourceKind(selected) if selected else None
        profile = cookie_id(form)
        policy = form_policy(form, s.config.defaults, PREVIEW_FIELDS)
        preview = await s.preview(value, kind, profile)
    ticket = issue_preview(s, {"identity": asdict(preview.identity), "original": value,
                               "policy": policy.model_dump(), "cookie": profile})
    entries = [(item, policy.rejection(item)) for item in preview.entries]
    context = {"preview": preview, "ticket": ticket, "entries": entries, "policy": policy,
               "preview_cover": youtube_cover(preview.identity.cover_url),
               "suggested_slug": s.suggest_slug(preview.identity, value),
               "value": value, "selected": selected, "profile": profile}
    if request.headers.get("hx-request") == "true":
        return render(request, "source_preview.html", **context)
    return sources_page(request, **context)


@router.post("/sources")
async def confirm_source(request: Request) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        payload = read_preview(s, text(form, "ticket"))
        identity = SourceIdentity(**payload["identity"])
        changes = payload["policy"]
        changes["fetch_history"] = text(form, "fetch_history") == "on"
        sid = await s.add_source(
            identity, payload["original"], SourcePolicy.model_validate(changes), payload["cookie"],
            title=text(form, "title", identity.title), slug=text(form, "slug") or None,
        )
    return redirect(f"/admin/sources/{sid}")


@router.get("/sources/{sid}")
def source_detail(request: Request, sid: int, page: int = Query(1, ge=1, le=100000)) -> Response:
    s: Services = request.app.state.services
    source = s.source(sid)
    rows, more = s.source_episodes(sid, page=page)
    with s.db.connect() as conn:
        counts_row = conn.execute(
            """SELECT coalesce(sum(e.state='published'), 0) AS published,
                      coalesce(sum(e.state='wanted'), 0) AS wanted,
                      coalesce(sum(e.state='wanted' AND v.state='failed'), 0) AS failed
               FROM source_entries e LEFT JOIN videos v ON v.video_id=e.video_id
               WHERE e.source_id=?""",
            (sid,),
        ).fetchone()
    return render(
        request, "source_detail.html", title=source["title"], nav="sources", source=source,
        source_counts=dict(counts_row),
        policy=policy_for(source), rows=rows, page=page, more=more, cookies=s.cookies(),
        rss=feed_url(s.config.web.base_url, source["feed_token"]),
    )


@router.post("/sources/{sid}")
async def source_action(request: Request, sid: int) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        action = text(form, "action")
        if action == "policy":
            source = s.source(sid)
            s.update_source(
                sid, form_policy(form, policy_for(source), POLICY_EDIT),
                cookie_id(form), number(form, "check_interval"),
            )
        elif action == "rename":
            s.rename_source(sid, text(form, "title"))
        elif action == "add-video":
            s.add_video(sid, text(form, "video"))
        elif action == "delete":
            selection = text(form, "files")
            if selection not in ("keep", "delete"):
                raise ValueError("choose how to handle the source folder")
            s.delete_source(sid, delete_files=selection == "delete")
            return redirect("/admin/sources")
        else:
            s.source_command(sid, action)
        if text(form, "from_list") == "yes":
            return redirect("/admin/sources")
    return redirect(f"/admin/sources/{sid}")


@router.post("/sources/{sid}/episodes/{vid}")
async def episode_action(request: Request, sid: int, vid: str) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        s.episode_command(sid, vid, text(form, "action"))
    return redirect(f"/admin/sources/{sid}")


@router.get("/videos")
def videos_page(request: Request, status: str = "queue", page: int = Query(1, ge=1, le=100000)) -> Response:
    if status not in TABS:
        raise ValueError("unknown video status")
    s: Services = request.app.state.services
    with s.db.connect() as conn:
        raw_counts = dict(conn.execute(
            """SELECT state,count(*) FROM videos v WHERE state='ready' OR EXISTS
               (SELECT 1 FROM source_entries e WHERE e.video_id=v.video_id AND e.state='wanted') GROUP BY state""",
        ).fetchall())
        tab_counts = {
            "queue": raw_counts.get("running", 0) + raw_counts.get("pending", 0) + raw_counts.get("deferred", 0),
            "failed": raw_counts.get("failed", 0),
            "unavailable": raw_counts.get("unavailable", 0),
            "ready": raw_counts.get("ready", 0),
        }
        order_clause = (
            "v.ready_at DESC, v.video_id DESC"
            if status == "ready"
            else "v.priority DESC, v.published_at IS NULL, v.published_at DESC, v.updated_at DESC, v.video_id"
        )
        source_entry_filter = "e.state='published'" if status == "ready" else "e.state='wanted'"
        rows = conn.execute(
            f"""SELECT v.*,
                       (SELECT s.title FROM source_entries e JOIN sources s ON s.id=e.source_id
                        WHERE e.video_id=v.video_id AND {source_entry_filter} ORDER BY s.id LIMIT 1) AS source_title,
                       (SELECT s.id FROM source_entries e JOIN sources s ON s.id=e.source_id
                        WHERE e.video_id=v.video_id AND {source_entry_filter} ORDER BY s.id LIMIT 1) AS source_id
                FROM videos v WHERE {TABS[status][1]}
                AND (v.state='ready' OR EXISTS (SELECT 1 FROM source_entries e
                WHERE e.video_id=v.video_id AND e.state='wanted'))
                ORDER BY {order_clause} LIMIT 101 OFFSET ?""",
            ((page - 1) * 100,),
        ).fetchall()
        has_pacing_override = bool(get_meta(conn, "pacing_overrides"))
    return render(
        request, "videos.html", title="Videos & Queue", nav="videos", rows=rows[:100],
        tab_counts=tab_counts,
        dispatch_status=s.dispatch_status(), tabs=TABS, status=status, page=page, more=len(rows) > 100,
        pacing=s.effective_pacing(), pacing_stats=s.pacing_stats(), has_pacing_override=has_pacing_override,
    )


@router.post("/videos")
async def videos_action(request: Request) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        action = text(form, "action")
        if action == "pacing":
            s.update_pacing({
                "max_concurrent_downloads": number(form, "max_concurrent_downloads"),
                "min_launch_gap_s": decimal(form, "min_launch_gap_s"),
                "launch_jitter_s": decimal(form, "launch_jitter_s"),
                "backfill_min_gap_s": decimal(form, "backfill_min_gap_s"),
                "backfill_jitter_s": decimal(form, "backfill_jitter_s"),
                "backfill_daily_cap": number(form, "backfill_daily_cap"),
                "daily_download_cap": number(form, "daily_download_cap"),
            })
        elif action == "reset-pacing":
            s.reset_pacing()
        else:
            s.retry(category=text(form, "category"))
    return redirect("/admin/videos")


@router.get("/videos/{vid}")
def video_detail(request: Request, vid: str) -> Response:
    s: Services = request.app.state.services
    with s.db.connect() as conn:
        video = conn.execute("SELECT * FROM videos WHERE video_id=?", (vid,)).fetchone()
        attempts = conn.execute("SELECT * FROM attempts WHERE video_id=? ORDER BY id DESC", (vid,)).fetchall()
        folders = conn.execute(
            """SELECT s.id,s.slug,s.title,e.state,e.filter_reason,e.entry_media_path FROM source_entries e
               JOIN sources s ON s.id=e.source_id WHERE e.video_id=? ORDER BY s.id""", (vid,),
        ).fetchall()
    if video is None:
        raise NotFound("video does not exist")
    has_wanted = any(row["state"] == "wanted" for row in folders)
    can_download = any(
        row["state"] == "candidate" or (row["state"] == "filtered" and row["filter_reason"] == "Skipped by administrator")
        for row in folders
    )
    if video["state"] == "running":
        display_status = "Downloading"
    elif video["state"] == "ready":
        display_status = "Ready"
    elif not has_wanted:
        stopped = any(row["filter_reason"] == "Skipped by administrator" for row in folders)
        display_status = "Stopped" if stopped else "Not queued"
    elif video["state"] == "deferred":
        display_status = "Upcoming"
    elif video["state"] == "pending" and (video["attempt_count"] or video["next_attempt_at"]):
        display_status = "Retrying"
    elif video["state"] == "pending":
        display_status = "Queued"
    else:
        display_status = video["state"].capitalize()
    return render(request, "video_detail.html", title=video["title"], nav="videos", video=video,
                  attempts=attempts, folders=folders, has_wanted=has_wanted,
                  can_download=can_download, display_status=display_status)


@router.post("/videos/{vid}")
async def video_action(request: Request, vid: str) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        s.video_command(vid, text(form, "action"))
        from_tab = text(form, "from_tab")
        from_page = number(form, "from_page")
    if from_tab in TABS:
        if from_page and from_page > 1:
            return redirect(f"/admin/videos?status={from_tab}&page={from_page}")
        return redirect(f"/admin/videos?status={from_tab}")
    return redirect(f"/admin/videos/{vid}")


@router.get("/cookies")
def cookies_page(request: Request, validated: str = "", notify: str = "") -> Response:
    s: Services = request.app.state.services
    settings = s.effective_notify()
    with s.db.connect() as conn:
        cookie_usage = dict(conn.execute(
            "SELECT cookie_profile_id, count(*) FROM sources WHERE cookie_profile_id IS NOT NULL GROUP BY cookie_profile_id",
        ).fetchall())
    return render(request, "cookies.html", title="Settings", nav="cookies", rows=s.cookies(),
                  cookie_usage=cookie_usage,
                  notify_url=settings.webhook_url, header_keys=list(json.loads(settings.webhook_headers_json or "{}")),
                  body_template=settings.webhook_body_template, has_notify_override=s.has_notify_override(),
                  notify=notify, last_notify_test=s.last_notify_test(),
                  config=json.dumps(s.effective_config_redacted(), indent=2), validated=validated)


@router.post("/cookies")
async def cookies_action(request: Request) -> Response:
    s: Services = request.app.state.services
    async with checked_form(request) as form:
        action = text(form, "action")
        if action == "notify_save":
            rows = []
            for key, value in zip(form.getlist("header_key"), form.getlist("header_value"), strict=True):
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ValueError("Webhook header names and values must contain text")
                rows.append((key, value))
            s.update_notify(text(form, "webhook_url"), rows, text(form, "webhook_body_template"))
            return redirect("/admin/cookies?notify=saved")
        if action == "notify_test":
            await s.test_notification()
            return redirect("/admin/cookies?notify=tested")
        if action == "notify_reset":
            s.reset_notify()
            return redirect("/admin/cookies?notify=reset")
        profile = number(form, "id")
        if action == "save":
            s.save_cookie(text(form, "name"), text(form, "contents"), text(form, "note"), profile)
        elif action == "delete" and profile:
            s.delete_cookie(profile)
        elif action == "validate" and profile:
            valid = await s.validate_cookie(profile, text(form, "video"))
            return redirect(f"/admin/cookies?validated={'ok' if valid else 'failed'}")
        else:
            raise ValueError("invalid cookie action")
    return redirect("/admin/cookies")


@router.get("/export/opml")
def export(request: Request) -> Response:
    s: Services = request.app.state.services
    opml = render_opml(s.config.web.base_url, (
        (row["title"], row["feed_token"], row["url"]) for row in s.sources() if row["enabled"]
    ))
    return Response(opml.content, media_type=opml.content_type, headers={
        **HEADERS, "Content-Disposition": 'attachment; filename="pod-hub.opml"',
    })


async def user_error(request: Request, error: Exception) -> Response:
    status = 404 if isinstance(error, NotFound) else 400
    if isinstance(error, sqlite3.IntegrityError):
        message = "The change conflicts with an existing record."
    elif hasattr(error, "errors"):
        # Pydantic's normal display can include raw secrets or form contents.
        message = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors())
    else:
        message = str(error)
    if request.headers.get("hx-request") == "true":
        return render(request, "error_fragment.html", status, message=message)
    return render(request, "error.html", status, title="Request failed", message=message)
