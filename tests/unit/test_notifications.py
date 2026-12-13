import json
import logging

import httpx
import pytest

from podhub.config import Notify
from podhub.core.notifications import Notifier, Transition, build_headers, format_notification, render_payload


@pytest.mark.parametrize("key, title, message", [
    ("local", "Local health error", "reason"),
    ("global", "Rate limit triggered", "reason"),
    ("cookie:7", "Cookie expired (Name)", "reason"),
    ("video:1", "Download failed", "Name (Channel) — code: reason"),
    ("source:3", "Source sync failed", "Name — code: reason"),
])
def test_problem_payload(key, title, message):
    event = Transition(key, "open", "code", "reason", "Name", "Channel")
    assert render_payload(event) == {"title": f"Pod Hub · {title}", "message": message}


def test_safe_nested_template():
    reason = '中文 "quoted"\n\\ {{title}}'
    event = Transition("source:1", "failed", None, reason, "Channel")
    payload = render_payload(event, '{"{{title}}":[null,42,true,{"text":"{{message}}","id":"{{event}}/{{category}}"}]}')
    assert payload == {"{{title}}": [None, 42, True, {"text": f"Channel — {reason}", "id": "source:1/"}]}
    assert format_notification(Transition("video:42", "failed", None, None))[1] == "video:42"
    assert build_headers('{"content-TYPE":"application/custom"}') == {"content-TYPE": "application/custom"}


async def test_live_delivery_and_safe_errors(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    requests = []
    settings = Notify()
    notifier = Notifier(lambda: settings)
    assert await notifier.send_test() == (False, "Webhook URL is not configured.")

    async def handle(self, request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200)
        if len(requests) == 2:
            return httpx.Response(403)
        raise httpx.ConnectError("secret-header https://example.org/private?token=private")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    settings = Notify(webhook_url="https://example.org/private?token=private",
                      webhook_headers_json='{"X-Key":"secret-header"}')
    event = Transition("local", "open", None, "中文")
    await notifier.send([Transition("global", "closed", None, None), event])
    assert len(requests) == 1
    assert requests[0].headers["content-type"] == "application/json; charset=utf-8"
    assert requests[0].headers["x-key"] == "secret-header"
    assert "中文".encode() in requests[0].content
    assert json.loads(requests[0].content) == render_payload(event)
    assert await notifier.send_test() == (False, "Failed: HTTP 403")
    ok, result = await notifier.send_test()
    assert not ok and result.startswith("Failed:")
    await notifier.send([event])
    assert "Webhook delivery failed" in caplog.text
    for secret in ("private", "secret-header", "example.org"):
        assert secret not in caplog.text + result
