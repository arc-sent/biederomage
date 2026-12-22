"""Ошибки видят только админы; графики ошибок считаются по дневным счётчикам."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

import bot
import db
import metrics
import scheduler
from test_plan_rule import _make_rule_with_source
from test_publish_flow import _Ctx, _queue

ADMIN, USER = 9, 1001
SECRET = "внутренняя причина сбоя"


@pytest.fixture(autouse=True)
def _admins(monkeypatch):
    monkeypatch.setattr(bot, "ADMIN_IDS", {ADMIN})
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {ADMIN})


class _Msg:
    def __init__(self):
        self.texts, self.photos, self.docs, self.kbs = [], [], [], []

    async def reply_text(self, text, reply_markup=None, **kw):
        self.texts.append(text)
        self.kbs.append(reply_markup)

    async def reply_photo(self, photo, caption=None, **kw):
        self.photos.append((photo.read(), caption))

    async def reply_document(self, document, filename=None, **kw):
        self.docs.append(document.read())


def _press(uid, data):
    msg, edits, alerts = _Msg(), [], []

    async def answer(text=None, **kw):
        alerts.append(text)

    async def edit(text, reply_markup=None, **kw):
        edits.append((text, reply_markup))
    q = SimpleNamespace(data=data, message=msg, answer=answer, edit_message_text=edit)
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid), callback_query=q)
    asyncio.run(bot.errors_callback(upd, None))
    return msg, edits, alerts


def _log(n=1, **kw):
    for _ in range(n):
        db.log_error(USER, **{"stage": "скачивание", "message": SECRET, "vk_group_id": 5,
                              "vk_group_name": "Группа", **kw})


def test_errors_command_is_silent_for_user_and_works_for_admin():
    _log()
    for uid, expected in ((USER, 0), (ADMIN, 1)):
        msg = _Msg()
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid), message=msg)
        asyncio.run(bot.cmd_errors(upd, None))
        assert len(msg.texts) == expected


@pytest.mark.parametrize("template", ["err_v_{id}", "err_tb_{id}", "err_au_0", "err_u_1001_0",
                                      "err_ch_7_0", "err_ch_7_1001", "err_self_0"])
def test_user_cannot_open_errors_even_own(template):
    _log()
    data = template.format(id=db.get_errors(USER)[0]["id"])
    msg, edits, alerts = _press(USER, data)
    assert alerts == ["Недостаточно прав"]
    assert not edits and not msg.texts and not msg.photos and not msg.docs


def test_admin_opens_error_and_every_button_answers():
    _log()
    todo, seen = ["err_au_0"], set()
    while todo:
        data = todo.pop()
        if data in seen:
            continue
        seen.add(data)
        msg, edits, alerts = _press(ADMIN, data)
        assert alerts and (edits or msg.photos or msg.docs), data
        todo += [b.callback_data for _, kb in edits if kb for row in kb.inline_keyboard for b in row]
    assert any(d.startswith("err_v_") for d in seen) and any(d.startswith("err_tb_") for d in seen)
    assert {"err_ch_7_0", "err_ch_30_0", "err_ch_90_0", "err_ch_30_1001"} <= seen


@pytest.mark.parametrize("owner_is_admin", [False, True])
def test_failed_post_message_hides_reason_from_user(user_group_source, tmp_path, monkeypatch,
                                                    owner_is_admin):
    if owner_is_admin:
        monkeypatch.setattr(scheduler, "ADMIN_IDS", {USER})
    rid = _make_rule_with_source(user_group_source, str(tmp_path))

    async def fail(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(scheduler, "_download", fail)
    ctx = _Ctx(_queue(rid))
    asyncio.run(scheduler._publish_job(ctx))
    text = ctx.bot.sent[-1]
    assert (SECRET in text) is owner_is_admin and ("/errors" in text) is owner_is_admin
    assert db.get_errors(USER)[0]["stage"] == "скачивание"      # админ увидит причину


def test_failed_parsing_hides_reason_and_is_logged(user_group_source, monkeypatch):
    sid = db.add_source(USER, "И", "", None, kind="account", account="nick")

    def fail(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(bot.account_source, "refresh_account", fail)
    msg = _Msg()

    async def edit(*a, **k):
        pass
    asyncio.run(bot._refresh_source(SimpleNamespace(message=msg, edit_message_text=edit), sid))
    assert SECRET not in "".join(msg.texts) and "Не удалось" in msg.texts[0]
    assert SECRET in db.get_errors(USER)[0]["message"]


# ─── Графики ──────────────────────────────────────────────────────────────────

def test_error_series_groups_and_survives_log_cleanup(monkeypatch):
    now = time.time()
    monkeypatch.setattr(db.time, "time", lambda: now - 20 * 86400)
    _log(3)
    monkeypatch.setattr(db.time, "time", lambda: now)
    _log(2, error_code=9)
    db.log_error(2002, stage="плашка", message="x")
    db.cleanup_old_errors(5)
    assert db.count_errors(USER) == 2                 # старый журнал удалён…
    s = metrics.error_series(30, now)
    assert sum(n for _, n in s["days"]) == 6 and len(s["days"]) == 30   # …а счётчики остались
    assert s["reasons"] == [("скачивание", 3), ("VK, код 9", 2), ("плашка", 1)]
    assert s["groups"] == [("Группа", 5), ("без группы", 1)]
    assert sum(n for _, n in metrics.error_series(7, now)["days"]) == 3
    assert sum(n for _, n in metrics.error_series(30, now, USER)["days"]) == 5


def test_error_day_is_moscow_day(monkeypatch):
    late = metrics.MOSCOW_TZ.localize(datetime(2026, 7, 24, 0, 30)).timestamp()   # 21:30 UTC 23-го
    monkeypatch.setattr(db.time, "time", lambda: late)
    _log()
    assert metrics.error_series(7, late)["days"][-1][1] == 1


def test_old_log_is_counted_once_on_upgrade():
    _log(4)
    with db._connect() as conn:
        conn.execute("DROP TABLE error_stats")
    db.init_db()
    db.init_db()
    assert sum(n for _, n in metrics.error_series(7)["days"]) == 4


def test_chart_renders_and_survives_odd_group_names():
    assert metrics.build_errors_chart(7) is None
    for i in range(12):
        _log(i + 1, vk_group_id=i + 1, vk_group_name=f"$Группа_{i}^ {'х' * 40}", stage=f"этап {i}")
    assert len(metrics.error_series(7)["groups"]) == metrics.ERROR_TOP + 1
    assert metrics.build_errors_chart(90).startswith(b"\x89PNG")
