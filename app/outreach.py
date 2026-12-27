"""Scoring leads and drafting first emails (both on the cheap bulk model)."""

from __future__ import annotations

import logging
from pathlib import Path

from app import activity, db, llm, notify
from app.config import get_settings
from app.facts import get_facts
from app.schemas import EmailDraft, FitScore

log = logging.getLogger(__name__)


def _lead_brief(lead: dict) -> str:
    return (
        f"Business: {lead.get('business_name') or '-'}\n"
        f"Website: {lead.get('website') or '-'}\n"
        f"City: {lead.get('city') or '-'}\n"
        f"Category: {lead.get('category') or '-'}\n"
        f"Search snippet: {lead.get('snippet') or '-'}\n"
        f"Website text:\n{(lead.get('site_text') or '-')[:4000]}"
    )


def score_system(known_types: list[str] | None = None) -> str:
    types = f"For business_type, reuse one of these when it fits: {', '.join(known_types)}. " if known_types else ""
    return (
        "You judge whether a business is a good client for the freelancer in the facts sheet. "
        "Score 0-100 for how likely they need these services and can pay. Disqualify directories, "
        "marketplaces, news sites, government bodies, big brands and anything that is not one business. "
        "The personal hook must be a concrete detail from the given text; never invent one. "
        + types + "\n\nFacts sheet:\n" + get_facts().as_prompt_text()
    )


def run_scoring() -> int:
    s = get_settings()
    with db.connect() as conn:
        leads = [dict(r) for r in conn.execute(
            "SELECT * FROM leads WHERE state = ? ORDER BY id LIMIT ?", (db.ENRICHED, s.score_batch))]
        # OpenStreetMap leads start with a raw tag such as amenity=dentist, which is not a type
        known = [r["category"] for r in conn.execute(
            "SELECT category, COUNT(*) n FROM leads WHERE fit_score IS NOT NULL AND category NOT LIKE '%=%' "
            "GROUP BY category ORDER BY n DESC LIMIT 20")]
    system = score_system(known)
    done = 0
    for i, lead in enumerate(leads, start=1):
        name = lead["business_name"] or lead["domain"]
        activity.doing("score", f"Checking if {name} is a good client", i, len(leads))
        try:
            result = llm.parse(schema=FitScore, system=system, user=_lead_brief(lead),
                               workflow="score", lead_id=lead["id"], max_tokens=2000)
        except llm.LLMUnavailable as exc:
            log.warning("scoring stopped: %s", exc)
            break
        except llm.LLMError as exc:
            log.warning("score failed for lead %s: %s", lead["id"], exc)
            continue
        qualified = (not result.disqualify) and result.fit_score >= s.fit_threshold
        with db.connect() as conn:
            conn.execute(
                "UPDATE leads SET fit_score = ?, fit_reasons = ?, personal_hook = ?, "
                "business_name = COALESCE(NULLIF(?, ''), business_name), category = COALESCE(NULLIF(?, ''), category) "
                "WHERE id = ?",
                (result.fit_score, "; ".join(result.reasons), result.personal_hook, result.business_name.strip(),
                 result.business_type.strip().capitalize(), lead["id"]),
            )
            db.set_lead_state(conn, lead["id"], db.QUALIFIED if qualified else db.REJECTED)
        name = result.business_name.strip() or name
        activity.event("score", f"{name} scored {result.fit_score}/100, {'kept' if qualified else 'dropped'}",
                       "good" if qualified else "info")
        done += 1
    log.info("scoring: %d leads", done)
    return done


def draft_system() -> str:
    facts = get_facts()
    return (
        f"You write a first cold email from {facts.owner_name or 'the owner'} "
        f"({facts.business_name or 'a freelancer'}) to a small business. Rules: plain text, under 120 words, "
        "open with the personal hook, one clear benefit, one soft question as the call to action. "
        "Never state prices, timelines, discounts or guarantees. Only claim what the facts sheet says, and list "
        "the ids you used in claims_used. No signature, no opt-out line: those are added automatically. "
        "Follow-ups are short (under 60 words), polite, and add one new reason to reply.\n\nFacts sheet:\n"
        + facts.as_prompt_text()
    )


def email_footer(lead: dict) -> str:
    s = get_settings()
    facts = get_facts()
    lines = [f"{s.sender_name or facts.owner_name}", facts.business_name]
    if s.wa_display_number:
        lines.append(f"WhatsApp me: https://wa.me/{s.wa_display_number}?text=Hi%2C%20ref%20{lead['ref_code']}")
    lines.append("")
    lines.append("Not relevant? Reply \"stop\" and I won't email you again.")
    return "\n".join(line for line in lines if line is not None)


def run_drafting() -> int:
    s = get_settings()
    if not Path(s.facts_path).exists():
        # The sample sheet would make the AI claim things that are not true about the owner.
        log.warning("drafting skipped: %s is missing", s.facts_path)
        activity.event("write", "Not writing emails yet: facts.yaml with your real details is missing", "warn")
        return 0
    with db.connect() as conn:
        leads = [dict(r) for r in conn.execute(
            "SELECT * FROM leads WHERE state = ? ORDER BY fit_score DESC LIMIT ?", (db.QUALIFIED, s.draft_batch))]
        manual = db.get_setting(conn, "approval_mode") != "auto"
    system = draft_system()
    known = get_facts().claim_ids
    done = 0
    for i, lead in enumerate(leads, start=1):
        name = lead["business_name"] or lead["domain"]
        activity.doing("write", f"Writing an email to {name}", i, len(leads))
        user = _lead_brief(lead) + f"\n\nPersonal hook: {lead.get('personal_hook') or '-'}"
        try:
            draft = llm.parse(schema=EmailDraft, system=system, user=user, workflow="draft",
                              lead_id=lead["id"], max_tokens=3000)
        except llm.LLMUnavailable as exc:
            log.warning("drafting stopped: %s", exc)
            break
        except llm.LLMError as exc:
            log.warning("draft failed for lead %s: %s", lead["id"], exc)
            continue
        footer = email_footer(lead)
        unknown = [c for c in draft.claims_used if c not in known]
        needs_review = manual or bool(unknown)
        ts = db.now_iso()
        with db.connect() as conn:
            cur = conn.execute(
                """INSERT INTO messages(lead_id, channel, direction, kind, subject, body, status, created_at)
                   VALUES (?, 'email', 'out', 'first', ?, ?, ?, ?)""",
                (lead["id"], draft.subject, f"{draft.body.strip()}\n\n{footer}",
                 "pending_approval" if needs_review else "queued", ts),
            )
            first_id = cur.lastrowid
            for i, body in enumerate((draft.followup_1, draft.followup_2), start=1):
                conn.execute(
                    """INSERT INTO messages(lead_id, channel, direction, kind, subject, body, status, created_at)
                       VALUES (?, 'email', 'out', ?, ?, ?, 'held', ?)""",
                    (lead["id"], f"followup{i}", f"Re: {draft.subject}", f"{body.strip()}\n\n{footer}", ts),
                )
            db.set_lead_state(conn, lead["id"], db.DRAFTED if needs_review else db.READY)
        activity.event("write", f"Wrote an email to {name}, " + ("waiting for your OK" if needs_review else "ready to send"))
        if needs_review:
            note = f"Unknown claim ids: {unknown}" if unknown else ""
            notify.request_approval(first_id, title=f"First email to {lead.get('business_name') or lead.get('domain')}",
                                    note=note)
        done += 1
    log.info("drafting: %d emails", done)
    return done
