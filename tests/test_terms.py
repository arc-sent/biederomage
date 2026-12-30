"""Пользовательское соглашение: без согласия к управлению не пускаем."""

import asyncio
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

import bot
import db
import referrals
import scheduler
import subscriptions
import terms

OWNER, CLIENT, STRANGER = 9, 1001, 2002


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(scheduler, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(bot, "ALLOWED_IDS", set())
    monkeypatch.setattr(bot, "ALLOW_EVERYONE", False)
    for cache in (bot._seen, bot._denied_replied, bot._terms_shown):
        cache.clear()
    subscriptions.grant(CLIENT, "main", 30, OWNER)


class _Chat:
    """Один человек: сообщения, кнопки и всё, что бот ему и владельцу ответил."""

    def __init__(self, uid):
        self.uid, self.out, self.owner = uid, [], []
        self.fail = False

    async def _reply(self, text, reply_markup=None, **kw):
        if self.fail:
            raise RuntimeError
        self.out.append((text, reply_markup))

    async def send_message(self, chat, text, **kw):
        self.owner.append((chat, text))

    async def _handle(self, upd, ctx, data):
        if data == "terms_ok":
            await bot.terms_button(upd, ctx)

    def send(self, text=None, data=None):
        """True — апдейт дошёл до обычных обработчиков."""
        async def answer(text=None, show_alert=False):
            pass
        message = SimpleNamespace(text=text, reply_text=self._reply)
        query = SimpleNamespace(data=data, answer=answer, message=message,
                                edit_message_text=self._reply) if data else None
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=self.uid, username="nick", full_name="Имя"),
                              effective_chat=SimpleNamespace(type="private"),
                              message=None if data else message, callback_query=query)
        ctx = SimpleNamespace(bot=self)

        async def go():
            try:
                await bot.access_gate(upd, ctx)
            except ApplicationHandlerStop:
                return False
            await self._handle(upd, ctx, data)
            return True
        self.out = []
        return asyncio.run(go())


def test_text_fits_telegram_with_accept_mark():
    assert len(terms.TEXT) < 4000


@pytest.mark.parametrize("kw", [{"text": "/start"}, {"text": bot.BTN_ACCOUNTS}, {"text": "/ref"},
                                {"text": "vk1.a.xxx"}, {"data": "rule_list"}])
def test_client_is_stopped_until_accepts(kw):
    c = _Chat(CLIENT)
    assert not c.send(**kw)
    assert c.out[0][0] == terms.TEXT and "terms_ok" in str(c.out[0][1])
    assert c.send(data="terms_ok")
    assert "✅ Принято" in c.out[0][0] and "Как настроить" in c.out[1][0]
    assert c.send(**{"text": "/start"}) and c.out == []


def test_stranger_accepts_first_then_owner_gets_request():
    c = _Chat(STRANGER)
    assert not c.send("/start")
    assert c.out[0][0] == terms.TEXT and c.owner == []
    c.send(data="terms_ok")
    assert "Запрос отправлен" in c.out[1][0]
    assert c.owner[0][0] == OWNER and str(STRANGER) in c.owner[0][1]
    c.send(data="terms_ok")                       # второе нажатие ничего не шлёт
    assert len(c.owner) == 1 and c.out == []


def test_stranger_gets_terms_only_on_start_and_not_too_often():
    c = _Chat(STRANGER)
    assert not c.send("привет") and c.out == []
    c.send("/start")
    assert not c.send("/start") and c.out == []


def test_invite_link_survives_terms():
    c = _Chat(STRANGER)
    c.send("/start")
    c.send(f"/start ref_{CLIENT}")
    c.send(data="terms_ok")
    assert referrals.referrer_of(STRANGER) == CLIENT
    assert "скидка 15%" in c.out[1][0] and "по приглашению" in c.owner[0][1]


def test_expired_client_still_hears_about_subscription():
    subscriptions.revoke(CLIENT)
    c = _Chat(CLIENT)
    assert not c.send("/start") and "Подписка закончилась" in c.out[0][0]


def test_partner_without_subscription_accepts_and_goes_to_ref():
    referrals.set_partner(STRANGER, 15)
    c = _Chat(STRANGER)
    assert not c.send("/ref") and c.out[0][0] == terms.TEXT
    c.send(data="terms_ok")
    assert "/ref" in c.out[1][0] and c.owner == []
    assert c.send("/ref")


def test_admin_is_not_asked():
    c = _Chat(OWNER)
    assert c.send("/start") and c.out == []


def test_failed_message_does_not_let_through():
    c = _Chat(CLIENT)
    c.fail = True
    assert not c.send(data="rule_list")


def test_new_version_is_asked_again_and_old_record_stays(monkeypatch):
    c = _Chat(CLIENT)
    c.send(data="terms_ok")
    first = terms.accepted_at(CLIENT)
    assert first and not terms.accept(CLIENT)
    monkeypatch.setattr(terms, "VERSION", terms.VERSION + 1)
    assert not c.send("/start") and terms.accepted_at(CLIENT) is None
    terms.accept(CLIENT)
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM terms_accepted").fetchone()[0] == 2


def test_panel_shows_acceptance():
    from test_webapp import call
    terms.accept(CLIENT)
    assert call(("GET", f"/api/users/{CLIENT}", None))[0][1]["terms_at"]


def test_publishing_does_not_depend_on_terms():
    assert scheduler.subscription_of(CLIENT) and terms.accepted_at(CLIENT) is None
    src = open(scheduler.__file__, encoding="utf-8").read()
    assert "import terms" not in src
