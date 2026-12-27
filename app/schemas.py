"""Typed outputs for every model call. Code branches on these fields only."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class SearchQueries(BaseModel):
    queries: list[str] = Field(description="Google search queries that surface likely clients")


class FitScore(BaseModel):
    business_name: str = Field(description="The real name only, without page titles, slogans or the city. "
                                           "Empty if the text does not show it")
    business_type: str = Field(description="One or two plain words in the singular, such as Dentist or Restaurant")
    fit_score: int = Field(description="0 to 100: how likely this business needs and can pay for the services")
    reasons: list[str] = Field(description="Short reasons for the score")
    personal_hook: str = Field(description="One specific, checkable observation from their website or listing")
    disqualify: bool = Field(description="True for directories, marketplaces, big brands, or non-businesses")


class EmailDraft(BaseModel):
    subject: str = Field(description="Under 60 characters, no clickbait")
    body: str = Field(description="Under 120 words, plain text, no prices, no signature or opt-out line")
    followup_1: str = Field(description="Short follow-up body for a few days later")
    followup_2: str = Field(description="Final short follow-up body")
    claims_used: list[str] = Field(description="Facts sheet ids the email relies on")


class Intent(str, Enum):
    interested = "interested"
    question = "question"
    objection = "objection"
    price_or_budget = "price_or_budget"
    wants_call = "wants_call"
    asks_if_bot = "asks_if_bot"
    not_interested = "not_interested"
    unsubscribe = "unsubscribe"
    out_of_office = "out_of_office"
    other = "other"


class ConversationTurn(BaseModel):
    intent: Intent
    interest_score: int = Field(description="0 to 100: how close this lead is to buying")
    score_reason: str
    reply: str = Field(description="The reply to send; empty string when no reply should be sent")
    makes_commitment: bool = Field(
        description="True if the reply states a price, timeline, guarantee, or anything not in the facts sheet"
    )
    claims_used: list[str] = Field(description="Facts sheet ids the reply relies on")
    summary_for_owner: str = Field(description="Three short lines: who they are, what they want, what to say next")
