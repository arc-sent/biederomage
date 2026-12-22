"""Белый список ALLOWED_IDS: кто может пользоваться ботом."""

import asyncio
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

import bot


def _update(uid):
    return SimpleNamespace(effective_user=None if uid is None else SimpleNamespace(id=uid))


def test_empty_whitelist_allows_only_admins(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_IDS", set())
    monkeypatch.setattr(bot, "ADMIN_IDS", {9})
    assert bot._is_allowed(9)
    assert not bot._is_allowed(123)
    assert not bot._is_allowed(None)


def test_star_opens_bot_to_everyone(monkeypatch):
    monkeypatch.setattr(bot, "ALLOW_EVERYONE", True)
    assert bot._is_allowed(123)


def test_whitelist_allows_listed_and_admins_only(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_IDS", {1, 2})
    monkeypatch.setattr(bot, "ADMIN_IDS", {9})
    assert bot._is_allowed(1)
    assert bot._is_allowed(2)
    assert bot._is_allowed(9)      # админ допущен, даже если его нет в ALLOWED_IDS
    assert not bot._is_allowed(3)
    assert not bot._is_allowed(None)


def test_gate_blocks_stranger_and_passes_allowed(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_IDS", {1})
    monkeypatch.setattr(bot, "ADMIN_IDS", set())
    asyncio.run(bot.access_gate(_update(1), None))  # пропускает, без исключения
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(_update(2), None))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(_update(None), None))
