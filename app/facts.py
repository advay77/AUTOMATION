"""The facts sheet: the only things the AI may claim about you.

Every item that can be cited has an id. The model must list the ids it relied
on in `claims_used`; a reply citing an unknown id is not sent automatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from app.config import get_settings


@dataclass(frozen=True)
class Facts:
    raw: dict
    owner_name: str
    business_name: str
    target_customers: str
    claim_ids: frozenset[str]
    skip_domains: frozenset[str]
    search_hints: tuple[str, ...] = field(default_factory=tuple)

    def as_prompt_text(self) -> str:
        """Facts rendered for a system prompt (stable text, so it caches well)."""
        return yaml.safe_dump(
            {k: v for k, v in self.raw.items() if k not in ("skip_domains", "search_hints")},
            sort_keys=True,
            allow_unicode=True,
        )


def _ids(items: list | None) -> set[str]:
    return {str(i["id"]) for i in (items or []) if isinstance(i, dict) and "id" in i}


def load_facts(path: str | None = None) -> Facts:
    file = Path(path or get_settings().facts_path)
    if not file.exists():
        file = Path("facts.example.yaml")
    data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    claim_ids = _ids(data.get("services")) | _ids(data.get("portfolio")) | _ids(data.get("claims"))
    return Facts(
        raw=data,
        owner_name=str(data.get("owner_name", "")),
        business_name=str(data.get("business_name", "")),
        target_customers=str(data.get("target_customers", "")),
        claim_ids=frozenset(claim_ids),
        skip_domains=frozenset(d.lower() for d in data.get("skip_domains", [])),
        search_hints=tuple(data.get("search_hints", [])),
    )


@lru_cache
def get_facts() -> Facts:
    return load_facts()
