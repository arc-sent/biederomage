"""Подписки: выдача, срок, лимиты в планировщике и доступ к боту."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytz
from telegram.ext import ApplicationHandlerStop

import bot
import db
import scheduler
import subscriptions
from conftest import FakeJobQueue, make_source_db

DAY = 86400
UID = 1001


class _Morning(datetime):
    @classmethod
    def now(cls, tz=None):
        return pytz.timezone("Europe/Moscow").localize(datetime(2026, 7, 23, 0, 30))


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


@pytest.fixture(autouse=True)
def _admins(monkeypatch):
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {8, 9})   # 8 — второй админ, не владелец
    monkeypatch.setattr(scheduler, "OWNER_ID", 9)
    monkeypatch.setattr(bot, "ADMIN_IDS", {8, 9})
    monkeypatch.setattr(bot, "ALLOWED_IDS", set())
    monkeypatch.setattr(bot, "ALLOW_EVERYONE", False)
    bot._seen.clear()
    bot._denied_replied.clear()


def _expire(uid=UID):
    with db._connect() as conn:
        conn.execute("UPDATE subscriptions SET expires_at = ? WHERE telegram_id = ?",
                     (int(time.time()) - 5, uid))


def _rules(tmp_path, n_groups=1, rules_per_group=1, per_day=5):
    acc = db.add_account(UID, "A", "vk1.a." + "x" * 40)
    ids = []
    for g in range(n_groups):
        db.add_group(UID, 100 + g, f"G{g}", acc)
    for i in range(rules_per_group):
        path = str(tmp_path / f"s{i}.db")
        make_source_db(path, [(f"{i}-{v}", "u", f"http://x/{i}/{v}", "t", 10, "2026-01-01")
                              for v in range(30)])
        db.add_source(UID, f"S{i}", path, None)
    for g in db.get_groups(UID):
        for s in db.get_sources(UID):
            db.add_rule(UID, s["id"], g["id"])
    for r in db.get_rules(UID):
        db.update_rule(r["id"], videos_per_day=per_day, enabled=1)
        ids.append(r["id"])
    return ids


def _plan_all(monkeypatch):
    monkeypatch.setattr(scheduler, "datetime", _Morning)
    return [scheduler.plan_rule(FakeJobQueue(), r) for r in db.get_enabled_rules()]


def test_grant_extends_and_revoke_ends():
    db.ensure_user(UID)
    first = subscriptions.grant(UID, "start", 10, 9)["sub"]["expires_at"]
    assert subscriptions.grant(UID, "main", 5, 9)["sub"]["expires_at"] == first + 5 * DAY
    assert subscriptions.grant(UID, "main", 0, 9)["sub"]["expires_at"] == first + 5 * DAY
    assert subscriptions.revoke(UID)
    assert not subscriptions.is_active(db.get_subscription(UID))
    with pytest.raises(subscriptions.SubscriptionError):
        subscriptions.grant(UID, "main", 0, 9)
    again = subscriptions.grant(UID, "main", 1, 9)["sub"]["expires_at"]
    assert abs(again - time.time() - DAY) < 5          # истёкший срок не «догоняется»
    assert not subscriptions.revoke(424242)


@pytest.mark.parametrize("uid,plan,days", [
    (UID, "gold", 3), (UID, "start", -1), (UID, "start", 367), (UID, "start", "3"),
    (UID, "start", True), (UID, "start", 2.5), (UID, "start", None), (0, "start", 3), (-5, "start", 3)])
def test_grant_rejects_bad_input(uid, plan, days):
    with pytest.raises(subscriptions.SubscriptionError):
        subscriptions.grant(uid, plan, days, 9)
    assert db.get_subscriptions() == []


def test_access_follows_subscription_over_whitelist(monkeypatch):
    assert not bot._is_allowed(UID)
    subscriptions.grant(UID, "trial", 3, 9)
    assert bot._is_allowed(UID)
    _expire()
    monkeypatch.setattr(bot, "ALLOWED_IDS", {UID, 2})
    assert not bot._is_allowed(UID)      # истекла — белый список не спасает
    assert bot._is_allowed(2)            # без подписки белый список работает как раньше
    subscriptions.grant(9, "trial", 1, 9)
    _expire(9)
    assert bot._is_allowed(9)


def test_group_limit_comes_from_plan():
    acc = db.add_account(UID, "A", "vk1.a." + "x" * 40) if db.ensure_user(UID) is None else None
    subscriptions.grant(UID, "start", 3, 9)
    for i in range(3):
        db.add_group(UID, i + 1, "g", acc)
    with pytest.raises(db.GroupLimitError):
        db.add_group(UID, 50, "g", acc)
    db.add_group(UID, 1, "новое имя", acc)   # обновление существующей лимит не задевает


def test_daily_limit_is_per_group_across_rules(tmp_path, monkeypatch):
    db.ensure_user(UID)
    _rules(tmp_path, rules_per_group=2)
    subscriptions.grant(UID, "start", 3, 9)
    assert sum(_plan_all(monkeypatch)) == 3
    assert sum(_plan_all(monkeypatch)) == 0


@pytest.mark.parametrize("admin", [False, True])
def test_three_videos_a_day_for_everyone(tmp_path, monkeypatch, admin):
    db.ensure_user(UID)
    if admin:
        monkeypatch.setattr(scheduler, "ADMIN_IDS", {UID})
    _rules(tmp_path, rules_per_group=2)
    assert _plan_all(monkeypatch) == [3, 0]


def test_smaller_plan_keeps_first_groups_only(tmp_path, monkeypatch):
    db.ensure_user(UID)
    _rules(tmp_path, n_groups=3)
    subscriptions.grant(UID, "trial", 3, 9)
    assert _plan_all(monkeypatch) == [3, 0, 0]


def test_expired_plans_nothing(tmp_path, monkeypatch):
    db.ensure_user(UID)
    _rules(tmp_path)
    subscriptions.grant(UID, "start", 3, 9)
    _expire()
    assert _plan_all(monkeypatch) == [0]


def test_plan_user_reset_rebuilds_queue(tmp_path, monkeypatch):
    db.ensure_user(UID)
    _rules(tmp_path, n_groups=2)
    assert _plan_all(monkeypatch) == [3, 3]
    result = subscriptions.grant(UID, "trial", 3, 9)
    assert result["shrunk"]
    asyncio.run(scheduler.plan_user(FakeJobQueue(), UID, reset=True))
    assert len(db.get_scheduled_posts()) == 3


def test_expired_post_is_dropped_without_marking_video(tmp_path, monkeypatch):
    db.ensure_user(UID)
    rid = _rules(tmp_path)[0]
    _plan_all(monkeypatch)
    subscriptions.grant(UID, "start", 3, 9)
    _expire()
    post = db.get_scheduled_posts()[0]

    async def no_download(*args, **kwargs):
        raise AssertionError("ролик не должен скачиваться")
    monkeypatch.setattr(scheduler, "_download", no_download)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"scheduled_post_id": post["id"]}), bot=_Bot(), job_queue=FakeJobQueue())
    asyncio.run(scheduler._publish_job(ctx))
    assert post["id"] not in {p["id"] for p in db.get_scheduled_posts()}
    assert db.get_published_ids(rid) == set()


def test_expired_sources_are_not_parsed(monkeypatch):
    import account_source
    db.ensure_user(UID)
    db.add_source(UID, "S", "", None, kind="account", account="nick")
    subscriptions.grant(UID, "start", 3, 9)
    calls = []
    monkeypatch.setattr(account_source, "refresh_account",
                        lambda *a: calls.append(a) or {"username": "n", "added": 0})
    assert asyncio.run(scheduler.refresh_account_sources(None)) == 1
    _expire()
    assert asyncio.run(scheduler.refresh_account_sources(None)) == 0
    assert len(calls) == 1


def test_reminders_are_sent_once_per_stage():
    subscriptions.grant(UID, "start", 2, 9)
    ctx = SimpleNamespace(bot=_Bot())
    asyncio.run(scheduler.subscription_reminder_job(ctx))
    asyncio.run(scheduler.subscription_reminder_job(ctx))
    assert sorted(c for c, _ in ctx.bot.sent) == [9, UID]
    _expire()
    asyncio.run(scheduler.subscription_reminder_job(ctx))
    asyncio.run(scheduler.subscription_reminder_job(ctx))
    assert len(ctx.bot.sent) == 4
    assert "закончилась" in ctx.bot.sent[2][1]


def _start(uid, text="/start", chat="private"):
    replies = []

    async def reply_text(text, **kwargs):
        replies.append(text)
    user = SimpleNamespace(id=uid, username="nick", full_name="Имя")
    return SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(type=chat),
                           message=SimpleNamespace(text=text, reply_text=reply_text)), replies


def test_stranger_gets_id_and_admin_gets_one_request():
    ctx = SimpleNamespace(bot=_Bot())
    for text, chat in (("привет", "private"), ("/start", "group"), ("/start", "private"), ("/start", "private")):
        upd, replies = _start(77, text, chat)
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot.access_gate(upd, ctx))
        if (text, chat) != ("/start", "private"):
            assert replies == []
    assert [c for c, _ in ctx.bot.sent] == [9]
    assert db.get_user(77)["username"] == "nick"


def test_users_and_grant_are_owner_only():
    app = SimpleNamespace(bot=_Bot(), job_queue=FakeJobQueue())
    ctx = SimpleNamespace(args=["77", "trial", "3"], application=app)
    for uid in (5, 8):
        upd, replies = _start(uid)
        asyncio.run(bot.cmd_grant(upd, ctx))
        asyncio.run(bot.cmd_users(upd, ctx))
        assert db.get_subscription(77) is None and replies == []
        assert bot.BTN_USERS not in str(bot.main_keyboard(uid).to_dict())
    assert bot.BTN_USERS in str(bot.main_keyboard(9).to_dict())
    upd, replies = _start(9)
    asyncio.run(bot.cmd_grant(upd, ctx))
    assert subscriptions.is_active(db.get_subscription(77)) and "✅" in replies[0]
    ctx.args = ["77", "gold", "3"]
    asyncio.run(bot.cmd_grant(upd, ctx))
    assert replies[1].startswith("❌")
    asyncio.run(bot.cmd_users(upd, ctx))
    assert "Пробный" in replies[2]


def test_old_users_table_is_migrated():
    with db._connect() as conn:
        conn.execute("DROP TABLE subscriptions")
        for col in ("username", "name", "first_seen", "last_seen"):
            conn.execute(f"ALTER TABLE users DROP COLUMN {col}")
        conn.execute("INSERT INTO users (telegram_id) VALUES (5)")
    db.init_db()
    assert db.touch_user(5, "n", "N") is False
    assert db.get_user(5)["name"] == "N"
