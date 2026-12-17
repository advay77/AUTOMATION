"""Claude calls with structured output and a cost log.

Uses Claude Haiku 5.5 by default (cheapest current model). Every call returns a
validated Pydantic object and is logged to `llm_calls` with its rupee cost.
"""

from __future__ import annotations

import logging
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from app import db
from app.config import get_settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_client: anthropic.Anthropic | None = None


class LLMError(RuntimeError):
    pass


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY; retries 429/5xx twice by default
    return _client


def cost_inr(input_tokens: int, output_tokens: int) -> float:
    s = get_settings()
    usd = input_tokens / 1e6 * s.price_in_per_mtok + output_tokens / 1e6 * s.price_out_per_mtok
    return round(usd * s.usd_to_inr, 4)


def parse(*, schema: type[T], system: str, user: str, workflow: str, model: str | None = None,
          lead_id: int | None = None, max_tokens: int = 4000) -> T:
    s = get_settings()
    model = model or s.bulk_model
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
        raise LLMError(f"rate limited: {exc}") from exc
    except anthropic.APIStatusError as exc:
        raise LLMError(f"API error {exc.status_code}: {exc}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError(f"connection error: {exc}") from exc

    usage = response.usage
    with db.connect() as conn:
        db.log_llm_call(
            conn,
            workflow=workflow,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_inr=cost_inr(usage.input_tokens, usage.output_tokens),
            lead_id=lead_id,
        )

    if response.stop_reason == "refusal":
        raise LLMError("model declined the request")
    if response.stop_reason == "max_tokens":
        raise LLMError("output cut off at max_tokens")
    parsed = response.parsed_output
    if parsed is None:
        raise LLMError("no structured output returned")
    return parsed
