from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from podhub.config import Notify

log = logging.getLogger(__name__)

# HTTPX normally logs the entire request URL at INFO. Silence only webhook requests.
_sending = ContextVar("sending_webhook", default=False)
logging.getLogger("httpx").addFilter(lambda record: not _sending.get())


@dataclass(frozen=True)
class Transition:
    key: str
    state: str
    category: str | None
    reason: str | None
    subject: str | None = None
    detail: str | None = None


def is_problem(event: Transition) -> bool:
    return event.state != "closed"


def format_notification(event: Transition) -> tuple[str, str]:
    kind = event.key.partition(":")[0]
    message = event.reason or event.category or event.state
    if kind == "test":
        return "Pod Hub · Test notification", event.reason or "Test notification from Pod Hub."
    if kind == "cookie":
        return f"Pod Hub · Cookie expired ({event.subject or event.key})", message
    if kind in ("video", "source"):
        subject = event.subject or event.key
        if kind == "video" and event.detail:
            subject += f" ({event.detail})"
        error = ": ".join(part for part in (event.category, event.reason) if part)
        title = "Download failed" if kind == "video" else "Source sync failed"
        return f"Pod Hub · {title}", f"{subject} — {error}" if error else subject
    title = {"local": "Local health error", "global": "Rate limit triggered"}.get(kind, event.key)
    return f"Pod Hub · {title}", message


def render_payload(event: Transition, template: str = "") -> dict[str, Any]:
    title, message = format_notification(event)
    if not template.strip():
        return {"title": title, "message": message}
    fields = {"title": title, "message": message, "event": event.key, "category": event.category or ""}

    def render(value: Any) -> Any:
        if isinstance(value, str):
            return re.sub(r"{{(title|message|event|category)}}", lambda m: fields[m[1]], value)
        if isinstance(value, list):
            return [render(item) for item in value]
        if isinstance(value, dict):
            return {key: render(item) for key, item in value.items()}
        return value

    return render(json.loads(template))


def build_headers(headers_json: str) -> dict[str, str]:
    headers = json.loads(headers_json or "{}")
    if not any(key.lower() == "content-type" for key in headers):
        headers["Content-Type"] = "application/json; charset=utf-8"
    return headers


class Notifier:
    def __init__(self, settings: Notify | Callable[[], Notify]):
        self.settings_provider = settings if callable(settings) else lambda: settings

    @staticmethod
    async def _post(client: httpx.AsyncClient, settings: Notify, event: Transition) -> tuple[bool, str]:
        token = _sending.set(True)
        try:
            payload = render_payload(event, settings.webhook_body_template)
            response = await client.post(
                settings.webhook_url, headers=build_headers(settings.webhook_headers_json),
                content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            if not 200 <= response.status_code < 300:
                return False, f"Failed: HTTP {response.status_code}"
            return True, f"Sent (HTTP {response.status_code})"
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, RecursionError) as exc:
            # Exception text can contain raw headers, credentials or URL paths.
            return False, f"Failed: {type(exc).__name__}"
        finally:
            _sending.reset(token)

    async def send(self, events: list[Transition]) -> None:
        problems = [event for event in events if is_problem(event)]
        if not problems:
            return
        settings = self.settings_provider()
        if not settings.webhook_url:
            return
        async with httpx.AsyncClient(timeout=10) as client:
            for event in problems:
                ok, result = await self._post(client, settings, event)
                if not ok:
                    log.warning("Webhook delivery failed for %s (%s)", event.key, result)

    async def send_test(self) -> tuple[bool, str]:
        settings = self.settings_provider()
        if not settings.webhook_url:
            return False, "Webhook URL is not configured."
        async with httpx.AsyncClient(timeout=10) as client:
            return await self._post(client, settings, Transition("test", "test", None, None))
