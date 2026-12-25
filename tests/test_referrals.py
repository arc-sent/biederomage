"""Рефералка: приглашение, скидка, начисления, вывод и записи об оплатах."""

import asyncio
import re
import sqlite3
import time
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

import bot
import db
import referrals
import scheduler
import subscriptions
import webapp_server
from conftest import FakeJobQueue

OWNER, REF, FRIEND, OTHER = 9, 1001, 2002, 3003
DAY = 86400


class _Bot:
    username = "test_bot"

    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {8, OWNER})
    monkeypatch.setattr(scheduler, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "ADMIN_IDS", {8, OWNER})
    monkeypatch.setattr(bot, "ALLOWED_IDS", set())
    monkeypatch.setattr(bot, "ALLOW_EVERYONE", False)
    bot._seen.clear()
    bot._denied_replied.clear()
    subscriptions.grant(REF, "main", 30, OWNER)


def _update(uid, text=None, data=None):
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)

    async def answer(text=None, show_alert=False):
        replies.append(text)

    async def edit(text, reply_markup=None):
        replies.append(text)
    message = SimpleNamespace(text=text, reply_text=reply_text)
    query = SimpleNamespace(data=data, answer=answer, edit_message_text=edit, message=message) if data else None
    user = SimpleNamespace(id=uid, username="nick", full_name="Имя")
    return SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(type="private"),
                           message=None if data else message, callback_query=query), replies


def _run(handler, uid, text=None, data=None, args=None, tg=None):
    tg = tg or _Bot()
    upd, replies = _update(uid, text, data)
    ctx = SimpleNamespace(bot=tg, args=args, application=SimpleNamespace(bot=tg, job_queue=FakeJobQueue()))
    asyncio.run(handler(upd, ctx))
    return [r for r in replies if r], tg.sent


def _invite(uid=FRIEND, ref=REF):
    assert referrals.bind(uid, ref, scheduler.is_admin)


def _pay(amount, uid=FRIEND, age_days=8):
    p = referrals.record_payment(uid, amount)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE payments SET created_at = ? WHERE id = ?", (int(time.time()) - age_days * DAY, p["id"]))
    return p


# ─── Приглашение ──────────────────────────────────────────────────────────────

def test_stranger_from_link_is_bound_and_told_about_discount():
    upd, replies = _update(FRIEND, f"/start ref_{REF}")
    tg = _Bot()
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(upd, SimpleNamespace(bot=tg)))
    assert "скидка 15%" in replies[0] and "по приглашению" in tg.sent[0][1]
    assert referrals.summary(REF)["invited"] == 1 and referrals.discount(FRIEND) == 15


def test_link_right_after_plain_start_still_counts():
    for text in ("/start", f"/start ref_{REF}"):
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot.access_gate(_update(FRIEND, text)[0], SimpleNamespace(bot=_Bot())))
    assert referrals.summary(REF)["invited"] == 1


@pytest.mark.parametrize("text", [None, "/start", "/start ref_", "/start ref_abc", "/start ref_²", "ref_1001",
                                  "/start ref_1001 x", "/start ref_" + "9" * 30])
def test_bad_links_are_ignored(text):
    assert referrals.referrer_from_start(text) is None


def test_who_cannot_be_bound():
    def bind(uid, ref):
        return referrals.bind(uid, ref, scheduler.is_admin)
    assert not bind(REF, REF)
    assert not bind(FRIEND, OWNER) and not bind(OWNER, REF)
    assert not bind(FRIEND, 777)              # такого пригласившего нет
    subscriptions.grant(OTHER, "trial", 3, OWNER)
    assert not bind(OTHER, REF)               # подписка уже была
    assert bind(FRIEND, REF)
    assert not bind(FRIEND, OTHER)            # закрепляется один раз
    subscriptions.grant(FRIEND, "trial", 3, OWNER)
    assert not bind(REF, FRIEND)


# ─── Начисления ───────────────────────────────────────────────────────────────

def test_reward_only_from_recorded_money():
    _invite()
    _run(bot.cmd_grant, OWNER, args=[str(FRIEND), "main", "30"])
    assert referrals.summary(REF)["cash"] + referrals.summary(REF)["hold"] == 0
    p = referrals.record_payment(FRIEND, 890)
    assert (p["cash"], p["credit"]) == (133, 178)
    s = referrals.summary(REF)
    assert (s["cash"], s["hold"], s["paying"]) == (0, 133, 1)   # семь дней ждём
    _pay(1890)
    assert referrals.summary(REF)["cash"] == 283


def test_no_second_level_and_no_reward_without_referrer():
    _invite()
    subscriptions.grant(FRIEND, "main", 30, OWNER)
    _invite(OTHER, FRIEND)
    _pay(1000, OTHER)
    assert referrals.summary(REF)["cash"] == 0 and referrals.summary(FRIEND)["cash"] == 150
    assert referrals.record_payment(REF, 890)["referrer"] is None


def test_discount_is_only_for_first_payment_and_first_month():
    _invite()
    assert referrals.quote(FRIEND, "main", 30) == {"amount": 756, "discount": 15}
    assert referrals.quote(FRIEND, "main", 90)["amount"] == 890 * 3 - 134
    assert referrals.quote(OTHER, "main", 30) == {"amount": 890, "discount": 0}
    p = _pay(756)
    assert referrals.quote(FRIEND, "main", 30)["amount"] == 890
    referrals.cancel_payment(p["id"])
    assert referrals.discount(FRIEND) == 15


def test_quote_for_extra_account_plan_change_and_trial():
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE subscriptions SET expires_at = ?", (int(time.time()) + 12 * DAY,))
    assert referrals.quote(REF, "main", 0, 2)["amount"] == 356          # 890 / 30 * 12
    assert referrals.quote(REF, "net", 0)["amount"] == 400              # (1890 - 890) / 30 * 12
    assert referrals.quote(REF, "main", 30)["amount"] == 890
    assert referrals.quote(REF, "start", 0)["amount"] == 0              # возврата не предлагаем
    subscriptions.grant(OTHER, "trial", 3, OWNER)
    assert referrals.quote(OTHER, "main", 30)["amount"] == 890


def test_personal_percent():
    _invite()
    out, _ = _run(bot.cmd_refrate, OWNER, args=[str(REF), "25"])
    assert "25% деньгами, 25% на подписку" in out[0]
    assert _pay(1000)["cash"] == 250
    _run(bot.cmd_refrate, OWNER, args=[str(REF)])
    assert referrals.percents(REF) == (15, 20)
    for bad in (["1", "51"], ["1", "-1"], ["x"], []):
        assert "Формат" in _run(bot.cmd_refrate, OWNER, args=bad)[0][0]


def test_default_settings():
    assert (referrals.PERCENT, referrals.CREDIT_PERCENT, referrals.DISCOUNT_PERCENT,
            referrals.MIN_PAYOUT, referrals.HOLD_DAYS) == (15, 20, 15, 1000, 7)
    assert [p.price for p in subscriptions.PLANS.values()] == [0, 450, 890, 1890]


# ─── Вывод ────────────────────────────────────────────────────────────────────

def test_cash_payout_is_requested_once_and_paid():
    _invite()
    _pay(6000)
    assert "Вывести 900" not in str(bot.ref_view(REF, "b")[1])
    assert "от 1000 ₽" in _run(bot.ref_button, REF, data="ref_cashok")[0][0]
    _pay(1000)
    assert "Вывести 1050 ₽" in str(bot.ref_view(REF, "b")[1])
    _, sent = _run(bot.ref_button, REF, data="ref_cashok")
    assert sent[0][0] == OWNER and "1050 ₽" in sent[0][1]
    assert "сейчас доступно 0" in _run(bot.ref_button, REF, data="ref_cashok")[0][0]
    pid = referrals.pending_payouts()[0]["id"]
    _, sent = _run(bot.ref_button, OWNER, data=f"ref_paid_{pid}")
    assert sent[0][0] == REF and "отправлена" in sent[0][1]
    assert "уже закрыта" in _run(bot.ref_button, OWNER, data=f"ref_rej_{pid}")[0][0]
    s = referrals.summary(REF)
    assert (s["cash"], s["requested"], s["paid"]) == (0, 0, 1050)


def test_rejected_payout_returns_bonus():
    _invite()
    _pay(10000)
    pid = referrals.claim(REF, "cash")["id"]
    assert referrals.summary(REF)["requested"] == 1500
    _run(bot.ref_button, OWNER, data=f"ref_rej_{pid}")
    s = referrals.summary(REF)
    assert (s["cash"], s["credit"], s["requested"], s["paid"]) == (1500, 2000, 0, 0)


@pytest.mark.parametrize("uid", [REF, 8, FRIEND])
def test_only_owner_closes_payouts(uid):
    _invite()
    _pay(10000)
    pid = referrals.claim(REF, "cash")["id"]
    assert _run(bot.ref_button, uid, data=f"ref_paid_{pid}")[0] == ["Недоступно"]
    assert len(referrals.pending_payouts()) == 1


def test_five_friends_cover_own_month():
    for i in range(5):
        _invite(5000 + i)
        _pay(890, 5000 + i)
    before = db.get_subscription(REF)["expires_at"]
    out, sent = _run(bot.ref_button, REF, data="ref_daysok")
    assert "продлена на 30 дн" in out[-1]
    assert db.get_subscription(REF)["expires_at"] - before == 30 * DAY
    assert referrals.summary(REF)["cash"] == 0 and OWNER not in [c for c, _ in sent]
    assert "не хватает" in _run(bot.ref_button, REF, data="ref_daysok")[0][0]


def test_failed_extension_keeps_bonus(monkeypatch):
    _invite()
    _pay(5000)

    async def broken(*a, **k):
        raise RuntimeError
    monkeypatch.setattr(webapp_server, "grant_and_notify", broken)
    assert "бонус остался" in _run(bot.ref_button, REF, data="ref_daysok")[0][0]
    assert referrals.summary(REF)["credit"] == 1000


def test_revoked_user_cannot_return_by_bonus_without_owner():
    _invite()
    _pay(5000)
    subscriptions.revoke(REF)
    _, sent = _run(bot.ref_button, REF, data="ref_daysok")
    assert sent[0][0] == OWNER and not subscriptions.is_active(db.get_subscription(REF))
    _run(bot.ref_button, OWNER, data=f"ref_paid_{referrals.pending_payouts()[0]['id']}")
    assert subscriptions.is_active(db.get_subscription(REF))


def test_trial_has_no_price_so_bonus_waits():
    subscriptions.grant(OTHER, "trial", 3, OWNER)
    _invite(FRIEND, OTHER)
    _pay(5000)
    assert referrals.credit_days(OTHER, 1000) == 0
    with pytest.raises(referrals.ReferralError):
        referrals.claim(OTHER, "credit")


# ─── Доступ ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,data,opened", [
    ("/ref", None, True), (bot.BTN_REF, None, True), (None, "ref_cash", True),
    ("/refund 1", None, False), ("/status", None, False), (None, "rule_list", False), (None, "ref_paid_1", False)])
def test_expired_user_opens_only_referral(text, data, opened):
    subscriptions.revoke(REF)
    upd, _ = _update(REF, text, data)
    gate = bot.access_gate(upd, SimpleNamespace(bot=_Bot()))
    if opened:
        asyncio.run(gate)
    else:
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(gate)


def test_stranger_cannot_open_referral():
    upd, _ = _update(FRIEND, "/ref")
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(upd, SimpleNamespace(bot=_Bot())))


@pytest.mark.parametrize("uid", [REF, 8])
def test_money_commands_are_owner_only(uid):
    p = _pay(100, REF)
    for handler, args in ((bot.cmd_paid, [str(REF), "5"]), (bot.cmd_refund, [str(p["id"])]),
                          (bot.cmd_refrate, [str(uid), "50"])):
        assert _run(handler, uid, args=args) == ([], [])
    assert len(referrals.get_payments(REF)) == 1 and referrals.percents(uid) == (15, 20)


# ─── Команды владельца и панель ───────────────────────────────────────────────

def test_paid_and_refund_commands():
    _invite()
    out, sent = _run(bot.cmd_paid, OWNER, args=[str(FRIEND), "890"])
    assert "133 ₽" in out[0] and sent[0][0] == REF
    assert str(FRIEND) not in sent[0][1]                 # кто оплатил — не раскрываем
    number = re.search(r"№(\d+)", out[0])[1]
    assert "бонус снят" in _run(bot.cmd_refund, OWNER, args=[number])[0][0]
    assert referrals.summary(REF)["hold"] == 0
    assert "уже отменён" in _run(bot.cmd_refund, OWNER, args=[number])[0][0]
    for args in ([], ["1"], ["x", "1"], [str(FRIEND), "0"], [str(FRIEND), "-5"], ["777", "10"]):
        assert re.search("Формат|❌", _run(bot.cmd_paid, OWNER, args=args)[0][0])


def test_refund_after_payout_is_refused():
    _invite()
    p = _pay(10000)
    referrals.claim(REF, "cash")
    assert "уже выведен" in _run(bot.cmd_refund, OWNER, args=[str(p["id"])])[0][0]


def test_grant_suggests_price_and_owner_sees_partners():
    _invite()
    out, _ = _run(bot.cmd_grant, OWNER, args=[str(FRIEND), "main", "30"])
    assert f"/paid {FRIEND} 756" in out[0]
    _pay(10000)
    referrals.claim(REF, "cash")
    out, _ = _run(bot.cmd_ref, OWNER)
    assert "пришло 1, платят 1, должен 1500 ₽" in out[0] and "Вывод №" in out[1]


@pytest.mark.parametrize("amount", ["890", -1, 1.5, True, 10**9, None])
def test_bad_amount_does_not_grant(amount):
    app = SimpleNamespace(bot=_Bot(), job_queue=FakeJobQueue())
    with pytest.raises(subscriptions.SubscriptionError):
        asyncio.run(webapp_server.grant_and_notify(app, FRIEND, "main", 30, OWNER, 1, amount))
    assert db.get_subscription(FRIEND) is None


def test_panel_records_payment_and_quotes():
    from test_webapp import call
    _invite()
    path = f"/api/users/{FRIEND}"
    quote, bad, grant, user = call(
        ("GET", path + "/quote?plan=main&days=30&accounts=1", None),
        ("GET", path + "/quote?plan=main&days=x&accounts=1", None),
        ("POST", path + "/subscription", {"plan": "main", "days": 30, "accounts": 1, "amount": 756}),
        ("GET", path, None))
    assert quote == (200, {"amount": 756, "discount": 15}) and bad[0] == 400 and grant[0] == 200
    assert user[1]["payments"][0]["amount"] == 756
    assert referrals.summary(REF)["hold"] == 113


def test_old_database_is_migrated():
    with sqlite3.connect(db.DB_PATH) as conn:
        for table in ("payments", "payouts"):
            conn.execute(f"DROP TABLE {table}")
        for col in ("referrer_id", "ref_percent"):
            conn.execute(f"ALTER TABLE users DROP COLUMN {col}")
    db.init_db()
    assert referrals.summary(REF)["invited"] == 0
    _invite()


def test_new_module_is_in_docker_image():
    from pathlib import Path
    root = Path(bot.__file__).parent
    docker = (root / "Dockerfile").read_text(encoding="utf-8")
    assert [p.name for p in root.glob("*.py") if p.name not in docker] == []
