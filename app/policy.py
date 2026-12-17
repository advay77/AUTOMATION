"""The policy gate: one pure function decides what happens after each inbound message.

Rules are checked in order and the first match wins. Rules 1 to 4 apply in auto
mode too, so the AI cannot talk past a stop, a price question or the reply cap.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.schemas import Intent

STOP_INTENTS = {Intent.unsubscribe, Intent.not_interested}
HANDOFF_INTENTS = {Intent.price_or_budget, Intent.wants_call, Intent.asks_if_bot}


class Action(str, Enum):
    STOP = "stop"                  # suppress forever, send nothing
    HANDOFF = "handoff"            # alert the owner, AI stops replying
    WAIT = "wait"                  # do nothing (out of office, empty reply)
    DRAFT = "draft"                # queue the reply for owner approval
    SEND = "send"                  # send the reply now


@dataclass(frozen=True)
class GateInput:
    intent: Intent
    interest_score: int
    ai_reply_count: int
    reply: str
    makes_commitment: bool
    claims_used: tuple[str, ...]
    known_claim_ids: frozenset[str]
    approval_mode: str             # "manual" | "auto"
    channel_open: bool = True      # WhatsApp: inside the 24-hour window


@dataclass(frozen=True)
class GateRules:
    handoff_score: int = 50
    max_ai_replies: int = 4


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


def decide(inp: GateInput, rules: GateRules) -> Decision:
    if inp.intent in STOP_INTENTS:
        return Decision(Action.STOP, f"intent {inp.intent.value}")
    if inp.intent in HANDOFF_INTENTS:
        return Decision(Action.HANDOFF, f"intent {inp.intent.value}")
    if inp.interest_score >= rules.handoff_score:
        return Decision(Action.HANDOFF, f"interest {inp.interest_score} >= {rules.handoff_score}")
    if inp.ai_reply_count >= rules.max_ai_replies:
        return Decision(Action.HANDOFF, f"AI already sent {inp.ai_reply_count} replies")
    if inp.intent == Intent.out_of_office or not inp.reply.strip():
        return Decision(Action.WAIT, "nothing to send")
    if not inp.channel_open:
        return Decision(Action.HANDOFF, "WhatsApp 24-hour window closed")
    unknown = [c for c in inp.claims_used if c not in inp.known_claim_ids]
    if inp.makes_commitment or unknown:
        why = "reply makes a commitment" if inp.makes_commitment else f"unknown claims {unknown}"
        return Decision(Action.DRAFT, why)
    if inp.approval_mode == "auto":
        return Decision(Action.SEND, "auto mode")
    return Decision(Action.DRAFT, "manual mode")
