"""Выключатель уведомлений, отчёт за день и массовая настройка правил."""

import asyncio
import sqlite3
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

import banner
import bot
import db
import scheduler
from conftest import FakeJobQueue
from test_plan_rule import _make_rule_with_source
from test_publish_flow import _Ctx, _queue, pipeline as publish_pipeline
from vk import VKError

UID, STRANGER = 1001, 2002


# ─── Уведомления и отчёт ──────────────────────────────────────────────────────

pipeline = publish_pipeline   # фикстура из test_publish_flow


@pytest.fixture
def rule(user_group_source, tmp_path):
    return _make_rule_with_source(user_group_source, tmp_path, n_videos=5)


def _publish(rid, vid="v1"):
    ctx = _Ctx(_queue(rid, vid))
    asyncio.run(scheduler._publish_job(ctx))
    return ctx.bot.sent


def test_posts_can_be_muted_but_still_counted(rule, pipeline):
    assert "✅ Опубликовано" in _publish(rule, "a")[0]
    db.set_notify(UID, posts=False)
    assert _publish(rule, "b") == []
    pipeline["vk_errors"] = [VKError(15, "Access denied")] * 5
    assert _publish(rule, "c") == []
    assert len(pipeline["uploads"]) == 2
    assert [r["ok"] for r in db.get_post_results(UID, 0, 2**40)] == [1, 1, 0]
    assert db.get_notify(UID) == (False, True)   # отчёт выключается отдельно


def test_report_numbers_and_reasons(user_group_source, monkeypatch):
    for i in range(37):
        db.add_post_result(UID, f"Группа {i % 4}", True)
    for _ in range(2):
        db.add_post_result(UID, "Сломанная", False, "VK, код 15")
    db.add_post_result(UID, "Сломанная", False, scheduler.BAD_TOKEN_REASON)
    monkeypatch.setattr(scheduler, "ADMIN_IDS", set())
    text = scheduler.build_daily_report(UID)
    assert "37 из 40 (92%)" in text and "Не вышло: 3 (8%)" in text
    assert "Сломанная — 3" in text and "сменить токен" in text
    assert "код 15" not in text and "Причины" not in text   # причины видят только админы
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {UID})
    assert "VK, код 15 — 2" in scheduler.build_daily_report(UID)


def test_report_ignores_others_and_old_posts(user_group_source):
    db.ensure_user(STRANGER)
    db.add_post_result(STRANGER, "Чужая", True)
    db.add_post_result(UID, "Старая", True)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE post_results SET created_at = ? WHERE telegram_id = ?",
                     (int(time.time()) - 90000, UID))
    assert "Публикаций не было" in scheduler.build_daily_report(UID)


@pytest.mark.parametrize("part,total,expected", [(0, 5, 0), (5, 5, 100), (999, 1000, 99), (1, 1000, 1)])
def test_percent_never_hides_failures(part, total, expected):
    assert scheduler._percent(part, total) == expected


def test_report_job_respects_switch_and_survives_errors(rule, monkeypatch):
    sent = []

    async def send_message(uid, text, **kw):
        sent.append(uid)
        raise RuntimeError("бот заблокирован")
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    asyncio.run(scheduler.daily_report_job(ctx))
    assert sent == [UID]
    db.set_notify(UID, report=False)
    asyncio.run(scheduler.daily_report_job(ctx))
    assert sent == [UID]
    db.set_notify(UID, report=True)
    monkeypatch.setattr(scheduler, "owner_active", lambda uid: False)
    asyncio.run(scheduler.daily_report_job(ctx))
    assert sent == [UID]


def test_report_time_is_after_publish_window():
    assert datetime(2026, 1, 1, scheduler.REPORT_HOUR) >= datetime(
        2026, 1, 1, scheduler.PUBLISH_WINDOW_END_HOUR)


def test_old_database_gets_notify_columns(user_group_source):
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("ALTER TABLE users DROP COLUMN notify_posts")
        conn.execute("ALTER TABLE users DROP COLUMN notify_report")
        conn.execute("DROP TABLE post_results")
    db.init_db()
    assert db.get_notify(UID) == (True, True)
    db.add_post_result(UID, "Г", True)
    assert len(db.get_post_results(UID, 0, 2**40)) == 1


# ─── Нажатия кнопок ───────────────────────────────────────────────────────────

class _Press:
    """Нажатие inline-кнопки: запоминает показанный экран и всплывающие ответы."""

    def __init__(self, data, same=False):
        self.data, self.same = data, same
        self.text, self.kb, self.answers, self.replies = None, None, [], []
        self.message = SimpleNamespace(reply_text=self._reply)

    async def answer(self, text=None, **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        if self.same:
            raise BadRequest("Message is not modified")
        self.text, self.kb = text, reply_markup

    async def _reply(self, text, reply_markup=None):
        self.replies.append(text)
        self.kb = reply_markup

    def buttons(self):
        return [b.callback_data for row in self.kb.inline_keyboard for b in row]


def _press(ctx, data, handler=None, uid=UID, **kw):
    q = _Press(data, **kw)
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=uid), message=None)
    asyncio.run((handler or bot.bulk_button)(upd, ctx))
    return q


def _type(ctx, text):
    out = _Press(None)
    msg = SimpleNamespace(text=text, reply_text=out._reply)
    asyncio.run(bot.bulk_value(SimpleNamespace(
        callback_query=None, effective_user=SimpleNamespace(id=UID), message=msg), ctx))
    return out


def test_notify_buttons(user_group_source):
    ctx = SimpleNamespace(user_data={})
    assert "выключены" in _press(ctx, "ntf_posts", bot.notify_button).text
    assert "выключен" in _press(ctx, "ntf_report", bot.notify_button).text
    assert db.get_notify(UID) == (False, False)
    _press(ctx, "ntf_posts", bot.notify_button)
    q = _press(ctx, "ntf_off", bot.notify_button)
    assert db.get_notify(UID)[0] is False and q.text is None   # само уведомление не затёрто
    assert "Отчёт" in _press(ctx, "ntf_now", bot.notify_button).replies[0]


# ─── Массовая настройка ───────────────────────────────────────────────────────

@pytest.fixture
def bulk(user_group_source):
    u = user_group_source   # с группой из фикстуры — ровно лимит, 40
    with sqlite3.connect(db.DB_PATH) as conn:   # одной транзакцией: 80 отдельных — это секунды
        conn.executemany(
            "INSERT INTO vk_groups (telegram_id, vk_group_id, name, account_id) VALUES (?, ?, ?, ?)",
            [(UID, 9000 + i, f"Группа {i}", u["account_id"]) for i in range(39)])
        conn.execute("INSERT INTO rules (telegram_id, source_id, group_id) "
                     "SELECT ?, ?, id FROM vk_groups ORDER BY id", (UID, u["source_id"]))
    rids = [r["id"] for r in db.get_rules(UID)]
    return SimpleNamespace(user_data={}, job_queue=FakeJobQueue()), rids


def _values(rids, field):
    return [db.get_rule(r)[field] for r in rids]


def _confirm(ctx, screen):
    ok = [b for b in screen.buttons() if b.startswith("blk_ok_")]
    assert len(ok) == 1
    return _press(ctx, ok[0])


def test_set_videos_per_day_for_all(bulk):
    ctx, rids = bulk
    _press(ctx, "blk_all")
    _press(ctx, "blk_set_nday", bot.bulk_set_start)
    assert "❌" in _type(ctx, "9999").replies[0]
    screen = _type(ctx, "2")
    assert "Правил: 40" in screen.replies[0]
    assert set(_values(rids, "videos_per_day")) == {3}   # до подтверждения ничего не меняется
    assert "Изменено правил: 40" in _confirm(ctx, screen).text
    assert set(_values(rids, "videos_per_day")) == {2}


def test_only_picked_rules_change(bulk):
    ctx, rids = bulk
    _press(ctx, "blk_open")
    for rid in rids[:3]:
        _press(ctx, f"blk_t_{rid}")
    _press(ctx, f"blk_t_{rids[2]}")   # снял галочку
    _confirm(ctx, _press(ctx, "blk_do_new"))
    assert _values(rids[:4], "order_dir") == ["new", "new", "old", "old"]


def test_confirm_applies_exactly_what_was_shown(bulk):
    ctx, rids = bulk
    _press(ctx, f"blk_t_{rids[0]}")
    old = _press(ctx, "blk_do_off")
    fresh = _press(ctx, "blk_do_new")
    _press(ctx, "blk_all")   # выбор после показа подтверждения уже не влияет
    assert "устарело" in _press(ctx, old.buttons()[0]).answers[0]
    _confirm(ctx, fresh)
    assert set(_values(rids, "enabled")) == {1}
    assert _values(rids[:2], "order_dir") == ["new", "old"]
    assert "устарело" in _press(ctx, fresh.buttons()[0]).answers[0]   # второй раз не сработает


def test_description_updates_queue_and_template_works(bulk):
    ctx, rids = bulk
    _press(ctx, "blk_all")
    _queue(rids[0])
    db.add_template(UID, "Т", "Подпишись!")
    tpl = db.get_templates(UID)[0]["id"]
    assert f"blk_tpl_{tpl}" in _press(ctx, "blk_set_desc", bot.bulk_set_start).buttons()
    _confirm(ctx, _press(ctx, f"blk_tpl_{tpl}", bot.bulk_value))
    assert set(_values(rids, "description")) == {"Подпишись!"}
    assert db.get_scheduled_posts()[0]["description"] == "Подпишись!"
    _press(ctx, "blk_set_desc", bot.bulk_set_start)
    _confirm(ctx, _type(ctx, "-"))
    assert set(_values(rids, "description")) == {None}


def test_copy_settings_keeps_group_title_and_status(bulk):
    ctx, rids = bulk
    donor, target, off = rids[:3]
    look = banner.parse_config(None) | {"title": "Донор", "button": "Жми"}
    db.update_rule(donor, videos_per_day=7, min_duration=10, max_duration=50, order_dir="new",
                   description="текст", banner=banner.dump_config(look))
    db.update_rule(target, banner=banner.dump_config(banner.parse_config(None) | {"title": "Своё"}))
    db.update_rule(off, enabled=0)
    for rid in (donor, target, off):
        _press(ctx, f"blk_t_{rid}")
    screen = _press(ctx, f"blk_from_{donor}")
    assert "Правил: 2" in screen.text
    _confirm(ctx, screen)
    r = db.get_rule(target)
    assert (r["videos_per_day"], r["min_duration"], r["max_duration"], r["order_dir"],
            r["description"]) == (7, 10, 50, "new", "текст")
    cfg = banner.parse_config(r["banner"])
    assert (cfg["title"], cfg["button"]) == ("Своё", "Жми")
    assert db.get_rule(off)["enabled"] == 0 and db.get_rule(rids[3])["videos_per_day"] == 3


def test_enable_plans_and_strangers_are_untouched(bulk, monkeypatch):
    ctx, rids = bulk
    planned = []
    monkeypatch.setattr(scheduler, "plan_rule", lambda jq, r: planned.append(r["id"]) or 2)
    for rid in rids[:2]:
        db.update_rule(rid, enabled=0)
        _press(ctx, f"blk_t_{rid}")
    q = _confirm(ctx, _press(ctx, "blk_do_on"))
    assert sorted(planned) == rids[:2] and "4 видео" in q.replies[0]
    # Чужой с подсунутыми id в состоянии: ни выбора, ни записи.
    db.ensure_user(STRANGER)
    evil = SimpleNamespace(user_data={"bulk_rules": rids, "bulk_pending": {
        "number": 1, "ids": rids, "fields": {"enabled": 0}, "copy_from": None, "what": "x"}},
        job_queue=FakeJobQueue())
    _press(evil, "blk_ok_1", uid=STRANGER)
    assert "отметь" in _press(evil, "blk_menu", uid=STRANGER).answers[0]
    assert set(_values(rids, "enabled")) == {1}


def test_screens_fit_telegram_and_buttons_are_handled(bulk):
    ctx, rids = bulk
    handled = {bot.bulk_button: r"^blk_(open|all|none|menu|copy|do_\w+|(t|pg|fpg|from|ok)_\d+)$"}
    src = open(bot.__file__, encoding="utf-8").read()
    assert all(p in src for p in handled.values())
    import re
    known = [re.compile(p) for p in handled.values()] + [
        re.compile(r"^blk_set_(nday|dur|desc)$"), re.compile(r"^rule_list$"), re.compile(r"^noop$")]
    for data in ("blk_all", "blk_pg_1", "blk_menu", "blk_copy", "blk_fpg_2", "blk_do_off"):
        q = _press(ctx, data)
        assert len(q.buttons()) < 100
        for cb in q.buttons():
            assert any(p.match(cb) for p in known), cb
    assert "blk_open" in str(bot.rules_kb(UID).to_dict())


def test_repeated_select_all_does_not_crash(bulk):
    _press(bulk[0], "blk_all", same=True)


def test_nothing_picked_asks_to_pick(bulk):
    ctx, rids = bulk
    assert "отметь" in _press(ctx, "blk_do_off").answers[0]
    assert "устарел" in _type(ctx, "5").replies[0]
