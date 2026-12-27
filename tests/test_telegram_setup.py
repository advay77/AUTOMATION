"""The setup helper connects only the person who holds the one-time link."""

import re

import pytest

from scripts import telegram_setup


def test_only_the_one_time_link_connects(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_CHAT_ID=\nOTHER=x\n", encoding="utf-8")
    monkeypatch.setattr(telegram_setup, "ENV", env)
    sent = []

    def call(token, method, **payload):
        if method == "getMe":
            return {"username": "my_bot"}
        if method == "sendMessage":
            sent.append(payload["chat_id"])
            return {}
        code = re.search(r"start=(\S+)", printed[0])[1] if printed else None
        return [{"update_id": 1, "message": {"text": "/start", "chat": {"id": 666, "type": "private"}}},
                {"update_id": 2, "message": {"text": f"/start {code}", "chat": {"id": 42, "type": "private"}}}]
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(a[0]))
    monkeypatch.setattr(telegram_setup, "call", call)
    telegram_setup.main()
    assert sent == [42]
    assert env.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_CHAT_ID=42\nOTHER=x\n"


def test_missing_token_is_explained(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    monkeypatch.setattr(telegram_setup, "ENV", env)
    with pytest.raises(SystemExit, match="empty"):
        telegram_setup.main()
