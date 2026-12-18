from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from podhub.core.attempts import finish_attempt
from podhub.db.repositories import claim_video, start_attempt
from podhub.domain.enums import Scope
from podhub.domain.models import stamp, utc_now
from podhub.errors.retry import plan_retry
from podhub.errors.taxonomy import classify, has_explicit_429
from podhub.ytdlp.runner import RunResult

from conftest import COOKIES, OTHER, VIDEO


@pytest.mark.parametrize("run, cookie, expected", [
    (RunResult(error={"http_status": 503, "msg": "busy"}), False, ("transient_network", "video", "high")),
    (RunResult(error={"http_status": 403}, phase="download"), False, ("download_403", "video", "high")),
    (RunResult(error={"http_status": 429}), False, ("rate_limit_or_bot", "global", "high")),
    (RunResult(error={"msg": "nsig extraction failed"}), False, ("unclassified", "video", "low")),
    (RunResult(warnings=["The supplied cookies are no longer valid"]), True, ("cookie_invalid", "cookie", "high")),
    (RunResult(error={"msg": "members-only content"}), False, ("auth_required", "video", "high")),
    (RunResult(gate={"action": "defer", "reason": "is_upcoming"}), False, ("not_ready", "video", "high")),
    (RunResult(error={"msg": "Video has been deleted"}), False, ("permanent_unavailable", "video", "high")),
    (RunResult(error={"msg": "Private video"}), False, ("soft_unavailable", "video", "medium")),
    (RunResult(phase="postprocess", error={"msg": "Thumbnail embed failed"}), False, ("degradable_postprocess", "video", "medium")),
    (RunResult(error={"exc_class": "CorruptedArtifact"}), False, ("corrupted_artifact", "video", "high")),
    (RunResult(exit_code=137), False, ("local_resource", "local", "high")),
    (RunResult(error={"msg": "ERROR: \r[download] Got error: 9630005 bytes read, 817815 more expected"}, phase="download"), False, ("transient_network", "video", "medium")),
    (RunResult(error={"exc_class": "IncompleteRead", "msg": "truncated"}), False, ("transient_network", "video", "high")),
    (RunResult(error={"msg": "[youtube] abc: No video formats found!"}, warnings=["Unable to download API page: HTTP Error 403: Forbidden"], phase="download"), False, ("download_403", "video", "medium")),
    (RunResult(error={"msg": "[youtube] abc: No video formats found!"}, phase="download"), False, ("unclassified", "video", "low")),
    (RunResult(error={"msg": "unexpected failure"}), False, ("unclassified", "video", "low")),
])
def test_classification_matrix(run, cookie, expected):
    result = classify(run, used_cookie=cookie)
    assert (result.category, result.scope, result.confidence) == expected


@pytest.mark.parametrize("message, exc_class, used_cookie, category, scope", [
    ("Private video. Sign in if you've been granted access to this video", None, False, "soft_unavailable", "video"),
    ("Private video. Sign in if you've been granted access to this video", None, True, "soft_unavailable", "video"),
    ("This video is private. Sign in if you’ve been granted access.", None, True, "soft_unavailable", "video"),
    ("This video is unavailable", None, False, "soft_unavailable", "video"),
    ("Sign in to confirm you’re not a bot", None, True, "rate_limit_or_bot", "global"),
    ("YouTube is requiring a captcha challenge before playback", None, False, "rate_limit_or_bot", "global"),
    ("This content isn’t available, try again later", None, False, "unclassified", "video"),
    ("This content isn‘t available", None, False, "unclassified", "video"),
    ("This live stream recording is not available", None, False, "permanent_unavailable", "video"),
    ("This video is no longer available", None, False, "permanent_unavailable", "video"),
    ("Join this channel to get access to members-only content", None, False, "auth_required", "video"),
    ("This video is available to this channel’s members", None, False, "auth_required", "video"),
    ("This video is available to this channel’s members", None, True, "auth_required", "video"),
    ("Join this channel to get access to members-only content", None, True, "auth_required", "video"),
    ("Sign in to confirm your age", None, True, "auth_required", "video"),
    ("This video is not available from your location due to geo restriction", "GeoRestrictedError", False, "soft_unavailable", "video"),
    ("The uploader has not made this video available in your country", None, False, "soft_unavailable", "video"),
    ("Unavailable here", "GeoRestrictedError", False, "soft_unavailable", "video"),
])
def test_youtube_playability_error_classification(message, exc_class, used_cookie, category, scope):
    run = RunResult(error={"msg": message, "exc_class": exc_class}, warnings=["n challenge solving failed: Some formats may be missing."])
    result = classify(run, used_cookie=used_cookie)
    assert (result.category, result.scope) == (category, scope)
    assert result.reason == message


async def test_unknown_retries_and_deadline(services, source_factory):
    sid = await source_factory()
    services.add_video(sid, VIDEO)
    with services.db.transaction() as conn:
        video = conn.execute("SELECT * FROM videos").fetchone()
        error = classify(RunResult(error={"msg": "Unknown"}))
        decision = plan_retry(services.config.retry, video, error)
        assert decision.state == "pending" and decision.unclassified and decision.next_attempt_at
        conn.execute("UPDATE videos SET category_attempts_json=? WHERE video_id=?", ('{"unclassified":3}', VIDEO))
        video = conn.execute("SELECT * FROM videos").fetchone()
        outcome = plan_retry(services.config.retry, video, error)
        assert outcome.state == "failed" and outcome.unclassified and outcome.next_attempt_at is None
        result = plan_retry(services.config.retry, video, error, now=utc_now() + timedelta(days=15))
        assert result.state == "failed"
        assert claim_video(conn, stamp(seconds=15 * 86400)) is None
        assert conn.execute("SELECT state FROM videos").fetchone()[0] == "failed"


@pytest.mark.parametrize("run, schedule", [
    (RunResult(error={"http_status": 503}), [120, 600, 1800, 7200, 21600]),
    (RunResult(error={"http_status": 403}, phase="download"), [120, 900, 3600]),
    (RunResult(error={"msg": "unexpected failure"}), [600, 3600, 21600]),
    (RunResult(error={"exc_class": "CorruptedArtifact"}), [600]),
])
async def test_retry_uses_every_configured_delay(services, source_factory, monkeypatch, run, schedule):
    monkeypatch.setattr("podhub.errors.retry.random.uniform", lambda *_: 1.0)
    sid = await source_factory()
    services.add_video(sid, VIDEO)
    failure = classify(run)
    now = utc_now()
    with services.db.transaction() as conn:
        for failures, delay in enumerate([*schedule, None]):
            conn.execute("UPDATE videos SET category_attempts_json=?", (json.dumps({failure.category: failures}),))
            video = conn.execute("SELECT * FROM videos").fetchone()
            result = plan_retry(services.config.retry, video, failure, now=now)
            assert result.category_attempts[failure.category] == failures + 1
            assert result.charge_attempt
            assert result.state == ("pending" if delay is not None else "failed")
            assert result.next_attempt_at == (stamp(now, seconds=delay) if delay is not None else None)


async def test_soft_unavailable_rechecks_through_hard_deadline(services, source_factory):
    sid = await source_factory()
    services.add_video(sid, VIDEO)
    failure = classify(RunResult(error={"msg": "Private video"}))
    now = utc_now()
    with services.db.transaction() as conn:
        for delay_days in [1, 3, 7, 7, 7]:
            video, source_id = claim_video(conn, stamp(now))
            assert source_id == sid
            decision = plan_retry(services.config.retry, video, failure, now=now)
            assert decision.state == "unavailable" and not decision.charge_attempt
            conn.execute(
                "UPDATE videos SET state=?,next_attempt_at=?,category_attempts_json=?,last_category=? WHERE video_id=?",
                (decision.state, decision.next_attempt_at, json.dumps(decision.category_attempts), failure.category, VIDEO),
            )
            now += timedelta(days=delay_days)
            assert decision.next_attempt_at == stamp(now)
            assert claim_video(conn, stamp(now, seconds=-1)) is None
        assert stamp(now) > video["give_up_at"]


def test_global_breaker_cooldown_is_capped(services):
    b = services.breakers
    bot = classify(RunResult(error={"msg": "Sign in to confirm you're not a bot"}))
    with services.db.transaction() as conn:
        for delay in (1800, 7200, 21600, 21600):
            b.trip(conn, "global", bot)
            assert not b.allowed(conn, ("global",))
            row = conn.execute("SELECT * FROM circuit_breakers").fetchone()
            assert row["state"] == "open"
            assert row["open_until"] == stamp(datetime.fromisoformat(row["opened_at"]), seconds=delay)
            assert b.trip(conn, "global", bot) is None
            conn.execute("UPDATE circuit_breakers SET open_until=?", (stamp(seconds=-1),))
            b.refresh(conn)
            row = conn.execute("SELECT state,open_until FROM circuit_breakers WHERE key='global'").fetchone()
            assert row["state"] == "half_open" and row["open_until"] is None
            assert b.allowed(conn, ("global",))
            attempt = start_attempt(conn, "download")
            b.reserve(conn, ("global",), attempt)
            assert not b.allowed(conn, ("global",))
        assert b.reset(conn, "global").state == "closed"


@pytest.mark.parametrize("exc", [
    "WatchdogTimeout", "TimeoutError", "ConnectError", "ConnectionResetError", "SSLError",
])
def test_extraction_warnings_cannot_override_timeout(exc):
    run = RunResult(error={"exc_class": exc}, warnings=[
        "n challenge solving failed", "no supported javascript runtime", "ffmpeg not found", "unable to extract",
    ])
    result = classify(run)
    assert (result.category, result.scope, result.reason) == ("transient_network", "video", "Unclassified failure")


@pytest.mark.parametrize("run", [
    RunResult(error={"exc_class": "ImportError"}), RunResult(error={"exc_class": "ModuleNotFoundError"}),
    RunResult(error={"exc_class": "ToolchainError"}), RunResult(hello={"ytdlp_version": "2020.01.01"}),
    RunResult(error={"msg": "ffmpeg not found"}), RunResult(error={"msg": "ffprobe not found"}),
    RunResult(error={"msg": "no supported javascript runtime"}),
])
def test_deterministic_tool_failure_is_local(run):
    assert (classify(run).category, classify(run).scope) == ("toolchain_broken", "local")


@pytest.mark.parametrize("msg", ["members-only", "confirm your age", "sign in", "login required", "authentication required"])
def test_auth_requires_explicit_cookie_evidence(msg):
    run = RunResult(error={"msg": msg})
    result = classify(run, used_cookie=True)
    assert result.category == "auth_required" and not result.retryable
    run.warnings.append("Cookies have expired")
    assert classify(run, used_cookie=True).category == "cookie_invalid"
    assert classify(run).category == "auth_required"


async def test_cookie_breaker_scope(services, source_factory):
    a, b = await source_factory("Cookie-backed"), await source_factory("Anonymous")
    cid = services.save_cookie("Login", COOKIES)
    services.update_source(a, services.config.defaults, cid, 60)
    services.add_video(a, VIDEO)
    services.add_video(b, OTHER)
    with services.db.transaction() as conn:
        reason = classify(RunResult(warnings=["cookies are no longer valid"]), used_cookie=True)
        services.breakers.trip(conn, f"cookie:{cid}", reason)
        assert conn.execute("SELECT status FROM cookie_profiles").fetchone()[0] == "expired"
        assert claim_video(conn, stamp())[1] == b
        assert claim_video(conn, stamp()) is None


@pytest.mark.parametrize("message, status, phase, category", [
    ("HTTP error", 403, "download", "download_403"),
    ("Requested format is not available", None, "download", "unclassified"),
])
async def test_distinct_sources_never_escalate(services, source_factory, message, status, phase, category):
    sources = [await source_factory(f"Source {index}") for index in range(4)]
    run = RunResult(error={"msg": message, "http_status": status}, phase=phase, hello={"ytdlp_version": "2026.11.01"})
    with services.db.transaction() as conn:
        for sid in sources:
            attempt = start_attempt(conn, "download", sid)
            result, _ = finish_attempt(conn, services.breakers, attempt, run, "error", classify(run))
            assert result.category == category and result.scope == "video"
        assert not conn.execute("SELECT 1 FROM circuit_breakers").fetchall()


async def test_long_live_uses_progressive_backoff_not_60s_loop(services, source_factory):
    sid = await source_factory()
    services.add_video(sid, VIDEO)
    failure = classify(RunResult(gate={"action": "defer", "reason": "is_live"}))
    now = utc_now()
    past_release = int((now - timedelta(hours=1)).timestamp())
    with services.db.transaction() as conn:
        for attempt_idx, expected_delay in enumerate((1800, 3600, 7200)):
            conn.execute("UPDATE videos SET category_attempts_json=?", (json.dumps({"not_ready": attempt_idx}),))
            video = conn.execute("SELECT * FROM videos").fetchone()
            decision = plan_retry(services.config.retry, video, failure, release=past_release, live_status="is_live", now=now)
            assert decision.state == "deferred"
            assert decision.next_attempt_at == stamp(now, seconds=expected_delay)


async def test_soft_unavailable_recheck_survives_transient_or_429_after_deadline(services, source_factory):
    sid = await source_factory()
    services.add_video(sid, VIDEO)
    now = utc_now()
    past_deadline = now + timedelta(days=20)
    with services.db.transaction() as conn:
        conn.execute(
            "UPDATE videos SET state='unavailable',last_category='soft_unavailable',next_attempt_at=? WHERE video_id=?",
            (stamp(past_deadline), VIDEO),
        )
        video = conn.execute("SELECT * FROM videos").fetchone()
        for run in (RunResult(error={"http_status": 429}), RunResult(error={"http_status": 503})):
            decision = plan_retry(services.config.retry, video, classify(run), now=past_deadline)
            assert decision.state == "unavailable" and decision.next_attempt_at is not None


async def test_stale_cookie_attempt_does_not_trip_updated_profile(services):
    cid = services.save_cookie("Login", COOKIES)
    with services.db.connect() as conn:
        old_updated = conn.execute("SELECT updated_at FROM cookie_profiles WHERE id=?", (cid,)).fetchone()[0]
    with services.db.transaction() as conn:
        conn.execute("UPDATE cookie_profiles SET updated_at=? WHERE id=?", (stamp(seconds=60), cid))
        attempt = start_attempt(conn, "download", cookie_id=cid)
        run = RunResult(warnings=["The provided YouTube account cookies are no longer valid"], error={"msg": "Sign in"})
        failure = classify(run, used_cookie=True)
        _, events = finish_attempt(conn, services.breakers, attempt, run, "error", failure, cid, cookie_updated_at=old_updated)
        assert not events
        assert services.breakers.allowed(conn, (f"cookie:{cid}",))
        assert conn.execute("SELECT status FROM cookie_profiles WHERE id=?", (cid,)).fetchone()[0] == "active"


def test_missing_cookie_file_is_task_scoped():
    assert classify(RunResult(error={"exc_class": "FileNotFoundError", "msg": "cookies.txt"})).scope == "video"


@pytest.mark.parametrize("scope", [Scope.SOURCE, Scope.REQUEST])
@pytest.mark.parametrize("warning,status,expected", [
    ("HTTP Error 429: Too Many Requests", None, 429), ("HTTP Error 429", 403, 403),
    ("confirm you are not a robot", None, None), ("captcha challenge", None, None),
    ("Too Many Requests", None, None), ("rate-limited", None, None),
])
def test_operation_rate_evidence(services, scope, warning, status, expected):
    run = RunResult(error={"msg": "Sign in required", "http_status": status}, warnings=[warning])
    failure = classify(run)
    assert failure.category == "rate_limit_or_bot" and failure.retryable
    assert has_explicit_429(run) == warning.startswith("HTTP")
    with services.db.transaction() as conn:
        attempt = start_attempt(conn, "discovery")
        finish_attempt(conn, services.breakers, attempt, run, "error", replace(failure, scope=scope))
        assert conn.execute("SELECT http_status FROM attempts WHERE id=?", (attempt,)).fetchone()[0] == expected
        assert services.breakers.allowed(conn, ("global",))
    run.error["msg"] = "no space left"
    assert classify(run).scope == Scope.LOCAL


def test_nonblocking_rate_warning_is_visible(services):
    run = RunResult(warnings=["HTTP Error 429: Too many requests"])
    with services.db.transaction() as conn:
        attempt = start_attempt(conn, "download")
        finish_attempt(conn, services.breakers, attempt, run, "ok")
        assert services.breakers.allowed(conn, ("global",))
        assert conn.execute("SELECT http_status FROM attempts").fetchone()[0] == 429
    assert services.dispatch_status()["extraction_warnings"]["sample"] == run.warnings[0]
