import pytest

from app.policy import Action, GateInput, GateRules, decide
from app.schemas import Intent

KNOWN = frozenset({"svc-web", "pf-1"})
RULES = GateRules(handoff_score=50, max_ai_replies=4)


def gate(**overrides):
    base = dict(intent=Intent.question, interest_score=30, ai_reply_count=0, reply="Happy to help.",
                makes_commitment=False, claims_used=("svc-web",), known_claim_ids=KNOWN, approval_mode="auto",
                channel_open=True)
    base.update(overrides)
    return decide(GateInput(**base), RULES)


@pytest.mark.parametrize("intent", [Intent.unsubscribe, Intent.not_interested])
def test_stop_intents_stop_even_in_auto(intent):
    assert gate(intent=intent, interest_score=90).action == Action.STOP


@pytest.mark.parametrize("intent", [Intent.price_or_budget, Intent.wants_call, Intent.asks_if_bot])
def test_handoff_intents(intent):
    assert gate(intent=intent).action == Action.HANDOFF


def test_score_at_threshold_hands_off():
    assert gate(interest_score=50).action == Action.HANDOFF
    assert gate(interest_score=49).action == Action.SEND


def test_reply_cap_hands_off():
    assert gate(ai_reply_count=4).action == Action.HANDOFF
    assert gate(ai_reply_count=3).action == Action.SEND


def test_out_of_office_and_empty_reply_wait():
    assert gate(intent=Intent.out_of_office).action == Action.WAIT
    assert gate(reply="   ").action == Action.WAIT


def test_closed_whatsapp_window_hands_off():
    assert gate(channel_open=False).action == Action.HANDOFF


def test_commitment_or_unknown_claim_forces_draft_in_auto():
    assert gate(makes_commitment=True).action == Action.DRAFT
    assert gate(claims_used=("made-up",)).action == Action.DRAFT


def test_manual_mode_drafts():
    assert gate(approval_mode="manual").action == Action.DRAFT
