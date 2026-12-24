"""Ссылки на сообщество (vk.ru, vk.com) и приём VK-токена с vkhost.github.io."""

import pytest

import bot
import vk

NEW = "vk1.a." + "Ab_-9" * 20


@pytest.mark.parametrize("link", [
    "https://vk.ru/dixez_roblox", "vk.ru/dixez_roblox", "http://www.vk.ru/dixez_roblox/",
    "https://m.vk.ru/dixez_roblox?from=search", "https://vk.com/dixez_roblox",
    "https://VK.RU/dixez_roblox", "@dixez_roblox", "https://vk.ru/@dixez_roblox", " dixez_roblox "])
def test_short_links_are_resolved(monkeypatch, link):
    asked = []
    monkeypatch.setattr(bot, "resolve_screen_name",
                        lambda t, name: asked.append(name) or {"type": "group", "object_id": 77})
    monkeypatch.setattr(bot, "fetch_group_name", lambda t, gid: "Roblox")
    assert bot.resolve_vk_group("token", link) == (77, "Roblox", None)
    assert asked == ["dixez_roblox"]


@pytest.mark.parametrize("link", ["https://vk.ru/club123", "vk.ru/public123", "https://vk.ru/wall-123_5"])
def test_numeric_links_need_no_token(link):
    assert bot.resolve_vk_group(None, link) == (123, None, None)


def _answer(monkeypatch, payload):
    class R:
        def json(self):
            if isinstance(payload, Exception):
                raise payload
            return payload
    monkeypatch.setattr(vk.requests, "get", lambda *a, **k: R())


@pytest.mark.parametrize("payload,expected", [
    ({"error": {"error_code": 5, "error_msg": "User authorization failed"}}, "не принимает токен"),
    ({"error": {"error_code": 15, "error_msg": "Access denied"}}, "код 15"),
    (ValueError("boom"), "VK не ответил"),
    ({"response": []}, "Не удалось найти сообщество"),
    ({"response": {"type": "user", "object_id": 1}}, "не сообщество")])
def test_failure_reason_is_shown(monkeypatch, payload, expected):
    _answer(monkeypatch, payload)
    gid, _, error = bot.resolve_vk_group("token", "https://vk.ru/dixez_roblox")
    assert gid is None and expected in error


@pytest.mark.parametrize("text", [
    NEW, f"  {NEW}\n", f"https://oauth.vk.com/blank.html#access_token={NEW}&expires_in=0&user_id=1",
    f"access_token={NEW}&expires_in=0"])
def test_token_is_taken_from_address_bar(text):
    assert bot._extract_token(text) == NEW
    assert bot._is_valid_token(bot._extract_token(text))


def test_token_validation():
    assert bot._is_valid_token("a1" * 43)
    for bad in ("", "vk1.a.x", "https://oauth.vk.com/authorize?" + "x" * 100, "слово " * 30):
        assert not bot._is_valid_token(bot._extract_token(bad))


def test_prompt_warns_about_group_limit_first():
    p = bot.VK_TOKEN_PROMPT
    assert p.index("50 групп") < p.index("vkhost.github.io") < p.index("Маруся")
    assert "Kate" not in p


@pytest.mark.parametrize("host", ["oauth.vk.com", "oauth.vk.ru"])
def test_dialogs_store_clean_token_from_link(host):
    """Весь путь: прислали ссылку из адресной строки — в базе только сам токен."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import db

    def send(token):
        text = f"https://{host}/blank.html#access_token={token}&expires_in=0&user_id=5"
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=1001),
            effective_chat=SimpleNamespace(send_message=AsyncMock()),
            message=SimpleNamespace(text=text, reply_text=AsyncMock(), delete=AsyncMock()))

    db.ensure_user(1001)
    ctx = SimpleNamespace(user_data={"acc_new_name": "Моя"})
    asyncio.run(bot.acc_token(send(NEW), ctx))
    account = db.get_accounts(1001)[0]
    assert db.get_vk_token_by_account(account["id"]) == NEW

    ctx.user_data["acc_edit_id"] = account["id"]
    asyncio.run(bot.acc_change_token(send(NEW + "zz"), ctx))
    assert db.get_vk_token_by_account(account["id"]) == NEW + "zz"
