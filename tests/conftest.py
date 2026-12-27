import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
os.environ["DISABLE_SCHEDULER"] = "1"


@pytest.fixture(autouse=True)
def fresh_env(tmp_path, monkeypatch):
    """Each test gets its own database and settings; no real network or API keys."""
    for key in list(os.environ):
        if key.startswith(("TELEGRAM_", "WA_", "SERPER_", "HUNTER_", "OWNER_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("FACTS_PATH", str(ROOT / "facts.example.yaml"))
    monkeypatch.setenv("MAILBOXES", "a@send.test:pw1,b@send.test:pw2")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    from app.config import Settings, get_settings
    monkeypatch.setitem(Settings.model_config, "env_file", None)  # never read the owner's real .env
    from app.facts import get_facts
    get_settings.cache_clear()
    get_facts.cache_clear()
    from app import db
    db.init_db()
    yield
    get_settings.cache_clear()
    get_facts.cache_clear()
