"""Панель админа: подпись входа, права, выдача и отчёты."""

import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

import db
import scheduler
import subscriptions
import webapp_server
from conftest import FakeJobQueue

TOKEN = "123456:test-token"
ADMIN, UID = 9, 1001


def sign(uid=ADMIN, token=TOKEN, age=0, **extra):
    data = {"auth_date": str(int(time.time()) - age), "query_id": "q",
            "user": json.dumps({"id": uid, "first_name": "Имя & <b>"}), **extra}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


class _Bot:
    username = "test_bot"

    def __init__(self, fail=False):
        self.sent, self.docs, self.fail = [], [], fail

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            raise RuntimeError("blocked")
        self.sent.append((chat_id, text))

    async def send_document(self, chat_id, document, filename, caption):
        self.docs.append((chat_id, document.read(), filename, caption))


@pytest.fixture(autouse=True)
def _admin(monkeypatch):
    monkeypatch.setattr(scheduler, "ADMIN_IDS", {ADMIN, 8})   # 8 — второй админ, не владелец
    monkeypatch.setattr(scheduler, "OWNER_ID", ADMIN)


def call(*requests, bot=None, init=None):
    """Выполнить запросы [(метод, путь, тело)] → [(код, json или текст)]."""
    async def run():
        tg_app = SimpleNamespace(bot=bot or _Bot(), job_queue=FakeJobQueue())
        app = webapp_server.make_app(tg_app, TOKEN, lambda: ({2}, False))
        out = []
        async with TestClient(TestServer(app)) as client:
            headers = {"Authorization": "tma " + (sign() if init is None else init)}
            for method, path, body in requests:
                r = await client.request(method, path, json=body, headers=headers)
                is_json = r.content_type == "application/json"
                out.append((r.status, await r.json() if is_json else await r.text()))
        return out
    return asyncio.run(run())


def test_init_data_signature():
    assert webapp_server.verify_init_data(sign(), TOKEN)["id"] == ADMIN
    good = sign()
    bad = ["", "x", "hash=1", good + "&user=%7B%22id%22%3A9%7D", good.replace("query_id=q", "query_id=z"),
           sign(token="1:other"), sign(age=13 * 3600), sign(age=-3600), good + "&hash=я"]
    for value in bad:
        assert webapp_server.verify_init_data(value, TOKEN) is None, value


ROUTES = [("GET", "/api/users", None), ("GET", f"/api/users/{UID}", None),
          ("POST", f"/api/users/{UID}/subscription", {"plan": "net", "days": 30}),
          ("DELETE", f"/api/users/{UID}/subscription", None), ("POST", f"/api/users/{UID}/report", None)]


@pytest.mark.parametrize("init,code", [("", 401), ("garbage", 401), (sign(token="1:x"), 401), (sign(uid=UID), 403), (sign(uid=8), 403)])
def test_api_is_closed_to_everyone_but_owner(init, code):
    db.ensure_user(UID)
    bot = _Bot()
    assert [status for status, _ in call(*ROUTES, init=init, bot=bot)] == [code] * len(ROUTES)
    assert db.get_subscription(UID) is None and not bot.sent


def test_static_pages_open_and_paths_do_not_leak():
    codes = [c for c, _ in call(("GET", "/", None), ("GET", "/app.js", None), ("GET", "/style.css", None),
                                ("GET", "/bot.py", None), ("GET", "/%2e%2e/.env", None), ("GET", "/api/nope", None))]
    assert codes == [200, 200, 200, 404, 404, 404]


def test_statuses_and_no_tokens_in_answers():
    for uid in (UID, 2, 3, ADMIN):
        db.ensure_user(uid)
    acc = db.add_account(UID, "A", "vk1.a.SECRETSECRETSECRETSECRETSECRET")
    db.add_group(UID, 55, "Группа", acc)
    subscriptions.grant(UID, "trial", 3, ADMIN)
    (_, data), (code, user), (missing, _) = call(
        ("GET", "/api/users", None), ("GET", f"/api/users/{UID}", None), ("GET", "/api/users/999", None))
    assert {u["id"]: u["status"] for u in data["users"]} == {UID: "active", 2: "listed", 3: "none", ADMIN: "admin"}
    assert code == 200 and user["max_groups"] == 1 and len(user["days"]) == 30
    assert user["group_list"][0]["name"] == "Группа" and missing == 404
    assert "SECRET" not in json.dumps([data, user])


def test_grant_and_revoke():
    bot = _Bot()
    (c1, r1), (c2, _) = call(("POST", f"/api/users/{UID}/subscription", {"plan": "start", "days": 7}),
                             ("DELETE", f"/api/users/{UID}/subscription", None), bot=bot)
    assert (c1, c2) == (200, 200) and r1["notified"]
    assert [c for c, _ in bot.sent] == [UID, UID]
    assert not subscriptions.is_active(db.get_subscription(UID))


def test_bad_grants_are_refused_and_unreachable_user_is_reported():
    path = f"/api/users/{UID}/subscription"
    answers = call(("POST", path, {"plan": "x", "days": 7}), ("POST", path, {"plan": "start", "days": "7"}),
                   ("POST", path, {"plan": "start"}), ("POST", path, [1]), ("DELETE", path, None))
    assert [c for c, _ in answers] == [400, 400, 400, 400, 404]
    [(code, body)] = call(("POST", path, {"plan": "start", "days": 7}), bot=_Bot(fail=True))
    assert code == 200 and body["notified"] is False


def test_report_goes_to_admin_and_covers_only_this_user():
    other = 2002
    for uid, gid, name in ((UID, 55, "Своя $группа$ {x"), (other, 66, "ЧУЖАЯ")):
        db.ensure_user(uid)
        db.add_group(uid, gid, name, db.add_account(uid, "A", "vk1.a." + "x" * 40))
    now = int(time.time())
    db.add_group_metrics([(55, 1500, "a"), (66, 9000, "b")], now - 100)
    import metrics
    assert [r["gid"] for r in metrics.report_data(None, UID)["rows"]] == [55]
    db.ensure_user(3003)
    bot = _Bot()
    answers = call(("POST", f"/api/users/{UID}/report", None), ("POST", "/api/users/3003/report", None),
                   ("POST", "/api/users/404/report", None), bot=bot)
    assert [c for c, _ in answers] == [200, 200, 404]
    chat, pdf, filename, caption = bot.docs[0]
    assert chat == ADMIN and pdf.startswith(b"%PDF") and str(UID) in filename and "Групп: 1" in caption
    assert bot.sent[0][0] == ADMIN and "PDF не собран" in bot.sent[0][1]
