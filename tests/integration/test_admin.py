from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET

import httpx
from fastapi.testclient import TestClient

from podhub.cli import main
from podhub.core.services import Services
from podhub.db.connection import set_meta
from podhub.db.repositories import claim_video, start_attempt
from podhub.domain.models import stamp
from podhub.errors.taxonomy import classify
from podhub.main import create_app
from podhub.ytdlp.runner import RunResult

from conftest import CHANNEL, COOKIES, OTHER, THIRD, VIDEO


def csrf_headers(client: TestClient) -> dict[str, str]:
    page = client.get("/admin")
    token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text)[1]
    return {"X-CSRF-Token": token}


def test_admin_source_preview_confirm_and_actions(services):
    services.runner.entries = [
        {"id": VIDEO, "title": "Included long episode", "duration": 100},
        {"id": OTHER, "title": "Short episode", "duration": 2},
    ]
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        overview_html = client.get("/admin").text
        assert "Recent attempts" in overview_html
        assert 'class="version"' in overview_html
        csrf = {"X-CSRF-Token": re.search(r'<meta name="csrf-token" content="([^"]+)"', overview_html)[1]}
        assert "overview-panel" in client.get("/admin/status").text
        assert client.get("/healthz").text == "ok\n"
        assert "2.0.8" in client.get("/static/htmx.min.js").text
        assert client.get("/admin/sources").status_code == 200
        response = client.post("/admin/sources/preview", data={
            "source_input": "@example", "min_duration_s": "60",
        }, headers={"HX-Request": "true", **csrf})
        assert response.status_code == 200
        assert CHANNEL in response.text and "Included long episode" in response.text
        assert "Filtered · Below minimum duration" in response.text
        assert 'name="title" value="Example Channel"' in response.text
        assert 'name="slug" value="Example Channel"' in response.text
        ticket = re.search(r'name="ticket" value="([^"]+)"', response.text)[1]
        assert client.post("/admin/sources", data={"ticket": f"{ticket}a"}, headers=csrf).status_code == 400
        confirm = client.post("/admin/sources", data={"ticket": ticket, "fetch_history": "on"}, headers=csrf, follow_redirects=False)
        assert confirm.status_code == 303
        detail = confirm.headers["location"]
        panel = client.get(detail)
        assert panel.status_code == 200
        assert "Add Single Video" not in panel.text
        assert "History &amp; Content" in panel.text and "Content Filters" in panel.text and "Retention" in panel.text
        assert "Keep files on disk" in panel.text and "Delete source folder on disk" in panel.text
        sid = int(detail.rsplit("/", 1)[1])
        assert services.source(sid)["external_id"] == CHANNEL
        previous = services.source(sid)["feed_token"]
        assert client.post(detail, data={"action": "rotate"}, headers=csrf).status_code == 200
        assert services.source(sid)["feed_token"] != previous
        assert client.post(detail, data={"action": "sync"}, headers=csrf).status_code == 200
        assert client.post(detail, data={"action": "pause"}, headers=csrf).status_code == 200
        assert services.source(sid)["enabled"] == 0
        assert client.post(detail, data={"action": "resume"}, headers=csrf).status_code == 200
        assert client.post(detail, data={"action": "add-video", "video": f"https://youtu.be/{VIDEO}"}, headers=csrf).status_code == 200
        assert client.post(f"{detail}/episodes/{VIDEO}", data={"action": "pin"}, headers=csrf).status_code == 200
        assert client.post(detail, data={"action": "policy", "keep_count": 10}, headers=csrf).status_code == 200
        assert services.source(sid)["policy_rev"] == 2
        assert client.post(detail, data={"action": "delete"}, headers=csrf).status_code == 400
        # CSRF blocks missing/wrong token, cross-site, and same-site, while allowing valid token on any temporary proxy/IP Origin.
        assert client.post("/admin/system", data={"action": "pause"}).status_code == 403
        assert client.post("/admin/system", data={"action": "pause"}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
        assert client.post("/admin/system", data={"action": "pause"}, headers={"Sec-Fetch-Site": "cross-site", **csrf}).status_code == 403
        assert client.post("/admin/system", data={"action": "pause"}, headers={"Sec-Fetch-Site": "same-site", **csrf}).status_code == 403
        # Forged unsigned CSRF cookie (even matching header) must be rejected.
        assert client.post("/admin/system", data={"action": "pause"}, cookies={"podhub_csrf": "forged-unsigned-token-0123456789"}, headers={"X-CSRF-Token": "forged-unsigned-token-0123456789"}).status_code == 403
        assert client.post("/admin/system", data={"action": "pause"}, headers={
            "Sec-Fetch-Site": "same-origin", "Origin": "https://temp-proxy.example", **csrf,
        }).status_code == 200
        assert client.post("/admin/system", data={"action": "resume", "csrf_token": csrf["X-CSRF-Token"]}, headers={
            "Origin": "http://192.168.1.10:9000",
        }).status_code == 200
        assert "Paused" in client.post("/admin/system", data={"action": "pause"}, headers=csrf).text
        assert "Running" in client.post("/admin/system", data={"action": "resume"}, headers=csrf).text
        assert "ffmpeg test" in client.post("/admin/system", data={"action": "doctor"}, headers=csrf).text
        assert client.post(detail, data={"action": "delete", "files": "keep"}, headers=csrf).status_code == 200
        assert client.get(detail).status_code == 404


def test_admin_slug_override_rejects_invalid_and_conflicting_folders(services):
    root = services.config.paths.output_dir
    (root / "example channel").mkdir()
    (root / "Cafe\u0301 音楽").mkdir()
    (root / "dangling").symlink_to(root / "missing")
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)
        preview = client.post("/admin/sources/preview", data={"source_input": "@example"}, headers=csrf)
        assert 'name="slug" value="Example Channel-2"' in preview.text
        ticket = re.search(r'name="ticket" value="([^"]+)"', preview.text)[1]
        form = {"ticket": ticket}
        for slug in ("../escape", ".hidden", "a" * 121, "番" * 41, "Example Channel", "Café 音楽", "dangling", "NUL"):
            assert client.post("/admin/sources", data={**form, "slug": slug}, headers=csrf).status_code == 400
        assert not services.sources()
        confirmed = client.post("/admin/sources", data={
            **form, "title": " 深夜ラジオ ", "slug": "  か\u3099く　档案 ",
        }, headers=csrf, follow_redirects=False)
        assert confirmed.status_code == 303
        source = services.sources()[0]
        assert (source["title"], source["slug"]) == ("深夜ラジオ", "がく 档案")


def test_admin_title_controls_default_folder_and_can_be_renamed(services):
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)
        preview = client.post("/admin/sources/preview", data={"source_input": "初期設定", "kind": "manual"}, headers=csrf)
        assert 'name="title" value="初期設定"' in preview.text
        assert 'name="slug" value="初期設定"' in preview.text
        ticket = re.search(r'name="ticket" value="([^"]+)"', preview.text)[1]
        form = {"ticket": ticket, "slug": ""}
        assert client.post("/admin/sources", data={**form, "title": "  "}, headers=csrf).status_code == 400
        confirmed = client.post("/admin/sources", data={**form, "title": "今日：中文节目"}, headers=csrf, follow_redirects=False)
        assert confirmed.status_code == 303
        source = services.sources()[0]
        assert source["slug"] == "今日：中文节目"
        folder = services.config.paths.output_dir / source["slug"]
        folder.mkdir()
        (folder / "keep").touch()
        detail = confirmed.headers["location"]
        feed_url = f"/feeds/{source['feed_token']}.xml"
        feed = client.get(feed_url)
        assert ET.fromstring(feed.content).findtext("channel/title") == "今日：中文节目"
        assert 'name="title" value="今日：中文节目"' in client.get(detail).text
        assert client.post(detail, data={"action": "rename", "title": "   "}, headers=csrf).status_code == 400
        updated = client.post(detail, data={"action": "rename", "title": " 新しい名前 "}, headers=csrf)
        assert updated.status_code == 200 and "新しい名前" in updated.text
        updated_source = services.source(source["id"])
        assert updated_source["slug"] == source["slug"]
        assert updated_source["feed_token"] == source["feed_token"]
        assert updated_source["policy_rev"] == source["policy_rev"]
        assert (folder / "keep").is_file()
        renamed_feed = client.get(feed_url, headers={"If-None-Match": feed.headers["etag"]})
        assert renamed_feed.status_code == 200
        assert ET.fromstring(renamed_feed.content).findtext("channel/title") == "新しい名前"


async def test_admin_queue_status_bulk_retry_and_video_timeline(services, source_factory):
    a = await source_factory()
    services.add_video(a, VIDEO)
    services.add_video(a, OTHER)
    with services.db.transaction() as conn:
        conn.execute("UPDATE videos SET state='failed',last_category='unclassified',unclassified=1 WHERE video_id=?", (VIDEO,))
        conn.execute("UPDATE videos SET state='failed',last_category='corrupted_artifact' WHERE video_id=?", (OTHER,))
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)
        for tab in ("queue", "failed", "unavailable", "ready"):
            assert client.get(f"/admin/videos?status={tab}").status_code == 200
        failed_html = client.get("/admin/videos?status=failed").text
        assert VIDEO in failed_html and OTHER in failed_html and "unclassified" in failed_html
        assert f'action="/admin/videos/{VIDEO}"' in failed_html
        assert 'name="action" value="retry"' not in client.get("/admin/videos?status=queue").text
        assert "Attempt timeline" in client.get(f"/admin/videos/{VIDEO}").text
        assert client.post("/admin/videos", data={"action": "pacing", "min_download_gap_s": "10", "backfill_daily_cap": "12", "daily_download_cap": "50"}, headers=csrf).status_code == 200
        assert services.effective_pacing().backfill_daily_cap == 12
        assert services.effective_pacing().min_download_gap_s == 10
        assert "&#34;backfill_daily_cap&#34;: 12" in client.get("/admin/cookies").text
        assert client.post("/admin/videos", data={"action": "reset-pacing"}, headers=csrf).status_code == 200
        assert services.effective_pacing().backfill_daily_cap == services.config.pacing.backfill_daily_cap
        retried = client.post(f"/admin/videos/{VIDEO}", data={"action": "retry", "from_tab": "failed"}, headers=csrf, follow_redirects=False)
        assert retried.status_code == 303 and retried.headers["location"] == "/admin/videos?status=failed"
        with services.db.connect() as conn:
            assert conn.execute("SELECT state FROM videos WHERE video_id=?", (VIDEO,)).fetchone()[0] == "pending"
            assert conn.execute("SELECT state FROM videos WHERE video_id=?", (OTHER,)).fetchone()[0] == "failed"
        # Video detail exposes state-appropriate actions and never "Mark Unavailable".
        queued_detail = client.get(f"/admin/videos/{VIDEO}").text
        assert "Run Now" in queued_detail and "Stop" in queued_detail and "Mark Unavailable" not in queued_detail
        assert client.post(f"/admin/videos/{VIDEO}", data={"action": "run_now"}, headers=csrf).status_code == 200
        with services.db.connect() as conn:
            row = conn.execute("SELECT state,priority,next_attempt_at FROM videos WHERE video_id=?", (VIDEO,)).fetchone()
            assert (row["state"], row["priority"], row["next_attempt_at"]) == ("pending", 100, None)
        # Stopping a failed video clears it from Failed without polluting Unavailable.
        assert client.post(f"/admin/videos/{OTHER}", data={"action": "stop"}, headers=csrf).status_code == 200
        assert OTHER not in client.get("/admin/videos?status=failed").text
        assert OTHER not in client.get("/admin/videos?status=unavailable").text
        # A stale inline Retry on a stopped video must NOT re-enroll it.
        assert client.post(f"/admin/videos/{OTHER}", data={"action": "retry", "from_tab": "failed", "from_page": "2"}, headers=csrf, follow_redirects=False).headers["location"] == "/admin/videos?status=failed&page=2"
        assert OTHER not in client.get("/admin/videos?status=queue").text
        stopped_detail = client.get(f"/admin/videos/{OTHER}").text
        assert "Stopped" in stopped_detail and "Download" in stopped_detail
        # Re-downloading a stopped video puts it back in Queue.
        assert client.post(f"/admin/videos/{OTHER}", data={"action": "download"}, headers=csrf).status_code == 200
        assert OTHER in client.get("/admin/videos?status=queue").text


async def test_cookies_create_update_expire_validate_and_delete(services, source_factory):
    services.config.notify.webhook_url = ""
    bound = await source_factory("Bound source")
    unbound = await source_factory("Unbound source")
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)
        create = client.post("/admin/cookies", data={"action": "save", "name": "Login", "contents": COOKIES}, headers=csrf)
        assert create.status_code == 200
        assert "sample-cookie-secret" not in create.text
        assert "Effective configuration" in create.text
        assert "youtube.com/robots.txt" in create.text
        row = services.cookies()[0]
        cookie_id = row["id"]
        services.update_source(bound, services.config.defaults, cookie_id, 1800)
        for sid, vid in ((bound, VIDEO), (bound, OTHER), (unbound, THIRD)):
            services.add_video(sid, vid)
        with services.db.transaction() as conn:
            conn.execute("UPDATE videos SET state='unavailable',last_category='auth_required',give_up_at=?", (stamp(seconds=-86400),))
            conn.execute("UPDATE source_entries SET state='candidate' WHERE video_id=?", (OTHER,))
            invalid = classify(RunResult(warnings=["cookies are no longer valid"]), used_cookie=True)
            services.breakers.trip(conn, f"cookie:{cookie_id}", invalid)
        assert services.cookies()[0]["status"] == "expired"
        assert client.post("/admin/cookies", data={
            "action": "save", "id": cookie_id, "name": "New login", "contents": COOKIES,
        }, headers=csrf).status_code == 200
        with services.db.connect() as conn:
            assert conn.execute("SELECT state FROM videos WHERE video_id=?", (VIDEO,)).fetchone()[0] == "unavailable"
        response = client.post("/admin/cookies", data={"action": "validate", "id": cookie_id, "video": VIDEO}, headers=csrf)
        assert response.status_code == 200 and "Cookie validated." in response.text
        assert services.cookies()[0]["status"] == "active"
        assert services.list_breakers()[-1]["state"] == "closed"
        with services.db.connect() as conn:
            assert dict(conn.execute("SELECT video_id,state FROM videos")) == {
                VIDEO: "pending", OTHER: "unavailable", THIRD: "unavailable",
            }
        assert client.post("/admin/cookies", data={"action": "delete", "id": cookie_id}, headers=csrf).status_code == 200
        assert not services.cookies()
        assert not (services.config.paths.state_dir / "cookies" / f"{cookie_id}.txt").exists()


async def test_binding_active_cookie_requeues_only_auth_blocked_wanted_videos(services, source_factory):
    sid = await source_factory()
    active = services.save_cookie("Active", COOKIES)
    expired = services.save_cookie("Expired", COOKIES)
    for vid in (VIDEO, OTHER):
        services.add_video(sid, vid)
    with services.db.transaction() as conn:
        conn.execute(
            "UPDATE videos SET state='unavailable',last_category='auth_required',give_up_at=?,attempt_count=2",
            (stamp(seconds=-86400),),
        )
        conn.execute("UPDATE videos SET last_category='soft_unavailable' WHERE video_id=?", (OTHER,))
        services.breakers.trip(conn, f"cookie:{expired}", classify(
            RunResult(warnings=["cookies are no longer valid"]), used_cookie=True,
        ))
    services.update_source(sid, services.config.defaults, expired, 1800)
    with services.db.transaction() as conn:
        assert claim_video(conn, stamp()) is None
    policy_rev = services.source(sid)["policy_rev"]
    services.update_source(sid, services.config.defaults, active, 1800)
    assert services.source(sid)["policy_rev"] == policy_rev
    with services.db.transaction() as conn:
        row = conn.execute("SELECT * FROM videos WHERE video_id=?", (VIDEO,)).fetchone()
        assert (row["state"], row["priority"], row["attempt_count"], row["next_attempt_at"]) == ("pending", 50, 0, None)
        assert row["give_up_at"] > stamp()
        assert claim_video(conn, stamp())[1] == sid
        assert conn.execute("SELECT state FROM videos WHERE video_id=?", (OTHER,)).fetchone()[0] == "unavailable"


def test_cli_uses_shared_services(config, tmp_path, capsys):
    path = tmp_path / "service.toml"
    path.write_text(
        f'[paths]\nstate_dir="{config.paths.state_dir}"\noutput_dir="{config.paths.output_dir}"\n',
    )
    flags = ["--config", str(path)]
    assert main([
        *flags, "sources", "add", "Listen Later", "--kind", "manual", "--title", "中文电台", "--slug", "がく 再生",
    ]) == 0
    sid = capsys.readouterr().out.strip()
    assert main([*flags, "sources", "add", "Other source", "--kind", "manual", "--slug", "か\u3099く 再生"]) == 1
    assert main([*flags, "sources", "add-video", sid, "--", VIDEO]) == 0
    assert main([*flags, "pause"]) == 0
    service = Services(config)
    source = service.source(int(sid))
    assert (source["title"], source["slug"]) == ("中文电台", "がく 再生")
    with service.db.connect() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='global_paused'").fetchone()[0] == "1"
        assert conn.execute("SELECT state FROM source_entries").fetchone()[0] == "wanted"


def test_app_version_uses_build_override(monkeypatch, services):
    from podhub.version import app_version
    app_version.cache_clear()
    monkeypatch.setenv("PODHUB_BUILD_VERSION", "v2.0.2+abc1234")
    try:
        assert app_version() == "v2.0.2+abc1234"
        with TestClient(create_app(services=services, run_scheduler=False)) as client:
            assert "v2.0.2+abc1234" in client.get("/admin").text
    finally:
        app_version.cache_clear()


async def test_overview_shows_kpis_activity_and_conditional_alerts(services, source_factory):
    sid = await source_factory("Podcast Show")
    services.add_video(sid, VIDEO)
    services.add_video(sid, OTHER)
    with services.db.transaction() as conn:
        conn.execute(
            "UPDATE videos SET state='ready',title='Finished Episode',ready_at=?,media_bytes=10485760,media_duration_s=1800 WHERE video_id=?",
            (stamp(), VIDEO),
        )
        conn.execute(
            "UPDATE source_entries SET state='published',published_at=? WHERE source_id=? AND video_id=?",
            (stamp(), sid, VIDEO),
        )
        conn.execute("UPDATE videos SET title='Queued Episode' WHERE video_id=?", (OTHER,))
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        healthy = client.get("/admin").text
        assert "Subscriptions" in healthy and "Recently Downloaded" in healthy and "Now &amp; Next" in healthy
        assert "Finished Episode" in healthy and "10.0 MiB" in healthy and "30m" in healthy
        assert "Queued Episode" in healthy
        assert "Attention needed" not in healthy
        # Tripping a breaker or recording a failing source surfaces the conditional Attention needed banner.
        with services.db.transaction() as conn:
            conn.execute("UPDATE sources SET consecutive_failures=2,last_error_message='429 rate limited' WHERE id=?", (sid,))
        alerted = client.get("/admin").text
        assert "Attention needed" in alerted and "2 failures" in alerted and "429 rate limited" in alerted


async def test_dispatch_status_and_queue_recovery_actions(services, source_factory):
    services.add_video(await source_factory(), VIDEO)
    assert services.dispatch_status()["next_doctor_check_at"] is None
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)
        with services.db.transaction() as conn:
            set_meta(conn, "last_doctor_tick", stamp())
            services.breakers.trip(conn, "local", classify(RunResult(error={"msg": "ffprobe not found"})))
        overview = client.get("/admin/status").text
        assert ">Blocked</strong>" in overview and overview.count("Blocked by local health") == 2
        assert "Waiting for pacing" not in overview
        queue = client.get("/admin/videos").text
        assert "ffprobe not found" in queue and "Next doctor check" in queue and "Run Doctor Check" in queue
        with services.db.transaction() as conn:
            services.breakers.trip(conn, "global", classify(RunResult(error={"msg": "Too many requests"})))
        services.pause(True)
        queue = client.get("/admin/videos").text
        assert "Paused by administrator" in queue and "Resume" in queue
        assert "Too many requests" in queue and "Next probe eligible" in queue and "Reset" in queue
        assert "Run Doctor Check" in queue
        response = client.post("/admin/system", data={"action": "doctor"}, headers=csrf)
        assert ">Paused</strong>" in response.text
        response = client.post("/admin/system", data={"action": "resume"}, headers=csrf)
        assert "Blocked by download cooldown" in response.text
        assert services.dispatch_status()["source_refresh_active"]
        assert services.dispatch_status()["download_blocked"]
        for path in ("/admin/status", "/admin/videos"):
            page = client.get(path).text
            assert "Rolling 24h" in page and "Source refresh stays active" in page
            assert "Download cooldown" in page
        assert 'name="min_download_gap_s"' in page and "min_launch_gap_s" not in page
        response = client.post("/admin/system", data={"action": "reset", "key": "global"}, headers=csrf)
        assert ">Running</strong>" in response.text
        assert 'aria-label="Dispatch status"' not in client.get("/admin/videos").text


def test_nonblocking_warning_summary_is_bounded(services):
    sample = "n challenge solving failed: Some formats may be missing"
    latest = stamp()
    with services.db.transaction() as conn:
        for kind, ended, warnings in [
            ("download", stamp(seconds=-8 * 86400), [sample]), ("doctor", latest, [sample]),
            ("discovery", stamp(seconds=-60), ["nsig extraction failed"]),
            ("download", latest, [sample, "missing PO token"]),
        ]:
            attempt = start_attempt(conn, kind)
            conn.execute("UPDATE attempts SET outcome='ok',ended_at=?,warnings_json=? WHERE id=?",
                         (ended, json.dumps(warnings), attempt))
    status = services.dispatch_status()
    assert status["effective_state"] == "running"
    assert status["extraction_warnings"] == {"count": 2, "latest_at": latest, "sample": sample}
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        overview = client.get("/admin").text
        assert "Non-blocking JS/extraction warnings" in overview and "yt-dlp-ejs" in overview
        assert ">Running</strong>" in overview
    with services.db.transaction() as conn:
        for _ in range(50):
            attempt = start_attempt(conn, "download")
            conn.execute("UPDATE attempts SET outcome='ok',ended_at=? WHERE id=?", (stamp(), attempt))
    assert services.dispatch_status()["extraction_warnings"] is None


def test_dispatch_tracks_half_open_probe_reservation(services):
    with services.db.transaction() as conn:
        services.breakers.trip(conn, "global", classify(RunResult(error={"http_status": 429})))
        conn.execute("UPDATE circuit_breakers SET open_until=?", (stamp(seconds=-1),))
        services.breakers.refresh(conn)
    assert services.dispatch_status()["effective_state"] == "running"
    with services.db.transaction() as conn:
        attempt = start_attempt(conn, "download")
        services.breakers.reserve(conn, ("global",), attempt)
    assert services.dispatch_status()["effective_state"] == "blocked"
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        for path in ("/admin", "/admin/videos"):
            page = client.get(path).text
            assert "Waiting for a successful probe" in page
            assert "Next probe eligible" not in page
    with services.db.transaction() as conn:
        services.breakers.complete_probe(conn, attempt, None)
    assert not services.dispatch_status()["blocking_breakers"]


def test_notification_settings(services, monkeypatch):
    sent = []

    async def post(self, url, *, headers, content):
        sent.append((url, headers, json.loads(content)))
        return httpx.Response(202)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    path = "/admin/cookies"
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        csrf = csrf_headers(client)

        def action(name, **values):
            response = client.post(path, data={"action": name, **values}, headers=csrf)
            assert "hidden-token" not in response.text
            return response

        page = client.get(path).text
        assert "<h1>Settings</h1>" in page and 'id="header-row-template"' in page
        assert 'class="secret-input"' in page and 'type="password"' not in page
        assert "/static/admin.js?v=" in page and "/static/admin.css?v=" in page
        assert client.get("/static/admin.js").headers.get("cache-control") == "no-cache"
        assert "Webhook URL is not configured." in action("notify_test").text
        url = "https://example.org/notify"
        template = '{"body":"{{title}} / {{event}}"}'
        saved = action("notify_save", webhook_url=url, header_key=["Authorization", "X-Other", ""],
                       header_value=["hidden-token", "second-secret", ""])
        assert saved.history[0].status_code == 303 and saved.url.query == b"notify=saved"
        assert "second-secret" not in saved.text and "Saved — leave blank to keep" in saved.text
        assert 'value="Authorization"' in saved.text and "Reset Defaults" in saved.text
        for keys, values in [(["new"], [""]), (["X", "x"], ["1", "2"]), (["Bad Name"], ["hidden-token"]),
                             (["Authorization"], ["bad\nvalue"]), (["a"], ["a", "b"])]:
            assert action("notify_save", header_key=keys, header_value=values).status_code == 400
        assert action("notify_save", webhook_url="invalid").status_code == 400
        assert action("notify_save", webhook_body_template="[]").status_code == 400
        updated = action("notify_save", webhook_url=url, header_key="authorization", header_value="",
                         webhook_body_template=template)
        assert "<details open>" in updated.text and "X-Other" not in updated.text
        config = services.effective_config_redacted()["notify"]
        assert config["webhook_headers_json"] == config["webhook_url"] == "<redacted>"
        assert config["webhook_body_template"] == template
        assert "Sent (HTTP 202)" in action("notify_test", webhook_url="invalid").text
        assert services.last_notify_test()["ok"]
        assert sent == [(url, {"authorization": "hidden-token", "Content-Type": "application/json; charset=utf-8"},
                         {"body": "Pod Hub · Test notification / test"})]
        assert "Reset Defaults" not in action("notify_reset").text
        assert services.last_notify_test() is None
        assert not services.has_notify_override() and services.effective_notify() == services.config.notify


def test_cookie_validation_rate_limit_message(services):
    cid = services.save_cookie("Login", COOKIES)

    async def limited(*args, **kwargs):
        return RunResult(error={"http_status": 429})

    services.runner.run = limited
    with TestClient(create_app(services=services, run_scheduler=False)) as client:
        response = client.post("/admin/cookies", data={"action": "validate", "id": cid}, headers=csrf_headers(client))
        assert "Cookie validation was rate-limited. Cookie status is unchanged." in response.text
