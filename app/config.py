"""Settings, read from the environment or a .env file.

Thresholds that you may want to change while the system runs (approval mode,
pause) live in the database `settings` table instead; see app/db.py.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Storage and files
    db_path: str = "data/outreach.db"
    backup_dir: str = "data/backups"
    facts_path: str = "facts.yaml"
    timezone: str = "Asia/Kolkata"

    # Password for the dashboard and the admin API. Empty disables both.
    admin_token: str = ""

    # Which AI does what: "gemini" or "claude". Bulk = searches, scoring, first emails. Chat = replies.
    bulk_provider: Literal["gemini", "claude"] = "gemini"
    chat_provider: Literal["gemini", "claude"] = "claude"

    # Gemini (free tier)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_requests_per_minute: int = 8
    gemini_price_in_per_mtok: float = 0.0
    gemini_price_out_per_mtok: float = 0.0

    # Claude
    anthropic_api_key: str = ""
    bulk_model: str = "claude-haiku-5-5"
    chat_model: str = "claude-haiku-5-5"
    llm_effort: str = "low"
    usd_to_inr: float = 90.0
    # $ per 1M tokens, for the cost log only. Re-check against current pricing.
    # The chat model has its own pair because it can be a bigger model.
    price_in_per_mtok: float = 0.10
    price_out_per_mtok: float = 0.50
    chat_price_in_per_mtok: float = 0.10
    chat_price_out_per_mtok: float = 0.50

    # Lead discovery
    serper_api_key: str = ""
    serper_free_queries: int = 2500  # one-time free searches on a new account
    serper_usd_per_1000: float = 1.0  # price after that, for the cost log only
    serper_queries_per_run: int = 8
    serper_results_per_query: int = 10
    serper_country: str = "in"
    osm_enabled: bool = True
    osm_areas: str = ""  # semicolon list of area names, e.g. "Indore;Bhopal"
    osm_tags: str = (
        "amenity=dentist;amenity=clinic;amenity=restaurant;amenity=cafe;amenity=beauty_salon;"
        "office=estate_agent;office=architect;office=educational_institution;"
        "shop=clothes;shop=jewelry;shop=furniture;shop=beauty;shop=travel_agency;"
        "tourism=hotel;tourism=guest_house;leisure=fitness_centre;healthcare=physiotherapist"
    )
    osm_limit_per_query: int = 500  # businesses with a website or email, per area
    osm_new_per_run: int = 40  # new leads added per day, so the free AI limits can keep up
    overpass_url: str = "https://overpass-api.de/api/interpreter"
    hunter_api_key: str = ""

    # Pipeline sizes per run
    enrich_batch: int = 25
    score_batch: int = 25
    draft_batch: int = 15
    fit_threshold: int = 60

    # Email sending. MAILBOXES = "a@dom.com:app-password,b@dom.com:app-password"
    mailboxes: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    sender_name: str = ""
    warmup_start_date: str = ""  # YYYY-MM-DD, the day real sends start
    warmup_start_per_inbox: int = 5
    warmup_step_per_day: int = 2
    max_per_inbox_per_day: int = 25
    sends_per_inbox_per_tick: int = 2
    send_window_start_hour: int = 10
    send_window_end_hour: int = 18
    followup_days: str = "3,7"
    bounce_pause_rate: float = 0.03
    bounce_min_sample: int = 20

    # Conversation rules
    handoff_score: int = 50
    max_ai_replies: int = 4
    approval_mode_default: str = "manual"  # manual | auto

    # Telegram (approvals + alerts). Free.
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    owner_name: str = ""  # shown on the dashboard
    # Owner email for hot-lead alerts (sent from the first mailbox)
    owner_email: str = ""

    # WhatsApp Cloud API (Meta, direct)
    wa_phone_number_id: str = ""
    wa_access_token: str = ""
    wa_verify_token: str = ""
    wa_app_secret: str = ""
    wa_display_number: str = Field(default="", description="E.164 without +, used in wa.me links")
    wa_graph_version: str = "v21.0"

    def mailbox_list(self) -> list[tuple[str, str]]:
        boxes = []
        for item in self.mailboxes.split(","):
            item = item.strip()
            if not item or ":" not in item:
                continue
            address, password = item.split(":", 1)
            boxes.append((address.strip(), password.strip()))
        return boxes

    def osm_area_list(self) -> list[str]:
        return [a.strip() for a in self.osm_areas.split(";") if a.strip()]

    def osm_tag_list(self) -> list[tuple[str, str]]:
        tags = []
        for item in self.osm_tags.split(";"):
            if "=" in item:
                key, value = item.split("=", 1)
                tags.append((key.strip(), value.strip()))
        return tags

    def followup_day_list(self) -> list[int]:
        return [int(d) for d in self.followup_days.split(",") if d.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
