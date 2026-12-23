"""Verify the credentials required by Fase 0.1 without sending anything.

Usage:
    python scripts/check_credentials.py

What it does:
- Validates the local secrets in .env (format only, values are never printed).
- Reads one comment thread from YouTube with the API key (read-only, 1 quota unit).
- Calls Gemini with a 1-word prompt until one model answers (free tier, $0).
- Logs into Gmail over STARTTLS and quits without sending any email.

It is a manual, offline-safe check: it is not part of the test suite and never
runs during `pytest`.
"""

from __future__ import annotations

import json
import smtplib
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.fernet import Fernet  # noqa: E402

from app.config import Settings, get_settings  # noqa: E402

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
TIMEOUT_SECONDS = 30


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


def check_local(settings: Settings) -> list[Result]:
    """Validate the non-network credentials held in .env."""
    results: list[Result] = []

    def add(name: str, ok: bool, detail: str) -> None:
        results.append(Result(name, ok, detail))

    add("FREE_TIER_ONLY", settings.free_tier_only, "true" if settings.free_tier_only else "false")
    add(
        "GOOGLE_CLIENT_ID",
        bool(settings.google_client_id),
        "set" if settings.google_client_id else "missing",
    )
    add(
        "GOOGLE_CLIENT_SECRET",
        bool(settings.google_client_secret),
        "set" if settings.google_client_secret else "missing",
    )
    add(
        "YOUTUBE_CHANNEL_ID",
        settings.youtube_channel_id.startswith("UC") and len(settings.youtube_channel_id) == 24,
        "looks like UC… id" if settings.youtube_channel_id else "missing",
    )
    add(
        "YOUTUBE_API_KEY",
        bool(settings.youtube_api_key),
        "set" if settings.youtube_api_key else "missing",
    )
    add("EMAIL_TO", "@" in settings.email_to, "set" if settings.email_to else "missing")
    add(
        "GMAIL_USER",
        "@" in settings.gmail_user,
        settings.gmail_user.split("@")[-1] if "@" in settings.gmail_user else "missing",
    )
    add(
        "GMAIL_APP_PASSWORD",
        len(settings.gmail_app_password.replace(" ", "")) == 16,
        "16 chars" if len(settings.gmail_app_password.replace(" ", "")) == 16 else "not 16 chars",
    )
    try:
        Fernet(settings.fernet_key.encode())
        add("FERNET_KEY", True, "valid Fernet key")
    except Exception as exc:  # noqa: BLE001 - report any format problem
        add("FERNET_KEY", False, f"invalid: {type(exc).__name__}")
    add("HMAC_SECRET", len(settings.hmac_secret) >= 32, f"{len(settings.hmac_secret)} chars")
    session_len = len(settings.session_secret)
    add("SESSION_SECRET", session_len >= 32, f"{session_len} chars")
    admin_len = len(settings.admin_password)
    add("ADMIN_PASSWORD", admin_len >= 12, f"{admin_len} chars")
    return results


def _gemini_request(url: str, api_key: str, body: dict[str, object]) -> tuple[int, dict]:
    payload = json.dumps(body).encode()
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def check_gemini(settings: Settings) -> list[Result]:
    """Minimal generateContent calls, one per model until one answers: $0."""
    body = {
        "contents": [{"parts": [{"text": "ping"}]}],
        "generationConfig": {"maxOutputTokens": 8, "temperature": 0},
    }
    failures: list[str] = []
    found_404 = False
    for model in settings.gemini_models:
        url = GEMINI_ENDPOINT.format(model=model)
        try:
            status, data = _gemini_request(url, settings.gemini_api_key, body)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            failures.append(f"{model}: network error {exc}")
            continue
        if status == 200:
            detail = f"model {model} answered"
            if failures:
                detail += f" (after: {'; '.join(failures)})"
            return [Result("Gemini", True, detail)]
        if status == 404:
            found_404 = True
        message = str(data.get("error", {}).get("message", ""))[:80]
        failures.append(f"{model}: HTTP {status} {message}".strip())

    detail = "; ".join(failures)
    if found_404:
        available = _list_gemini_models(settings.gemini_api_key)
        if available:
            detail += f" | available: {', '.join(available[:6])}"
    return [Result("Gemini", False, detail)]


def _list_gemini_models(api_key: str) -> list[str]:
    request = urllib.request.Request(GEMINI_MODELS_URL, headers={"x-goog-api-key": api_key})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, urllib.error.HTTPError):
        return []
    names = [m["name"].removeprefix("models/") for m in data.get("models", [])]
    return [n for n in names if "generateContent" in str(n) and "flash" in n]


def check_youtube(settings: Settings) -> list[Result]:
    """One read-only commentThreads.list call (1 quota unit, no OAuth, $0)."""
    params = urlencode(
        {
            "part": "id",
            "allThreadsRelatedToChannelId": settings.youtube_channel_id,
            "maxResults": "1",
            "key": settings.youtube_api_key,
        }
    )
    url = f"https://youtube.googleapis.com/youtube/v3/commentThreads?{params}"
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:
            status, data = response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        status, data = exc.code, json.loads(exc.read().decode() or "{}")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return [Result("YouTube API key", False, f"network error: {exc}")]

    if status == 200:
        count = len(data.get("items", []))
        return [Result("YouTube API key", True, f"read {count} comment thread(s)")]

    errors = data.get("error", {}).get("errors") or [{}]
    reason = str(errors[0].get("reason", ""))
    message = str(data.get("error", {}).get("message", ""))[:120]
    return [Result("YouTube API key", False, f"HTTP {status}: {reason or message}")]


def check_gmail(settings: Settings) -> list[Result]:
    """STARTTLS + LOGIN + QUIT. No message is composed or sent."""
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(settings.gmail_user, settings.gmail_app_password)
    except smtplib.SMTPAuthenticationError:
        return [Result("Gmail SMTP", False, "auth failed: check 2FA + App Password")]
    except (smtplib.SMTPException, OSError) as exc:
        return [Result("Gmail SMTP", False, f"{type(exc).__name__}: {exc}")]
    return [Result("Gmail SMTP", True, f"logged in as {settings.gmail_user}")]


def main() -> int:
    settings = get_settings()
    results = check_local(settings)

    network_checks = [
        lambda: check_youtube(settings),
        lambda: check_gemini(settings),
        lambda: check_gmail(settings),
    ]
    if all(r.ok for r in results):
        for run in network_checks:
            results.extend(run())
    else:
        results.append(Result("Network checks", False, "skipped: fix local secrets first"))

    for result in results:
        status = "OK  " if result.ok else "FAIL"
        print(f"[{status}] {result.name:20} {result.detail}")

    failed = [r.name for r in results if not r.ok]
    if failed:
        print(f"\n{len(failed)} check(s) failed: {', '.join(failed)}")
        return 1
    print("\nAll credential checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
