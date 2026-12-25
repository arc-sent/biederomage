"""«Микс», лимит 3 ролика в день на группу, оплаченные VK-аккаунты и метрика режимов."""

import asyncio
import re
import sqlite3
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
from test_publish_flow import _Ctx, pipeline as publish_pipeline

UID, OTHER, OWNER = 1001, 2002, 9
MSK = pytz.timezone("Europe/Moscow")
pipeline = publish_pipeline


@pytest.fixture(autouse=True)
def _ids(monkeypatch):
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(scheduler, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(bot, "ALLOWED_IDS", {UID, OTHER})
    bot._account_asked.clear()


def _clock(monkeypatch, day, hour=0):
    fixed = MSK.localize(datetime(2027, 1, day, hour, 30))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(db.time, "time", lambda: fixed.timestamp())
    return fixed


@pytest.fixture
def make(tmp_path):
    """make(источников, групп, роликов в источнике) → id микса (запущен)."""
    def build(n_sources=3, n_groups=2, n_videos=20, enabled=True, first=0):
        db.ensure_user(UID)
        acc = db.get_accounts(UID)[0]["id"] if db.get_accounts(UID) else db.add_account(
            UID, "A", "vk1.a." + "x" * 40)
        mix = db.add_source(UID, f"🎲 M{first}", "", None, kind="mix", account_id=acc)
        for i in range(first, first + n_sources):
            path = str(tmp_path / f"s{i}.db")
            make_source_db(path, [(f"{i}-{v:03}", "u", f"http://x/{i}/{v}", "t", 10, f"2026-01-{v % 28 + 1:02}")
                                  for v in range(n_videos)])
            db.set_mix_source(mix, db.add_source(UID, f"S{i}", path, None, account_id=acc), True)
        for g in range(first, first + n_groups):
            db.add_group(UID, 100 + g, f"G{g}", acc)
            gid = next(x["id"] for x in db.get_groups(UID) if x["vk_group_id"] == 100 + g)
            db.add_rule(UID, mix, gid, enabled=enabled)
        return mix
    return build


def _plan():
    return [scheduler.plan_rule(FakeJobQueue(), r) for r in db.get_enabled_rules()]


def _publish_all():
    for p in db.get_scheduled_posts():
        db.mark_published(p["rule_id"], p["tt_video_id"], p["source_id"])
        db.delete_scheduled_post(p["id"])


# ─── Раздача роликов ──────────────────────────────────────────────────────────

def test_each_group_gets_quota_and_no_video_repeats(make, monkeypatch):
    _clock(monkeypatch, 1)
    make(n_sources=5, n_groups=4)
    assert _plan() == [3, 3, 3, 3]
    assert _plan() == [0, 0, 0, 0]   # повторный прогон не добавляет
    posts = db.get_scheduled_posts()
    assert len({p["tt_video_id"] for p in posts}) == 12
    for rid in {p["rule_id"] for p in posts}:   # три ролика — из трёх разных источников
        assert len({p["source_id"] for p in posts if p["rule_id"] == rid}) == 3


def test_yesterdays_sources_are_not_repeated_while_others_exist(make, monkeypatch):
    make(n_sources=6, n_groups=1, n_videos=40)
    previous = None
    for day in range(1, 8):
        _clock(monkeypatch, day)
        assert _plan() == [3]
        today = {p["source_id"] for p in db.get_scheduled_posts()}
        assert not previous or not today & previous
        previous = today
        _clock(monkeypatch, day, hour=15)
        _publish_all()


def test_choice_is_random_between_days(make, monkeypatch):
    make(n_sources=10, n_groups=1, n_videos=60)
    seen = set()
    for day in range(1, 15):
        _clock(monkeypatch, day)
        _plan()
        seen.add(frozenset(p["source_id"] for p in db.get_scheduled_posts()))
        _clock(monkeypatch, day, hour=15)
        _publish_all()
    assert len(seen) > 5


def test_empty_and_broken_sources_are_replaced_by_others(make, monkeypatch, tmp_path):
    _clock(monkeypatch, 1)
    mix = make(n_sources=2, n_groups=1)
    acc = db.get_accounts(UID)[0]["id"]
    make_source_db(str(tmp_path / "empty.db"), [])
    db.set_mix_source(mix, db.add_source(UID, "пусто", str(tmp_path / "empty.db"), None, account_id=acc), True)
    db.set_mix_source(mix, db.add_source(UID, "нет файла", "/нет.db", None, account_id=acc), True)
    assert _plan() == [3]
    assert db.count_errors(UID) == 0


def test_all_sources_broken_is_reported(make, monkeypatch):
    _clock(monkeypatch, 1)
    mix = make(n_sources=1, n_groups=1)
    db.set_source_db_path(db.get_mix_sources(mix)[0]["id"], "/нет.db")
    assert _plan() == [0]
    assert db.count_errors(UID) == 1


def test_history_outlives_rules_and_covers_plain_rules(make, monkeypatch):
    _clock(monkeypatch, 1)
    mix = make(n_sources=1, n_groups=2, n_videos=4)
    source, r1 = db.get_mix_sources(mix)[0], db.get_rules(UID)[0]
    plain = db.add_rule(UID, source["id"], r1["group_id"])
    db.mark_published(plain, "0-000")
    db.mark_published(r1["id"], "0-001", source["id"])
    db.delete_rule(plain)
    db.delete_rule(r1["id"])
    _clock(monkeypatch, 2)
    assert _plan() == [2]
    assert {p["tt_video_id"] for p in db.get_scheduled_posts()} == {"0-002", "0-003"}


def test_repeats_only_in_other_group_after_a_month(make, monkeypatch):
    _clock(monkeypatch, 1)
    make(n_sources=1, n_groups=2, n_videos=1)
    r1, r2 = db.get_rules(UID)
    db.mark_published(r1["id"], "0-000")
    for r in (r1, r2):
        db.update_rule(r["id"], allow_repost=1)
    _clock(monkeypatch, 20)
    assert _plan() == [0, 0]
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE post_history SET published_at = published_at - ?", (31 * 86400,))
    assert _plan() == [0, 1]   # в своей группе — никогда


def test_replacement_and_test_button_use_mix(make, monkeypatch):
    _clock(monkeypatch, 1, hour=12)
    make(n_sources=2, n_groups=1)
    rid = db.get_rules(UID)[0]["id"]
    assert scheduler.schedule_replacement(FakeJobQueue(), rid)
    ok, text = scheduler.schedule_test_now(FakeJobQueue(), rid)
    assert ok, text
    assert len({p["tt_video_id"] for p in db.get_scheduled_posts()}) == 2


def test_stock_and_low_stock_warning(make):
    mix = make(n_sources=2, n_groups=2, n_videos=6)
    rules = db.get_rules(UID)
    assert scheduler.mix_stock(rules) == (12, 2)
    assert "хватит примерно на 2 дн" in scheduler.build_daily_report(UID)
    text, _ = bot.mix_view(UID, db.get_source(mix))
    assert "Новых роликов: 12" in text and "скоро кончатся" in text
    for r in rules:
        db.update_rule(r["id"], allow_repost=1)
    assert "хватит" not in scheduler.build_daily_report(UID)


def test_backlog_counts_mix_sources(make):
    mix = make(n_sources=2, n_groups=4)
    result = scheduler._rules_by_source(db.get_enabled_rules())
    assert set(result) == {s["id"] for s in db.get_mix_sources(mix)}
    for rules in result.values():
        assert [r["videos_per_day"] for r in rules] == [6]   # 12 в день на 2 источника
        assert scheduler._min_remaining(rules, 18) == 18


# ─── Три ролика в день ────────────────────────────────────────────────────────

def test_day_limit_survives_rule_recreation(make, monkeypatch):
    _clock(monkeypatch, 1)
    mix = make(n_sources=3, n_groups=1)
    _plan()
    _clock(monkeypatch, 1, hour=12)
    _publish_all()
    rule = db.get_rules(UID)[0]
    db.delete_rule(rule["id"])
    db.add_rule(UID, mix, rule["group_id"])
    assert _plan() == [0]


def test_fourth_post_of_the_day_is_not_published(make, pipeline):
    make(n_sources=1, n_groups=1)
    rid = db.get_rules(UID)[0]["id"]
    rule = db.get_rule(rid)

    def publish(vid):
        pid = scheduler._add_post(FakeJobQueue(), rule, {"tt_video_id": vid, "url": "https://www.tiktok.com/@a/video/1",
                                                         "title": "t", "source_id": rule["source_id"]}, int(time.time()))
        asyncio.run(scheduler._publish_job(_Ctx(pid)))
    for i in range(4):
        publish(f"v{i}")
    assert len(pipeline["uploads"]) == 3
    assert db.get_scheduled_posts() == [] and "v3" not in db.get_published_ids(rid)
    assert scheduler.schedule_test_now(FakeJobQueue(), rid)[0] is False


def test_rule_value_is_capped_at_three():
    db.ensure_user(UID)
    assert bot._parse_rule_value("nday", "3", UID) == ({"videos_per_day": 3}, None)
    assert "от 1 до 3" in bot._parse_rule_value("nday", "4", UID)[1]


# ─── Оплаченные аккаунты ──────────────────────────────────────────────────────

class _Query:
    def __init__(self, data=""):
        self.data, self.texts, self.kbs, self.answers = data, [], [], []
        self.message = SimpleNamespace(reply_text=self._reply, chat_id=1)

    async def _reply(self, text, reply_markup=None):
        self.texts.append(text)

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.texts.append(text)
        self.kbs.append(reply_markup)


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))


def _press(handler, data, uid=UID, user_data=None):
    q = _Query(data)
    ctx = SimpleNamespace(user_data={} if user_data is None else user_data, bot=_Bot(), job_queue=FakeJobQueue())
    update = SimpleNamespace(callback_query=q, message=None, effective_user=SimpleNamespace(id=uid, full_name="Иван"))
    result = asyncio.run(handler(update, ctx))
    return q, ctx, result


def test_new_account_needs_payment():
    db.ensure_user(UID)
    subscriptions.grant(UID, "main", 30, OWNER)
    db.add_account(UID, "A", "vk1.a." + "x" * 40)
    q, _, state = _press(bot.acc_button, "acc_add")
    assert "ещё один тариф «Основной»" in q.texts[0] and "до 10 групп" in q.texts[0]
    assert state != bot.ACC_NAME
    before = db.get_subscription(UID)["expires_at"]
    subscriptions.grant(UID, "main", 0, OWNER, 2)
    assert db.get_subscription(UID)["expires_at"] == before
    assert _press(bot.acc_button, "acc_add")[2] == bot.ACC_NAME
    subscriptions.grant(UID, "main", 30, OWNER)            # продление число аккаунтов не сбрасывает
    assert db.get_subscription(UID)["accounts"] == 2


def test_account_request_reaches_owner_once():
    db.ensure_user(UID)
    subscriptions.grant(UID, "net", 30, OWNER)
    _, ctx, _ = _press(bot.acc_button, "acc_ask")
    chat, text = ctx.bot.sent[0]
    assert chat == OWNER and f"/grant {UID} net 0 2" in text
    assert _press(bot.acc_button, "acc_ask")[1].bot.sent == []


def test_token_is_not_saved_over_paid_limit():
    db.ensure_user(UID)
    db.add_account(UID, "A", "vk1.a." + "x" * 40)
    sent, deleted = [], []

    async def send_message(text, reply_markup=None):
        sent.append(text)

    async def delete():
        deleted.append(1)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=UID),
                             message=SimpleNamespace(text="vk1.a." + "y" * 60, delete=delete),
                             effective_chat=SimpleNamespace(send_message=send_message))
    asyncio.run(bot.acc_token(update, SimpleNamespace(user_data={})))
    assert len(db.get_accounts(UID)) == 1 and deleted and "🔒" in sent[0]


def test_admin_accounts_are_unlimited():
    assert scheduler.account_limit(OWNER) is None
    assert scheduler.account_limit(UID) == 1


def test_unpaid_account_stops_and_paid_one_works(make, monkeypatch):
    _clock(monkeypatch, 1)
    make(n_sources=2, n_groups=1)
    second = db.add_account(UID, "B", "vk1.a." + "z" * 40)
    db.add_group(UID, 900, "На втором", second)
    gid = db.get_groups(UID, account_id=second)[0]["id"]
    db.add_rule(UID, db.get_sources(UID)[0]["id"], gid)
    subscriptions.grant(UID, "start", 30, OWNER, 2)
    assert _plan() == [3, 3]
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("DELETE FROM scheduled_posts")
    assert subscriptions.grant(UID, "start", 0, OWNER, 1)["shrunk"]
    assert _plan() == [3, 0]


@pytest.mark.parametrize("accounts", [0, -1, 21, True, "2", 1.5])
def test_bad_account_number_is_refused(accounts):
    with pytest.raises(subscriptions.SubscriptionError):
        subscriptions.grant(UID, "main", 3, OWNER, accounts)


# ─── Кнопки ───────────────────────────────────────────────────────────────────

def test_create_and_run_mix_from_buttons(make, monkeypatch):
    make(n_sources=2, n_groups=2)
    db.delete_source(db.get_mixes(UID)[0]["id"])
    assert db.get_rules(UID) == [] and len(db.get_sources(UID)) == 2
    user_data = {}
    assert "mix_new" in str(_press(bot.rules_button, "rule_add")[0].kbs[0])
    assert _press(bot.mix_name_start, "mix_new", user_data=user_data)[2] == bot.MIX_NAME
    replies = []

    async def reply_text(text, reply_markup=None):
        replies.append((text, reply_markup))
    asyncio.run(bot.mix_name_save(
        SimpleNamespace(effective_user=SimpleNamespace(id=UID), message=SimpleNamespace(text="Roblox", reply_text=reply_text)),
        SimpleNamespace(user_data=user_data)))
    mix = db.get_mixes(UID)[0]
    assert mix["name"] == "🎲 Roblox" and "источники" in replies[0][0]
    assert "Сначала отметь" in _press(bot.mix_button, f"mix_run_{mix['id']}")[0].answers[0]
    for s in db.get_sources(UID):
        _press(bot.mix_button, f"mix_s_{mix['id']}_{s['id']}")
    for g in db.get_groups(UID):
        _press(bot.mix_button, f"mix_g_{mix['id']}_{g['id']}")
    assert [r["enabled"] for r in db.get_rules(UID)] == [0, 0]   # до «Запустить» ничего не выходит
    q, _, _ = _press(bot.mix_button, f"mix_run_{mix['id']}")
    assert "Работает" in q.texts[0] and len(db.get_scheduled_posts()) == 6
    assert "🎲 Roblox · 2 ист. → 2 гр." in str(bot.rules_kb(UID))
    _press(bot.mix_button, f"mix_pause_{mix['id']}")
    assert not any(r["enabled"] for r in db.get_rules(UID))


def test_group_lives_in_one_mix_and_inherits_settings(make):
    first = make(n_sources=1, n_groups=2)
    second = make(n_sources=1, n_groups=1, first=5)
    group = db.get_groups(UID)[0]["id"]
    assert "уже в" in _press(bot.mix_button, f"mix_g_{second}_{group}")[0].answers[0]
    _press(bot.mix_button, f"mix_g_{first}_{group}")            # убрали из первого
    for r in db.get_rules(UID):
        if r["source_id"] == second:
            db.update_rule(r["id"], description="общее", videos_per_day=2)
    _press(bot.mix_button, f"mix_g_{second}_{group}")
    new = next(r for r in db.get_rules(UID) if r["group_id"] == group)
    assert (new["source_id"], new["description"], new["videos_per_day"], new["enabled"]) == (second, "общее", 2, 1)


def test_plain_rules_of_mix_groups_can_be_switched_off(make):
    mix = make(n_sources=1, n_groups=1)
    plain = db.add_rule(UID, db.get_sources(UID)[0]["id"], db.get_groups(UID)[0]["id"])
    assert "обычные правила (1)" in bot.mix_view(UID, db.get_source(mix))[0]
    assert "просят 6 видео" in bot.rule_detail_text(db.get_rule(plain))
    _press(bot.mix_button, f"mix_old_{mix}")
    assert db.get_rule(plain)["enabled"] == 0


def test_bulk_settings_apply_to_whole_mix(make):
    mix = make(n_sources=1, n_groups=3)
    user_data = {}
    q, _, _ = _press(bot.mix_button, f"mix_set_{mix}", user_data=user_data)
    assert "Выбрано правил: 3" in q.texts[0] and len(user_data["bulk_rules"]) == 3


ACTIONS = ["open", "run", "pause", "rep", "old", "set", "each", "done", "del", "delok", "srcs", "grps", "name"]


@pytest.mark.parametrize("tail", [f"{a}_{{}}" for a in ACTIONS] + ["s_{}_1", "g_{}_1", "srcs_{}_1"])
def test_stranger_cannot_press_mix_buttons(make, tail):
    data = "mix_" + tail.format(make(n_sources=1, n_groups=1))
    assert bot._owns_callback_target(UID, data)
    assert not bot._owns_callback_target(OTHER, data)
    q = _Query(data)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=OTHER, username=None, full_name="X"),
                             callback_query=q, message=None)
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(update, None))


def test_ordinary_source_or_garbage_is_not_a_mix(make):
    make(n_sources=1, n_groups=1)
    for data in (f"mix_open_{db.get_sources(UID)[0]['id']}", "mix_open_", "mix_open_²", "mix_open_1_2_3", "mix_open_999"):
        assert not bot._owns_callback_target(UID, data)


def test_foreign_source_and_group_do_not_get_into_mix(make):
    mix = make(n_sources=1, n_groups=1)
    db.ensure_user(OTHER)
    acc = db.add_account(OTHER, "B", "vk1.a." + "x" * 40)
    db.add_group(OTHER, 7, "Чужая", acc)
    source = db.add_source(OTHER, "Чужой", "/x.db", None, account_id=acc)
    _press(bot.mix_button, f"mix_s_{mix}_{source}")
    _press(bot.mix_button, f"mix_g_{mix}_{db.get_groups(OTHER)[0]['id']}")
    assert len(db.get_mix_sources(mix)) == 1 and len(bot._mix_rules(UID, mix)) == 1


def test_every_mix_button_has_a_handler(make):
    mix = make(n_sources=20, n_groups=20)
    src = open(bot.__file__, encoding="utf-8").read()
    patterns = [re.compile(p) for p in re.findall(r'pattern=r"(\^(?:mix|rule|noop)[^"]+)"', src)]
    patterns += [re.compile(p) for p in re.findall(r'pattern=r"(\^\([^"]+[$)])"', src) if p.count("(") == p.count(")")]
    views = [bot.mix_view(UID, db.get_source(mix)), bot._mix_picker(UID, db.get_source(mix), "s"),
             bot._mix_picker(UID, db.get_source(mix), "g", 1)]
    kbs = [kb for _, kb in views] + [_press(bot.mix_button, f"mix_{a}_{mix}")[0].kbs[0] for a in ("each", "del")]
    for kb in kbs:
        buttons = [b.callback_data for row in kb.inline_keyboard for b in row]
        assert len(buttons) < 100
        for data in buttons:
            assert any(p.match(data) for p in patterns), data
            assert len(data.encode()) <= 64


# ─── Статус, метрика, миграция ────────────────────────────────────────────────

def test_status_is_split_and_mix_is_one_line(make):
    make(n_sources=2, n_groups=30)
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=UID), message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(bot.cmd_status(update, SimpleNamespace(user_data={})))
    assert len(sent) == 1 and "→ 30 гр." in sent[0] and "осталось 40" in sent[0]
    assert "→ 30 гр." in bot._build_stats_text(UID, "week", {})
    parts = bot._split_message(["x" * 90] * 100)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)


def test_mode_metrics(make):
    make(n_sources=2, n_groups=3)
    db.touch_user(UID, None, "Иван")
    db.ensure_user(OTHER)
    acc = db.add_account(OTHER, "B", "vk1.a." + "x" * 40)
    db.add_group(OTHER, 7, "G", acc)
    plain = db.add_rule(OTHER, db.add_source(OTHER, "S", "/x.db", None, account_id=acc), db.get_groups(OTHER)[0]["id"])
    for vid in "abc":
        db.mark_published(db.get_rules(UID)[0]["id"], vid)
    db.mark_published(plain, "z")
    db.delete_rule(plain)   # ролики удалённого правила из метрики не пропадают
    text = bot.modes_text()
    assert "за 30 дн 3 (75%)" in text and "за 30 дн 1 (25%)" in text
    assert "быстрее растёт: 🎲 Микс" in text and "Иван: 🎲 Микс 3 / 3" in text


def test_modes_are_owner_only(make):
    make()
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)
    for uid in (UID, OWNER):
        asyncio.run(bot.cmd_modes(SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                                                  message=SimpleNamespace(reply_text=reply_text)), None))
    assert len(sent) == 1


def test_old_database_is_migrated(make):
    make(n_sources=1, n_groups=1)
    rid = db.get_rules(UID)[0]["id"]
    subscriptions.grant(UID, "main", 3, OWNER)
    db.mark_published(rid, "старый")
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("DROP TABLE post_history")
        conn.execute("ALTER TABLE subscriptions DROP COLUMN accounts")
        conn.execute("ALTER TABLE rules DROP COLUMN created_at")
        conn.execute("ALTER TABLE scheduled_posts DROP COLUMN source_id")
    db.init_db()
    db.init_db()
    assert db.get_history_ids(UID) == {"старый"}
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM post_history").fetchone()[0] == 1
    assert db.get_subscription(UID)["accounts"] == 1
