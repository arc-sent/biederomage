"""Мини-аппа админа: пользователи, подписки, отчёты (статика — папка webapp/).

Работает в одном процессе с ботом. Наружу отдаётся только через HTTPS-прокси (Caddy):
Telegram открывает мини-аппы лишь по https. Каждый запрос к /api проверяется по подписи
Telegram (initData) и пускает только владельца (OWNER_ID) — одного знания адреса недостаточно.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import parse_qsl

from aiohttp import web

import db
import metrics
import referrals
import scheduler
import subscriptions
import terms

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")
INIT_DATA_MAX_AGE = 12 * 3600   # дольше открытая панель попросит переоткрыть себя
DAY = 86400

_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
        "frame-ancestors https://web.telegram.org https://*.telegram.org"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def verify_init_data(init_data: str, token: str, now: float | None = None) -> dict | None:
    """Пользователь Telegram из подписанной строки initData или None, если ей нельзя верить."""
    now = time.time() if now is None else now
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            return None
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if not -300 <= now - int(data["auth_date"]) <= INIT_DATA_MAX_AGE:
            return None
        user = json.loads(data["user"])
        return user if isinstance(user, dict) and type(user.get("id")) is int else None
    except (KeyError, ValueError):
        return None


@web.middleware
async def _guard(request, handler):
    try:
        if request.path.startswith("/api/"):
            scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
            user = verify_init_data(init_data, request.app["token"]) if scheme == "tma" else None
            if user is None:
                response = _error("Сессия устарела — закрой панель и открой её заново из бота.", 401)
            elif not scheduler.is_owner(user["id"]):
                response = _error("Панель доступна только владельцу бота.", 403)
            else:
                request["admin_id"] = user["id"]
                response = await handler(request)
        else:
            response = await handler(request)
    except web.HTTPException as exc:
        if request.path.startswith("/api/"):
            response = _error("Не найдено." if exc.status == 404 else "Неверный запрос.", exc.status)
        else:
            exc.headers.update(_HEADERS)
            raise
    except (subscriptions.SubscriptionError, referrals.ReferralError) as exc:
        response = _error(str(exc), 400)
    except Exception:
        logger.exception("Панель: ошибка %s %s", request.method, request.path)
        response = _error("Внутренняя ошибка — подробности в логе бота.", 500)
    response.headers.update(_HEADERS)
    return response


def _error(text: str, status: int) -> web.Response:
    return web.json_response({"error": text}, status=status)


def _user_id(request) -> int:
    return int(request.match_info["id"])


async def _body(request) -> dict:
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise subscriptions.SubscriptionError("Неверный запрос.")
    return data


# ─── Данные ───────────────────────────────────────────────────────────────────

def _status(uid: int, plan: str | None, expires_at: int | None, listed: set, everyone: bool) -> str:
    """admin | active | expired | listed (белый список, без подписки) | none (ждёт доступа)."""
    if scheduler.is_admin(uid):
        return "admin"
    if plan:
        return "active" if expires_at > time.time() else "expired"
    return "listed" if everyone or uid in listed else "none"


def _user_row(r, listed: set, everyone: bool) -> dict:
    uid = r["telegram_id"]
    limited = bool(r["plan"]) and not scheduler.is_admin(uid)
    limit = min(r["max_groups"], db.MAX_GROUPS_PER_ACCOUNT) if limited else db.MAX_GROUPS_PER_ACCOUNT
    return {
        "id": uid, "name": r["name"], "username": r["username"],
        "first_seen": r["first_seen"], "last_seen": r["last_seen"],
        "status": _status(uid, r["plan"], r["expires_at"], listed, everyone),
        "plan": r["plan"], "plan_title": subscriptions.plan_title(r["plan"]) if r["plan"] else None,
        "expires_at": r["expires_at"], "videos_per_day": r["videos_per_day"],
        "groups": r["groups"], "rules": r["rules"], "posts": r["posts"], "errors": r["errors"],
        "accounts": r["accounts"] or 1, "vk_accounts": r["vk_accounts"],
        "max_groups": limit * (r["accounts"] if limited else max(r["vk_accounts"], 1)),
    }


def _overview(access) -> list[dict]:
    since = int(time.time()) - 7 * DAY
    day = (datetime.now(metrics.MOSCOW_TZ).date() - timedelta(days=6)).isoformat()
    return [_user_row(r, *access()) for r in db.get_users_overview(since, day)]


def _details(uid: int, access) -> dict | None:
    user = next((u for u in _overview(access) if u["id"] == uid), None)
    if not user:
        return None
    now = int(time.time())
    today = datetime.now(metrics.MOSCOW_TZ).date()
    per_day = {(today - timedelta(days=i)).isoformat(): 0 for i in range(29, -1, -1)}
    for ts in db.get_published_timestamps_for_user(uid, now - 31 * DAY, now + 1):
        day = datetime.fromtimestamp(ts, metrics.MOSCOW_TZ).date().isoformat()
        if day in per_day:
            per_day[day] += 1
    report = metrics.report_data(now, uid)
    known = {r["gid"]: r for r in report["rows"]}
    groups = []
    sub = scheduler.subscription_of(uid)
    for g in db.get_groups(uid):
        m = known.get(abs(g["vk_group_id"]))
        groups.append({
            "name": g["name"], "vk_id": abs(g["vk_group_id"]),
            "over_limit": bool(sub) and not scheduler.group_in_limit(sub, uid, g["id"]),
            "members": m["members"] if m else None,
            "growth": m["deltas"][7][0] if m else None,
            "posts": db.count_published_to_vk_group(g["vk_group_id"], now - 7 * DAY, now + 1, uid),
        })
    sources = [{"name": s["name"], "account": s["account"],
                "platform": s["platform"] if s["kind"] == "account" else "db"}
               for s in db.get_sources(uid)]
    return {**user, "days": [{"day": d, "posts": n} for d, n in per_day.items()],
            "group_list": groups, "source_list": sources, "terms_at": terms.accepted_at(uid),
            "referral": {**referrals.summary(uid), "referrer": referrals.referrer_of(uid),
                         "twins": referrals.shared_with(uid), "default_percent": referrals.PERCENT},
            "payments": [{"id": p["id"], "at": p["created_at"], "amount": p["amount"],
                          "cancelled": bool(p["cancelled"])} for p in referrals.get_payments(uid)],
            "error_reasons": metrics.error_series(7, now, uid)["reasons"]}


# ─── Обработчики ──────────────────────────────────────────────────────────────

async def _run(func, *args):
    return await asyncio.get_running_loop().run_in_executor(None, func, *args)


async def _users(request):
    return web.json_response({
        "users": await _run(_overview, request.app["access"]),
        "plans": [{"code": code, "title": p.title, "max_groups": p.max_groups,
                   "videos_per_day": p.videos_per_day, "price": p.price} for code, p in subscriptions.PLANS.items()],
        "max_days": subscriptions.MAX_DAYS, "max_accounts": subscriptions.MAX_ACCOUNTS,
        "warn_days": subscriptions.WARN_DAYS,
    })


async def _user(request):
    data = await _run(_details, _user_id(request), request.app["access"])
    return web.json_response(data) if data else _error("Пользователь не найден.", 404)


async def grant_and_notify(tg_app, uid: int, plan: str, days: int, admin_id: int,
                           accounts: int | None = None, amount: int = 0):
    """Общая выдача для панели и /grant: запись, план публикаций, сообщение пользователю.

    amount — сколько рублей получено (0 — ничего): с них считается доля пригласившего.
    Возвращает (подписка, доставлено ли сообщение)."""
    referrals.check_amount(amount)
    quote = referrals.quote(uid, plan, max(0, days), accounts) \
        if amount and isinstance(days, int) and isinstance(accounts, (int, type(None))) else None
    result = subscriptions.grant(uid, plan, days, admin_id, accounts)
    sub = result["sub"]
    logger.info("Подписка: %s → %s, %s дн, аккаунтов %s (админ %s)",
                uid, plan, days, sub["accounts"], admin_id)
    until = f"{datetime.fromtimestamp(sub['expires_at'], metrics.MOSCOW_TZ):%d.%m.%Y}"
    notified = await _notify(
        tg_app, uid,
        f"🎫 Подписка «{subscriptions.plan_title(plan)}» действует до {until}.\n"
        f"VK-аккаунтов: {sub['accounts']}, групп на каждом: до {sub['max_groups']}, "
        f"роликов в день на группу: до {scheduler.day_limit(uid)}.\n\n"
        "Нажми /start, чтобы открыть меню.")
    if amount:
        # Скидку за друзей списываем, только если её и правда дали.
        await record_payment(tg_app, uid, amount, min(quote["own"], max(0, quote["full"] - amount)))
    try:
        await scheduler.plan_user(tg_app.job_queue, uid, reset=result["shrunk"])
    except Exception:
        logger.exception("План после выдачи подписки не разложен: %s", uid)
    return sub, notified


async def record_payment(tg_app, uid: int, amount: int, discount: int = 0) -> dict:
    """Записать полученные деньги и сообщить пригласившему (кто оплатил — не говорим)."""
    payment = referrals.record_payment(uid, amount, discount)
    logger.info("Оплата №%s: %s, %s ₽", payment["id"], uid, amount)
    if payment["cash"]:
        await _notify(tg_app, payment["referrer"],
                      f"🤝 Твой друг оплатил подписку: тебе +{payment['cash']} ₽. Забрать можно через "
                      f"{referrals.HOLD_DAYS} дн.: /ref")
    elif payment["referrer"]:
        await _notify(tg_app, payment["referrer"],
                      f"🤝 Твой друг оплатил подписку. Через {referrals.HOLD_DAYS} дн. он начнёт давать "
                      "тебе скидку: /ref")
    return payment


async def set_partner(tg_app, uid: int, percent: int | None) -> bool:
    """Назначить партнёра с выплатами (None — убрать) и сообщить ему. Вернуть, дошло ли сообщение."""
    if percent is not None and scheduler.is_admin(uid):
        raise referrals.ReferralError("Админу партнёрская ссылка не нужна.")
    referrals.set_partner(uid, percent)
    logger.info("Партнёр %s: %s", uid, percent)
    if percent is None:
        text = "🤝 Партнёрские выплаты отключены. Уже заработанное осталось за тобой: /ref"
    else:
        text = (f"🤝 Тебе открыта партнёрская программа: {percent}% деньгами с каждой оплаты тех, кто "
                f"придёт по твоей ссылке:\n{referrals.link(tg_app.bot.username, uid)}\n\nЗаработок: /ref")
    return await _notify(tg_app, uid, text)


async def _partner(request):
    percent = (await _body(request)).get("percent")
    notified = await set_partner(request.app["tg_app"], _user_id(request), percent)
    return web.json_response({"ok": True, "notified": notified})


async def _notify(tg_app, uid: int, text: str) -> bool:
    try:
        await tg_app.bot.send_message(uid, text)
        return True
    except Exception:
        return False   # не нажимал /start или заблокировал бота


async def _grant(request):
    uid, data = _user_id(request), await _body(request)
    _, notified = await grant_and_notify(request.app["tg_app"], uid, str(data.get("plan")),
                                         data.get("days"), request["admin_id"], data.get("accounts"),
                                         data.get("amount", 0))
    return web.json_response({"ok": True, "notified": notified})


async def _quote(request):
    """Сколько взять по тарифу — подсказка в окне выдачи."""
    query = request.query
    try:
        days, accounts = int(query["days"]), int(query["accounts"])
    except (KeyError, ValueError):
        raise subscriptions.SubscriptionError("Неверный запрос.") from None
    if not (0 <= days <= subscriptions.MAX_DAYS and 1 <= accounts <= subscriptions.MAX_ACCOUNTS):
        raise subscriptions.SubscriptionError("Неверный запрос.")
    return web.json_response(referrals.quote(_user_id(request), query.get("plan", ""), days, accounts))


async def _revoke(request):
    uid = _user_id(request)
    if not subscriptions.revoke(uid):
        return _error("У пользователя нет подписки.", 404)
    logger.info("Подписка отключена: %s (админ %s)", uid, request["admin_id"])
    notified = await _notify(request.app["tg_app"], uid,
                             "⛔ Подписка отключена, публикации остановлены. "
                             "Группы и правила сохранены.")
    return web.json_response({"ok": True, "notified": notified})


def _build_report(uid: int, access) -> tuple[dict | None, bytes | None]:
    return _details(uid, access), metrics.build_pdf(None, 30, uid)


async def _report(request):
    """Отчёт по одному пользователю — в чат админу, который его запросил."""
    uid, bot = _user_id(request), request.app["tg_app"].bot
    async with request.app["report_lock"]:   # pyplot не рассчитан на параллельные потоки
        user, pdf = await _run(_build_report, uid, request.app["access"])
    if not user:
        return _error("Пользователь не найден.", 404)
    month = sum(d["posts"] for d in user["days"])
    lines = [f"📊 Отчёт: {user['name'] or uid} (id {uid})"]
    if user["plan"] and user["status"] != "admin":
        until = f"{datetime.fromtimestamp(user['expires_at'], metrics.MOSCOW_TZ):%d.%m.%Y}"
        lines.append(f"🎫 {user['plan_title']} · аккаунтов {user['accounts']} · до {until}"
                     + (" · закончилась" if user["status"] == "expired" else ""))
    lines += [f"👥 Групп: {user['groups']} из {user['max_groups']} · активных правил: {user['rules']}",
              f"✅ Роликов за 7 дн: {user['posts']} · за 30 дн: {month}",
              f"⚠️ Ошибок за 7 дн: {user['errors']}"]
    lines += [f"   • {name}: {n}" for name, n in user["error_reasons"]]
    text = "\n".join(lines)
    admin = request["admin_id"]
    if pdf:
        await bot.send_document(admin, document=BytesIO(pdf), filename=f"report_{uid}.pdf",
                                caption=text[:1024])
    else:
        await bot.send_message(admin, text + "\n\nГрупп пока нет, поэтому PDF не собран.")
    return web.json_response({"ok": True})


def _static(name: str):
    async def handler(request):
        return web.FileResponse(os.path.join(STATIC_DIR, name))
    return handler


def make_app(tg_app, token: str, access) -> web.Application:
    """access() → (белый список, открыт ли бот всем)."""
    app = web.Application(middlewares=[_guard], client_max_size=16 * 1024)
    app["tg_app"], app["token"], app["access"] = tg_app, token, access
    app["report_lock"] = asyncio.Lock()
    app.add_routes([
        web.get("/", _static("index.html")),
        web.get("/app.js", _static("app.js")),
        web.get("/style.css", _static("style.css")),
        web.get("/api/users", _users),
        web.get(r"/api/users/{id:\d{1,15}}", _user),
        web.get(r"/api/users/{id:\d{1,15}}/quote", _quote),
        web.post(r"/api/users/{id:\d{1,15}}/subscription", _grant),
        web.delete(r"/api/users/{id:\d{1,15}}/subscription", _revoke),
        web.post(r"/api/users/{id:\d{1,15}}/partner", _partner),
        web.post(r"/api/users/{id:\d{1,15}}/report", _report),
    ])
    return app


async def start(tg_app, token: str, access, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(tg_app, token, access), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except OSError:
        await runner.cleanup()
        raise
    logger.info("Панель админа слушает %s:%s", host, port)
    return runner
