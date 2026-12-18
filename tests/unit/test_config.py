from __future__ import annotations

import logging

import pytest

from podhub.config import Config, Notify, Pacing, _warn_legacy, load_config
from podhub.db.connection import set_meta
from podhub.domain.policy import SourcePolicy
from podhub.storage.paths import canonical_video, parse_video

from conftest import VIDEO


def test_config_file_env_and_redaction(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[web]\nlisten_port = 9000\nbase_url = "https://pod.example/"\n[toolchain]\nytdlp_python = "/system/python"\n')
    monkeypatch.setenv("PODHUB_CONFIG", str(path))
    monkeypatch.setenv("PODHUB_BASE_URL", "https://other.example")
    monkeypatch.setenv("PODHUB_WEB__BASE_URL", "https://preferred.example/")
    monkeypatch.setenv("PODHUB_DEFAULT_YTDLP_PYTHON", "/wrapped/python")
    monkeypatch.setenv("PODHUB_WEBHOOK_URL", "https://hook.example/SECRET")
    monkeypatch.setenv("PODHUB_RETRY__UNCLASSIFIED_BACKOFF_S", "[5, 10]")
    config = load_config()
    assert config.web.listen_port == 9000
    assert config.web.base_url == "https://preferred.example"
    assert config.toolchain.ytdlp_python == "/system/python"
    assert config.retry.unclassified_backoff_s == [5, 10]
    assert config.redacted()["notify"]["webhook_url"] == "<redacted>"


@pytest.mark.parametrize("relative", [".", "tmp", "cookies/nested", "app.db"])
def test_output_cannot_overlap_private_state(tmp_path, relative):
    with pytest.raises(ValueError, match="overlaps private state"):
        Config.model_validate({"paths": {"state_dir": tmp_path, "output_dir": tmp_path / relative}})


def test_default_nixos_nested_output_is_valid(tmp_path):
    config = Config.model_validate({"paths": {"state_dir": tmp_path, "output_dir": tmp_path / "output"}})
    assert config.paths.output_dir == tmp_path / "output"


def test_input_validation():
    assert parse_video(f"https://youtu.be/{VIDEO}") == VIDEO
    assert canonical_video(VIDEO).endswith(f"v={VIDEO}")
    with pytest.raises(ValueError):
        parse_video(f"https://youtube.com.evil.example/watch?v={VIDEO}")
    with pytest.raises(ValueError, match="invalid title pattern"):
        SourcePolicy(title_include_regex="[")


@pytest.mark.parametrize("url", ["ftp://example.com", "https:///path", "http://a b", "https://a\nb",
                                 "https://a/\x7f", "https://a:bad", "example.com"])
def test_invalid_webhook_url(url):
    with pytest.raises(ValueError):
        Notify(webhook_url=url)


@pytest.mark.parametrize("headers", [
    "[]", '{"X":1}', '{"X":"a","x":"b"}', '{"X":"a","X":"b"}', '{"":"a"}',
    '{"Bad Key":"a"}', '{"A:B":"a"}', '{"Ü":"a"}', r'{"X":"a\r\nb"}', r'{"X\n":"a"}',
])
def test_invalid_webhook_headers(headers):
    with pytest.raises(ValueError):
        Notify(webhook_headers_json=headers)


def test_notification_defaults_and_template():
    assert Notify().webhook_url == ""
    settings = Notify(webhook_url=" https://example.com ", webhook_body_template=' {"data":[]} ')
    assert settings.webhook_url == "https://example.com"
    assert settings.webhook_body_template == '{"data":[]}'
    for invalid in ("[1]", "null", "{", '"string"', '{"n":NaN}', '{"n":1e999}', '{"n":Infinity}'):
        with pytest.raises(ValueError):
            Notify(webhook_body_template=invalid)


def test_retired_db_pacing_warning_once_per_key_set(services, caplog):
    _warn_legacy.cache_clear()
    for payload in (
        '{"backfill_min_gap_s":45}',
        '{"backfill_min_gap_s":45,"backfill_jitter_s":30}',
    ):
        with services.db.transaction() as conn:
            set_meta(conn, "pacing_overrides", payload)
        for _ in range(2):
            assert services.effective_pacing() == services.config.pacing
    warnings = [msg for name, level, msg in caplog.record_tuples if name == "podhub.config" and level == logging.WARNING]
    assert len(warnings) == 2
    assert "(backfill_min_gap_s)" in warnings[0]
    assert "(backfill_jitter_s, backfill_min_gap_s)" in warnings[1]


def test_pacing_migration_and_static_rejection(tmp_path, monkeypatch, services):
    assert Pacing().model_dump() == {
        "min_download_gap_s": 120, "backfill_daily_cap": 30, "daily_download_cap": 0,
        "default_check_interval_s": 1800, "playlist_check_interval_s": 3600,
    }
    path = tmp_path / "legacy.toml"
    path.write_text("[pacing]\nmin_launch_gap_s=17\nmax_concurrent_downloads=3\nlaunch_jitter_s=10\n")
    with pytest.raises(ValueError, match="Retired pacing setting.*min_download_gap_s"):
        load_config(path)
    path.write_text("[pacing]\nbackfill_min_gap_s=45\n")
    with pytest.raises(ValueError, match="backfill_min_gap_s"):
        load_config(path)
    path.write_text("[pacing]\nmin_download_gap_s=12\n")
    assert load_config(path).pacing.min_download_gap_s == 12
    for env_name in ("PODHUB_MIN_LAUNCH_GAP_S", "PODHUB_PACING__BACKFILL_JITTER_S"):
        monkeypatch.setenv(env_name, "23")
        with pytest.raises(ValueError, match=env_name):
            load_config(path)
        monkeypatch.delenv(env_name)
    path.write_text("[pacing]\nunknown=1")
    with pytest.raises(ValueError, match="unknown"):
        load_config(path)
    with services.db.transaction() as conn:
        set_meta(conn, "pacing_overrides", '{"min_launch_gap_s":7,"backfill_min_gap_s":1,"backfill_jitter_s":5}')
    assert services.effective_pacing().min_download_gap_s == 7
    with services.db.transaction() as conn:
        set_meta(conn, "pacing_overrides", '{"unknown":42}')
    with pytest.raises(ValueError, match="unknown"):
        services.effective_pacing()
