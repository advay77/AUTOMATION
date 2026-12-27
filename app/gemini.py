"""Gemini over plain HTTPS, used for bulk work on the free tier.

Free tier content may be used by Google and read by reviewers, so email addresses and
phone numbers are removed from the text first. Calls are spaced out to stay under the
per-minute limit.
"""

from __future__ import annotations

import re
import threading
import time

import httpx

from app.config import get_settings

URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Contact details in page text (data parsing, not intent matching).
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"\+?\(?\d(?:[ ().-]{0,2}\d){8,14}")

_lock = threading.Lock()
_next_slot = 0.0


class GeminiError(RuntimeError):
    def __init__(self, message: str, *, stop: bool = False):
        super().__init__(message)
        self.stop = stop  # True: the next call would fail too (bad key, limit reached)


def redact(text: str) -> str:
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text))


def _wait_for_slot() -> None:
    global _next_slot
    gap = 60 / max(get_settings().gemini_requests_per_minute, 1)
    with _lock:
        now = time.monotonic()
        start = max(now, _next_slot)
        _next_slot = start + gap
    time.sleep(start - now)


def generate(*, system: str, user: str, json_schema: dict, max_tokens: int) -> tuple[str, int, int]:
    """Returns (json text, input tokens, output tokens)."""
    s = get_settings()
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": redact(user)}]}],
        "generationConfig": {"maxOutputTokens": max_tokens, "responseMimeType": "application/json",
                             "responseJsonSchema": json_schema},
    }
    for attempt in range(3):
        _wait_for_slot()
        try:
            resp = httpx.post(URL.format(model=s.gemini_model), json=payload, timeout=90,
                              headers={"x-goog-api-key": s.gemini_api_key})
        except httpx.HTTPError as exc:
            if attempt == 2:
                raise GeminiError("no connection") from exc
            continue
        if resp.status_code < 500:
            break
        time.sleep(2 * (attempt + 1))
    if resp.status_code == 429:
        raise GeminiError("free limit reached, will continue on a later run", stop=True)
    if resp.status_code != 200:
        try:
            reason = resp.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = "no details"
        raise GeminiError(f"error {resp.status_code}: {reason[:160]}", stop=resp.status_code < 500)

    data = resp.json()
    usage = data.get("usageMetadata", {})
    tokens_in = usage.get("promptTokenCount", 0)
    tokens_out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiError("the request was blocked")
    finish = candidates[0].get("finishReason")
    if finish != "STOP":
        raise GeminiError(f"stopped early ({finish})")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts if not p.get("thought")), tokens_in, tokens_out
