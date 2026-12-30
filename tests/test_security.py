"""Безопасность: чужие записи, секреты в состоянии/логах, адреса скачивания."""

import asyncio
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

import bot
import db
import downloader

OWNER, STRANGER = 1001, 2002
TOKEN = "vk1.a.SECRET_token_value_" + "z" * 40


class _Query:
    def __init__(self, data):
        self.data, self.answers, self.texts = data, [], []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)

    async def edit_message_text(self, text, **kwargs):
        self.texts.append(text)


class _Message:
    def __init__(self, text, can_delete=True):
        self.text, self.can_delete, self.deleted, self.replies = text, can_delete, False, []

    async def delete(self):
        if not self.can_delete:
            raise RuntimeError("no rights")
        self.deleted = True

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


def _update(uid, *, query=None, message=None):
    sent = []

    async def send_message(text, **kwargs):
        sent.append(text)
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid), callback_query=query,
                           message=message, sent=sent,
                           effective_chat=SimpleNamespace(send_message=send_message))


@pytest.fixture
def ids(user_group_source, monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_IDS", {OWNER, STRANGER})
    monkeypatch.setattr(bot, "ADMIN_IDS", set())
    db.ensure_user(STRANGER)
    u = user_group_source
    db.add_template(OWNER, "Т", "текст")
    return {"account": u["account_id"], "group": u["group_id"], "source": u["source_id"],
            "rule": db.add_rule(OWNER, u["source_id"], u["group_id"]),
            "template": db.get_templates(OWNER)[0]["id"]}


OWNED = {
    "account": ["acc_switch_", "acc_rename_", "acc_token_", "acc_del_"],
    "group": ["g_del_", "g_rename_", "rule_grp_"],
    "source": ["src_del_", "src_refresh_", "src_start_", "rule_src_"],
    "template": ["t_del_", "t_edit_", "rule_tpl_", "blk_tpl_"],
    "rule": ["blk_t_", "blk_from_", "rule_open_", "rule_toggle_", "rule_order_", "rule_repost_", "rule_now_", "rule_del_",
             "rule_nday_", "rule_slots_", "rule_desc_", "rule_dur_", "rule_btitle_", "rule_bhint_",
             "rule_bbtn_"] + [f"bn_{a}_" for a in ("open", "toggle", "pos", "when", "color", "size",
                                                   "click", "prev", "refresh")],
}


@pytest.mark.parametrize("kind, prefix", [(k, p) for k, ps in OWNED.items() for p in ps])
def test_only_owner_can_press_button(ids, kind, prefix):
    data = f"{prefix}{ids[kind]}"
    asyncio.run(bot.access_gate(_update(OWNER, query=_Query(data)), None))
    stranger = _Query(data)
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.access_gate(_update(STRANGER, query=stranger), None))
    assert stranger.answers


def test_every_id_button_is_covered_by_owner_check():
    """Новая кнопка с id записи без проверки владельца должна уронить этот тест."""
    src = Path(bot.__file__).read_text(encoding="utf-8")
    prefixes = set(re.findall(r'callback_data=f"(\w+_)\{', src))
    # Не id записей: страницы, периоды, режимы. err_ — только админам (test_errors.py).
    free = {p for p in prefixes
            if re.match(r"^(?:err_|proc_|met_|stats_|acc_page_|g_page_|t_pg_|blk_ok_)", p)}
    # mix_* проверяются отдельно: test_mix.py::test_stranger_cannot_press_mix_buttons
    free |= {p for p in prefixes if p.startswith("mix_")}
    # ref_paid_/ref_rej_ — только владельцу бота: test_referrals.py
    free |= {p for p in prefixes if p.startswith("ref_")}
    # plan_ — код тарифа из subscriptions.PLANS, а не запись: test_plans.py
    free |= {p for p in prefixes if p.startswith("plan_")}
    known = {p for ps in OWNED.values() for p in ps}
    assert prefixes - free <= known, prefixes - free - known


@pytest.mark.parametrize("data", ["rule_open_", "rule_open_abc", "rule_open_999999",
                                  "rule_open_" + "9" * 40, "bn_open_²"])
def test_malformed_or_missing_id_is_rejected(ids, data):
    assert not bot._owns_callback_target(OWNER, data)


@pytest.mark.parametrize("data", ["rule_list", "rule_add", "rule_one", "mix_new", "acc_ask", "rule_page_1", "rule_spg_1", "rule_gpg_1",
                                  "rule_desc_manual", "rule_desc_clear", "acc_add", "src_page_2",
                                  "src_type_youtube", "g_confirmname", "noop"])
def test_buttons_without_record_pass(ids, data):
    assert bot._owns_callback_target(OWNER, data)


# ─── Секреты ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, secret", [
    ("https://api.vk.com/method/x?access_token=abc123&v=5", "abc123"),
    (f"bad token {TOKEN}", "SECRET"),
    ("old " + "a1" * 42 + "b", "a1a1a1"),
    ("https://api.telegram.org/bot123456789:" + "A" * 35 + "/getMe", "A" * 35),
    ("proxy socks5h://user:pa55word@1.2.3.4:1080 failed", "pa55word"),
    ("vless://11111111-2222@host:443?pbk=KEY", "11111111"),
])
def test_sanitize_hides_secrets(text, secret):
    assert secret not in db.sanitize(text)


def test_sanitize_keeps_ordinary_text():
    text = "Ошибка https://www.tiktok.com/@user/video/7520139243537141010: HTTP 403"
    assert db.sanitize(text) == text


def test_log_formatter_hides_secret_in_traceback():
    try:
        raise RuntimeError(TOKEN)
    except RuntimeError:
        import sys
        record = logging.LogRecord("x", logging.ERROR, "f", 1, "сбой", (), sys.exc_info())
    out = bot._RedactingFormatter("%(message)s").format(record)
    assert "RuntimeError" in out and "SECRET" not in out


def test_token_never_reaches_user_data():
    src = Path(bot.__file__).read_text(encoding="utf-8")
    assert not re.search(r'user_data\["[^"]*token[^"]*"\]\s*=', src)


def test_old_tokens_are_purged_from_saved_state(monkeypatch):
    calls = []

    class App:
        user_data = {1: {"pending_account_token": TOKEN, "current_account_id": 5}, 2: {}}

        def mark_data_for_update_persistence(self, user_ids):
            calls.append(user_ids)

        async def update_persistence(self):
            calls.append("saved")

    async def restore(app):
        calls.append("restored")
    monkeypatch.setattr(bot.scheduler, "restore_and_schedule", restore)
    asyncio.run(bot._post_init(App()))
    assert App.user_data[1] == {"current_account_id": 5}
    assert calls == [[1], "saved", "restored"]


@pytest.mark.parametrize("can_delete", [True, False])
def test_message_with_token_is_deleted(monkeypatch, can_delete):
    db.ensure_user(OWNER)
    message = _Message(TOKEN, can_delete)
    update = _update(OWNER, message=message)
    context = SimpleNamespace(user_data={"new_acc_name": "Акк"})
    asyncio.run(bot.acc_token(update, context))
    assert message.deleted is can_delete
    assert ("удали его сам" in update.sent[0]) is not can_delete
    assert TOKEN not in update.sent[0]


# ─── Источники и адреса ────────────────────────────────────────────────────

def test_ready_made_db_cannot_be_added():
    """Путь к файлу на сервере пользователь указать не может: ни кнопки, ни шага диалога."""
    message = _Message("Источник")
    keyboards = []

    async def reply_text(text, reply_markup=None):
        keyboards.append(reply_markup)
    message.reply_text = reply_text
    asyncio.run(bot.sources_name(_update(OWNER, message=message), SimpleNamespace(user_data={})))
    buttons = {b.callback_data for row in keyboards[0].inline_keyboard for b in row}
    assert buttons == {"src_type_account", "src_type_youtube", "src_type_ytvideos"}
    src = Path(bot.__file__).read_text(encoding="utf-8")
    assert "src_type_db" not in src and 'kind="db"' not in src


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest?x=tiktok.com/", "http://localhost/tiktok.com/video",
    "https://tiktok.com.evil.org/@a/video/1", "https://eviltiktok.com/@a/video/1",
    "https://user@evil.org/?tiktok.com/", "file:///etc/passwd#tiktok.com/",
])
def test_foreign_hosts_are_not_taken_for_tiktok(url):
    assert downloader.detect_platform(url) is None


@pytest.mark.parametrize("url", [
    "https://www.tiktok.com/@a/video/1", "https://vm.tiktok.com/ZM123/", "https://tiktok.com/@a/video/1"])
def test_real_tiktok_links_still_work(url):
    assert downloader.detect_platform(url) == "tiktok"
