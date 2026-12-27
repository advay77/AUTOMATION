"""AI calls with structured output and a cost log.

Gemini's free tier does the bulk work and Claude Haiku 5.5 handles replies, unless
.env says otherwise. Every call returns a validated Pydantic object and is logged to
`llm_calls` with its rupee cost.
"""

from __future__ import annotations

import logging
import os
from typing import TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from app import activity, db, gemini
from app.config import get_settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_client: anthropic.Anthropic | None = None


class LLMError(RuntimeError):
    pass


class LLMUnavailable(LLMError):
    """The next call would fail too (limit reached, bad key), so stop this batch."""


class LLMNotConfigured(LLMUnavailable):
    pass


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        # Retries 429/5xx twice by default. None lets the SDK find its own credentials.
        _client = anthropic.Anthropic(api_key=get_settings().anthropic_api_key or None)
    return _client


def configured(provider: str) -> bool:
    s = get_settings()
    if provider == "gemini":
        return bool(s.gemini_api_key)
    return bool(s.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def cost_inr(input_tokens: int, output_tokens: int, *, chat: bool = False, provider: str = "claude") -> float:
    s = get_settings()
    if provider == "gemini":
        price_in, price_out = s.gemini_price_in_per_mtok, s.gemini_price_out_per_mtok
    elif chat:
        price_in, price_out = s.chat_price_in_per_mtok, s.chat_price_out_per_mtok
    else:
        price_in, price_out = s.price_in_per_mtok, s.price_out_per_mtok
    usd = input_tokens / 1e6 * price_in + output_tokens / 1e6 * price_out
    return round(usd * s.usd_to_inr, 4)


def _record_failure(provider: str, reason: str) -> None:
    activity.api_call(provider, "message", ok=False)
    activity.event("system", f"{provider.capitalize()} call failed: {reason}", "warn")


def parse(*, schema: type[T], system: str, user: str, workflow: str, lead_id: int | None = None,
          max_tokens: int = 4000) -> T:
    """One typed answer from the AI chosen for this kind of work (see BULK_PROVIDER, CHAT_PROVIDER)."""
    s = get_settings()
    chat = workflow == "conversation"
    provider = s.chat_provider if chat else s.bulk_provider
    if not configured(provider):
        raise LLMNotConfigured(f"{provider.capitalize()} has no API key in .env")
    call = _parse_gemini if provider == "gemini" else _parse_claude
    return call(schema=schema, system=system, user=user, workflow=workflow, lead_id=lead_id,
                max_tokens=max_tokens, chat=chat)


def _log_usage(provider: str, model: str, workflow: str, lead_id: int | None, tokens_in: int, tokens_out: int,
               chat: bool) -> None:
    with db.connect() as conn:
        db.log_llm_call(conn, workflow=workflow, model=model, input_tokens=tokens_in, output_tokens=tokens_out,
                        cost_inr=cost_inr(tokens_in, tokens_out, chat=chat, provider=provider), lead_id=lead_id)


def _parse_gemini(*, schema: type[T], system: str, user: str, workflow: str, lead_id: int | None,
                  max_tokens: int, chat: bool) -> T:
    try:
        text, tokens_in, tokens_out = gemini.generate(system=system, user=user, max_tokens=max_tokens,
                                                      json_schema=schema.model_json_schema())
    except gemini.GeminiError as exc:
        _record_failure("gemini", str(exc))
        raise (LLMUnavailable if exc.stop else LLMError)(f"Gemini {exc}") from exc
    _log_usage("gemini", get_settings().gemini_model, workflow, lead_id, tokens_in, tokens_out, chat)
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        raise LLMError("Gemini answer did not match the expected fields") from exc


def _parse_claude(*, schema: type[T], system: str, user: str, workflow: str, lead_id: int | None,
                  max_tokens: int, chat: bool) -> T:
    s = get_settings()
    model = s.chat_model if chat else s.bulk_model
    try:
        response = client().messages.parse(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            output_config={"effort": s.llm_effort},
        )
    except anthropic.RateLimitError as exc:
        _record_failure("claude", "rate limited")
        raise LLMUnavailable(f"rate limited: {exc}") from exc
    except anthropic.APIStatusError as exc:
        _record_failure("claude", f"error {exc.status_code}")
        raise LLMError(f"API error {exc.status_code}: {exc}") from exc
    except anthropic.APIConnectionError as exc:
        _record_failure("claude", "no connection")
        raise LLMError(f"connection error: {exc}") from exc

    _log_usage("claude", model, workflow, lead_id, response.usage.input_tokens, response.usage.output_tokens, chat)
    if response.stop_reason == "refusal":
        raise LLMError("model declined the request")
    if response.stop_reason == "max_tokens":
        raise LLMError("output cut off at max_tokens")
    parsed = response.parsed_output
    if parsed is None:
        raise LLMError("no structured output returned")
    return parsed
