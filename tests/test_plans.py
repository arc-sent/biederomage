"""Экран тарифов и заявка на подписку: видны и без подписки, но только после соглашения."""

import time

import pytest

import bot
import db
import referrals
import subscriptions
import terms
from test_terms import CLIENT, OWNER, STRANGER, _Chat, _setup  # noqa: F401 - _setup: общая подготовка


class _User(_Chat):
    async def _handle(self, upd, ctx, data):
        if data and data.startswith("plan_"):
            await bot.plan_button(upd, ctx)
        elif data is None and upd.message.text in ("/plans", bot.BTN_PLANS):
            await bot.cmd_plans(upd, ctx)


@pytest.fixture(autouse=True)
def _clean():
    bot._plan_asked.clear()


def _press(uid, data=None, text=None):
    c = _User(uid)
    return c, c.send(text=text, data=data)


def _buttons(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def _expire(uid):
    db.expire_subscription(uid)


@pytest.mark.parametrize("uid", [CLIENT, STRANGER])
@pytest.mark.parametrize("text", ["/plans", bot.BTN_PLANS])
def test_everyone_sees_prices(uid, text):
    c, ok = _press(uid, text=text)
    body, kb = c.out[0]
    assert ok and all(f"{p} ₽" in body for p in (450, 890, 1890)) and "Пробный" not in body
    assert _buttons(kb) == ["plan_pick_start", "plan_pick_main", "plan_pick_net"]
    assert ("У тебя «Основной»" in body) == (uid == CLIENT)


def test_expired_client_can_ask_to_renew():
    _expire(CLIENT)
    c, ok = _press(CLIENT, text="/plans")
    assert ok and "Подписка закончилась" in c.out[0][0]
    c, ok = _press(CLIENT, "plan_ask_main")
    assert ok and f"/grant {CLIENT} main 30" in c.owner[0][1]


def test_request_goes_to_owner_once_an_hour_per_plan():
    c, _ = _press(STRANGER, "plan_pick_main")
    assert "К оплате: 890 ₽" in c.out[0][0] and c.owner == []
    c, _ = _press(STRANGER, "plan_ask_main")
    chat, text = c.owner[0]
    assert chat == OWNER and "890 ₽" in text and f"/grant {STRANGER} main 30" in text and "@nick" in text
    assert "Заявка отправлена" in c.out[0][0]
    assert db.get_subscription(STRANGER) is None          # сама заявка доступа не даёт
    assert _press(STRANGER, "plan_ask_main")[0].owner == []
    assert len(_press(STRANGER, "plan_ask_net")[0].owner) == 1


def test_undelivered_request_can_be_repeated():
    c = _User(STRANGER)

    async def broken(*a, **k):
        raise RuntimeError
    c.send_message = broken
    c.send(data="plan_ask_main")
    assert c.out == [] and len(_press(STRANGER, "plan_ask_main")[0].owner) == 1


def test_price_includes_invite_discount():
    db.ensure_user(CLIENT)
    assert referrals.bind(STRANGER, CLIENT, lambda uid: False)
    assert "757 ₽ (скидка 133 ₽" in _press(STRANGER, "plan_pick_main")[0].out[0][0]


def test_price_matches_owner_quote_when_plan_changes():
    amount = referrals.quote(CLIENT, "net", 30)["amount"]
    body = _press(CLIENT, "plan_pick_net")[0].out[0][0]
    assert f"{amount} ₽" in body and amount > 1890 and "оставшиеся дни" in body
    subscriptions.grant(CLIENT, "net", 300, OWNER)
    assert "уточнит администратор" in _press(CLIENT, "plan_pick_start")[0].out[0][0]


def test_duplicate_warning_only_for_owner(monkeypatch):
    monkeypatch.setattr(referrals, "shared_with", lambda uid: [777])
    c, _ = _press(STRANGER, "plan_ask_main")
    assert "777" in c.owner[0][1] and "777" not in c.out[0][0]


@pytest.mark.parametrize("data", ["plan_ask_trial", "plan_pick_nope"])
def test_free_or_unknown_plan_cannot_be_asked(data):
    c, _ = _press(STRANGER, data)
    assert c.owner == [] and c.out == []


def test_admin_sees_plans_without_buttons():
    c, _ = _press(OWNER, text="/plans")
    assert c.out[0][1] is None


@pytest.mark.parametrize("uid", [CLIENT, STRANGER])
def test_terms_come_first(uid, monkeypatch):
    monkeypatch.setattr(terms, "accepted_at", lambda u: None)
    c, ok = _press(uid, text="/plans")
    assert not ok and c.out[0][0] == terms.TEXT
    c, ok = _press(uid, "plan_ask_main")
    assert not ok and c.owner == []


def test_new_and_expired_people_get_plans_button():
    c, _ = _press(STRANGER, text="/start")
    assert "890 ₽" in c.out[0][0] and _buttons(c.out[0][1]) == ["plan_list"]
    _expire(CLIENT)
    c, _ = _press(CLIENT, text="/start")
    assert _buttons(c.out[0][1]) == ["plan_list"]


def test_days_left_shown():
    db.save_subscription(CLIENT, "net", 40, 3, int(time.time()) + 5 * 86400 + 60, OWNER, 2)
    text, _ = bot.plans_view(CLIENT)
    assert "осталось 5 дн" in text and "оплачено: 2" in text
