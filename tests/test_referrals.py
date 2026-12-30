"""Рефералка: скидка за друзей, партнёры с выплатами, защита от накруток, записи об оплатах."""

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


def _partner(uid=REF, percent=15):
    referrals.set_partner(uid, percent)


def _friend(uid=FRIEND, ref=REF, amount=890, age_days=8, group=None):
    """Живой платящий друг: пришёл по ссылке, оплатил, ролики выходят."""
    _invite(uid, ref)
    subscriptions.grant(uid, "main", 30, OWNER)
    _pay(amount, uid, age_days)
    _posted(uid, group or uid)


def _posted(uid, group):
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("INSERT INTO post_history (telegram_id, vk_group_id, tt_video_id, mode, published_at) "
                     "VALUES (?, ?, 'v', 'rule', ?)", (uid, group, int(time.time())))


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
    assert referrals.summary(REF)["invited"] == 1 and referrals.is_first_payment(FRIEND)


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

def test_partner_reward_only_from_recorded_money():
    _partner()
    _invite()
    _run(bot.cmd_grant, OWNER, args=[str(FRIEND), "main", "30"])
    assert referrals.summary(REF)["cash"] + referrals.summary(REF)["hold"] == 0
    p = referrals.record_payment(FRIEND, 890)
    assert (p["cash"], p["credit"]) == (133, 0)
    s = referrals.summary(REF)
    assert (s["cash"], s["hold"], s["wait"]) == (0, 133, 1)   # семь дней ждём
    _pay(1890)
    assert referrals.summary(REF)["cash"] == 283


def test_ordinary_user_never_gets_cash():
    _friend(amount=50000)
    s = referrals.summary(REF)
    assert (s["cash"], s["hold"], s["percent"]) == (0, 0, 5)
    text, kb = bot.ref_view(REF, "b")
    assert "Вывести" not in text + str(kb) and "Твоя скидка сейчас: 5%" in text
    with pytest.raises(referrals.ReferralError):
        referrals.claim(REF)


def test_no_second_level_and_no_reward_without_referrer():
    _partner()
    _partner(FRIEND)
    _invite()
    subscriptions.grant(FRIEND, "main", 30, OWNER)
    _invite(OTHER, FRIEND)
    _pay(1000, OTHER)
    assert referrals.summary(REF)["cash"] == 0 and referrals.summary(FRIEND)["cash"] == 150
    assert referrals.record_payment(REF, 890)["referrer"] is None


def _q(*args):
    q = referrals.quote(*args)
    return q["amount"], q["discount"]


def test_first_discount_is_only_for_first_payment_and_first_month():
    _invite()
    assert _q(FRIEND, "main", 30) == (757, 133)
    assert _q(FRIEND, "main", 90) == (890 * 3 - 133, 133)
    assert _q(OTHER, "main", 30) == (890, 0)
    p = _pay(757)
    assert _q(FRIEND, "main", 30) == (890, 0)
    referrals.cancel_payment(p["id"])
    assert referrals.is_first_payment(FRIEND)


# ─── Скидка за друзей ─────────────────────────────────────────────────────────

def test_more_friends_bigger_discount_up_to_limit():
    for i, expected in enumerate((5, 10, 15, 20, 20, 20)):
        _friend(5000 + i)
        assert referrals.own_discount(REF)[0] == expected
    assert _q(REF, "main", 30) == (712, 178)
    assert _q(REF, "main", 90) == (890 * 3 - 178, 178)   # только на один месяц


def test_discount_is_spent_and_runs_out():
    _friend()                                            # 20% от 890 = 178 ₽
    assert referrals.quote(REF, "main", 30)["own"] == 44
    for left in (134, 90, 46, 2):
        app = SimpleNamespace(bot=_Bot(), job_queue=FakeJobQueue())
        asyncio.run(webapp_server.grant_and_notify(app, REF, "main", 30, OWNER, None, 846))
        assert referrals.own_discount(REF) == (5, left)
    assert _q(REF, "main", 30) == (888, 2)
    _pay(890)                                            # друг заплатил снова
    assert _q(REF, "main", 30) == (846, 44)


def test_full_price_paid_does_not_spend_discount():
    _friend()
    app = SimpleNamespace(bot=_Bot(), job_queue=FakeJobQueue())
    asyncio.run(webapp_server.grant_and_notify(app, REF, "main", 30, OWNER, None, 890))
    assert referrals.own_discount(REF) == (5, 178)


def test_cancelled_payment_returns_spent_discount():
    _friend()
    p = referrals.record_payment(REF, 801, 89)
    assert referrals.own_discount(REF)[1] == 89
    referrals.cancel_payment(p["id"])
    assert referrals.own_discount(REF)[1] == 178


# ─── Накрутки ─────────────────────────────────────────────────────────────────

def test_friend_does_not_count_until_paid_aged_and_posting():
    _invite()
    assert referrals.friends(REF)["idle"] == [FRIEND]
    subscriptions.grant(FRIEND, "trial", 3, OWNER)
    _posted(FRIEND, 55)
    assert referrals.friends(REF)["idle"] == [FRIEND]    # пробный — не друг
    _pay(890, age_days=1)
    assert referrals.friends(REF)["wait"] == [FRIEND]    # неделя не прошла
    _pay(890, age_days=8)
    assert referrals.friends(REF)["active"] == [FRIEND]
    subscriptions.revoke(FRIEND)
    assert referrals.friends(REF)["idle"] == [FRIEND] and referrals.own_discount(REF)[0] == 0


def test_paid_friend_without_posts_waits():
    _invite()
    subscriptions.grant(FRIEND, "main", 30, OWNER)
    _pay(890)
    assert referrals.friends(REF)["wait"] == [FRIEND]


@pytest.mark.parametrize("sign", [1, -1])
def test_second_account_with_same_group_is_not_counted(sign):
    _posted(REF, 777)
    _friend(group=777 * sign)
    assert referrals.friends(REF)["cheat"] == [FRIEND]
    assert referrals.own_discount(REF) == (0, 0)
    assert "Не засчитаны" in bot.ref_view(REF, "b")[0]
    q = referrals.quote(FRIEND, "main", 30)
    assert q["discount"] == 0 and str(REF) in q["warning"]


def test_no_first_discount_for_second_account_seen_on_trial():
    _posted(REF, 777)
    _invite()
    subscriptions.grant(FRIEND, "trial", 3, OWNER)
    _posted(FRIEND, 777)
    assert _q(FRIEND, "main", 30) == (890, 0)
    assert "похоже на тот же человек" in _run(bot.cmd_grant, OWNER, args=[str(FRIEND), "main", "30"])[0][0]


def test_partner_gets_nothing_for_second_account():
    _partner()
    _posted(REF, 777)
    _friend(group=777, amount=10000)
    s = referrals.summary(REF)
    assert (s["cash"], s["hold"], s["cheat"]) == (0, 0, 1)
    with pytest.raises(referrals.ReferralError):
        referrals.claim(REF)


@pytest.mark.parametrize("mine", ["start", "main", "net"])
@pytest.mark.parametrize("fake", ["start", "main", "net"])
@pytest.mark.parametrize("count", [1, 3, 5, 10])
def test_paying_for_fake_friends_never_pays_off(mine, fake, count):
    """Даже с разными группами VK накрутка дороже полученной скидки за всё время."""
    subscriptions.grant(REF, mine, 1, OWNER)
    spent = 0
    for i in range(count):
        uid = 5000 + i
        _invite(uid)
        price = referrals.quote(uid, fake, 30)["amount"]
        subscriptions.grant(uid, fake, 30, OWNER)
        _pay(price, uid)
        _posted(uid, uid)
        spent += price
    saved = 0
    for _ in range(30):
        q = referrals.quote(REF, mine, 30)
        referrals.record_payment(REF, q["amount"], q["own"])
        saved += q["discount"]
    assert 0 < saved <= spent * 0.2


def test_quote_for_extra_account_plan_change_and_trial():
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE subscriptions SET expires_at = ?", (int(time.time()) + 12 * DAY,))
    assert referrals.quote(REF, "main", 0, 2)["amount"] == 356          # 890 / 30 * 12
    assert referrals.quote(REF, "net", 0)["amount"] == 400              # (1890 - 890) / 30 * 12
    assert referrals.quote(REF, "main", 30)["amount"] == 890
    assert referrals.quote(REF, "start", 0)["amount"] == 0              # возврата не предлагаем
    subscriptions.grant(OTHER, "trial", 3, OWNER)
    assert referrals.quote(OTHER, "main", 30)["amount"] == 890


# ─── Партнёры ─────────────────────────────────────────────────────────────────

def test_owner_appoints_and_removes_partner():
    out, sent = _run(bot.cmd_partner, OWNER, args=[str(REF), "25"])
    assert "партнёр, 25%" in out[0] and f"ref_{REF}" in out[0]
    assert sent[0][0] == REF and "25% деньгами" in sent[0][1]
    _friend(amount=1000)
    assert referrals.summary(REF)["cash"] == 250 and referrals.own_discount(REF) == (0, 0)
    assert "обычная рефералка" in _run(bot.cmd_partner, OWNER, args=[str(REF), "off"])[0][0]
    assert referrals.summary(REF)["cash"] == 250         # заработанное осталось
    assert referrals.record_payment(FRIEND, 1000)["cash"] == 0
    _run(bot.cmd_partner, OWNER, args=[str(REF)])
    assert referrals.partner_percent(REF) == 15
    for bad in (["1", "51"], ["1", "0"], ["1", "-1"], ["x"], [], ["1", "2", "3"], [str(OWNER), "10"]):
        assert re.search("Формат|❌", _run(bot.cmd_partner, OWNER, args=bad)[0][0])
    assert referrals.partner_percent(1) is None


def test_partner_without_subscription_works():
    _run(bot.cmd_partner, OWNER, args=["4004", "20"])
    assert referrals.bind(FRIEND, 4004, scheduler.is_admin)
    asyncio.run(bot.access_gate(_update(4004, "/ref")[0], SimpleNamespace(bot=_Bot())))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(_update(4004, "/status")[0], SimpleNamespace(bot=_Bot())))
    assert "Ты партнёр: 20%" in _run(bot.cmd_ref, 4004)[0][0]


def test_default_settings():
    assert (referrals.PERCENT, referrals.STEP_PERCENT, referrals.MAX_PERCENT, referrals.BUDGET_PERCENT,
            referrals.DISCOUNT_PERCENT, referrals.MIN_PAYOUT, referrals.HOLD_DAYS) == (15, 5, 20, 20, 15, 1000, 7)
    assert [p.price for p in subscriptions.PLANS.values()] == [0, 450, 890, 1890]


# ─── Вывод ────────────────────────────────────────────────────────────────────

def test_cash_payout_is_requested_once_and_paid():
    _partner()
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
    _partner()
    _invite()
    _pay(10000)
    pid = referrals.claim(REF)["id"]
    assert referrals.summary(REF)["requested"] == 1500
    _run(bot.ref_button, OWNER, data=f"ref_rej_{pid}")
    s = referrals.summary(REF)
    assert (s["cash"], s["requested"], s["paid"]) == (1500, 0, 0)


@pytest.mark.parametrize("uid", [REF, 8, FRIEND])
def test_only_owner_closes_payouts(uid):
    _partner()
    _invite()
    _pay(10000)
    pid = referrals.claim(REF)["id"]
    assert _run(bot.ref_button, uid, data=f"ref_paid_{pid}")[0] == ["Недоступно"]
    assert len(referrals.pending_payouts()) == 1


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
                          (bot.cmd_partner, [str(uid), "50"])):
        assert _run(handler, uid, args=args) == ([], [])
    assert len(referrals.get_payments(REF)) == 1 and referrals.partner_percent(uid) is None


# ─── Команды владельца и панель ───────────────────────────────────────────────

def test_paid_and_refund_commands():
    _partner()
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
    _partner()
    _invite()
    p = _pay(10000)
    referrals.claim(REF)
    assert "уже выведен" in _run(bot.cmd_refund, OWNER, args=[str(p["id"])])[0][0]


def test_grant_suggests_price_and_owner_sees_partners():
    _invite()
    out, _ = _run(bot.cmd_grant, OWNER, args=[str(FRIEND), "main", "30"])
    assert f"/paid {FRIEND} 757" in out[0] and "скидка 133 ₽" in out[0]
    _partner()
    _pay(10000)
    referrals.claim(REF)
    out, _ = _run(bot.cmd_ref, OWNER)
    assert "партнёр 15%, должен 1500 ₽" in out[0] and "Пришло 1, засчитано 0" in out[0] and "Вывод №" in out[1]


@pytest.mark.parametrize("amount", ["890", -1, 1.5, True, 10**9, None])
def test_bad_amount_does_not_grant(amount):
    app = SimpleNamespace(bot=_Bot(), job_queue=FakeJobQueue())
    with pytest.raises(subscriptions.SubscriptionError):
        asyncio.run(webapp_server.grant_and_notify(app, FRIEND, "main", 30, OWNER, 1, amount))
    assert db.get_subscription(FRIEND) is None


def test_panel_records_payment_and_quotes():
    from test_webapp import call
    _invite()
    _partner()
    path = f"/api/users/{FRIEND}"
    quote, bad, grant, user = call(
        ("GET", path + "/quote?plan=main&days=30&accounts=1", None),
        ("GET", path + "/quote?plan=main&days=x&accounts=1", None),
        ("POST", path + "/subscription", {"plan": "main", "days": 30, "accounts": 1, "amount": 757}),
        ("GET", path, None))
    assert quote == (200, {"amount": 757, "full": 890, "discount": 133, "own": 0, "warning": ""}) and bad[0] == 400 and grant[0] == 200
    assert user[1]["payments"][0]["amount"] == 757
    assert referrals.summary(REF)["hold"] == 113


def test_panel_manages_partner():
    from test_webapp import call
    path = f"/api/users/{REF}"
    ok, bad, text, user, off, admin = call(
        ("POST", path + "/partner", {"percent": 20}), ("POST", path + "/partner", {"percent": 99}),
        ("POST", path + "/partner", {"percent": "20"}), ("GET", path, None),
        ("POST", path + "/partner", {"percent": None}), ("POST", f"/api/users/{OWNER}/partner", {"percent": 20}))
    assert ok[0] == off[0] == 200 and bad[0] == text[0] == admin[0] == 400
    assert user[1]["referral"]["partner"] == 20 and referrals.partner_percent(REF) is None


def test_payments_table_gets_discount_column():
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("ALTER TABLE payments DROP COLUMN discount")
    db.init_db()
    assert referrals.record_payment(REF, 100, 10)["id"]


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
