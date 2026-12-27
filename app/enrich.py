"""Enrichment: read the lead's website and find a public business email.

Free first: mailto links and addresses printed on the homepage and contact page.
Hunter (50 free credits a month) is used only when that finds nothing and a key is set.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from app import activity, db
from app.config import get_settings
from app.discovery import FREE_MAIL_DOMAINS

log = logging.getLogger(__name__)

# Parses the email address format out of page text (data parsing, not intent matching).
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CONTACT_PATHS = ("/contact", "/contact-us", "/about")
BAD_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
MAX_BYTES = 600_000
USER_AGENT = "Mozilla/5.0 (compatible; lead-finder/1.0)"


def fetch(url: str) -> str | None:
    try:
        with httpx.Client(follow_redirects=True, timeout=12, headers={"User-Agent": USER_AGENT}) as http:
            resp = http.get(url)
        ok = resp.status_code == 200 and "html" in resp.headers.get("content-type", "")
        activity.api_call("websites", "page", ok=ok)
        if not ok:
            return None
        return resp.text[:MAX_BYTES]
    except httpx.HTTPError:
        activity.api_call("websites", "page", ok=False)
        return None


def extract_emails(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    found: list[str] = []
    for a in soup.select('a[href^="mailto:"]'):
        address = a["href"][7:].split("?", 1)[0].strip()
        if address:
            found.append(address)
    found.extend(EMAIL_PATTERN.findall(soup.get_text(" ")))
    clean: list[str] = []
    for email in found:
        email = email.strip().strip(".").lower()
        if email.endswith(BAD_SUFFIXES) or email in clean:
            continue
        clean.append(email)
    return clean


def page_text(html: str, limit: int = 5000) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    text = " ".join(soup.get_text(" ").split())
    return f"{title}\n{text}"[:limit]


def pick_email(emails: list[str], domain: str | None) -> str | None:
    """Prefer an address on the business's own domain, then any non-free address, then any."""
    if not emails:
        return None
    if domain:
        own = [e for e in emails if e.endswith("@" + domain) or e.endswith("." + domain)]
        if own:
            return own[0]
    business = [e for e in emails if e.split("@", 1)[1] not in FREE_MAIL_DOMAINS]
    return (business or emails)[0]


def hunter_lookup(domain: str) -> str | None:
    key = get_settings().hunter_api_key
    if not key or not domain:
        return None
    try:
        resp = httpx.get("https://api.hunter.io/v2/domain-search",
                         params={"domain": domain, "api_key": key, "limit": 5}, timeout=20)
        resp.raise_for_status()
        emails = resp.json().get("data", {}).get("emails", [])
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("hunter failed for %s: %s", domain, exc)
        activity.api_call("hunter", "lookup", ok=False)
        return None
    activity.api_call("hunter", "lookup")
    ranked = sorted(emails, key=lambda e: e.get("confidence", 0), reverse=True)
    return ranked[0]["value"].lower() if ranked else None


def enrich_lead(lead: dict) -> tuple[str | None, str | None, str]:
    """Returns (email, email_source, site_text)."""
    website = lead.get("website")
    if website and "://" not in website:
        website = "https://" + website
    texts, emails = [], []
    if website:
        home = fetch(website)
        if home:
            texts.append(page_text(home))
            emails.extend(extract_emails(home))
        if not emails:
            for path in CONTACT_PATHS:
                html = fetch(urljoin(website, path))
                if html:
                    emails.extend(extract_emails(html))
                    if emails:
                        break
    email = pick_email(emails, lead.get("domain"))
    source = "website" if email else None
    if not email:
        email = hunter_lookup(lead.get("domain") or "")
        source = "hunter" if email else None
    return email, source, "\n".join(texts)[:6000]


def run_enrich() -> int:
    s = get_settings()
    with db.connect() as conn:
        leads = [dict(r) for r in conn.execute(
            "SELECT * FROM leads WHERE state = ? ORDER BY id LIMIT ?", (db.NEW, s.enrich_batch))]
    done = 0
    for i, lead in enumerate(leads, start=1):
        name = lead["business_name"] or lead["domain"]
        activity.doing("enrich", f"Looking for the email of {name}", i, len(leads))
        with db.connect() as conn:
            has_contact = conn.execute("SELECT email FROM contacts WHERE lead_id = ? AND email IS NOT NULL",
                                       (lead["id"],)).fetchone()
        email, source, text = (has_contact["email"], "listing", "") if has_contact else (None, None, "")
        if not has_contact or lead.get("website"):
            found_email, found_source, text = enrich_lead(lead)
            if not email:
                email, source = found_email, found_source
        with db.connect() as conn:
            if text:
                conn.execute("UPDATE leads SET site_text = ? WHERE id = ?", (text, lead["id"]))
            if email and db.is_suppressed(conn, email=email):
                email = None
            if email and not has_contact:
                if not db.add_contact_email(conn, lead["id"], email, source or "website"):
                    email = None  # already belongs to another lead
            db.set_lead_state(conn, lead["id"], db.ENRICHED if email else db.DEAD)
        activity.event("enrich", f"Found an email for {name}" if email else f"No usable email for {name}, skipped")
        done += 1
    log.info("enrich: processed %d leads", done)
    return done
