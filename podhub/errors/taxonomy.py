from __future__ import annotations

import re
from dataclasses import dataclass

from podhub.domain.enums import Category, Confidence, Scope
from podhub.ytdlp.runner import RunResult
from podhub.ytdlp.shim import version_parts

APOSTROPHES = str.maketrans("’‘", "''")
INCOMPLETE_READ = re.compile(r"\d+ bytes read,\s*\d+ more expected")
COOKIE_ERRORS = (
    "cookies are no longer valid", "cookies have expired", "cookies are invalid", "cookies have likely been rotated",
    "cookie file must be in netscape",
)


@dataclass(frozen=True)
class Classification:
    category: Category
    scope: Scope
    confidence: Confidence
    retryable: bool
    reason: str


HTTP_429 = re.compile(r"\bhttp(?:/\d(?:\.\d)?)?(?: error| status)?[: ]+429\b", re.I)
RATE_MARKERS = ("not a bot", "not a robot", "captcha challenge", "rate-limited", "too many requests")


def rate_limit_evidence(run: RunResult) -> str | None:
    lines = (run.error.get("msg") or "", run.gate.get("reason") or "", *run.warnings)
    if run.error.get("http_status") == 429 or any(HTTP_429.search(line) for line in lines):
        return "explicit_http_429"
    if any(marker in line.lower() for line in lines for marker in RATE_MARKERS):
        return "bot_or_rate_limit_marker"
    return None


def has_explicit_429(run: RunResult) -> bool:
    return rate_limit_evidence(run) == "explicit_http_429"


def has_cookie_invalidation(run: RunResult) -> bool:
    for line in (run.error.get("msg") or "", *run.warnings):
        normalized = line.translate(APOSTROPHES).lower()
        if any(marker in normalized for marker in COOKIE_ERRORS):
            return True
    return False


def cookie_failure() -> Classification:
    return Classification(Category.COOKIE_INVALID, Scope.COOKIE, Confidence.HIGH, True, "YouTube cookies are invalid")


def classify(run: RunResult, *, used_cookie: bool = False, minimum: str = "2025.01.01") -> Classification:
    gate_reason = run.gate.get("reason") if run.gate.get("action") else None
    reason = str(run.error.get("msg") or gate_reason or "Unclassified failure")
    message = reason.translate(APOSTROPHES).lower()
    status = run.error.get("http_status")
    exc = run.error.get("exc_class")
    phase = run.error.get("phase", run.phase)

    def rule(cat: Category, scope: Scope = Scope.VIDEO, confidence: Confidence = Confidence.HIGH,
             retry: bool = True) -> Classification:
        return Classification(cat, scope, confidence, retry, reason)

    if (run.exit_code in (137, -9) and exc != "WatchdogTimeout") or exc in ("PermissionError", "LocalResource"):
        return rule(Category.LOCAL_RESOURCE, Scope.LOCAL)
    if exc in ("ImportError", "ModuleNotFoundError", "ToolchainError") or any(
        text in message for text in ("ffmpeg not found", "ffprobe not found", "no supported javascript runtime")
    ):
        return rule(Category.TOOLCHAIN_BROKEN, Scope.LOCAL)
    if run.version and version_parts(run.version) < version_parts(minimum):
        reason = f"yt-dlp {run.version} is older than {minimum}"
        return rule(Category.TOOLCHAIN_BROKEN, Scope.LOCAL)
    if any(text in message for text in ("no space left", "permission denied", "read-only file system", "disk quota exceeded")):
        return rule(Category.LOCAL_RESOURCE, Scope.LOCAL)
    if rate_limit_evidence(run):
        return rule(Category.RATE_LIMIT_OR_BOT, Scope.GLOBAL)
    if exc == "GeoRestrictedError" or any(text in message for text in (
        "private video", "video is private", "not available in your country", "not available from your location",
        "not made this video available in your country", "geo-blocked",
    )):
        return rule(Category.SOFT_UNAVAILABLE, confidence=Confidence.MEDIUM)
    if run.gate.get("action") == "defer" or run.probe.get("live_status") in ("is_upcoming", "is_live", "post_live") or any(
        text in message for text in ("premieres in", "live event will begin", "live stream will begin", "live archive is processing")
    ):
        return rule(Category.NOT_READY)
    if exc == "CorruptedArtifact" or any(text in message for text in (
        "ffprobe could not", "duration mismatch", "smaller than 16 kib", "invalid audio duration", "no audio stream",
    )):
        return rule(Category.CORRUPTED_ARTIFACT)
    if phase == "download" and (status == 403 or "http error 403" in message):
        return rule(Category.DOWNLOAD_403)
    if any(text in message for text in (
        "video has been removed", "video was removed", "video has been deleted", "copyright", "account has been terminated",
        "account associated with this video has been terminated", "drm protected", "drm-protected",
        "live stream recording is not available", "this video is no longer available",
    )):
        return rule(Category.PERMANENT_UNAVAILABLE, retry=False)
    if used_cookie and has_cookie_invalidation(run):
        return cookie_failure()
    if any(text in message for text in (
        "members-only", "join this channel", "available to this channel's members", "available to youtube premium members",
        "confirm your age", "sign in", "login required", "authentication required",
    )):
        return rule(Category.AUTH_REQUIRED, retry=False)
    if any(text in message for text in ("this video is unavailable", "video unavailable", "video is unavailable")):
        return rule(Category.SOFT_UNAVAILABLE, confidence=Confidence.MEDIUM)
    if phase == "postprocess" and any(text in message for text in ("thumbnail", "metadata tag", "embed artwork")):
        return rule(Category.DEGRADABLE_POSTPROCESS, confidence=Confidence.MEDIUM, retry=False)
    if (isinstance(status, int) and status >= 500) or exc in (
        "WatchdogTimeout", "TimeoutError", "ConnectError", "RemoteProtocolError", "ConnectionResetError", "SSLError",
        "IncompleteRead", "ContentTooShortError",
    ) or any(text in message for text in (
        "timed out", "timeout", "connection reset", "temporary failure", "name resolution", "name or service not known",
        "certificate verify", "incomplete read",
        "fragment not found", "unable to download fragment", "tls", "http error 5",
    )) or INCOMPLETE_READ.search(message):
        return rule(Category.TRANSIENT_NETWORK, confidence=Confidence.HIGH if status or exc else Confidence.MEDIUM)
    if any(text in message for text in ("no video formats found", "requested format is not available")) and any(
        "http error 403" in warning.lower() for warning in run.warnings
    ):
        return rule(Category.DOWNLOAD_403, confidence=Confidence.MEDIUM)
    return rule(Category.UNCLASSIFIED, confidence=Confidence.LOW)
