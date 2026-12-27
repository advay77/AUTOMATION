"""Lead discovery from free sources.

- Serper (Google results): 2,500 free queries. Haiku writes the queries from the facts sheet.
- OpenStreetMap Overpass API: free and legal to use; gives name, website, phone and
  sometimes email for local businesses in an area.

No Google Maps scraping and no LinkedIn: both break those sites' terms.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

import httpx

from app import activity, db, llm
from app.config import get_settings
from app.facts import get_facts
from app.schemas import SearchQueries

log = logging.getLogger(__name__)

FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com", "live.com",
    "rediffmail.com", "icloud.com", "proton.me", "protonmail.com", "aol.com",
})


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or None


def is_skipped(domain: str | None) -> bool:
    if not domain:
        return False
    skip = get_facts().skip_domains
    return any(domain == d or domain.endswith("." + d) for d in skip)


# ---------- Serper ----------

def generate_queries(n: int) -> list[str]:
    facts = get_facts()
    system = (
        "You write Google search queries that find small businesses likely to hire the freelancer "
        "described in the facts sheet. Prefer queries that surface the businesses' own websites, "
        "not directories or marketplaces. Vary city, niche and wording.\n\nFacts sheet:\n"
        + facts.as_prompt_text()
    )
    hints = "\n".join(f"- {h}" for h in facts.search_hints) or "- (none)"
    user = f"Write {n} distinct queries. Example directions from the owner:\n{hints}"
    result = llm.parse(schema=SearchQueries, system=system, user=user, workflow="discovery_queries",
                       max_tokens=2000)
    return [q.strip() for q in result.queries if q.strip()][:n]


def serper_search(query: str) -> list[dict]:
    s = get_settings()
    resp = httpx.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": s.serper_api_key, "Content-Type": "application/json"},
        json={"q": query, "gl": s.serper_country, "num": s.serper_results_per_query},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("organic", [])


def run_serper() -> int:
    s = get_settings()
    if not s.serper_api_key:
        log.info("serper: no API key, skipped")
        return 0
    added = 0
    activity.doing("find", "Thinking of Google searches to try")
    queries = generate_queries(s.serper_queries_per_run)
    for i, query in enumerate(queries, start=1):
        activity.doing("find", f"Searching Google for \"{query}\"", i, len(queries))
        cost = activity.serper_cost_inr()
        try:
            results = serper_search(query)
        except httpx.HTTPError as exc:
            log.warning("serper query failed %r: %s", query, exc)
            activity.api_call("serper", "search", ok=False)
            activity.event("find", f"Google search failed: \"{query}\"", "warn")
            continue
        activity.api_call("serper", "search", cost_inr=cost)
        before = added
        with db.connect() as conn:
            for item in results:
                link = item.get("link")
                domain = domain_of(link)
                if not domain or is_skipped(domain):
                    continue
                lead_id = db.insert_lead(
                    conn, source="serper", domain=domain, business_name=item.get("title"),
                    website=f"https://{domain}", snippet=item.get("snippet"),
                    raw_json=json.dumps({"query": query, **item})[:4000],
                )
                added += lead_id is not None
        activity.event("find", f"Searched Google for \"{query}\": {added - before} new businesses")
    log.info("serper: %d new leads", added)
    return added


# ---------- OpenStreetMap ----------

def overpass_query(area: str, key: str, value: str, limit: int) -> str:
    selector = f'["{key}"]' if value == "*" else f'["{key}"="{value}"]'
    safe_area = area.replace('"', "")
    return (
        f'[out:json][timeout:60];area["name"="{safe_area}"]->.a;'
        f"(nwr{selector}[\"name\"](area.a););out center tags {limit};"
    )


def run_osm() -> int:
    s = get_settings()
    if not s.osm_enabled or not s.osm_area_list():
        log.info("osm: no areas configured, skipped")
        return 0
    added = 0
    for area in s.osm_area_list():
        for key, value in s.osm_tag_list():
            label = f"{value.replace('_', ' ')} in {area}"
            activity.doing("find", f"Searching OpenStreetMap for {label}")
            try:
                resp = httpx.post(s.overpass_url, data={"data": overpass_query(area, key, value, s.osm_limit_per_query)},
                                  timeout=90, headers={"User-Agent": "lead-finder/1.0"})
                resp.raise_for_status()
                elements = resp.json().get("elements", [])
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("osm %s %s=%s failed: %s", area, key, value, exc)
                activity.api_call("openstreetmap", "search", ok=False)
                activity.event("find", f"OpenStreetMap search failed: {label}", "warn")
                continue
            activity.api_call("openstreetmap", "search")
            before = added
            with db.connect() as conn:
                for el in elements:
                    tags = el.get("tags", {})
                    website = tags.get("website") or tags.get("contact:website")
                    email = tags.get("email") or tags.get("contact:email")
                    domain = domain_of(website)
                    if not domain and email and "@" in email:
                        mail_domain = email.split("@", 1)[1].lower()
                        domain = None if mail_domain in FREE_MAIL_DOMAINS else mail_domain
                    if not website and not email:
                        continue  # nothing to contact them by
                    if is_skipped(domain):
                        continue
                    lead_id = db.insert_lead(
                        conn, source="osm", domain=domain, business_name=tags.get("name"),
                        website=website, phone=tags.get("phone") or tags.get("contact:phone"),
                        city=tags.get("addr:city") or area, category=f"{key}={tags.get(key, value)}",
                        raw_json=json.dumps(tags)[:4000], email=email,
                    )
                    added += lead_id is not None
            activity.event("find", f"Searched OpenStreetMap for {label}: {added - before} new businesses")
    log.info("osm: %d new leads", added)
    return added


def run_discovery() -> int:
    return run_osm() + run_serper()
