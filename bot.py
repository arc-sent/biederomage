"""Автопостер: Telegram-бот настройки автоматической публикации видео из
TikTok и YouTube в VK-группы по правилам «источник → группа».

Пользователь задаёт свои VK-аккаунты (токены, можно несколько), добавляет группы
и источники, а затем связывает их правилами. Дальше публикует планировщик.
"""

import os
import re
import asyncio
import sqlite3
import time
import logging
from io import BytesIO
from urllib.parse import urlencode
from datetime import datetime, timedelta, time as dtime

import pytz
# matplotlib (и numpy под ним) импортируется лениво — в функциях графиков через
# metrics._plt(): если библиотека не загрузится (как с numpy под x86-64-v2 на CPU сервера),
# сломаются только графики, а не запуск бота и публикация.
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram import MenuButtonWebApp, WebAppInfo
from telegram.error import BadRequest
from telegram.ext import (
    Application, ApplicationHandlerStop, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, TypeHandler, filters,
    ContextTypes, PicklePersistence,
)
from dotenv import load_dotenv

import db
import scheduler
import subscriptions
import terms
import referrals
import webapp_server
import account_source
import video_processor
import metrics
import banner
from vk import resolve_screen_name, fetch_group_name, VKError
from source_reader import SourceError

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
MOSCOW_TZ = pytz.timezone("Europe/Moscow")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
scheduler.ADMIN_IDS = ADMIN_IDS   # scheduler импортирован до load_dotenv — отдаём ему тот же набор
# Владелец: панель, /users и /grant видит только он. Должен быть и в ADMIN_IDS.
scheduler.OWNER_ID = int(os.getenv("OWNER_ID", "").strip() or scheduler.OWNER_ID)
# Белый список: кто вообще может пользоваться ботом. Админы (ADMIN_IDS) допущены всегда.
# Пусто — только админы: забытая настройка не должна открывать бота всему Telegram.
# Осознанно открыть всем — ALLOWED_IDS=*.
_ALLOWED_RAW = os.getenv("ALLOWED_IDS", "").replace(" ", "")
ALLOW_EVERYONE = _ALLOWED_RAW == "*"
ALLOWED_IDS = set() if ALLOW_EVERYONE else {int(x) for x in _ALLOWED_RAW.split(",") if x}
# Мини-аппа админа (webapp_server.py): внешний https-адрес. Не задан — сервер не запускается.
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
WEBAPP_HOST = os.getenv("WEBAPP_HOST", "127.0.0.1")
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT", "8080"))
ERROR_RETENTION_DAYS = int(os.getenv("ERROR_RETENTION_DAYS", "5"))
ERROR_CLEANUP_INTERVAL_DAYS = int(os.getenv("ERROR_CLEANUP_INTERVAL_DAYS", "5"))
ERRORS_PAGE_SIZE = 8
# Ежедневный снимок подписчиков всех групп (МСК) — из него строится история роста.
METRICS_HOUR = int(os.getenv("METRICS_HOUR", "23"))
METRICS_MINUTE = int(os.getenv("METRICS_MINUTE", "50"))
GROUPS_PAGE_SIZE = 15
# Telegram: не больше 100 кнопок в сообщении, иначе правка/отправка клавиатуры падает
# и список «не переключается». Размер страницы × кнопок на элемент держим << 100.
ACCOUNTS_PAGE_SIZE = 6    # 5 кнопок на аккаунт
SOURCES_PAGE_SIZE = 8     # до 4 кнопок на источник
RULES_PAGE_SIZE = 15      # 1 кнопка на правило / источник в выборе


class _RedactingFormatter(logging.Formatter):
    """Вырезает токены и пароли прокси из всего, что пишется в лог, включая traceback."""

    def format(self, record):
        return db.sanitize(super().format(record))


_log_handler = logging.StreamHandler()
_log_handler.setFormatter(
    _RedactingFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ─── Состояния разговоров ─────────────────────────────────────────────────────
ACC_NAME, ACC_TOKEN, ACC_RENAME, ACC_CHANGE_TOKEN = range(10, 14)
G_ADD_ID, G_ADD_CONFIRM, G_ADD_NAME, G_RENAME = range(20, 24)
SRC_NAME, SRC_TYPE, SRC_ACCOUNT, SRC_START = range(30, 34)
RULE_EDIT_VALUE = 40
RULE_DESC_PICK = 41
BULK_VALUE = 42
MIX_NAME = 43
T_TITLE, T_BODY = range(50, 52)

# ─── Постоянное меню ──────────────────────────────────────────────────────────
BTN_ACCOUNTS = "🔑 Аккаунт"
BTN_GROUPS = "👥 Группы"
BTN_SOURCES = "🎬 Источники"
BTN_RULES = "📋 Правила"
BTN_STATUS = "📊 Статус"
BTN_STATS = "📈 Статистика"
BTN_TEMPLATES = "📝 Описания"
BTN_NOTIFY = "🔔 Уведомления"
BTN_PROCESS = "⚙️ Обработка"
BTN_METRICS = "📊 Метрика"
BTN_USERS = "🎫 Пользователи"
BTN_REF = "🤝 Пригласить друга"
BTN_PLANS = "💳 Тарифы"
MENU_BUTTON_TEXTS = [BTN_ACCOUNTS, BTN_GROUPS, BTN_SOURCES, BTN_RULES, BTN_STATUS,
                     BTN_STATS, BTN_TEMPLATES, BTN_NOTIFY, BTN_PROCESS, BTN_METRICS, BTN_USERS, BTN_REF,
                     BTN_PLANS]


def main_keyboard(telegram_id: int | None = None) -> ReplyKeyboardMarkup:
    """Постоянное меню. «Обработка» и «Метрика» — только владельцу (ADMIN_IDS)."""
    rows = [[BTN_ACCOUNTS, BTN_GROUPS], [BTN_SOURCES, BTN_RULES],
            [BTN_STATUS, BTN_STATS], [BTN_TEMPLATES, BTN_NOTIFY], [BTN_PLANS, BTN_REF]]
    if telegram_id is not None and _is_admin(telegram_id):
        rows.append([BTN_PROCESS, BTN_METRICS])
    if telegram_id is not None and scheduler.is_owner(telegram_id):
        rows.append([BTN_USERS])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def _mask_token(token: str) -> str:
    if len(token) <= 12:
        return "•" * len(token)
    return f"{token[:6]}…{token[-4:]}"


def _get_current_account(telegram_id: int, user_data: dict):
    """Текущий аккаунт из user_data; если не выбран или удалён — первый из списка (или None)."""
    accounts = db.get_accounts(telegram_id)
    if not accounts:
        return None
    aid = user_data.get("current_account_id")
    if aid:
        for a in accounts:
            if a["id"] == aid:
                return a
    user_data["current_account_id"] = accounts[0]["id"]
    return accounts[0]


# ─── /start ───────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db.ensure_user(update.effective_user.id)
    _bind_referrer(update)
    await _welcome(update.message, update.effective_user.id)


async def _welcome(message, telegram_id: int) -> None:
    await message.reply_text(
        "Привет! Я сам публикую видео из TikTok и YouTube в твои VK-группы по расписанию.\n\n"
        "Как настроить:\n"
        f"1. {BTN_ACCOUNTS} — добавь свой VK-аккаунт (токен). На странице должно быть не больше 50 групп.\n"
        f"2. {BTN_GROUPS} — добавь целевые группы VK.\n"
        f"3. {BTN_SOURCES} — добавь источники (TikTok-аккаунты и YouTube-каналы).\n"
        f"4. {BTN_RULES} — свяжи источник с группой и настрой расписание.\n\n"
        "Дальше публикация идёт автоматически.\n\n"
        "Условия использования: /terms",
        reply_markup=main_keyboard(telegram_id),
    )


# ─── Меню ─────────────────────────────────────────────────────────────────────

async def main_menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text
    telegram_id = update.effective_user.id
    db.ensure_user(telegram_id)
    cur = _get_current_account(telegram_id, context.user_data)
    cur_acc_id = cur["id"] if cur else None
    if text == BTN_ACCOUNTS:
        await show_accounts(update, context)
    elif text == BTN_GROUPS:
        await update.message.reply_text("Твои группы VK:", reply_markup=groups_kb(telegram_id, cur_acc_id))
    elif text == BTN_SOURCES:
        await update.message.reply_text("Твои источники:", reply_markup=sources_kb(telegram_id, cur_acc_id))
    elif text == BTN_RULES:
        await update.message.reply_text("Твои правила публикации:", reply_markup=rules_kb(telegram_id, cur_acc_id))
    elif text == BTN_STATUS:
        await cmd_status(update, context)
    elif text == BTN_STATS:
        await cmd_stats(update, context)
    elif text == BTN_TEMPLATES:
        await update.message.reply_text(
            "Твои заготовки описаний:",
            reply_markup=build_templates_manage_keyboard(telegram_id),
        )
    elif text == BTN_NOTIFY:
        await cmd_notify(update, context)
    elif text == BTN_PROCESS:
        await cmd_process(update, context)
    elif text == BTN_METRICS:
        await cmd_metrics(update, context)
    elif text == BTN_USERS:
        await cmd_users(update, context)
    elif text == BTN_REF:
        await cmd_ref(update, context)
    elif text == BTN_PLANS:
        await cmd_plans(update, context)


# ─── Аккаунт VK (токен) ──────────────────────────────────────────────────────

ACCOUNT_TITLE = "Твои VK-аккаунты:"


def _paginate(items: list, page: int, size: int) -> tuple[list, int, int]:
    """(элементы страницы, номер страницы, всего страниц); номер зажимается в диапазон."""
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return items[page * size:(page + 1) * size], page, pages


def _nav_row(prefix: str, page: int, pages: int) -> list:
    """Ряд ⬅️ «стр/всего» ➡️ для callback_data вида <prefix>_<номер>; пусто, если страница одна."""
    if pages <= 1:
        return []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"{prefix}_{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"{prefix}_{page + 1}"))
    return [nav]


def accounts_kb(telegram_id: int, current_account_id: int | None = None,
                page: int | None = None) -> InlineKeyboardMarkup:
    """page=None — страница, на которой стоит текущий аккаунт (чтобы был виден ✅)."""
    all_accounts = list(db.get_accounts(telegram_id))
    if page is None:
        idx = next((i for i, a in enumerate(all_accounts) if a["id"] == current_account_id), 0)
        page = idx // ACCOUNTS_PAGE_SIZE
    chunk, page, pages = _paginate(all_accounts, page, ACCOUNTS_PAGE_SIZE)
    rows = []
    for a in chunk:
        is_active = a["id"] == current_account_id
        marker = "✅ " if is_active else ""
        token_hint = f" · {_mask_token(db.get_vk_token_by_account(a['id']) or '')}" if a["vk_token"] else " · (нет токена)"
        rows.append([InlineKeyboardButton(f"{marker}👤 {a['name']}{token_hint}", callback_data="noop")])
        btn_row = []
        if not is_active:
            btn_row.append(InlineKeyboardButton("→ Перейти", callback_data=f"acc_switch_{a['id']}"))
        btn_row += [
            InlineKeyboardButton("✏️", callback_data=f"acc_rename_{a['id']}"),
            InlineKeyboardButton("🔑 Токен", callback_data=f"acc_token_{a['id']}"),
            InlineKeyboardButton("🗑", callback_data=f"acc_del_{a['id']}"),
        ]
        rows.append(btn_row)
    rows += _nav_row("acc_page", page, pages)
    rows.append([InlineKeyboardButton("➕ Добавить аккаунт", callback_data="acc_add")])
    return InlineKeyboardMarkup(rows)


def _account_price(sub) -> str:
    plan = subscriptions.PLANS.get(sub["plan"])
    return f"{plan.price} ₽ в месяц, " if plan and plan.price else ""


def _account_offer(telegram_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    """Оплаченные VK-аккаунты заняты: что ответить на «добавить аккаунт». None — место есть."""
    limit = scheduler.account_limit(telegram_id)
    if limit is None or len(db.get_accounts(telegram_id)) < limit:
        return None
    sub = db.get_subscription(telegram_id)
    if sub:
        text = (f"🔒 Оплачено VK-аккаунтов: {limit}, все заняты.\n\n"
                f"Ещё один аккаунт — это ещё один тариф «{subscriptions.plan_title(sub['plan'])}»: "
                f"{_account_price(sub)}до {db.group_limit(telegram_id)} групп на новом аккаунте, до "
                f"{scheduler.day_limit(telegram_id)} роликов в день на группу. "
                "Срок — общий с твоей подпиской.")
    else:
        text = "🔒 Второй VK-аккаунт доступен только с подпиской."
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 Попросить ещё один аккаунт", callback_data="acc_ask")],
        [InlineKeyboardButton("⬅️ К аккаунтам", callback_data="acc_page_0")]])


_account_asked: dict[int, float] = {}   # когда последний раз передавали просьбу владельцу


async def _ask_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, user = update.callback_query, update.effective_user
    if time.monotonic() - _account_asked.get(user.id, -1e9) < 3600:
        await query.answer("Просьба уже отправлена. Дождись ответа.", show_alert=True)
        return
    sub = db.get_subscription(user.id)
    text = f"💳 {user.full_name} (id {user.id}) просит ещё один VK-аккаунт."
    if sub:
        until = f"{datetime.fromtimestamp(sub['expires_at'], tz=MOSCOW_TZ):%d.%m.%Y}"
        text += (f"\nСейчас: «{subscriptions.plan_title(sub['plan'])}», аккаунтов {sub['accounts']}, до {until}."
                 f"\n\nПосле оплаты: /grant {user.id} {sub['plan']} 0 {sub['accounts'] + 1}")
    else:
        text += "\nПодписки нет. Выдать: /grant ID тариф дни аккаунтов"
    try:
        await context.bot.send_message(scheduler.OWNER_ID, text, reply_markup=_users_button("Открыть панель", user.id))
    except Exception:
        logger.exception("Просьба об аккаунте не доставлена владельцу")
        await query.answer("Не получилось отправить. Попробуй позже.", show_alert=True)
        return
    _account_asked[user.id] = time.monotonic()
    await query.answer("✅ Передал. Тебе напишут.", show_alert=True)


async def show_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    cur = _get_current_account(telegram_id, context.user_data)
    await update.message.reply_text(
        ACCOUNT_TITLE, reply_markup=accounts_kb(telegram_id, cur["id"] if cur else None)
    )


VK_TOKEN_PROMPT = (
    "Пришли VK токен.\n\n"
    "⚠️ Важно: под управлением страницы VK должно быть не больше 50 групп. Считаются все "
    "группы, где ты админ, редактор или модератор, а не только добавленные в бота. "
    "Если их больше, VK может сразу заблокировать страницу.\n\n"
    "Как получить токен:\n"
    "1. Открой https://vkhost.github.io в браузере, где ты вошёл в нужную страницу VK.\n"
    "2. Нажми «Маруся», затем «Разрешить».\n"
    "3. Скопируй адресную строку целиком и пришли сюда. Можно и только сам токен: "
    "часть от access_token= до &expires_in.\n\n"
    "Никому больше не показывай эту строку: она даёт доступ к странице."
)


def _extract_token(text: str) -> str:
    """Токен из сообщения: сам по себе или внутри адресной строки (…#access_token=…&expires_in=…)."""
    m = re.search(r"access_token=([^&\s]+)", text)
    return m.group(1) if m else text.strip()


def _is_valid_token(token: str) -> bool:
    if not re.fullmatch(r"[\w.\-]+", token, re.ASCII):
        return False   # ссылка без токена или обычный текст
    return (token.startswith("vk1.a.") and len(token) >= 26) or len(token) >= 85


async def acc_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data
    telegram_id = update.effective_user.id

    if data == "noop":
        await query.answer()
        return ConversationHandler.END

    if data.startswith("acc_page_"):
        await query.answer()
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            ACCOUNT_TITLE,
            reply_markup=accounts_kb(telegram_id, cur["id"] if cur else None,
                                     int(data.rsplit("_", 1)[1])),
        )
        return ConversationHandler.END

    if data.startswith("acc_switch_"):
        aid = int(data.rsplit("_", 1)[1])
        account = db.get_account(aid)
        if not account or account["telegram_id"] != telegram_id:
            await query.answer("Аккаунт не найден", show_alert=True)
            return ConversationHandler.END
        context.user_data["current_account_id"] = aid
        await query.answer("✅ Аккаунт переключён")
        await query.edit_message_text(ACCOUNT_TITLE, reply_markup=accounts_kb(telegram_id, aid))
        return ConversationHandler.END

    if data == "acc_ask":
        await _ask_account(update, context)
        return ConversationHandler.END

    if data == "acc_add":
        await query.answer()
        offer = _account_offer(telegram_id)
        if offer:
            await query.edit_message_text(offer[0], reply_markup=offer[1])
            return ConversationHandler.END
        await query.edit_message_text("Введи название аккаунта (например «Основной» или «Клиент Иванов»):")
        return ACC_NAME

    if data.startswith("acc_rename_"):
        aid = int(data.rsplit("_", 1)[1])
        context.user_data["acc_edit_id"] = aid
        await query.answer()
        await query.edit_message_text("Введи новое название аккаунта:")
        return ACC_RENAME

    if data.startswith("acc_token_"):
        aid = int(data.rsplit("_", 1)[1])
        context.user_data["acc_edit_id"] = aid
        await query.answer()
        await query.edit_message_text(VK_TOKEN_PROMPT)
        return ACC_CHANGE_TOKEN

    if data.startswith("acc_del_"):
        aid = int(data.rsplit("_", 1)[1])
        cnt = db.count_groups_for_account(aid)
        if cnt > 0:
            await query.answer(
                f"Нельзя удалить: к этому аккаунту привязано {cnt} групп. Сначала удали их.",
                show_alert=True,
            )
            return ConversationHandler.END
        await query.answer("Удалено")
        # Если удалили текущий — сбрасываем, _get_current_account выберет первый доступный.
        if context.user_data.get("current_account_id") == aid:
            context.user_data.pop("current_account_id", None)
        db.delete_account(aid)
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            ACCOUNT_TITLE, reply_markup=accounts_kb(telegram_id, cur["id"] if cur else None)
        )
        return ConversationHandler.END

    await query.answer()
    return ConversationHandler.END


async def acc_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if name in MENU_BUTTON_TEXTS:
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
        return ConversationHandler.END
    context.user_data["acc_new_name"] = name
    await update.message.reply_text(VK_TOKEN_PROMPT)
    return ACC_TOKEN


async def _forget_secret_message(update: Update) -> str:
    """Удалить из чата сообщение с токеном. Вернуть предупреждение, если не вышло."""
    try:
        await update.message.delete()
        return ""
    except Exception:
        return "\n⚠️ Не смог удалить сообщение с токеном — удали его сам."


async def acc_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    token = update.message.text.strip()
    if token in MENU_BUTTON_TEXTS:
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
        return ConversationHandler.END
    token = _extract_token(token)
    if not _is_valid_token(token):
        await update.message.reply_text("❌ Это не похоже на VK токен. Пришли правильный или /cancel.")
        return ACC_TOKEN
    telegram_id = update.effective_user.id
    name = context.user_data.pop("acc_new_name", "Аккаунт")
    note = await _forget_secret_message(update)
    offer = _account_offer(telegram_id)   # место могли занять, пока шёл диалог
    if offer:
        await update.effective_chat.send_message(offer[0] + note, reply_markup=offer[1])
        return ConversationHandler.END
    db.add_account(telegram_id, name, token)
    cur = _get_current_account(telegram_id, context.user_data)
    await update.effective_chat.send_message(
        f"✅ Аккаунт «{name}» добавлен.{note}\n\n" + ACCOUNT_TITLE,
        reply_markup=accounts_kb(telegram_id, cur["id"] if cur else None),
    )
    return ConversationHandler.END


async def acc_rename(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if name in MENU_BUTTON_TEXTS:
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
        return ConversationHandler.END
    aid = context.user_data.pop("acc_edit_id", None)
    if aid:
        db.update_account_name(aid, name)
    tid = update.effective_user.id
    await update.message.reply_text(
        "✅ Переименовано.\n\n" + ACCOUNT_TITLE,
        reply_markup=accounts_kb(tid, context.user_data.get("current_account_id")),
    )
    return ConversationHandler.END


async def acc_change_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    token = update.message.text.strip()
    if token in MENU_BUTTON_TEXTS:
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
        return ConversationHandler.END
    token = _extract_token(token)
    if not _is_valid_token(token):
        await update.message.reply_text("❌ Это не похоже на VK токен. Пришли правильный или /cancel.")
        return ACC_CHANGE_TOKEN
    aid = context.user_data.pop("acc_edit_id", None)
    if aid:
        db.update_account_token(aid, token)
    note = await _forget_secret_message(update)
    tid = update.effective_user.id
    await update.effective_chat.send_message(
        f"✅ Токен обновлён.{note}\n\n" + ACCOUNT_TITLE,
        reply_markup=accounts_kb(tid, context.user_data.get("current_account_id")),
    )
    return ConversationHandler.END


# ─── Группы ───────────────────────────────────────────────────────────────────

_VK_HOST_RE = re.compile(r"(?:https?://)?(?:m\.|www\.)?(?:vk\.com|vk\.ru|vkontakte\.ru)/", re.IGNORECASE)


def _extract_screen_name(text: str) -> str:
    text = _VK_HOST_RE.sub("", text.strip())
    text = text.split("?")[0].split("#")[0].strip("/")
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return text.lstrip("@")


def resolve_vk_group(vk_token: str | None, text: str) -> tuple[int | None, str | None, str | None]:
    raw = _extract_screen_name(text)
    if not raw:
        return None, None, "Пустая ссылка. Пришли ссылку на сообщество VK."
    m = re.match(r"(?:video|wall|clip|photo)-(\d+)", raw, re.IGNORECASE)
    if m:
        gid = int(m.group(1))
        return gid, fetch_group_name(vk_token, gid) if vk_token else None, None
    m = re.match(r"(?:club|public|event)(\d+)$", raw, re.IGNORECASE)
    if m:
        gid = int(m.group(1))
        return gid, fetch_group_name(vk_token, gid) if vk_token else None, None
    if re.fullmatch(r"-?\d+", raw):
        gid = abs(int(raw))
        return gid, fetch_group_name(vk_token, gid) if vk_token else None, None
    if not vk_token:
        return None, None, (
            "Для добавления по короткой ссылке нужен токен аккаунта. "
            "Либо пришли ссылку вида vk.ru/club123."
        )
    try:
        obj = resolve_screen_name(vk_token, raw)
    except VKError as exc:   # виновата не ссылка — не посылать человека её проверять
        if exc.code == 5:
            return None, None, ("VK не принимает токен этого аккаунта. Получи новый и обнови его "
                                f"в разделе «{BTN_ACCOUNTS}», потом пришли ссылку ещё раз.")
        if exc.network:
            return None, None, "VK не ответил. Пришли ссылку ещё раз через минуту."
        return None, None, f"VK отказал в поиске сообщества: {exc}"
    if not obj:
        return None, None, "Не удалось найти сообщество по этой ссылке. Проверь её."
    if obj.get("type") not in ("group", "page"):
        return None, None, "Это не сообщество. Пришли ссылку именно на группу/паблик VK."
    gid = int(obj["object_id"])
    return gid, fetch_group_name(vk_token, gid), None


def groups_kb(telegram_id: int, account_id: int | None = None, page: int = 0) -> InlineKeyboardMarkup:
    all_groups = db.get_groups(telegram_id, account_id=account_id)
    total = len(all_groups)
    pages = max(1, (total + GROUPS_PAGE_SIZE - 1) // GROUPS_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    rows = []
    for g in all_groups[page * GROUPS_PAGE_SIZE:(page + 1) * GROUPS_PAGE_SIZE]:
        rows.append([InlineKeyboardButton(
            f"{g['name']} (id {g['vk_group_id']})", callback_data="noop"
        )])
        rows.append([
            InlineKeyboardButton("✏️ Переименовать", callback_data=f"g_rename_{g['id']}"),
            InlineKeyboardButton("🗑 Удалить", callback_data=f"g_del_{g['id']}"),
        ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"g_page_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"g_page_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("➕ Добавить группу", callback_data="g_add")])
    return InlineKeyboardMarkup(rows)


def _rule_group_picker_kb(groups: list, page: int = 0) -> InlineKeyboardMarkup:
    total = len(groups)
    pages = max(1, (total + GROUPS_PAGE_SIZE - 1) // GROUPS_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    rows = [[InlineKeyboardButton(f"{g['name']} (id {g['vk_group_id']})",
                                  callback_data=f"rule_grp_{g['id']}")] for g in groups[page * GROUPS_PAGE_SIZE:(page + 1) * GROUPS_PAGE_SIZE]]
    rows += _nav_row("rule_gpg", page, pages)
    return InlineKeyboardMarkup(rows)


def build_templates_manage_keyboard(telegram_id: int, page: int = 0) -> InlineKeyboardMarkup:
    all_templates = db.get_templates(telegram_id)
    total = len(all_templates)
    pages = max(1, (total + GROUPS_PAGE_SIZE - 1) // GROUPS_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    rows = []
    for t in all_templates[page * GROUPS_PAGE_SIZE:(page + 1) * GROUPS_PAGE_SIZE]:
        rows.append([InlineKeyboardButton(f"📝 {t['title']}", callback_data="noop")])
        rows.append([
            InlineKeyboardButton("✏️ Изменить", callback_data=f"t_edit_{t['id']}"),
            InlineKeyboardButton("🗑 Удалить", callback_data=f"t_del_{t['id']}"),
        ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"t_pg_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"t_pg_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("➕ Добавить заготовку", callback_data="t_add")])
    return InlineKeyboardMarkup(rows)


def build_desc_picker_kb(telegram_id: int) -> InlineKeyboardMarkup:
    templates = db.get_templates(telegram_id)
    rows = [[InlineKeyboardButton(f"📝 {t['title']}", callback_data=f"rule_tpl_{t['id']}")] for t in templates]
    rows.append([
        InlineKeyboardButton("✏️ Ввести вручную", callback_data="rule_desc_manual"),
        InlineKeyboardButton("🗑 Очистить", callback_data="rule_desc_clear"),
    ])
    return InlineKeyboardMarkup(rows)


def _group_limit_text(telegram_id: int) -> str:
    return (f"❌ Достигнут лимит: не больше {db.group_limit(telegram_id)} групп на один VK-аккаунт. "
            "Удали ненужную группу, чтобы добавить новую.")


async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    db.ensure_user(update.effective_user.id)
    cur = _get_current_account(update.effective_user.id, context.user_data)
    await update.message.reply_text(
        "Твои группы VK:", reply_markup=groups_kb(update.effective_user.id, cur["id"] if cur else None)
    )
    return ConversationHandler.END


async def groups_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data
    telegram_id = update.effective_user.id

    if data == "noop":
        await query.answer()
        return ConversationHandler.END

    if data == "g_add":
        await query.answer()
        cur = _get_current_account(telegram_id, context.user_data)
        if not cur:
            await query.edit_message_text(
                f"Сначала добавь хотя бы один VK-аккаунт ({BTN_ACCOUNTS})."
            )
            return ConversationHandler.END
        if db.count_groups_for_account(cur["id"]) >= db.group_limit(telegram_id):
            await query.edit_message_text(
                _group_limit_text(telegram_id) + "\n\nТвои группы VK:",
                reply_markup=groups_kb(telegram_id, cur["id"]),
            )
            return ConversationHandler.END
        context.user_data["pending_account_id"] = cur["id"]
        await query.edit_message_text(
            "Пришли ссылку на сообщество VK:\n"
            "• https://vk.ru/my_group\n• vk.com/my_group\n• vk.com/club123456"
        )
        return G_ADD_ID

    if data.startswith("g_page_"):
        await query.answer()
        page = int(data.rsplit("_", 1)[1])
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            "Твои группы VK:",
            reply_markup=groups_kb(telegram_id, cur["id"] if cur else None, page),
        )
        return ConversationHandler.END

    if data.startswith("g_del_"):
        await query.answer("Удалено")
        db.delete_group(int(data.rsplit("_", 1)[1]))
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            "Твои группы VK:",
            reply_markup=groups_kb(telegram_id, cur["id"] if cur else None),
        )
        return ConversationHandler.END

    if data.startswith("g_rename_"):
        await query.answer()
        context.user_data["rename_group_id"] = int(data.rsplit("_", 1)[1])
        await query.edit_message_text("Введи новое название группы:")
        return G_RENAME

    await query.answer()
    return ConversationHandler.END


async def groups_add_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    # Токен берём из БД, а не из user_data: тот сохраняется в bot_state.pickle открытым.
    account_id = context.user_data.get("pending_account_id")
    vk_token = db.get_vk_token_by_account(account_id) if account_id else None
    loop = asyncio.get_running_loop()
    group_id, name, error = await loop.run_in_executor(
        None, resolve_vk_group, vk_token, update.message.text
    )
    if error:
        await update.message.reply_text(error + "\n\nПопробуй ещё раз или /cancel.")
        return G_ADD_ID
    context.user_data["pending_group_id"] = group_id
    if name:
        context.user_data["pending_group_name"] = name
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Сохранить", callback_data="g_confirmname")],
            [InlineKeyboardButton("✏️ Задать своё имя", callback_data="g_manualname")],
        ])
        await update.message.reply_text(f"Нашёл: «{name}» (id {group_id}). Сохранить?", reply_markup=kb)
        return G_ADD_CONFIRM
    await update.message.reply_text(f"Сообщество найдено (id {group_id}). Введи название вручную:")
    return G_ADD_NAME


async def groups_add_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    telegram_id = update.effective_user.id
    account_id = context.user_data.get("pending_account_id")
    if query.data == "g_confirmname":
        try:
            db.add_group(telegram_id, context.user_data["pending_group_id"],
                         context.user_data["pending_group_name"], account_id)
        except db.GroupLimitError:
            await query.edit_message_text(
                _group_limit_text(telegram_id) + "\n\nТвои группы VK:",
                reply_markup=groups_kb(telegram_id, account_id),
            )
            return ConversationHandler.END
        await query.edit_message_text(
            "✅ Группа добавлена.\n\nТвои группы VK:",
            reply_markup=groups_kb(telegram_id, account_id),
        )
        return ConversationHandler.END
    await query.edit_message_text("Введи название группы вручную:")
    return G_ADD_NAME


async def groups_add_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    account_id = context.user_data.get("pending_account_id")
    try:
        db.add_group(telegram_id, context.user_data["pending_group_id"],
                     update.message.text.strip(), account_id)
    except db.GroupLimitError:
        await update.message.reply_text(
            _group_limit_text(telegram_id) + "\n\nТвои группы VK:",
            reply_markup=groups_kb(telegram_id, account_id),
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "✅ Группа добавлена.\n\nТвои группы VK:",
        reply_markup=groups_kb(telegram_id, account_id),
    )
    return ConversationHandler.END


async def groups_rename(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    cur = _get_current_account(telegram_id, context.user_data)
    db.rename_group(context.user_data["rename_group_id"], update.message.text.strip())
    await update.message.reply_text(
        "✅ Переименовано.\n\nТвои группы VK:",
        reply_markup=groups_kb(telegram_id, cur["id"] if cur else None),
    )
    return ConversationHandler.END


# ─── Источники ────────────────────────────────────────────────────────────────

def _too_long_note(res: dict) -> str:
    """Пометка, сколько полноценных роликов YouTube не взято из-за лимита длительности."""
    n = res.get("too_long") or 0
    return (f"\n⏭ Пропущено длиннее лимита (YOUTUBE_VIDEO_MAX_DURATION): {n}."
            if n else "")


# Значок источника-аккаунта по платформе.
SOURCE_ICONS = {"tiktok": "🎵", "youtube": "▶️", "youtube_videos": "📺"}


def _source_platform(s) -> str:
    """Платформа источника-аккаунта (tiktok/youtube); до миграции колонки нет — TikTok."""
    return (s["platform"] if "platform" in s.keys() else None) or "tiktok"


def sources_kb(telegram_id: int, account_id: int | None = None,
               page: int = 0) -> InlineKeyboardMarkup:
    chunk, page, pages = _paginate(
        list(db.get_sources(telegram_id, for_account_id=account_id)), page, SOURCES_PAGE_SIZE)
    rows = []
    for s in chunk:
        if s["kind"] == "account":
            icon = SOURCE_ICONS.get(_source_platform(s), "🎵")
            label = f"{icon} {s['name']} (@{s['account']})"
        else:
            label = f"🗄 {s['name']}" + (f" · @{s['username']}" if s["username"] else "")
        rows.append([InlineKeyboardButton(label, callback_data="noop")])
        btn_row = []
        if s["kind"] == "account":
            btn_row.append(InlineKeyboardButton("🔄 Обновить", callback_data=f"src_refresh_{s['id']}"))
            start = s["parse_start"] if "parse_start" in s.keys() else 1
            btn_row.append(InlineKeyboardButton(f"⚙️ Старт: {start}", callback_data=f"src_start_{s['id']}"))
        btn_row.append(InlineKeyboardButton("🗑 Удалить", callback_data=f"src_del_{s['id']}"))
        rows.append(btn_row)
    rows += _nav_row("src_page", page, pages)
    rows.append([InlineKeyboardButton("➕ Добавить источник", callback_data="src_add")])
    return InlineKeyboardMarkup(rows)


async def cmd_sources(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    db.ensure_user(update.effective_user.id)
    cur = _get_current_account(update.effective_user.id, context.user_data)
    await update.message.reply_text(
        "Твои источники:", reply_markup=sources_kb(update.effective_user.id, cur["id"] if cur else None)
    )
    return ConversationHandler.END


async def sources_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data
    telegram_id = update.effective_user.id
    if data == "noop":
        await query.answer()
        return ConversationHandler.END
    if data.startswith("src_page_"):
        await query.answer()
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            "Твои источники:",
            reply_markup=sources_kb(telegram_id, cur["id"] if cur else None,
                                    int(data.rsplit("_", 1)[1])),
        )
        return ConversationHandler.END
    if data == "src_add":
        await query.answer()
        cur = _get_current_account(telegram_id, context.user_data)
        if not cur:
            await query.edit_message_text(
                f"Сначала добавь хотя бы один VK-аккаунт ({BTN_ACCOUNTS})."
            )
            return ConversationHandler.END
        context.user_data["src_account_id"] = cur["id"]
        await query.edit_message_text("Введи название источника (например «TikTok Batek»):")
        return SRC_NAME
    if data.startswith("src_del_"):
        await query.answer("Удалено")
        db.delete_source(int(data.rsplit("_", 1)[1]))
        cur = _get_current_account(telegram_id, context.user_data)
        await query.edit_message_text(
            "Твои источники:",
            reply_markup=sources_kb(telegram_id, cur["id"] if cur else None),
        )
        return ConversationHandler.END
    if data.startswith("src_refresh_"):
        await query.answer("Обновляю…")
        cur = _get_current_account(telegram_id, context.user_data)
        await _refresh_source(query, int(data.rsplit("_", 1)[1]), cur["id"] if cur else None)
        return ConversationHandler.END
    if data.startswith("src_start_"):
        sid = int(data.rsplit("_", 1)[1])
        s = db.get_source(sid)
        if not s or s["kind"] != "account":
            await query.answer()
            return ConversationHandler.END
        await query.answer()
        context.user_data["src_start_id"] = sid
        cur_start = s["parse_start"] if "parse_start" in s.keys() else 1
        # Резервный embed-парсер есть только у TikTok.
        embed_note = (
            "\n\n⚠️ Резервный embed-парсер отдаёт лишь последние ~10-30 роликов, "
            "поэтому большой старт сработает только пока yt-dlp читает аккаунт."
            if _source_platform(s) == "tiktok" else ""
        )
        await query.edit_message_text(
            f"С какого ролика начинать парсинг @{s['account']}?\n\n"
            f"Сейчас: {cur_start} (1 = с самого свежего).\n"
            "Пришли число (например 20 — пропустить 19 свежих и парсить окно старее)."
            + embed_note
        )
        return SRC_START
    await query.answer()
    return ConversationHandler.END


async def sources_start_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = update.message.text.strip()
    try:
        start = int(raw)
        if start < 1:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Нужно целое число ≥ 1. Пришли ещё раз или /cancel.")
        return SRC_START
    sid = context.user_data.get("src_start_id")
    if sid is None:
        return ConversationHandler.END
    db.set_source_parse_start(sid, start)
    cur = _get_current_account(update.effective_user.id, context.user_data)
    await update.message.reply_text(
        f"✅ Старт парсинга: {start}. Применится при следующем обновлении.\n\n"
        "Твои источники:",
        reply_markup=sources_kb(update.effective_user.id, cur["id"] if cur else None),
    )
    return ConversationHandler.END


async def _refresh_source(query, source_id: int, account_id: int | None = None) -> None:
    s = db.get_source(source_id)
    if not s or s["kind"] != "account":
        return
    await query.edit_message_text(f"⏳ Парсю @{s['account']}…")
    path = s["db_path"] or account_source.source_db_path(source_id)
    start = s["parse_start"] if "parse_start" in s.keys() else 1
    loop = asyncio.get_running_loop()
    try:
        res = await loop.run_in_executor(
            None, account_source.refresh_account, s["account"], path,
            account_source.PARSE_LIMIT, start, _source_platform(s),
        )
        note = f"✅ @{res['username']}: всего {res['total']}, новых {res['added']} (старт {start})."
        note += _too_long_note(res)
    except Exception as exc:
        scheduler._record_error(s["telegram_id"], exc, stage="парсинг источника",
                                platform=_source_platform(s))
        note = (f"❌ Не удалось спарсить @{s['account']}. Проверь ник или попробуй позже."
                + _user_error_text(s["telegram_id"], exc))
    await query.message.reply_text(note)
    await query.message.reply_text("Твои источники:", reply_markup=sources_kb(s["telegram_id"], account_id))


async def sources_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["src_name"] = update.message.text.strip()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎵 TikTok-аккаунт (бот парсит сам)", callback_data="src_type_account")],
        [InlineKeyboardButton("▶️ YouTube-канал, шортсы (бот парсит сам)", callback_data="src_type_youtube")],
        [InlineKeyboardButton("📺 YouTube-канал, обычные видео (бот парсит сам)",
                              callback_data="src_type_ytvideos")],
    ])
    await update.message.reply_text("Какой это источник?", reply_markup=kb)
    return SRC_TYPE


async def sources_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "src_type_ytvideos":
        context.user_data["src_platform"] = "youtube_videos"
        await query.edit_message_text(
            "Пришли ссылку или @handle YouTube-канала — бот будет брать его обычные "
            "ролики (вкладка «Видео»), не шортсы.\n"
            "Например: https://www.youtube.com/@smexoshorts или @smexoshorts\n\n"
            "Публикуются обычным видео VK. Длительность не ограничена — лимит "
            "включается только переменной YOUTUBE_VIDEO_MAX_DURATION (секунды)."
        )
        return SRC_ACCOUNT
    if query.data == "src_type_youtube":
        context.user_data["src_platform"] = "youtube"
        await query.edit_message_text(
            "Пришли ссылку или @handle YouTube-канала — бот будет брать его шортсы.\n"
            "Например: https://www.youtube.com/@smexoshorts или @smexoshorts"
        )
        return SRC_ACCOUNT
    context.user_data["src_platform"] = "tiktok"
    await query.edit_message_text(
        "Пришли ссылку или @ник TikTok-аккаунта, который парсить.\n"
        "Например: https://www.tiktok.com/@batek.official или @batek.official"
    )
    return SRC_ACCOUNT


async def sources_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = update.message.text.strip()
    platform = context.user_data.get("src_platform", "tiktok")
    try:
        username, _ = account_source.normalize(raw, platform)
    except ValueError as e:
        await update.message.reply_text(f"❌ {db.sanitize(str(e))}\nПришли корректную ссылку/ник или /cancel.")
        return SRC_ACCOUNT

    telegram_id = update.effective_user.id
    account_id = context.user_data.get("src_account_id")
    sid = db.add_source(telegram_id, context.user_data["src_name"], "", None,
                        kind="account", account=username, account_id=account_id,
                        platform=platform)
    path = account_source.source_db_path(sid)
    db.set_source_db_path(sid, path)

    await update.message.reply_text(f"⏳ Первый парсинг @{username}…")
    loop = asyncio.get_running_loop()
    try:
        res = await loop.run_in_executor(
            None, account_source.refresh_account, username, path,
            account_source.PARSE_LIMIT, 1, platform,
        )
        note = f"✅ Источник добавлен. Собрано ссылок: {res['total']} (новых {res['added']})."
        note += _too_long_note(res)
    except Exception as exc:
        scheduler._record_error(telegram_id, exc, stage="парсинг источника", platform=platform)
        note = ("⚠️ Источник добавлен, но первый парсинг не удался. "
                "Можно повторить кнопкой «🔄 Обновить»."
                + _user_error_text(telegram_id, exc))
    await update.message.reply_text(note)
    await update.message.reply_text(
        "Твои источники:", reply_markup=sources_kb(telegram_id, account_id)
    )
    return ConversationHandler.END


# ─── Правила ──────────────────────────────────────────────────────────────────

def _is_mix(r) -> bool:
    return r["source_kind"] == "mix"


def _grouped(rules) -> list[list]:
    """Обычное правило — само по себе, все группы одного микса — вместе."""
    result: dict = {}
    for r in rules:
        result.setdefault(("mix", r["source_id"]) if _is_mix(r) else r["id"], []).append(r)
    return list(result.values())


def _rules_target(rules: list) -> str:
    return f"{len(rules)} гр." if _is_mix(rules[0]) else rules[0]["group_name"]


def rules_kb(telegram_id: int, account_id: int | None = None,
             page: int = 0) -> InlineKeyboardMarkup:
    rules = list(db.get_rules(telegram_id, account_id=account_id))
    items = []
    for m in db.get_mixes(telegram_id, for_account_id=account_id):
        own = [r for r in rules if r["source_id"] == m["id"]]
        mark = "🟢" if any(r["enabled"] for r in own) else "⚪"
        items.append((f"{mark} {m['name']} · {len(db.get_mix_sources(m['id']))} ист. → {len(own)} гр.",
                      f"mix_open_{m['id']}"))
    items += [(f"{'🟢' if r['enabled'] else '⚪'} {r['source_name']} → {r['group_name']}",
               f"rule_open_{r['id']}") for r in rules if not _is_mix(r)]
    chunk, page, pages = _paginate(items, page, RULES_PAGE_SIZE)
    rows = [[InlineKeyboardButton(text, callback_data=data)] for text, data in chunk]
    rows += _nav_row("rule_page", page, pages)
    if len(rules) > 1:
        rows.append([InlineKeyboardButton("⚙️ Настроить несколько сразу", callback_data="blk_open")])
    rows.append([InlineKeyboardButton("➕ Добавить правило", callback_data="rule_add")])
    return InlineKeyboardMarkup(rows)


def _rule_source_picker_kb(sources: list, page: int = 0) -> InlineKeyboardMarkup:
    chunk, page, pages = _paginate(list(sources), page, RULES_PAGE_SIZE)
    rows = [[InlineKeyboardButton(s["name"], callback_data=f"rule_src_{s['id']}")] for s in chunk]
    rows += _nav_row("rule_spg", page, pages)
    return InlineKeyboardMarkup(rows)


def rule_detail_text(r) -> str:
    dur = "любая"
    if r["min_duration"] is not None or r["max_duration"] is not None:
        lo = r["min_duration"] if r["min_duration"] is not None else 0
        hi = r["max_duration"] if r["max_duration"] is not None else "∞"
        dur = f"{lo}..{hi} сек"
    order = "старые→новые" if r["order_dir"] == "old" else "новые→старые"
    repost = "🔁 вкл" if r["allow_repost"] else "выкл"
    if _is_mix(r) and r["allow_repost"]:
        repost = f"в другой группе через {scheduler.MIX_REPEAT_DAYS} дн."
    limit = scheduler.day_limit(r["telegram_id"])
    wanted = sum(x["videos_per_day"] for x in db.get_rules(r["telegram_id"])
                 if x["group_id"] == r["group_id"] and x["enabled"])
    note = (f"\n\n⚠️ На эту группу правила просят {wanted} видео в день, а выйдет не больше {limit}."
            if wanted > limit else "")
    return (
        f"📋 Правило #{r['id']}\n"
        f"🎬 Источник: {r['source_name']}\n"
        f"👥 Группа: {r['group_name']} (id {r['vk_group_id']})\n"
        f"▶️ Статус: {'включено' if r['enabled'] else 'выключено'}\n"
        f"🔢 Видео в день: {r['videos_per_day']}\n"
        f"🕒 Слоты (МСК): {r['slots']}\n"
        f"⏱ Длительность: {dur}\n"
        f"↕️ Порядок: {order}\n"
        f"🔄 Перезаливка: {repost}\n"
        f"📝 Описание: {(r['description'] or '—')[:100]}\n"
        f"🏷 Плашка: {banner.describe(banner.parse_config(r['banner']))}\n"
        f"✅ Опубликовано: {db.count_published(r['id'])}{note}"
    )


def rule_detail_kb(r) -> InlineKeyboardMarkup:
    rid = r["id"]
    delete = ("🗑 Убрать группу из микса" if _is_mix(r) else "🗑 Удалить правило")
    back = ([InlineKeyboardButton("⬅️ К миксу", callback_data=f"mix_open_{r['source_id']}")] if _is_mix(r)
            else [InlineKeyboardButton("⬅️ К списку", callback_data="rule_list")])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⛔ Выключить" if r["enabled"] else "✅ Включить",
                              callback_data=f"rule_toggle_{rid}")],
        [InlineKeyboardButton("🔢 Видео/день", callback_data=f"rule_nday_{rid}"),
         InlineKeyboardButton("🕒 Слоты", callback_data=f"rule_slots_{rid}")],
        [InlineKeyboardButton("⏱ Длительность", callback_data=f"rule_dur_{rid}"),
         InlineKeyboardButton("↕️ Порядок", callback_data=f"rule_order_{rid}")],
        [InlineKeyboardButton("📝 Описание", callback_data=f"rule_desc_{rid}"),
         InlineKeyboardButton("🏷 Плашка", callback_data=f"bn_open_{rid}")],
        [InlineKeyboardButton(
            "🔄 Перезаливка: выкл" if not r["allow_repost"] else "🔄 Перезаливка: вкл",
            callback_data=f"rule_repost_{rid}",
        )],
        [InlineKeyboardButton("▶️ Тест: опубликовать 1 сейчас", callback_data=f"rule_now_{rid}")],
        [InlineKeyboardButton(delete, callback_data=f"rule_del_{rid}")],
        back,
    ])


# ─── Плашка «Подписаться» (banner.py) ─────────────────────────────────────────

def banner_text(r) -> str:
    cfg = banner.parse_config(r["banner"])
    title = f"«{cfg['title']}»" if cfg["title"] else "авто — название группы из VK"
    hint = f"«{cfg['hint']}»" if cfg["hint"] else "нет"
    return (
        f"🏷 Плашка «Подписаться» · правило #{r['id']}\n"
        f"👥 {r['source_name']} → {r['group_name']}\n\n"
        f"Статус: {'✅ включена' if cfg['enabled'] else '⛔ выключена'}\n"
        f"Название: {title}\n"
        f"Аватарка: из VK (нет — буква на цветном круге)\n"
        f"↳ из VK берутся один раз; поменяли в группе — нажми «🔄 Название и аватарка»\n"
        f"Подпись: {hint}\n"
        f"Кнопка: «{cfg['button']}»\n"
        f"Где: {banner.POSITIONS[cfg['position']]} · когда: {banner.WHEN[cfg['when']]}\n"
        f"Цвет: {banner.COLORS[cfg['color']][0]} · размер: {banner.SIZES[cfg['size']][0]}\n"
        f"Клик курсором → «{banner.DONE_LABEL}»: {'да' if cfg['click'] else 'нет'}\n\n"
        f"ℹ️ Плашка вшивается в ролик перед публикацией (перекодирование, как у «Обработки»). "
        f"Ролики длиннее {banner.MAX_DURATION} с уходят без неё. Если наложить не вышло — "
        f"ролик всё равно публикуется."
    )


def banner_kb(r) -> InlineKeyboardMarkup:
    rid = r["id"]
    cfg = banner.parse_config(r["banner"])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⛔ Выключить" if cfg["enabled"] else "✅ Включить",
                              callback_data=f"bn_toggle_{rid}")],
        [InlineKeyboardButton(f"📍 {banner.POSITIONS[cfg['position']]}", callback_data=f"bn_pos_{rid}"),
         InlineKeyboardButton(f"⏱ {banner.WHEN[cfg['when']]}", callback_data=f"bn_when_{rid}")],
        [InlineKeyboardButton(f"🎨 {banner.COLORS[cfg['color']][0]}", callback_data=f"bn_color_{rid}"),
         InlineKeyboardButton(f"📏 {banner.SIZES[cfg['size']][0]}", callback_data=f"bn_size_{rid}")],
        [InlineKeyboardButton(f"🖱 Клик: {'вкл' if cfg['click'] else 'выкл'}", callback_data=f"bn_click_{rid}")],
        [InlineKeyboardButton("✏️ Название", callback_data=f"rule_btitle_{rid}"),
         InlineKeyboardButton("✏️ Подпись", callback_data=f"rule_bhint_{rid}"),
         InlineKeyboardButton("✏️ Кнопка", callback_data=f"rule_bbtn_{rid}")],
        [InlineKeyboardButton("🔄 Название и аватарка", callback_data=f"bn_refresh_{rid}"),
         InlineKeyboardButton("👁 Предпросмотр", callback_data=f"bn_prev_{rid}")],
        [InlineKeyboardButton("⬅️ К правилу", callback_data=f"rule_open_{rid}")],
    ])


_BANNER_CYCLES = {
    "pos":   ("position", banner.POSITIONS),
    "when":  ("when", banner.WHEN),
    "color": ("color", banner.COLORS),
    "size":  ("size", banner.SIZES),
}


async def banner_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, action, rid = query.data.split("_")
    r = db.get_rule(int(rid))
    if not r or r["telegram_id"] != update.effective_user.id:
        await query.answer("Правило не найдено", show_alert=True)
        return
    cfg = banner.parse_config(r["banner"])

    if action == "prev":
        await query.answer("Рисую предпросмотр…")
        await _send_banner_preview(query.message, r, cfg)
        return

    if action == "refresh":
        await query.answer("Обновляю из VK…")
        token = db.get_vk_token_by_account(r["account_id"]) if r["account_id"] else None
        loop = asyncio.get_running_loop()
        try:
            name, avatar = await loop.run_in_executor(
                None, lambda: banner.group_brand(token, r["vk_group_id"], r["group_name"],
                                                 refresh=True))
        except Exception as exc:
            scheduler._record_error(r["telegram_id"], exc, stage="плашка",
                                    vk_group_id=r["vk_group_id"], vk_group_name=r["group_name"])
            await query.message.reply_text("❌ Не удалось обновить из VK. Попробуй позже."
                                           + _user_error_text(r["telegram_id"], exc))
            return
        await query.message.reply_text(
            f"🔄 Обновлено из VK.\nНазвание: {name}\n"
            f"Аватарка: {'есть' if avatar else 'нет — будет буква'}\n"
            f"Новые ролики пойдут уже с ними. Посмотреть — «👁 Предпросмотр».")
        return

    await query.answer()
    if action == "toggle":
        cfg["enabled"] = not cfg["enabled"]
    elif action == "click":
        cfg["click"] = not cfg["click"]
    elif action in _BANNER_CYCLES:
        key, options = _BANNER_CYCLES[action]
        cfg[key] = banner.cycle(options, cfg[key])
    if action != "open":
        db.update_rule(r["id"], banner=banner.dump_config(cfg))
        r = db.get_rule(r["id"])
    await query.edit_message_text(banner_text(r), reply_markup=banner_kb(r))


async def _send_banner_preview(message, r, cfg) -> None:
    """Отрисовать плашку на тёмном фоне 9:16 и прислать анимацией."""
    import tempfile
    token = db.get_vk_token_by_account(r["account_id"]) if r["account_id"] else None
    fd, out = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    loop = asyncio.get_running_loop()
    try:
        async with scheduler._process_semaphore():  # не грузить ядро вместе с публикацией
            await loop.run_in_executor(
                None, banner.preview, cfg, token, r["vk_group_id"], r["group_name"], out)
        with open(out, "rb") as f:
            await message.reply_animation(
                f, caption="👁 Так плашка ляжет поверх ролика"
                           + ("" if cfg["enabled"] else " (сейчас выключена)"))
    except Exception as exc:
        logger.exception("Предпросмотр плашки не удался")
        scheduler._record_error(r["telegram_id"], exc, stage="плашка",
                                vk_group_id=r["vk_group_id"], vk_group_name=r["group_name"])
        await message.reply_text("❌ Предпросмотр не удался. Попробуй позже."
                                 + _user_error_text(r["telegram_id"], exc))
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


async def _plan_and_notify(query, context, rule_id: int) -> None:
    r = db.get_rule(rule_id)
    if not r or not r["enabled"]:
        return
    n = scheduler.plan_rule(context.job_queue, r)
    if n:
        try:
            await context.bot.send_message(query.message.chat_id, f"🗓 Запланировано на сегодня: {n} видео.")
        except Exception:
            pass


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    db.ensure_user(update.effective_user.id)
    cur = _get_current_account(update.effective_user.id, context.user_data)
    await update.message.reply_text(
        "Твои правила публикации:", reply_markup=rules_kb(update.effective_user.id, cur["id"] if cur else None)
    )
    return ConversationHandler.END


async def rules_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data
    telegram_id = update.effective_user.id

    cur_acc = _get_current_account(telegram_id, context.user_data)
    cur_acc_id = cur_acc["id"] if cur_acc else None

    if data.startswith("rule_page_"):
        await query.answer()
        await query.edit_message_text(
            "Твои правила публикации:",
            reply_markup=rules_kb(telegram_id, cur_acc_id, int(data.rsplit("_", 1)[1])),
        )
        return

    if data.startswith("rule_spg_"):
        # Страница выбора источника: группа уже выбрана и лежит в user_data.
        await query.answer()
        group = db.get_group(context.user_data.get("new_rule_group") or 0)
        if not group:
            await query.edit_message_text(
                "Что-то пошло не так, начни заново.",
                reply_markup=rules_kb(telegram_id, cur_acc_id),
            )
            return
        sources = db.get_sources(telegram_id, for_account_id=group["account_id"])
        await query.edit_message_text(
            "Теперь выбери источник:",
            reply_markup=_rule_source_picker_kb(sources, int(data.rsplit("_", 1)[1])),
        )
        return

    if data == "rule_list":
        await query.answer()
        await query.edit_message_text(
            "Твои правила публикации:", reply_markup=rules_kb(telegram_id, cur_acc_id)
        )
        return

    if data == "rule_add":
        await query.answer()
        await query.edit_message_text(
            "Какое правило создать?\n\n"
            "🎯 Обычное — один источник публикуется в одну группу.\n\n"
            "🎲 Микс — несколько источников на несколько групп. Бот сам каждый день случайно "
            "раздаёт ролики, один ролик не выходит дважды.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎯 Обычное", callback_data="rule_one")],
                [InlineKeyboardButton("🎲 Микс", callback_data="mix_new")],
                [InlineKeyboardButton("⬅️ К списку", callback_data="rule_list")]]))
        return

    if data == "rule_one":
        await query.answer()
        groups = db.get_groups(telegram_id, account_id=cur_acc_id)
        sources = db.get_sources(telegram_id, for_account_id=cur_acc_id)
        if not sources or not groups:
            await query.edit_message_text(
                "Сначала добавь хотя бы один источник и одну группу "
                f"({BTN_SOURCES}, {BTN_GROUPS})."
            )
            return
        await query.edit_message_text("Выбери группу:", reply_markup=_rule_group_picker_kb(groups))
        return

    if data.startswith("rule_gpg_"):
        await query.answer()
        page = int(data.rsplit("_", 1)[1])
        groups = db.get_groups(telegram_id, account_id=cur_acc_id)
        await query.edit_message_text("Выбери группу:", reply_markup=_rule_group_picker_kb(groups, page))
        return

    if data.startswith("rule_grp_"):
        await query.answer()
        group_id = int(data.rsplit("_", 1)[1])
        context.user_data["new_rule_group"] = group_id
        group = db.get_group(group_id)
        account_id = group["account_id"] if group else None
        sources = db.get_sources(telegram_id, for_account_id=account_id)
        if not sources:
            await query.edit_message_text(
                f"Нет источников для этого аккаунта. Добавь источник ({BTN_SOURCES}).",
                reply_markup=rules_kb(telegram_id, cur_acc_id),
            )
            return
        await query.edit_message_text("Теперь выбери источник:",
                                      reply_markup=_rule_source_picker_kb(sources))
        return

    if data.startswith("rule_src_"):
        await query.answer()
        source_id = int(data.rsplit("_", 1)[1])
        group_id = context.user_data.get("new_rule_group")
        if not group_id:
            await query.edit_message_text(
                "Что-то пошло не так, начни заново.",
                reply_markup=rules_kb(telegram_id, cur_acc_id),
            )
            return
        try:
            rid = db.add_rule(telegram_id, source_id, group_id)
        except Exception:
            await query.edit_message_text(
                "⚠️ Такое правило (этот источник → эта группа) уже существует.",
                reply_markup=rules_kb(telegram_id, cur_acc_id),
            )
            return
        r = db.get_rule(rid)
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        await _plan_and_notify(query, context, rid)
        return

    if data.startswith("rule_open_"):
        await query.answer()
        r = db.get_rule(int(data.rsplit("_", 1)[1]))
        if not r:
            await query.edit_message_text("Правило не найдено.", reply_markup=rules_kb(telegram_id, cur_acc_id))
            return
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        return

    if data.startswith("rule_toggle_"):
        await query.answer()
        rid = int(data.rsplit("_", 1)[1])
        r = db.get_rule(rid)
        was_enabled = r["enabled"]
        db.update_rule(rid, enabled=0 if was_enabled else 1)
        r = db.get_rule(rid)
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        if not was_enabled:
            await _plan_and_notify(query, context, rid)
        return

    if data.startswith("rule_repost_"):
        await query.answer()
        rid = int(data.rsplit("_", 1)[1])
        r = db.get_rule(rid)
        db.update_rule(rid, allow_repost=0 if r["allow_repost"] else 1)
        r = db.get_rule(rid)
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        return

    if data.startswith("rule_now_"):
        rid = int(data.rsplit("_", 1)[1])
        ok, msg = scheduler.schedule_test_now(context.job_queue, rid)
        await query.answer(msg[:200], show_alert=True)
        return

    if data.startswith("rule_order_"):
        await query.answer()
        rid = int(data.rsplit("_", 1)[1])
        r = db.get_rule(rid)
        db.update_rule(rid, order_dir="new" if r["order_dir"] == "old" else "old")
        r = db.get_rule(rid)
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        return

    if data.startswith("rule_del_"):
        await query.answer("Удалено")
        db.delete_rule(int(data.rsplit("_", 1)[1]))
        await query.edit_message_text(
            "Твои правила публикации:", reply_markup=rules_kb(telegram_id, cur_acc_id)
        )
        return

    await query.answer()


_RULE_FIELD_PROMPTS = {
    "nday":  "Сколько видео в день публиковать? Пришли число (например 3):",
    "slots": "Во сколько публиковать? Пришли часы МСК через запятую (например 9,15,20):",
    "desc":  "Пришли текст описания к записям (или «-», чтобы убрать):",
    "dur":   ("Фильтр по длительности в секундах. Пришли «min max» (например «30 60»).\n"
              "Только минимум: «30 -». Только максимум: «- 60». Убрать фильтр: «-»."),
    "btitle": (f"Название на плашке (до {banner.MAX_TEXT} символов).\n"
               "«-» — брать название группы из VK автоматически."),
    "bhint":  (f"Подпись под названием (до {banner.MAX_TEXT} символов), например «Новые видео каждый день».\n"
               "«-» — без подписи."),
    "bbtn":   (f"Текст кнопки (до {banner.MAX_TEXT} символов), например «Подписаться».\n"
               "«-» — вернуть «Подписаться»."),
}
_BANNER_FIELDS = {"btitle": "title", "bhint": "hint", "bbtn": "button"}


async def rule_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    _, field, rid = query.data.split("_")
    rid = int(rid)
    context.user_data["edit_rule_id"] = rid
    context.user_data["edit_rule_field"] = field
    if field == "desc" and db.get_templates(update.effective_user.id):
        await query.edit_message_text(
            "Выбери заготовку или введи описание вручную:",
            reply_markup=build_desc_picker_kb(update.effective_user.id),
        )
        return RULE_DESC_PICK
    await query.edit_message_text(_RULE_FIELD_PROMPTS[field])
    return RULE_EDIT_VALUE


async def rule_desc_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    rid = context.user_data.get("edit_rule_id")
    data = query.data

    if data == "rule_desc_manual":
        await query.edit_message_text(_RULE_FIELD_PROMPTS["desc"])
        return RULE_EDIT_VALUE

    if data == "rule_desc_clear":
        db.update_rule(rid, description=None)
        db.update_scheduled_posts_description(rid, None)
        r = db.get_rule(rid)
        context.user_data.pop("edit_rule_id", None)
        context.user_data.pop("edit_rule_field", None)
        await query.edit_message_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
        return ConversationHandler.END

    if data.startswith("rule_tpl_"):
        tpl_id = int(data.rsplit("_", 1)[1])
        tpl = db.get_template(tpl_id)
        new_desc = tpl["body"] if tpl else None
        db.update_rule(rid, description=new_desc)
        synced = db.update_scheduled_posts_description(rid, new_desc)
        r = db.get_rule(rid)
        msg = rule_detail_text(r)
        if synced:
            msg += f"\n\n📝 Применено к {synced} запланированным постам."
        context.user_data.pop("edit_rule_id", None)
        context.user_data.pop("edit_rule_field", None)
        await query.edit_message_text(msg, reply_markup=rule_detail_kb(r))
        return ConversationHandler.END

    return RULE_DESC_PICK


def _parse_rule_value(field: str, text: str, telegram_id: int) -> tuple[dict, str | None]:
    """Разобрать присланное значение: (поля правила, None) или ({}, текст ошибки)."""
    if field == "nday":
        cap = scheduler.day_limit(telegram_id)
        if not (text.isdecimal() and len(text) <= 9 and 1 <= int(text) <= cap):
            return {}, f"Нужно целое число от 1 до {cap}."
        return {"videos_per_day": int(text)}, None
    if field == "dur":
        lo, hi, err = _parse_duration_input(text)
        return ({}, err) if err else ({"min_duration": lo, "max_duration": hi}, None)
    return {"description": None if text == "-" else text}, None


async def rule_edit_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    rid = context.user_data.get("edit_rule_id")
    field = context.user_data.get("edit_rule_field")
    text = update.message.text.strip()
    if rid is None or field is None:
        await update.message.reply_text("Сессия истекла, открой правило заново.")
        return ConversationHandler.END

    error = None
    if field in ("nday", "dur"):
        fields, error = _parse_rule_value(field, text, update.effective_user.id)
        if not error:
            db.update_rule(rid, **fields)
    elif field == "slots":
        hours = scheduler.parse_slots(text)
        if not hours:
            error = "Не понял слоты. Пример: 9,15,20 (часы 0–23)."
        else:
            db.update_rule(rid, slots=",".join(str(h) for h in hours))
    elif field == "desc":
        new_desc = None if text == "-" else text
        db.update_rule(rid, description=new_desc)
        synced = db.update_scheduled_posts_description(rid, new_desc)
        if synced:
            await update.message.reply_text(
                f"📝 Описание обновлено и применено к {synced} уже запланированным постам."
            )
    elif field in _BANNER_FIELDS:
        key = _BANNER_FIELDS[field]
        if text != "-" and len(text) > banner.MAX_TEXT:
            error = f"Слишком длинно: максимум {banner.MAX_TEXT} символов."
        else:
            cfg = banner.parse_config(db.get_rule(rid)["banner"])
            if text == "-":
                cfg[key] = {"title": None, "hint": "", "button": banner.DEFAULTS["button"]}[key]
            else:
                cfg[key] = text
            db.update_rule(rid, banner=banner.dump_config(cfg))

    if error:
        await update.message.reply_text(f"❌ {error} Попробуй ещё раз или /cancel.")
        return RULE_EDIT_VALUE

    r = db.get_rule(rid)
    if field in _BANNER_FIELDS:
        await update.message.reply_text(banner_text(r), reply_markup=banner_kb(r))
    else:
        await update.message.reply_text(rule_detail_text(r), reply_markup=rule_detail_kb(r))
    context.user_data.pop("edit_rule_id", None)
    context.user_data.pop("edit_rule_field", None)
    return ConversationHandler.END


def _parse_duration_input(text: str) -> tuple[int | None, int | None, str | None]:
    if text == "-":
        return None, None, None
    parts = text.split()
    if len(parts) != 2:
        return None, None, "Формат: «min max», например «30 60» (или '-' для пусто)."

    def one(tok):
        if tok == "-":
            return None, None
        if tok.isdecimal() and len(tok) <= 9:
            return int(tok), None
        return None, "не число"

    lo, e1 = one(parts[0])
    hi, e2 = one(parts[1])
    if e1 or e2:
        return None, None, "Границы должны быть числами или '-'."
    if lo is not None and hi is not None and lo > hi:
        return None, None, "Минимум больше максимума."
    return lo, hi, None


# ─── Уведомления ──────────────────────────────────────────────────────────────

def notify_view(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    posts, report = db.get_notify(telegram_id)
    when = f"{scheduler.REPORT_HOUR}:{scheduler.REPORT_MINUTE:02d}"
    text = (
        "🔔 Уведомления\n\n"
        f"О каждом ролике: {'включены' if posts else 'выключены'}\n"
        f"Отчёт за день в {when} МСК: {'включён' if report else 'выключен'}\n\n"
        "В отчёте — сколько роликов вышло, сколько нет и в каких группах."
    )
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton("🔕 Выключить о каждом ролике" if posts else "🔔 Включить о каждом ролике",
                              callback_data="ntf_posts")],
        [InlineKeyboardButton("🔕 Выключить отчёт за день" if report else "🔔 Включить отчёт за день",
                              callback_data="ntf_report")],
        [InlineKeyboardButton("📊 Показать отчёт сейчас", callback_data="ntf_now")],
    ])


async def cmd_notify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db.ensure_user(update.effective_user.id)
    text, kb = notify_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def notify_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    telegram_id = update.effective_user.id
    posts, report = db.get_notify(telegram_id)
    if query.data == "ntf_off":   # кнопка под самим уведомлением: его текст не трогаем
        db.set_notify(telegram_id, posts=False)
        await query.answer(f"Выключено. Вернуть — «{BTN_NOTIFY}» или /notify.", show_alert=True)
        return
    if query.data == "ntf_now":
        await query.answer()
        await query.message.reply_text(scheduler.build_daily_report(telegram_id))
        return
    if query.data == "ntf_posts":
        db.set_notify(telegram_id, posts=not posts)
    else:
        db.set_notify(telegram_id, report=not report)
    await query.answer("Сохранено")
    text, kb = notify_view(telegram_id)
    await query.edit_message_text(text, reply_markup=kb)


# ─── Массовая настройка правил ────────────────────────────────────────────────
# Выбор и подготовленное изменение лежат в user_data. Меняет правила только кнопка
# «Применить» (blk_ok_<номер>): номер связывает её с показанным на экране изменением,
# старая кнопка из переписки не применит чужое. id правил берём лишь из своих.

_BULK_PRESETS = {
    "blk_do_on": ({"enabled": 1}, "включить"),
    "blk_do_off": ({"enabled": 0}, "выключить"),
    "blk_do_old": ({"order_dir": "old"}, "порядок: старые→новые"),
    "blk_do_new": ({"order_dir": "new"}, "порядок: новые→старые"),
    "blk_do_rep1": ({"allow_repost": 1}, "перезаливка: вкл"),
    "blk_do_rep0": ({"allow_repost": 0}, "перезаливка: выкл"),
}
_BULK_COPY_FIELDS = ("videos_per_day", "slots", "description", "min_duration",
                     "max_duration", "order_dir", "allow_repost")


async def _edit_quiet(query, text: str, kb: InlineKeyboardMarkup) -> None:
    """Правка сообщения; «ничего не изменилось» (второе нажатие) — не ошибка."""
    try:
        await query.edit_message_text(text, reply_markup=kb)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def _bulk_rules(telegram_id: int, user_data: dict) -> tuple[list, list]:
    """(все правила текущего аккаунта, отмеченные из них)."""
    cur = _get_current_account(telegram_id, user_data)
    rules = list(db.get_rules(telegram_id, account_id=cur["id"] if cur else None))
    picked = set(user_data.get("bulk_rules") or [])
    return rules, [r for r in rules if r["id"] in picked]


def bulk_pick_kb(rules: list, picked: set, page: int = 0) -> InlineKeyboardMarkup:
    chunk, page, pages = _paginate(rules, page, RULES_PAGE_SIZE)
    rows = [[InlineKeyboardButton(
        f"{'✅' if r['id'] in picked else '⬜'} {r['group_name']} ← {r['source_name']} · {r['videos_per_day']}/день",
        callback_data=f"blk_t_{r['id']}")] for r in chunk]
    rows += _nav_row("blk_pg", page, pages)
    rows.append([InlineKeyboardButton("✅ Выбрать все", callback_data="blk_all"),
                 InlineKeyboardButton("⬜ Снять все", callback_data="blk_none")])
    rows.append([InlineKeyboardButton(f"➡️ Настроить выбранные: {len(picked)}", callback_data="blk_menu")])
    rows.append([InlineKeyboardButton("⬅️ К списку", callback_data="rule_list")])
    return InlineKeyboardMarkup(rows)


def bulk_menu_kb() -> InlineKeyboardMarkup:
    def b(text, data):
        return InlineKeyboardButton(text, callback_data=data)
    return InlineKeyboardMarkup([
        [b("📋 Скопировать настройки с правила", "blk_copy")],
        [b("🔢 Видео/день", "blk_set_nday"), b("⏱ Длительность", "blk_set_dur")],
        [b("📝 Описание", "blk_set_desc")],
        [b("↕️ Старые→новые", "blk_do_old"), b("↕️ Новые→старые", "blk_do_new")],
        [b("🔄 Перезаливка вкл", "blk_do_rep1"), b("🔄 Перезаливка выкл", "blk_do_rep0")],
        [b("✅ Включить", "blk_do_on"), b("⛔ Выключить", "blk_do_off")],
        [b("⬅️ К выбору правил", "blk_open")],
    ])


def _bulk_menu_text(picked: list) -> str:
    return f"⚙️ Выбрано правил: {len(picked)}\n\nЧто поменять у всех сразу?"


def _bulk_confirm(user_data: dict, picked: list, what: str, *, fields: dict | None = None,
                  copy_from: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Запомнить изменение и показать, что и у каких правил поменяется."""
    number = user_data["bulk_number"] = user_data.get("bulk_number", 0) + 1
    user_data["bulk_pending"] = {"number": number, "ids": [r["id"] for r in picked],
                                 "fields": fields, "copy_from": copy_from, "what": what}
    names = "\n".join(f"• {r['group_name']} ← {r['source_name']}" for r in picked[:15])
    if len(picked) > 15:
        names += f"\n…и ещё {len(picked) - 15}"
    return (f"Проверь изменение\n\n{what}\n\nПравил: {len(picked)}\n{names}",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Применить", callback_data=f"blk_ok_{number}")],
                [InlineKeyboardButton("⬅️ Отмена", callback_data="blk_menu")]]))


def _bulk_source_kb(rules: list, page: int = 0) -> InlineKeyboardMarkup:
    chunk, page, pages = _paginate(rules, page, RULES_PAGE_SIZE)
    rows = [[InlineKeyboardButton(f"{r['group_name']} ← {r['source_name']} · {r['videos_per_day']}/день",
                                  callback_data=f"blk_from_{r['id']}")] for r in chunk]
    rows += _nav_row("blk_fpg", page, pages)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="blk_menu")])
    return InlineKeyboardMarkup(rows)


def _bulk_apply(telegram_id: int, pending: dict) -> list[int]:
    """Записать изменение в правила. Вернуть id изменённых."""
    fields, donor = pending["fields"], None
    if pending["copy_from"]:
        donor = db.get_rule(pending["copy_from"])
        if not donor or donor["telegram_id"] != telegram_id:
            return []
        fields = {key: donor[key] for key in _BULK_COPY_FIELDS}
    done = []
    for rid in pending["ids"]:
        rule = db.get_rule(rid)
        if not rule or rule["telegram_id"] != telegram_id or (donor and rid == donor["id"]):
            continue
        values = dict(fields)
        if donor:
            # Название на плашке у каждой группы своё — копируем только вид.
            cfg = banner.parse_config(donor["banner"])
            cfg["title"] = banner.parse_config(rule["banner"])["title"]
            values["banner"] = banner.dump_config(cfg)
        db.update_rule(rid, **values)
        if "description" in values:
            db.update_scheduled_posts_description(rid, values["description"])
        done.append(rid)
    return done


async def _bulk_plan(job_queue, rule_ids: list[int]) -> int:
    loop = asyncio.get_running_loop()
    total = 0
    for rid in rule_ids:
        rule = db.get_rule(rid)
        if rule and rule["enabled"]:
            try:
                total += await loop.run_in_executor(None, scheduler.plan_rule, job_queue, rule)
            except Exception:
                logger.exception("Ошибка при планировании правила %s", rid)
    return total


async def bulk_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, data = update.callback_query, update.callback_query.data
    telegram_id, user_data = update.effective_user.id, context.user_data
    rules, picked = _bulk_rules(telegram_id, user_data)
    ids = {r["id"] for r in picked}

    async def show(text, kb):
        await _edit_quiet(query, text, kb)

    if data == "blk_open" or data in ("blk_all", "blk_none") or data.startswith(("blk_t_", "blk_pg_")):
        if data == "blk_all":
            ids = {r["id"] for r in rules}
        elif data == "blk_none":
            ids = set()
        elif data.startswith("blk_t_"):
            ids ^= {int(data.rsplit("_", 1)[1])}
        elif data.startswith("blk_pg_"):
            user_data["bulk_page"] = int(data.rsplit("_", 1)[1])
        user_data["bulk_rules"] = sorted(ids)
        await query.answer()
        await show("Отметь правила, которые хочешь настроить вместе:",
                   bulk_pick_kb(rules, ids, user_data.get("bulk_page", 0)))
        return

    if data.startswith("blk_ok_"):
        pending = user_data.get("bulk_pending")
        if not pending or pending["number"] != int(data.rsplit("_", 1)[1]):
            await query.answer("Это изменение уже применено или устарело", show_alert=True)
            return
        user_data.pop("bulk_pending")   # до первого await: второе нажатие ничего не сделает
        done = _bulk_apply(telegram_id, pending)
        await query.answer("Готово")
        text = f"✅ Изменено правил: {len(done)}\n{pending['what']}"
        fields = pending["fields"] or {}
        if pending["copy_from"] or "videos_per_day" in fields:
            text += "\n\nНовое число видео в день заработает со следующего плана (ночью)."
        if fields.get("enabled") == 0:
            text += "\n\nРолики, которые уже стоят в плане, ещё выйдут."
        await show(text, bulk_menu_kb())
        if fields.get("enabled") == 1:
            planned = await _bulk_plan(context.job_queue, done)
            if planned:
                await query.message.reply_text(f"🗓 Запланировано: {planned} видео.")
        return

    if not picked:
        await query.answer("Сначала отметь хотя бы одно правило", show_alert=True)
        return
    await query.answer()

    if data == "blk_menu":
        user_data.pop("bulk_pending", None)
        await show(_bulk_menu_text(picked), bulk_menu_kb())
    elif data in _BULK_PRESETS:
        fields, what = _BULK_PRESETS[data]
        await show(*_bulk_confirm(user_data, picked, what[0].upper() + what[1:], fields=fields))
    elif data == "blk_copy" or data.startswith("blk_fpg_"):
        page = int(data.rsplit("_", 1)[1]) if data != "blk_copy" else 0
        await show("С какого правила скопировать настройки?", _bulk_source_kb(rules, page))
    elif data.startswith("blk_from_"):
        donor = db.get_rule(int(data.rsplit("_", 1)[1]))
        targets = [r for r in picked if donor and r["id"] != donor["id"]]
        if not targets:
            await show("Отмечено только само это правило — копировать некуда.", bulk_menu_kb())
            return
        what = (f"Скопировать настройки с «{donor['group_name']} ← {donor['source_name']}»: "
                f"{donor['videos_per_day']} видео в день, длительность, порядок, перезаливка, "
                "описание и вид плашки")
        await show(*_bulk_confirm(user_data, targets, what, copy_from=donor["id"]))


async def bulk_set_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    _, picked = _bulk_rules(update.effective_user.id, context.user_data)
    if not picked:
        await query.answer("Сначала отметь хотя бы одно правило", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    field = context.user_data["bulk_field"] = query.data.rsplit("_", 1)[1]
    rows = []
    if field == "desc":
        # Кнопок в сообщении не больше 100; остальные заготовки можно вставить текстом.
        rows = [[InlineKeyboardButton(f"📝 {t['title']}", callback_data=f"blk_tpl_{t['id']}")]
                for t in list(db.get_templates(update.effective_user.id))[:50]]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="blk_menu")])
    prompt = _RULE_FIELD_PROMPTS[field] + ("\n\nИли выбери заготовку:" if len(rows) > 1 else "")
    await query.edit_message_text(f"Для выбранных правил ({len(picked)}).\n\n{prompt}",
                                  reply_markup=InlineKeyboardMarkup(rows))
    return BULK_VALUE


async def bulk_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Значение текстом или заготовкой. Правила не меняет — показывает подтверждение."""
    telegram_id, query = update.effective_user.id, update.callback_query
    field = context.user_data.get("bulk_field")
    _, picked = _bulk_rules(telegram_id, context.user_data)
    if query:
        await query.answer()
        tpl = db.get_template(int(query.data.rsplit("_", 1)[1]))
        field, text, reply = "desc", tpl["body"] if tpl else "", query.message.reply_text
    else:
        text, reply = update.message.text.strip(), update.message.reply_text
    if not picked or not field or not text:
        await reply("Выбор устарел, открой массовую настройку заново.")
        return ConversationHandler.END
    fields, error = _parse_rule_value(field, text, telegram_id)
    if error:
        await reply(f"❌ {error} Попробуй ещё раз или /cancel.")
        return BULK_VALUE
    if field == "nday":
        what = f"Видео в день: {fields['videos_per_day']}"
    elif field == "dur":
        lo, hi = fields["min_duration"], fields["max_duration"]
        what = ("Длительность: любая" if lo is None and hi is None
                else f"Длительность: {lo or 0}..{'∞' if hi is None else hi} сек")
    else:
        what = f"Описание: {fields['description'][:300]}" if fields["description"] else "Убрать описание"
    msg, kb = _bulk_confirm(context.user_data, picked, what, fields=fields)
    await reply(msg, reply_markup=kb)
    return ConversationHandler.END


# ─── «Микс»: несколько источников → несколько групп ───────────────────────────
# Микс — источник с kind='mix', каждая его группа — обычное правило на этот источник, поэтому
# плашка, описание, массовая настройка и очередь работают как у всех. Как выбираются ролики —
# scheduler._pick_videos. Владелец кнопок mix_* проверяется в _owns_callback_target.

def _mix_rules(telegram_id: int, mix_id: int) -> list:
    return [r for r in db.get_rules(telegram_id) if r["source_id"] == mix_id]


def _plain_rules_in_mix(telegram_id: int, rules: list) -> list:
    """Включённые обычные правила тех же групп: они делят с миксом дневной лимит."""
    groups = {r["group_id"] for r in rules}
    return [r for r in db.get_rules(telegram_id)
            if r["group_id"] in groups and r["enabled"] and not _is_mix(r)]


def mix_view(telegram_id: int, mix) -> tuple[str, InlineKeyboardMarkup]:
    mid = mix["id"]
    rules, sources = _mix_rules(telegram_id, mid), db.get_mix_sources(mid)
    running = [r for r in rules if r["enabled"]]
    plain = _plain_rules_in_mix(telegram_id, rules)
    repeat = bool(rules) and all(r["allow_repost"] for r in rules)
    lines = [mix["name"], "",
             "▶️ Работает" if running else "⏸ Не запущен",
             f"🎬 Источников: {len(sources)}",
             f"👥 Групп: {len(rules)}" + (f" (включено {len(running)})" if 0 < len(running) < len(rules) else "")]
    if rules:
        counts = sorted({r["videos_per_day"] for r in rules})
        lines += [f"🔢 Видео в день на группу: {counts[0] if len(counts) == 1 else f'{counts[0]}–{counts[-1]}'}",
                  "♻️ Повторы: " + (f"в другой группе через {scheduler.MIX_REPEAT_DAYS} дн." if repeat
                                    else "никогда")]
    if rules and sources:
        fresh, days = scheduler.mix_stock(rules)
        lines.append(f"📂 Новых роликов: {fresh}" + (f", хватит примерно на {days} дн." if days is not None else ""))
        if days is not None and days < scheduler.MIX_LOW_DAYS and not repeat:
            lines.append("⚠️ Ролики скоро кончатся: добавь источники или включи повторы.")
    if plain:
        lines += ["", f"⚠️ У этих групп есть обычные правила ({len(plain)}). Вместе выйдет не больше "
                      f"{scheduler.day_limit(telegram_id)} роликов в день на группу, и миксу может не хватить места."]

    def b(text, action):
        return InlineKeyboardButton(text, callback_data=f"mix_{action}_{mid}")
    rows = [[b("⏸ Остановить", "pause") if running else b("▶️ Запустить", "run")],
            [b("🎬 Источники", "srcs"), b("👥 Группы", "grps")]]
    if rules:
        rows += [[b("⚙️ Настройки всех групп", "set")], [b("🔧 Настроить одну группу", "each")],
                 [b("♻️ Запретить повторы" if repeat else "♻️ Разрешить повторы", "rep")]]
    if plain:
        rows.append([b("⛔ Выключить обычные правила этих групп", "old")])
    rows += [[b("✏️ Название", "name"), b("🗑 Удалить", "del")],
             [InlineKeyboardButton("⬅️ К списку", callback_data="rule_list")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _mix_picker(telegram_id: int, mix, kind: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """Галочки: kind 's' — источники, 'g' — группы микса."""
    mid = mix["id"]
    if kind == "s":
        items, picked = db.get_sources(telegram_id, for_account_id=mix["account_id"]), {
            s["id"] for s in db.get_mix_sources(mid)}
        busy, title = {}, "Отметь источники, из которых брать ролики:"
    else:
        items = db.get_groups(telegram_id, account_id=mix["account_id"])
        rules = [r for r in db.get_rules(telegram_id) if _is_mix(r)]
        picked = {r["group_id"] for r in rules if r["source_id"] == mid}
        busy = {r["group_id"]: r["source_name"] for r in rules if r["source_id"] != mid}
        title = "Отметь группы, в которые публиковать:"
    if not items:
        what = f"источников ({BTN_SOURCES})" if kind == "s" else f"групп ({BTN_GROUPS})"
        title = f"На этом VK-аккаунте пока нет {what}. Добавь их и вернись сюда."
    chunk, page, pages = _paginate(list(items), page, RULES_PAGE_SIZE)
    rows = []
    for x in chunk:
        mark = "✅" if x["id"] in picked else "🔒" if x["id"] in busy else "⬜"
        label = f"{mark} {x['name']}" + (f" · {busy[x['id']]}" if x["id"] in busy else "")
        rows.append([InlineKeyboardButton(label, callback_data=f"mix_{kind}_{mid}_{x['id']}")])
    rows += _nav_row(f"mix_{'srcs' if kind == 's' else 'grps'}_{mid}", page, pages)
    if kind == "s" and not _mix_rules(telegram_id, mid):
        rows.append([InlineKeyboardButton("➡️ Дальше: группы", callback_data=f"mix_grps_{mid}")])
    rows.append([InlineKeyboardButton(f"✅ Готово (отмечено {len(picked)})", callback_data=f"mix_done_{mid}")])
    return f"{mix['name']}\n\n{title}", InlineKeyboardMarkup(rows)


def _mix_toggle_group(telegram_id: int, mix, group_id: int) -> str | None:
    """Добавить группу в микс или убрать. Вернуть причину отказа."""
    rules = [r for r in db.get_rules(telegram_id) if _is_mix(r)]
    own = [r for r in rules if r["source_id"] == mix["id"]]
    current = next((r for r in own if r["group_id"] == group_id), None)
    if current:
        db.delete_rule(current["id"])
        return None
    other = next((r for r in rules if r["group_id"] == group_id), None)
    if other:
        return f"Группа уже в «{other['source_name']}». Сначала убери её оттуда."
    group = db.get_group(group_id)
    if not group or group["telegram_id"] != telegram_id or group["account_id"] != mix["account_id"]:
        return "Группа не найдена."
    try:
        rid = db.add_rule(telegram_id, mix["id"], group_id, enabled=any(r["enabled"] for r in own),
                          videos_per_day=scheduler.day_limit(telegram_id))
    except sqlite3.IntegrityError:   # второе нажатие, пока шло первое
        return None
    if own:   # новая группа берёт общие настройки микса
        _bulk_apply(telegram_id, {"ids": [rid], "fields": None, "copy_from": own[0]["id"]})
    return None


async def mix_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, telegram_id = update.callback_query, update.effective_user.id
    _, action, mid, *rest = query.data.split("_")
    mix, arg = db.get_source(int(mid)), int(rest[0]) if rest else 0
    rules = _mix_rules(telegram_id, mix["id"])
    note = ""

    if action in ("s", "g"):
        if action == "g":
            error = _mix_toggle_group(telegram_id, mix, arg)
            if error:
                await query.answer(error, show_alert=True)
                return
            items = db.get_groups(telegram_id, account_id=mix["account_id"])
        else:
            items = db.get_sources(telegram_id, for_account_id=mix["account_id"])
            if arg not in {s["id"] for s in items}:
                await query.answer("Источник не найден", show_alert=True)
                return
            db.set_mix_source(mix["id"], arg, arg not in {s["id"] for s in db.get_mix_sources(mix["id"])})
        await query.answer()
        index = next((i for i, x in enumerate(items) if x["id"] == arg), 0)
        await _edit_quiet(query, *_mix_picker(telegram_id, mix, action, index // RULES_PAGE_SIZE))
        return
    if action in ("srcs", "grps"):
        await query.answer()
        await _edit_quiet(query, *_mix_picker(telegram_id, mix, action[0], arg))
        return

    if action == "run":
        if not rules or not db.get_mix_sources(mix["id"]):
            await query.answer("Сначала отметь хотя бы один источник и одну группу", show_alert=True)
            return
        for r in rules:
            db.update_rule(r["id"], enabled=1)
        note = "▶️ Микс запущен."
    elif action == "pause":
        for r in rules:
            db.update_rule(r["id"], enabled=0)
        note = "⏸ Микс остановлен. Ролики, которые уже стоят в плане, ещё выйдут."
    elif action == "rep":
        on = not all(r["allow_repost"] for r in rules)
        for r in rules:
            db.update_rule(r["id"], allow_repost=int(on))
    elif action == "old":
        plain = _plain_rules_in_mix(telegram_id, rules)
        for r in plain:
            db.update_rule(r["id"], enabled=0)
        note = (f"⛔ Выключено обычных правил: {len(plain)}. Их ролики, которые уже стоят в плане, "
                "ещё выйдут, поэтому полностью микс заработает завтра.")
    elif action == "set":
        if not rules:
            await query.answer("Сначала добавь группы", show_alert=True)
            return
        await query.answer()
        context.user_data["current_account_id"] = mix["account_id"]
        context.user_data["bulk_rules"] = [r["id"] for r in rules]
        await _edit_quiet(query, _bulk_menu_text(rules), bulk_menu_kb())
        return
    elif action == "each":
        await query.answer()
        chunk, page, pages = _paginate(rules, arg, RULES_PAGE_SIZE)
        rows = [[InlineKeyboardButton(
            f"{'🟢' if r['enabled'] else '⚪'} {r['group_name']} · {r['videos_per_day']}/день",
            callback_data=f"rule_open_{r['id']}")] for r in chunk]
        rows += _nav_row(f"mix_each_{mix['id']}", page, pages)
        rows.append([InlineKeyboardButton("⬅️ К миксу", callback_data=f"mix_open_{mix['id']}")])
        await _edit_quiet(query, f"{mix['name']}\n\nКакую группу настроить отдельно?", InlineKeyboardMarkup(rows))
        return
    elif action == "del":
        await query.answer()
        await _edit_quiet(query, f"Удалить {mix['name']}? Источники, группы и история роликов останутся, "
                                 "запланированные ролики микса снимутся.",
                          InlineKeyboardMarkup([
                              [InlineKeyboardButton("🗑 Да, удалить", callback_data=f"mix_delok_{mix['id']}")],
                              [InlineKeyboardButton("⬅️ Отмена", callback_data=f"mix_open_{mix['id']}")]]))
        return
    elif action == "delok":
        db.delete_source(mix["id"])
        await query.answer("Удалено")
        await _edit_quiet(query, "Твои правила публикации:", rules_kb(telegram_id, mix["account_id"]))
        return

    await query.answer()
    text, kb = mix_view(telegram_id, mix)
    await _edit_quiet(query, f"{text}\n\n{note}" if note else text, kb)
    if action in ("run", "done"):
        planned = await _bulk_plan(context.job_queue, [r["id"] for r in rules])
        if planned:
            await query.message.reply_text(f"🗓 Запланировано: {planned} видео.")
        elif action == "run":
            await query.message.reply_text(
                "🗓 Сейчас ставить нечего: дневной лимит групп занят или в источниках ещё нет новых "
                "роликов. Бот составит план сам, ночью.")


async def mix_name_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Новый микс (mix_new) или переименование (mix_name_<id>)."""
    query = update.callback_query
    if query.data == "mix_new" and not db.get_accounts(update.effective_user.id):
        await query.answer(f"Сначала добавь VK-аккаунт ({BTN_ACCOUNTS})", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    context.user_data["mix_edit"] = None if query.data == "mix_new" else int(query.data.rsplit("_", 1)[1])
    await query.edit_message_text("Как назвать микс? Например: Roblox")
    return MIX_NAME


async def mix_name_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id, name = update.effective_user.id, update.message.text.strip()
    if name in MENU_BUTTON_TEXTS:
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(telegram_id))
        return ConversationHandler.END
    name = f"🎲 {name[:40]}"
    mix_id = context.user_data.pop("mix_edit", None)
    if mix_id:
        if not db.get_source(mix_id):
            await update.message.reply_text("Этот микс уже удалён.")
            return ConversationHandler.END
        db.rename_source(mix_id, name)
        text, kb = mix_view(telegram_id, db.get_source(mix_id))
    else:
        account = _get_current_account(telegram_id, context.user_data)
        mix_id = db.add_source(telegram_id, name, "", None, kind="mix", account_id=account["id"])
        text, kb = _mix_picker(telegram_id, db.get_source(mix_id), "s")
    await update.message.reply_text(text, reply_markup=kb)
    return ConversationHandler.END


# ─── Заготовки описаний ───────────────────────────────────────────────────────

async def cmd_templates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    db.ensure_user(telegram_id)
    await update.message.reply_text(
        "Твои заготовки описаний:",
        reply_markup=build_templates_manage_keyboard(telegram_id),
    )
    return ConversationHandler.END


async def templates_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data
    telegram_id = update.effective_user.id

    if data.startswith("t_pg_"):
        await query.answer()
        page = int(data[len("t_pg_"):])
        await query.edit_message_text(
            "Твои заготовки описаний:",
            reply_markup=build_templates_manage_keyboard(telegram_id, page),
        )
        return ConversationHandler.END

    if data == "t_add":
        await query.answer()
        context.user_data.pop("edit_template_id", None)
        await query.edit_message_text("Введи название заготовки (короткое, для себя):")
        return T_TITLE

    if data.startswith("t_del_"):
        await query.answer("Удалено")
        db.delete_template(int(data.rsplit("_", 1)[1]))
        await query.edit_message_text(
            "Твои заготовки описаний:",
            reply_markup=build_templates_manage_keyboard(telegram_id),
        )
        return ConversationHandler.END

    if data.startswith("t_edit_"):
        await query.answer()
        context.user_data["edit_template_id"] = int(data.rsplit("_", 1)[1])
        await query.edit_message_text("Введи новое название заготовки:")
        return T_TITLE

    await query.answer()
    return ConversationHandler.END


async def templates_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["template_title"] = update.message.text.strip()
    await update.message.reply_text("Теперь введи текст описания:")
    return T_BODY


async def templates_body(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    title = context.user_data.get("template_title", "")
    body = update.message.text
    edit_id = context.user_data.get("edit_template_id")
    if edit_id:
        db.update_template(edit_id, title, body)
        msg = "✅ Заготовка обновлена."
    else:
        db.add_template(telegram_id, title, body)
        msg = "✅ Заготовка добавлена."
    context.user_data.pop("edit_template_id", None)
    context.user_data.pop("template_title", None)
    await update.message.reply_text(
        f"{msg}\n\nТвои заготовки описаний:",
        reply_markup=build_templates_manage_keyboard(telegram_id),
    )
    return ConversationHandler.END


# ─── Статус ───────────────────────────────────────────────────────────────────

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    db.ensure_user(telegram_id)
    cur = _get_current_account(telegram_id, context.user_data)
    cur_acc_id = cur["id"] if cur else None
    rules = db.get_rules(telegram_id, account_id=cur_acc_id)
    if not rules:
        await update.message.reply_text(_subscription_line(telegram_id)
                                        + "Пока нет ни одного правила. Добавь через 📋 Правила.")
        return

    acc_label = f"🔑 Аккаунт: {cur['name']}\n" if cur else ""
    pause_note = "⏸ Публикация ОСТАНОВЛЕНА (/startBot — включить)\n\n" if scheduler.is_publishing_paused() else ""
    lines = [f"{pause_note}{_subscription_line(telegram_id)}📊 Статус автопубликации:\n{acc_label}"]
    for bunch in _grouped(rules):
        r = bunch[0]
        mark = "🟢" if any(x["enabled"] for x in bunch) else "⚪"
        published = sum(db.count_published(x["id"]) for x in bunch)
        queued = sum(len(db.get_scheduled_ids(x["id"])) for x in bunch)
        try:
            available = str(scheduler.available_count(r))
        except SourceError:
            available = "нет доступа к базе"
        lines.append(
            f"{mark} {r['source_name']} → {_rules_target(bunch)}\n"
            f"    {r['videos_per_day']}/день · "
            f"опубл. {published} · в очереди {queued} · осталось {available}"
        )
    for text in _split_message(lines):
        await update.message.reply_text(text)


def _split_message(lines: list[str], limit: int = 4000) -> list[str]:
    """Собрать строки в сообщения: Telegram не принимает длиннее 4096 символов."""
    parts = [""]
    for line in lines:
        if parts[-1] and len(parts[-1]) + len(line) + 1 > limit:
            parts.append("")
        parts[-1] += ("\n" if parts[-1] else "") + line[:limit]
    return parts


# ─── Статистика публикаций ────────────────────────────────────────────────────

_STATS_PERIODS = {"today": "Сегодня", "week": "7 дней", "all": "Всё время"}


def _stats_period_bounds(period: str) -> tuple[int, int]:
    now = datetime.now(MOSCOW_TZ)
    end_ts = int(now.timestamp())
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = int(start.timestamp())
    elif period == "week":
        start_ts = end_ts - 7 * 24 * 3600
    else:
        start_ts = 0
    return start_ts, end_ts


def _build_stats_text(telegram_id: int, period: str, user_data: dict) -> str:
    cur = _get_current_account(telegram_id, user_data)
    cur_acc_id = cur["id"] if cur else None
    rules = db.get_rules(telegram_id, account_id=cur_acc_id)
    if not rules:
        return "Пока нет ни одного правила. Добавь через 📋 Правила."

    start_ts, end_ts = _stats_period_bounds(period)
    lines = [f"📈 Статистика публикаций · {_STATS_PERIODS[period]}\n"]
    total_pub = total_q = total_avail = 0

    bunches = _grouped(rules)
    for bunch in bunches:
        r = bunch[0]
        published = sum(
            db.count_published(x["id"]) if period == "all"
            else db.count_published_between(x["id"], start_ts, end_ts) for x in bunch)
        queued = sum(len(db.get_scheduled_ids(x["id"])) for x in bunch)
        try:
            available_n = scheduler.available_count(r)
            available_s = str(available_n)
        except SourceError:
            available_n, available_s = 0, "?"

        total_pub += published
        total_q += queued
        total_avail += available_n
        mark = "🟢" if any(x["enabled"] for x in bunch) else "⚪"
        lines.append(
            f"{mark} {r['source_name']} → {_rules_target(bunch)}\n"
            f"   ✅ Выложено: {published}   📅 В очереди: {queued}   📂 Осталось: {available_s}"
        )

    parts = _split_message(lines, 3800)
    text = parts[0] + ("\n…список обрезан: слишком много правил" if len(parts) > 1 else "")
    if len(bunches) > 1:
        text += f"\n\n📊 Итого: выложено {total_pub} · в очереди {total_q} · осталось {total_avail}"
    return text


def _stats_keyboard(current_period: str) -> InlineKeyboardMarkup:
    period_row = [
        InlineKeyboardButton(
            ("✅ " if k == current_period else "") + label,
            callback_data=f"stats_period_{k}",
        )
        for k, label in _STATS_PERIODS.items()
    ]
    chart_row = [InlineKeyboardButton("📊 График", callback_data=f"stats_chart_{current_period}")]
    return InlineKeyboardMarkup([period_row, chart_row])


def _build_stats_chart(telegram_id: int, period: str) -> bytes | None:
    """Строит bar-chart публикаций за период. Возвращает PNG-байты или None если данных нет."""
    start_ts, end_ts = _stats_period_bounds(period)
    timestamps = db.get_published_timestamps_for_user(telegram_id, start_ts, end_ts)
    if not timestamps:
        return None

    now = datetime.now(MOSCOW_TZ)

    if period == "today":
        # Группируем по часам 0-23
        buckets: dict[int, int] = {h: 0 for h in range(24)}
        for ts in timestamps:
            hour = datetime.fromtimestamp(ts, tz=MOSCOW_TZ).hour
            buckets[hour] = buckets.get(hour, 0) + 1
        labels = [f"{h:02d}:00" for h in range(24)]
        values = [buckets[h] for h in range(24)]
        xlabel = "Час (МСК)"
        title = f"Публикации за сегодня, {now.strftime('%d.%m.%Y')}"
    elif period == "week":
        # Группируем по дням за последние 7 дней
        days = [(now - timedelta(days=i)).date() for i in range(6, -1, -1)]
        buckets2: dict = {d: 0 for d in days}
        for ts in timestamps:
            d = datetime.fromtimestamp(ts, tz=MOSCOW_TZ).date()
            if d in buckets2:
                buckets2[d] += 1
        labels = [d.strftime("%d.%m") for d in days]
        values = [buckets2[d] for d in days]
        xlabel = "Дата"
        title = "Публикации за 7 дней"
    else:
        # Все данные: группируем по дням
        dates_set: dict = {}
        for ts in timestamps:
            d = datetime.fromtimestamp(ts, tz=MOSCOW_TZ).date()
            dates_set[d] = dates_set.get(d, 0) + 1
        sorted_dates = sorted(dates_set.keys())
        labels = [d.strftime("%d.%m") for d in sorted_dates]
        values = [dates_set[d] for d in sorted_dates]
        xlabel = "Дата"
        title = "Публикации за всё время"

    plt = metrics._plt()
    fig, ax = plt.subplots(figsize=(10, 4))
    bar_color = "#5b9bd5"
    bars = ax.bar(range(len(labels)), values, color=bar_color, width=0.6, zorder=3)
    ax.set_xticks(range(len(labels)))
    ax.set_xticklabels(labels, rotation=45 if len(labels) > 10 else 0,
                       ha="right" if len(labels) > 10 else "center", fontsize=9)
    ax.set_xlabel(xlabel, fontsize=10)
    ax.set_ylabel("Роликов", fontsize=10)
    ax.set_title(title, fontsize=12, fontweight="bold")
    ax.yaxis.get_major_locator().set_params(integer=True)
    ax.grid(axis="y", linestyle="--", alpha=0.5, zorder=0)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    # Подписи значений на столбцах
    for bar, val in zip(bars, values):
        if val > 0:
            ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.05,
                    str(val), ha="center", va="bottom", fontsize=8)
    fig.tight_layout()
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=130)
    plt.close(fig)
    buf.seek(0)
    return buf.read()


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    db.ensure_user(telegram_id)
    period = "today"
    text = _build_stats_text(telegram_id, period, context.user_data)
    await update.message.reply_text(text, reply_markup=_stats_keyboard(period))


async def stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    period = query.data.replace("stats_period_", "")
    if period not in _STATS_PERIODS:
        return
    telegram_id = query.from_user.id
    db.ensure_user(telegram_id)
    text = _build_stats_text(telegram_id, period, context.user_data)
    await query.edit_message_text(text, reply_markup=_stats_keyboard(period))


async def stats_chart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    period = query.data.replace("stats_chart_", "")
    if period not in _STATS_PERIODS:
        return
    telegram_id = query.from_user.id
    db.ensure_user(telegram_id)
    chart = _build_stats_chart(telegram_id, period)
    if chart is None:
        await query.answer("Нет данных для графика за этот период.", show_alert=True)
        return
    caption = f"📊 График публикаций · {_STATS_PERIODS[period]}"
    await query.message.reply_photo(photo=BytesIO(chart), caption=caption)


# ─── Обработка видео (только владелец) ────────────────────────────────────────

def _process_settings() -> tuple[str, bool]:
    mode = db.get_setting(video_processor.SETTING_MODE, video_processor.OFF)
    downscale = db.get_setting(video_processor.SETTING_DOWNSCALE, "0") == "1"
    return mode, downscale


def process_view() -> tuple[str, InlineKeyboardMarkup]:
    """Экран настройки обработки: текущий режим + кнопки-переключатели."""
    mode, downscale = _process_settings()
    enabled = video_processor.is_enabled(mode)

    if enabled:
        p = video_processor.PRESETS[mode]
        current = f"{p['label']} ({p['x264']}, CRF {p['crf']}, {p['eta']})"
    else:
        current = "выключено — видео публикуется как есть"

    text = (
        "⚙️ Обработка видео перед публикацией\n\n"
        f"Сейчас: {current}\n"
        f"Даунскейл до {video_processor.DOWNSCALE_SHORT_SIDE}p: "
        f"{'✅ вкл' if downscale else '❌ выкл'}\n\n"
        "Ролик перекодируется целиком (меняется хеш файла), метаданные TikTok "
        "заменяются на правдоподобные «съёмка с телефона».\n"
        f"Ролики длиннее {video_processor.MAX_DURATION} с публикуются без обработки.\n"
        "Оценки времени — для минутного ролика на 1 ядре."
    )

    rows = [[InlineKeyboardButton(
        ("✅ " if not enabled else "") + "Выключено",
        callback_data=f"proc_set_{video_processor.OFF}")]]
    for key, p in video_processor.PRESETS.items():
        mark = "✅ " if mode == key else ""
        rows.append([InlineKeyboardButton(
            f"{mark}{p['label']} · {p['x264']} · {p['eta']}",
            callback_data=f"proc_set_{key}")])
    rows.append([InlineKeyboardButton(
        f"📐 Даунскейл до {video_processor.DOWNSCALE_SHORT_SIDE}p: "
        f"{'✅ вкл' if downscale else '❌ выкл'}",
        callback_data="proc_ds")])
    return text, InlineKeyboardMarkup(rows)


async def cmd_process(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update.effective_user.id):
        return  # не владелец — раздела просто не существует
    text, kb = process_view()
    await update.message.reply_text(text, reply_markup=kb)


async def process_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_admin(update.effective_user.id):
        await query.answer("Недоступно", show_alert=True)
        return
    data = query.data

    if data == "proc_ds":
        mode, downscale = _process_settings()
        db.set_setting(video_processor.SETTING_DOWNSCALE, "0" if downscale else "1")
        note = (f"📐 Даунскейл до {video_processor.DOWNSCALE_SHORT_SIDE}p "
                f"{'выключен' if downscale else 'включён'}.")
        if not video_processor.is_enabled(mode):
            note += " Заработает, когда включишь обработку."
    else:
        new_mode = data[len("proc_set_"):]
        if new_mode != video_processor.OFF and not video_processor.is_enabled(new_mode):
            await query.answer("Неизвестный режим")
            return
        db.set_setting(video_processor.SETTING_MODE, new_mode)
        if new_mode == video_processor.OFF:
            note = "✅ Обработка выключена — видео публикуется как есть."
        else:
            p = video_processor.PRESETS[new_mode]
            note = (f"✅ Режим обработки: {p['label']} "
                    f"({p['x264']}, CRF {p['crf']}, {p['eta']}).")
        note += "\nПрименится к следующей публикации, включая уже запланированные."

    await query.answer()
    text, kb = process_view()
    await query.edit_message_text(f"{note}\n\n{text}", reply_markup=kb)


# ─── Ошибки / админ-панель ────────────────────────────────────────────────────

def _is_admin(telegram_id: int) -> bool:
    return telegram_id in ADMIN_IDS


def _is_allowed(telegram_id: int | None) -> bool:
    """Пускать ли в бота. Админ — всегда; есть подписка — решает её срок; иначе белый
    список ALLOWED_IDS (всех — только при ALLOWED_IDS=*)."""
    if telegram_id is not None and telegram_id not in ADMIN_IDS:
        sub = db.get_subscription(telegram_id)
        if sub:
            return subscriptions.is_active(sub)
    if ALLOW_EVERYONE:
        return True
    return telegram_id is not None and (telegram_id in ALLOWED_IDS or telegram_id in ADMIN_IDS)


# Кнопки с id записи из БД → чем её достать. callback_data приходит от клиента и её можно
# подделать, поэтому принадлежность проверяется здесь, в одном месте, для всех обработчиков.
# Новая кнопка с id — сразу сюда (см. tests/test_security.py).
_OWNED_CALLBACKS = (
    (re.compile(r"^acc_(?:switch|rename|token|del)_"), "get_account"),
    (re.compile(r"^(?:g_(?:del|rename)|rule_grp)_"), "get_group"),
    (re.compile(r"^(?:src_(?:del|refresh|start)|rule_src)_"), "get_source"),
    (re.compile(r"^(?:t_(?:del|edit)|rule_tpl|blk_tpl)_"), "get_template"),
    (re.compile(r"^(?:bn_|blk_(?:t|from)_|rule_(?:open|toggle|order|repost|now|del|nday|slots|dur|btitle|bhint"
                r"|bbtn|desc(?!_(?:manual|clear)$))_)"), "get_rule"),
)


_MIX_CALLBACK_RE = re.compile(r"mix_[a-z]+_([0-9]{1,18})(?:_[0-9]{1,18})?")


def _owns_callback_target(telegram_id: int, data: str) -> bool:
    if data.startswith("mix_") and data != "mix_new":
        # Первое число — микс. Второе (источник, группа, страница) сверяет сам mix_button.
        found = _MIX_CALLBACK_RE.fullmatch(data)
        mix = db.get_source(int(found[1])) if found else None
        return bool(mix) and mix["kind"] == "mix" and mix["telegram_id"] == telegram_id
    for pattern, getter in _OWNED_CALLBACKS:
        if pattern.match(data):
            row_id = data.rsplit("_", 1)[1]
            if not (row_id.isascii() and row_id.isdigit() and len(row_id) <= 18):
                return False
            row = getattr(db, getter)(int(row_id))
            return bool(row) and row["telegram_id"] == telegram_id
    return True


_seen: dict[int, tuple] = {}            # что уже записано о пользователе — не писать на каждый апдейт
_denied_replied: dict[int, float] = {}   # когда последний раз отвечали тому, у кого нет доступа


def _remember_user(user) -> bool:
    """Обновить имя и время визита (не чаще раза в 10 минут). True — пришёл впервые."""
    username, name = getattr(user, "username", None), getattr(user, "full_name", None)
    state = (username, name, int(time.time() // 600))
    if _seen.get(user.id) == state:
        return False
    _seen[user.id] = state
    return db.touch_user(user.id, username, (name or "")[:100] or None)


def _users_button(text: str, telegram_id: int | None = None) -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL.startswith("https://"):
        return None
    url = WEBAPP_URL + (f"/?u={telegram_id}" if telegram_id else "/")
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, web_app=WebAppInfo(url))]])


async def _reply_denied(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Объяснить отказ: на /start — как получить доступ, при истёкшей подписке — почему молчим."""
    user, message = update.effective_user, getattr(update, "message", None)
    chat = getattr(update, "effective_chat", None)
    if not user or not message or not chat or chat.type != "private":
        return
    expired = db.get_subscription(user.id) is not None
    if not expired and not (message.text or "").startswith("/start"):
        return
    # Сначала «новый ли», потом привязка: она сама создаёт запись о пользователе.
    # И то и другое до паузы в минуту, иначе ссылка сразу после обычного /start потеряется.
    is_new = not expired and _remember_user(user)
    if not expired:
        _bind_referrer(update)
    now = time.time()
    if now - _denied_replied.get(user.id, 0) < 60:
        return
    _denied_replied[user.id] = now
    if expired:
        await message.reply_text("⛔ Подписка закончилась. Группы и правила сохранены — "
                                 "после продления всё продолжится.", reply_markup=_plans_button())
        return
    await _request_access(message, user, context.bot, is_new)


async def _request_access(message, user, tg_bot, notify_owner: bool) -> None:
    """Ответить тому, у кого нет подписки, и передать его просьбу владельцу."""
    invited = referrals.is_first_payment(user.id)
    await message.reply_text(
        f"Доступ к боту — по подписке, её выдаёт администратор.\nТвой ID: {user.id}\n\n"
        "Запрос отправлен. Когда доступ откроют, придёт сообщение.\n\n" + _plan_lines()
        + (f"\n\n🎁 Ты пришёл по приглашению: скидка {referrals.DISCOUNT_PERCENT}% на первый месяц."
           if invited else ""), reply_markup=_plans_button())
    if notify_owner:
        who = f"{user.full_name}" + (f" (@{user.username})" if user.username else "")
        try:
            await tg_bot.send_message(
                scheduler.OWNER_ID, f"🙋 Просит доступ: {who}\nID: {user.id}\n"
                                    + ("Пришёл по приглашению.\n" if invited else "") + "\n"
                                    f"Выдать: /grant {user.id} trial 3",
                reply_markup=_users_button("Открыть в панели", user.id))
        except Exception:
            logger.info("Владельцу не доставлен запрос доступа от %s", user.id)


def _bind_referrer(update: Update) -> bool:
    """Запомнить пригласившего из ссылки t.me/бот?start=ref_ID."""
    user, referrer = update.effective_user, referrals.referrer_from_start(getattr(update.message, "text", None))
    return bool(referrer) and referrals.bind(user.id, referrer, scheduler.is_admin)


def _wants_referral(update: Update) -> bool:
    query, message = getattr(update, "callback_query", None), getattr(update, "message", None)
    if query:
        return bool(re.fullmatch(r"ref_(open|cash|cashok)", query.data or ""))
    text = (getattr(message, "text", None) or "").strip()
    return text == BTN_REF or text.split("@")[0] == "/ref"


def _wants_plans(update: Update) -> bool:
    """Тарифы и заявка на подписку доступны и без подписки (в личном чате)."""
    query, message = getattr(update, "callback_query", None), getattr(update, "message", None)
    if getattr(getattr(update, "effective_chat", None), "type", None) != "private":
        return False
    if query:
        return (query.data or "").startswith("plan_")
    text = (getattr(message, "text", None) or "").strip()
    return text == BTN_PLANS or text.split("@")[0] == "/plans"


# ─── Пользовательское соглашение (terms.py) ───────────────────────────────────

_terms_shown: dict[int, float] = {}   # когда последний раз показали тому, у кого нет доступа


async def _ask_terms(update: Update) -> bool:
    """Показать соглашение тому, кто его ещё не принял. True — апдейт дальше не пускать.

    Публикации по уже настроенным правилам от этого не зависят: закрыто только управление."""
    user, query = update.effective_user, getattr(update, "callback_query", None)
    message = getattr(update, "message", None)
    if not user or _is_admin(user.id) or (query and query.data == "terms_ok") or terms.accepted_at(user.id):
        return False
    if (not _is_allowed(user.id) and not _wants_plans(update)
            and not (_wants_referral(update) and referrals.can_invite(user.id))):
        chat = getattr(update, "effective_chat", None)
        if (db.get_subscription(user.id) or not message or not chat or chat.type != "private"
                or not (message.text or "").startswith("/start")):
            return False   # ответит обычный отказ в доступе
        _bind_referrer(update)   # до паузы, иначе ссылка сразу после обычного /start потеряется
        if time.time() - _terms_shown.get(user.id, 0) < 60:
            return True
        _terms_shown[user.id] = time.time()
    elif message:
        _bind_referrer(update)
    if query:
        await query.answer("Сначала прими условия")
        message = query.message
    if message:
        await message.reply_text(terms.TEXT, reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("✅ Принимаю", callback_data="terms_ok")]]))
    return True


async def terms_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«Принимаю»: записать согласие и сразу показать следующий шаг."""
    query, user = update.callback_query, update.effective_user
    is_first = terms.accept(user.id)
    await query.answer("Принято" if is_first else "Условия уже приняты")
    if not is_first:
        return
    logger.info("Соглашение v%s принял telegram_id=%s", terms.VERSION, user.id)
    await _edit_quiet(query, f"{terms.TEXT}\n\n✅ Принято {_fmt_ts(int(time.time()))} МСК", None)
    _remember_user(user)
    if _is_allowed(user.id):
        await _welcome(query.message, user.id)
    elif referrals.can_invite(user.id):
        await query.message.reply_text("Тарифы и продление: /plans\nПриглашения и заработок: /ref")
    else:
        await _request_access(query.message, user, context.bot, True)


async def cmd_terms(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(terms.TEXT)


async def access_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Первым в цепочке: чужие апдейты молча отбрасываются, остальные обработчики их не видят."""
    user = update.effective_user
    try:
        stop = await _ask_terms(update)
    except Exception:   # не смогли показать — без согласия всё равно не пускаем
        logger.exception("Не удалось показать соглашение: %s", user.id)
        stop = True
    if stop:
        raise ApplicationHandlerStop
    query = getattr(update, "callback_query", None)
    if user and query and query.data == "terms_ok":
        return   # нажать «Принимаю» может и тот, у кого доступа ещё нет
    if _is_allowed(user.id if user else None):
        if user:
            _remember_user(user)
        query = getattr(update, "callback_query", None)
        if query is None or _owns_callback_target(user.id, query.data or ""):
            return
        logger.warning("Чужая или удалённая запись: telegram_id=%s кнопка=%r", user.id, query.data)
        await query.answer("Не найдено — открой список заново", show_alert=True)
        raise ApplicationHandlerStop
    if user and _wants_plans(update):
        return   # соглашение к этому месту уже принято (_ask_terms)
    if user and _wants_referral(update) and referrals.can_invite(user.id):
        return   # подписка кончилась или это партнёр без подписки: заработанное забрать можно
    logger.info("Доступ закрыт для telegram_id=%s", user.id if user else None)
    try:
        await _reply_denied(update, context)
    except Exception:
        logger.exception("Не удалось ответить пользователю без доступа")
    raise ApplicationHandlerStop


def _fmt_ts(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=MOSCOW_TZ).strftime("%d.%m.%Y %H:%M")


def _err_btn_label(e) -> str:
    ts = datetime.fromtimestamp(e["created_at"], tz=MOSCOW_TZ).strftime("%d.%m %H:%M")
    code = f"VK{e['error_code']}" if e["error_code"] is not None else (e["stage"] or "ошибка")
    return f"{ts} · {e['platform'] or '—'} · {code}"[:60]


def _kb(rows):
    return InlineKeyboardMarkup(rows) if rows else None


def _pager_rows(page: int, total: int, prefix: str):
    pages = (total + ERRORS_PAGE_SIZE - 1) // ERRORS_PAGE_SIZE
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"{prefix}_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"{prefix}_{page + 1}"))
    return [nav] if nav else []


def _error_chart_row(target_id: int = 0) -> list[InlineKeyboardButton]:
    """Кнопки графиков: все пользователи (0) или один."""
    return [InlineKeyboardButton(f"📈 {d} дн", callback_data=f"err_ch_{d}_{target_id}")
            for d in metrics.CHART_PERIODS]


def _user_error_text(telegram_id: int, exc: Exception) -> str:
    """Текст исключения — только админу; остальным ничего (подробности в журнале)."""
    return f"\n{db.sanitize(str(exc))}" if _is_admin(telegram_id) else ""


def _admin_users_view(page: int):
    total = db.count_users_with_errors()
    if not total:
        return "🛠 Админ-панель ошибок\n\n✅ Журнал пуст.", InlineKeyboardMarkup([_error_chart_row()])
    users = db.get_users_with_errors(ERRORS_PAGE_SIZE, page * ERRORS_PAGE_SIZE)
    rows = [[InlineKeyboardButton(
        f"👤 {u['telegram_id']} · {u['cnt']} ошиб. · {_fmt_ts(u['last_at'])}",
        callback_data=f"err_u_{u['telegram_id']}_0")] for u in users]
    rows += _pager_rows(page, total, "err_au")
    rows.append(_error_chart_row())
    return f"🛠 Админ-панель ошибок\nПользователей с ошибками: {total}", _kb(rows)


def _admin_user_errors_view(target_id: int, page: int):
    total = db.count_errors(target_id)
    errors = db.get_errors(target_id, ERRORS_PAGE_SIZE, page * ERRORS_PAGE_SIZE)
    rows = [[InlineKeyboardButton(_err_btn_label(e), callback_data=f"err_v_{e['id']}")] for e in errors]
    rows += _pager_rows(page, total, f"err_u_{target_id}")
    rows.append(_error_chart_row(target_id))
    rows.append([InlineKeyboardButton("⬅️ К пользователям", callback_data="err_au_0")])
    return f"👤 Пользователь {target_id}\nОшибок: {total}", InlineKeyboardMarkup(rows)


def _detail_view(e):
    grp = e["vk_group_name"] or "—"
    if e["vk_group_id"]:
        grp += f" (id {e['vk_group_id']})"
    code = f"VK {e['error_code']}" if e["error_code"] is not None else "—"
    text = (
        f"🆔 Ошибка #{e['id']}\n🕒 {_fmt_ts(e['created_at'])} МСК\n"
        f"📍 Этап: {e['stage'] or '—'}\n🎬 Платформа: {e['platform'] or '—'}\n"
        f"👥 Группа: {grp}\n🔢 Код: {code}\n🔗 {e['url'] or '—'}\n\n💬 {e['message'] or '—'}"
    )
    tb = e["traceback"]
    if tb:
        budget = 3500 - len(text)
        if budget > 200:
            snippet = tb if len(tb) <= budget else "…(обрезано)…\n" + tb[-budget:]
            text += f"\n\n🧩 Traceback:\n{snippet}"
    if len(text) > 4096:
        text = text[:4000] + "\n…(обрезано)"
    rows = [[InlineKeyboardButton("📄 Полный traceback файлом", callback_data=f"err_tb_{e['id']}")]]
    rows.append([InlineKeyboardButton(
        "⬅️ Назад", callback_data=f"err_u_{e['telegram_id']}_0")])
    return text, InlineKeyboardMarkup(rows)


async def cmd_errors(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/errors — журнал и графики ошибок всех пользователей. Только админы."""
    if not _is_admin(update.effective_user.id):
        return
    text, kb = _admin_users_view(0)
    await update.message.reply_text(text, reply_markup=kb)


async def errors_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    # Проверка на входе: у пользователей могли остаться старые кнопки и подделанные id.
    if not _is_admin(update.effective_user.id):
        await query.answer("Недостаточно прав", show_alert=True)
        return
    parts = query.data.split("_")
    kind = parts[1]

    if kind == "au":
        await query.answer()
        text, kb = _admin_users_view(int(parts[2]))
        await query.edit_message_text(text, reply_markup=kb)
    elif kind == "u":
        await query.answer()
        text, kb = _admin_user_errors_view(int(parts[2]), int(parts[3]))
        await query.edit_message_text(text, reply_markup=kb)
    elif kind == "ch":
        await query.answer()
        days, target = int(parts[2]), int(parts[3])
        loop = asyncio.get_running_loop()
        chart = await loop.run_in_executor(
            None, metrics.build_errors_chart, days, None, target or None)
        if chart is None:
            await query.message.reply_text(f"✅ За {days} дн ошибок нет.")
            return
        who = f"Пользователь {target}" if target else "Все пользователи"
        await query.message.reply_photo(photo=BytesIO(chart), caption=f"📈 Ошибки · {who} · {days} дн")
    elif kind in ("v", "tb"):
        e = db.get_error(int(parts[2]))
        if not e:
            await query.answer("Не найдено", show_alert=True)
            return
        await query.answer()
        if kind == "v":
            text, kb = _detail_view(e)
            await query.edit_message_text(text, reply_markup=kb)
            return
        content = e["traceback"] or e["message"] or "—"
        name = f"error_{e['id']}.txt"
        await query.message.reply_document(document=BytesIO(content.encode("utf-8")), filename=name)
    else:
        await query.answer()


async def _cleanup_errors_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    loop = asyncio.get_running_loop()
    deleted = await loop.run_in_executor(None, db.cleanup_old_errors, ERROR_RETENTION_DAYS)
    if deleted:
        logger.info("Очистка логов ошибок: удалено %s записей", deleted)


# ─── Пользователи и подписки (только владелец) ───────────────────────────────────

def _webapp_access() -> tuple[set, bool]:
    return ALLOWED_IDS, ALLOW_EVERYONE


def _subscription_line(telegram_id: int) -> str:
    sub = scheduler.subscription_of(telegram_id)
    if not sub:
        return ""
    until = f"{datetime.fromtimestamp(sub['expires_at'], tz=MOSCOW_TZ):%d.%m.%Y}"
    return (f"🎫 Подписка «{subscriptions.plan_title(sub['plan'])}» до {until} · "
            f"VK-аккаунтов {len(db.get_accounts(telegram_id))} из {sub['accounts']} · "
            f"групп {db.count_groups(telegram_id)} (до {db.group_limit(telegram_id)} на аккаунт) · "
            f"до {scheduler.day_limit(telegram_id)} роликов в день на группу\n\n")


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/users — кнопка панели и короткий список пользователей."""
    if not scheduler.is_owner(update.effective_user.id):
        return
    users = webapp_server._overview(_webapp_access)
    marks = {"admin": "👑", "active": "🟢", "expired": "🔴", "listed": "⚪", "none": "🙋"}
    order = ["none", "active", "expired", "listed", "admin"]
    users.sort(key=lambda u: (order.index(u["status"]), u["expires_at"] or 0))
    lines = [f"🎫 Пользователей: {len(users)}", ""]
    for u in users[:30]:
        line = f"{marks[u['status']]} {u['name'] or 'без имени'} · {u['id']}"
        if u["status"] in ("active", "expired"):
            until = datetime.fromtimestamp(u["expires_at"], tz=MOSCOW_TZ)
            line += f" · {u['plan_title']}{' ×' + str(u['accounts']) if u['accounts'] > 1 else ''} до {until:%d.%m.%Y}"
        lines.append(line)
    if len(users) > 30:
        lines.append(f"…и ещё {len(users) - 30} — в панели")
    lines += ["", "🟢 подписка · 🔴 закончилась · ⚪ белый список · 🙋 ждёт доступа",
              f"Выдать: /grant ID тариф дни [аккаунтов] (тарифы: {', '.join(subscriptions.PLANS)})",
              "Записать оплату: /paid ID сумма · возврат: /refund номер",
              "Какими режимами пользуются: /modes · рефералка: /ref"]
    kb = _users_button("Открыть панель")
    if not kb:
        lines.append("Панель не подключена: задай WEBAPP_URL (см. README).")
    await update.message.reply_text("\n".join(lines)[:4096], reply_markup=kb)


_MODES = {"rule": "🎯 Обычные правила", "mix": "🎲 Микс"}


def modes_text() -> str:
    """Какой режим публикации популярнее и какой быстрее растёт — для владельца."""
    now = int(time.time())
    week, month = db.get_mode_stats(now - 7 * 86400), db.get_mode_stats(now - 30 * 86400)

    def total(stats, mode, key):
        return sum(v[key] for (_, m), v in stats.items() if m == mode)

    lines = ["🧭 Режимы публикации", ""]
    all_posts = sum(v["posts"] for v in month.values())
    for mode, title in _MODES.items():
        users = sum(1 for (_, m), v in week.items() if m == mode and v["groups"])
        posts = total(month, mode, "posts")
        share = f" ({scheduler._percent(posts, all_posts)}%)" if all_posts else ""
        lines += [title,
                  f"   Сейчас: людей {users}, групп {total(week, mode, 'groups')}",
                  f"   Новых групп: за 7 дн +{total(week, mode, 'new')}, за 30 дн +{total(month, mode, 'new')}",
                  f"   Роликов: за 7 дн {total(week, mode, 'posts')}, за 30 дн {posts}{share}", ""]
    new = {mode: total(week, mode, "new") for mode in _MODES}
    if new["rule"] != new["mix"]:
        lines += [f"🚀 За неделю быстрее растёт: {_MODES[max(new, key=new.get)]}", ""]
    people = sorted({uid for (uid, _), v in month.items() if v["groups"] or v["posts"]},
                    key=lambda uid: -sum(v["posts"] for (u, _), v in month.items() if u == uid))
    if people:
        lines.append("По людям (групп сейчас / роликов за 30 дн):")
    for uid in people[:20]:
        user = db.get_user(uid)
        parts = [f"{title} {v['groups']} / {v['posts']}" for mode, title in _MODES.items()
                 if (v := month.get((uid, mode))) and (v["groups"] or v["posts"])]
        lines.append(f"• {(user['name'] if user else None) or uid}: {', '.join(parts)}")
    if len(people) > 20:
        lines.append(f"…и ещё {len(people) - 20}")
    return "\n".join(lines)


async def cmd_modes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if scheduler.is_owner(update.effective_user.id):
        await update.message.reply_text(modes_text()[:4096])


async def cmd_grant(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/grant <id> <тариф> <дни> [аккаунтов] — выдать подписку без панели."""
    if not scheduler.is_owner(update.effective_user.id):
        return
    try:
        uid, plan, days = int(context.args[0]), context.args[1].lower(), int(context.args[2])
        accounts = int(context.args[3]) if len(context.args) > 3 else None
    except (IndexError, ValueError):
        await update.message.reply_text(
            "Формат: /grant ID тариф дни [сколько VK-аккаунтов]\n"
            "Например: /grant 123456789 trial 3\n"
            "Добавить второй аккаунт без продления: /grant 123456789 net 0 2\n"
            f"Тарифы: {', '.join(subscriptions.PLANS)}")
        return
    try:
        quote = referrals.quote(uid, plan, days, accounts)   # до выдачи: зависит от старой подписки
        sub, notified = await webapp_server.grant_and_notify(
            context.application, uid, plan, days, update.effective_user.id, accounts)
    except subscriptions.SubscriptionError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    until = f"{datetime.fromtimestamp(sub['expires_at'], tz=MOSCOW_TZ):%d.%m.%Y}"
    price = ""
    if quote["amount"]:
        off = f" (скидка {quote['discount']} ₽ уже вычтена)" if quote["discount"] else ""
        own = f" {quote['own']}" if quote["own"] else ""
        price = (f"\n💰 По тарифу это {quote['amount']} ₽{off}. "
                 f"Когда получишь деньги: /paid {uid} {quote['amount']}{own}")
    if quote["warning"]:
        price += f"\n⚠️ {quote['warning']}"
    await update.message.reply_text(
        f"✅ {uid}: «{subscriptions.plan_title(plan)}» до {until}, VK-аккаунтов: {sub['accounts']}.{price}"
        + ("" if notified else "\n⚠️ Сообщение ему не доставлено: пусть нажмёт /start в боте."))


# ─── Тарифы и заявка на подписку ─────────────────────────────────────────────
# Денег бот не принимает: заявка уходит владельцу, он берёт оплату и выдаёт подписку сам.

PLAN_DAYS = 30
_plan_asked: dict[tuple[int, str], float] = {}   # (кто, тариф) → когда передали заявку


def _paid_plans() -> dict:
    return {code: p for code, p in subscriptions.PLANS.items() if p.price}


def _plan_lines() -> str:
    return "💳 Тарифы за 30 дней:\n" + "\n".join(
        f"• {p.title}: {p.price} ₽ — групп до {p.max_groups}, до {p.videos_per_day} роликов в день на группу"
        for p in _paid_plans().values())


def _plans_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("💳 Выбрать тариф", callback_data="plan_list")]])


def plans_view(telegram_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    sub, lines = db.get_subscription(telegram_id), []
    if subscriptions.is_active(sub):
        left = max(1, int((sub["expires_at"] - time.time()) // 86400))
        lines.append(f"🎫 У тебя «{subscriptions.plan_title(sub['plan'])}» до {_fmt_ts(sub['expires_at'])[:10]}, "
                     f"осталось {left} дн. VK-аккаунтов оплачено: {sub['accounts']}.")
    elif sub:
        lines.append("⛔ Подписка закончилась. Группы и правила сохранены.")
    lines += [_plan_lines(), "Лимит групп — на один VK-аккаунт. Каждый следующий аккаунт — ещё одна цена тарифа.",
              "Выбери тариф, и я посчитаю точную сумму с твоей скидкой."]
    if _is_admin(telegram_id):
        return "\n\n".join(lines[:-1]), None
    current = sub["plan"] if sub else None
    return "\n\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton(
        f"{'✅ ' if code == current else ''}{p.title} · {p.price} ₽", callback_data=f"plan_pick_{code}")]
        for code, p in _paid_plans().items()])


def _plan_offer(telegram_id: int, code: str) -> tuple[str, dict]:
    """(что покупает человек и за сколько, расчёт)."""
    sub, plan = db.get_subscription(telegram_id), subscriptions.PLANS[code]
    quote = referrals.quote(telegram_id, code, PLAN_DAYS)
    accounts = sub["accounts"] if sub else 1
    text = f"«{plan.title}», {PLAN_DAYS} дн." + (f", VK-аккаунтов: {accounts}" if accounts > 1 else "")
    changes = subscriptions.is_active(sub) and sub["plan"] != code and subscriptions.PLANS.get(sub["plan"])
    if not quote["amount"]:
        text += "\n💰 Сумму уточнит администратор: у тебя ещё оплачен более дорогой тариф."
        return text, quote
    text += f"\n💰 К оплате: {quote['amount']} ₽"
    if quote["discount"]:
        text += f" (скидка {quote['discount']} ₽ уже учтена)"
    if changes and changes.price:
        text += "\nТариф сменится сразу, поэтому в сумме учтены и оставшиеся дни."
    return text, quote


async def cmd_plans(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = plans_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def plan_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, user = update.callback_query, update.effective_user
    if query.data == "plan_list":
        await query.answer()
        await _edit_quiet(query, *plans_view(user.id))
        return
    action, code = query.data.removeprefix("plan_").split("_", 1)
    if code not in _paid_plans() or _is_admin(user.id):
        await query.answer("Такого тарифа нет", show_alert=True)
        return
    text, quote = _plan_offer(user.id, code)
    back = [InlineKeyboardButton("⬅️ Тарифы", callback_data="plan_list")]
    if action == "pick":
        await query.answer()
        await _edit_quiet(query, f"{text}\n\nОтправь заявку: администратор напишет, как оплатить, "
                                 "и включит подписку.",
                          InlineKeyboardMarkup([[InlineKeyboardButton("📨 Отправить заявку",
                                                                      callback_data=f"plan_ask_{code}")], back]))
        return
    if time.monotonic() - _plan_asked.get((user.id, code), -1e9) < 3600:
        await query.answer("Заявка уже отправлена. Дождись ответа.", show_alert=True)
        return
    sub = db.get_subscription(user.id)
    now = (f"Сейчас: «{subscriptions.plan_title(sub['plan'])}» до {_fmt_ts(sub['expires_at'])[:10]}"
           if sub else "Подписки ещё не было")
    who = f"{user.full_name}" + (f" (@{user.username})" if user.username else "")
    try:
        await context.bot.send_message(
            scheduler.OWNER_ID,
            f"💳 Заявка на подписку\n{who}\nID: {user.id}\n{now}\n\nХочет: {text}"
            + (f"\n⚠️ {quote['warning']}" if quote["warning"] else "")
            + f"\n\nКогда получишь деньги: /grant {user.id} {code} {PLAN_DAYS}\n"
              "или выдай в панели и впиши сумму.",
            reply_markup=_users_button("Открыть в панели", user.id))
    except Exception:
        logger.exception("Заявка на подписку не доставлена владельцу")
        await query.answer("Не получилось отправить. Попробуй позже.", show_alert=True)
        return
    _plan_asked[(user.id, code)] = time.monotonic()
    await query.answer("✅ Заявка отправлена")
    await _edit_quiet(query, f"✅ Заявка отправлена\n\n{text}\n\nАдминистратор напишет, как оплатить.",
                      InlineKeyboardMarkup([back]))


# ─── Рефералка (referrals.py) ─────────────────────────────────────────────────

def ref_view(telegram_id: int, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    s = referrals.summary(telegram_id)
    link = referrals.link(bot_username, telegram_id)
    lines = ["🤝 Пригласи друга", ""]
    if s["partner"] is not None:
        lines.append(f"Ты партнёр: {s['partner']}% деньгами с каждой оплаты друга, пока он платит.")
    else:
        lines.append(f"Каждый платящий друг — скидка {referrals.STEP_PERCENT}% на твою подписку, "
                     f"максимум {referrals.MAX_PERCENT}%. Больше друзей — больше скидка.")
    lines += [f"Друг получает скидку {referrals.DISCOUNT_PERCENT}% на первый месяц.", "",
              f"Твоя ссылка:\n{link}", "",
              f"👥 Пришло: {s['invited']} · засчитано: {s['active']}"]
    if s["wait"]:
        lines.append(f"⏳ Оплатили, ещё не засчитаны: {s['wait']}")
    if s["cheat"]:
        lines.append(f"🚫 Не засчитаны, их группы VK уже есть у другого пользователя: {s['cheat']}")
    if s["partner"] is None:
        lines.append(f"🎁 Твоя скидка сейчас: {s['percent']}%"
                     + (f", но не больше {s['budget']} ₽" if s["percent"] else ""))
        lines += ["", f"Друг засчитывается через {referrals.HOLD_DAYS} дн. после оплаты, если у него выходят "
                  "ролики. Скидка действует на месяц при продлении, пока друзья платят. Всего скидок — "
                  f"не больше {referrals.BUDGET_PERCENT}% от того, что заплатили друзья."]
    if s["partner"] is not None or s["cash"] or s["hold"]:
        lines.append(f"💰 Доступно к выводу: {s['cash']} ₽")
        if s["hold"]:
            lines.append(f"⏳ Ещё {s['hold']} ₽ откроются через {referrals.HOLD_DAYS} дн. после оплаты друга")
        if s["cash"] < referrals.MIN_PAYOUT:
            lines.append(f"Вывести можно от {referrals.MIN_PAYOUT} ₽.")
    if s["requested"]:
        lines.append(f"📤 Ждёт выплаты: {s['requested']} ₽")
    if s["paid"]:
        lines.append(f"✅ Выплачено за всё время: {s['paid']} ₽")
    rows = [[InlineKeyboardButton("📨 Отправить другу", url="https://t.me/share/url?" + urlencode(
        {"url": link, "text": "Бот сам публикует видео из TikTok и YouTube в группы VK. "
                              f"По этой ссылке скидка {referrals.DISCOUNT_PERCENT}% на первый месяц."}))]]
    if s["cash"] >= max(1, referrals.MIN_PAYOUT):
        rows.append([InlineKeyboardButton(f"💸 Вывести {s['cash']} ₽", callback_data="ref_cash")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _payout_kb(payout_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Готово", callback_data=f"ref_paid_{payout_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"ref_rej_{payout_id}")]])


def _who(telegram_id: int) -> str:
    user = db.get_user(telegram_id)
    name = (user["name"] if user else None) or "без имени"
    return f"{name}{' @' + user['username'] if user and user['username'] else ''} (id {telegram_id})"


def _payout_text(p) -> str:
    people = referrals.friends(p["telegram_id"])
    cheat = (f"\n🚫 Не засчитано {len(people['cheat'])}: те же группы VK у других пользователей"
             if people["cheat"] else "")
    return (f"💸 Вывод №{p['id']}: {p['amount']} ₽\n{_who(p['telegram_id'])}\n"
            f"Друзей платит: {len(people['active']) + len(people['wait'])}{cheat}\n\n"
            "Напиши человеку, переведи деньги сам и нажми «Готово».")


def partners_text() -> str:
    got, bonus = referrals.income(int(time.time()) - 30 * 86400)
    lines = ["🤝 Рефералка", "", f"За 30 дн. получено {got} ₽, партнёрам начислено {bonus} ₽", ""]
    people = referrals.inviters()
    for p in people[:25]:
        if p["partner"] is not None:
            deal = f"партнёр {p['partner']}%, должен {p['cash'] + p['hold'] + p['requested']} ₽, выплачено {p['paid']} ₽"
        else:
            deal = f"скидка {p['percent']}%"
        lines.append(f"• {_who(p['id'])}: {deal}. Пришло {p['invited']}, засчитано {p['active']}"
                     + (f", 🚫 похожи на вторые аккаунты: {p['cheat']}" if p["cheat"] else ""))
    if len(people) > 25:
        lines.append(f"…и ещё {len(people) - 25}")
    if not people:
        lines.append("Пока никто никого не пригласил.")
    lines += ["", f"/partner ID процент — партнёр с выплатами (без процента — {referrals.PERCENT}%)",
              "/partner ID off — вернуть обычную скидку",
              "/paid ID сумма — записать оплату", "/refund номер — отменить оплату"]
    return "\n".join(lines)


async def cmd_ref(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if scheduler.is_owner(uid):
        await update.message.reply_text(partners_text()[:4096])
        for p in referrals.pending_payouts()[:20]:
            await update.message.reply_text(_payout_text(p), reply_markup=_payout_kb(p["id"]))
        return
    if scheduler.is_admin(uid) or not referrals.can_invite(uid):
        await update.message.reply_text("Приглашать друзей можно, если у тебя есть подписка.")
        return
    text, kb = ref_view(uid, context.bot.username)
    await update.message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


async def ref_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, uid, data = update.callback_query, update.effective_user.id, update.callback_query.data
    if data.startswith(("ref_paid_", "ref_rej_")):
        await _close_payout(query, context, uid, data)
        return
    s = referrals.summary(uid)
    back = [InlineKeyboardButton("⬅️ Назад", callback_data="ref_open")]
    if data == "ref_cash":
        await query.answer()
        await _edit_quiet(query, f"Вывести {s['cash']} ₽ деньгами?\n\nАдминистратор напишет тебе и переведёт. "
                                 "Номер карты сюда не присылай.",
                          InlineKeyboardMarkup([[InlineKeyboardButton("✅ Да, вывести", callback_data="ref_cashok")], back]))
        return
    note = ""
    if data == "ref_cashok":
        try:
            payout = referrals.claim(uid)
        except referrals.ReferralError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        note = "✅ Заявка отправлена администратору.\n\n"
        try:
            await context.bot.send_message(scheduler.OWNER_ID, _payout_text(payout),
                                           reply_markup=_payout_kb(payout["id"]))
        except Exception:   # заявка сохранена, владелец увидит её в /ref
            logger.exception("Владельцу не доставлена заявка №%s", payout["id"])
    await query.answer()
    text, kb = ref_view(uid, context.bot.username)
    await _edit_quiet(query, note + text, kb)


async def _close_payout(query, context, uid: int, data: str) -> None:
    if not scheduler.is_owner(uid):
        await query.answer("Недоступно", show_alert=True)
        return
    done = data.startswith("ref_paid_")
    payout = referrals.finish(int(data.rsplit("_", 1)[1]), done)
    if not payout:
        await query.answer("Эта заявка уже закрыта", show_alert=True)
        return
    await query.answer("Готово")
    try:
        await context.bot.send_message(
            payout["telegram_id"],
            f"✅ Выплата {payout['amount']} ₽ отправлена. Спасибо, что приглашаешь друзей!" if done
            else f"❌ Заявка на {payout['amount']} ₽ отклонена, деньги вернулись на баланс: /ref")
    except Exception:
        logger.info("Сообщение о выплате не доставлено: %s", payout["telegram_id"])
    await _edit_quiet(query, f"{'✅ Закрыта' if done else '❌ Отклонена'}: №{payout['id']}, "
                             f"{payout['amount']} ₽, {_who(payout['telegram_id'])}", InlineKeyboardMarkup([]))


async def cmd_paid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/paid <id> <сумма> [скидка] — записать полученные деньги (скидку за друзей подставляет /grant)."""
    if not scheduler.is_owner(update.effective_user.id):
        return
    try:
        uid, amount, *rest = map(int, context.args)
        (discount,) = rest or (0,)
    except (TypeError, ValueError):
        await update.message.reply_text("Формат: /paid ID сумма\nНапример: /paid 123456789 890")
        return
    try:
        p = await webapp_server.record_payment(context.application, uid, amount, discount)
    except subscriptions.SubscriptionError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    bonus = ""
    if p["cash"]:
        bonus = f"\n🤝 Партнёру {_who(p['referrer'])}: {p['cash']} ₽."
    elif p["referrer"]:
        bonus = f"\n🤝 Пригласил {_who(p['referrer'])}: друг пойдёт в его скидку."
    await update.message.reply_text(
        f"✅ Оплата №{p['id']}: {amount} ₽ от {_who(uid)}.{bonus}\n\nОшибся или вернул деньги: /refund {p['id']}")


async def cmd_refund(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/refund <номер оплаты> — отменить запись и бонус. Подписку и деньги не трогает."""
    if not scheduler.is_owner(update.effective_user.id):
        return
    try:
        (number,) = map(int, context.args)
        p = referrals.cancel_payment(number)
    except referrals.ReferralError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    except (TypeError, ValueError):
        await update.message.reply_text("Формат: /refund номер (номер есть в ответе на /paid и в панели)")
        return
    await update.message.reply_text(
        f"✅ Оплата №{number} на {p['amount']} ₽ отменена, бонус снят. Деньги верни сам. "
        "Подписка осталась — отключить её можно в панели.")


async def cmd_partner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/partner <id> [процент|off] — рефералка с выплатами деньгами, назначает только владелец."""
    if not scheduler.is_owner(update.effective_user.id):
        return
    try:
        uid, *rest = context.args
        uid, (value,) = int(uid), rest or (str(referrals.PERCENT),)
        percent = None if value.lower() == "off" else int(value.rstrip("%"))
        if not 0 < uid < 2 ** 52:
            raise ValueError
    except (TypeError, ValueError):
        await update.message.reply_text("Формат: /partner ID процент (от 1 до 50)\n"
                                        "Убрать выплаты: /partner ID off")
        return
    try:
        notified = await webapp_server.set_partner(context.application, uid, percent)
    except referrals.ReferralError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    await update.message.reply_text(
        (f"✅ {_who(uid)}: партнёр, {percent}% деньгами с новых оплат.\n"
         f"Его ссылка: {referrals.link(context.bot.username, uid)}" if percent is not None
         else f"✅ {_who(uid)}: обычная рефералка со скидкой. Заработанное раньше осталось за ним.")
        + ("" if notified else "\n⚠️ Сообщение ему не доставлено: пусть нажмёт /start в боте."),
        disable_web_page_preview=True)


# ─── Метрика групп (только админ) ─────────────────────────────────────────────

def _metrics_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📈 График {d} дн", callback_data=f"met_chart_{d}")
         for d in metrics.CHART_PERIODS],
        [InlineKeyboardButton("🔄 Обновить (PDF)", callback_data="met_refresh"),
         InlineKeyboardButton("📝 Текстом", callback_data="met_text")],
    ])


async def _send_metrics_report(message, *, refresh: bool) -> None:
    """Снять свежий снимок (если refresh) и прислать PDF-отчёт по всем группам."""
    loop = asyncio.get_running_loop()
    note = ""
    wait = await message.reply_text(
        "⏳ Снимаю подписчиков всех групп и собираю PDF…" if refresh else "⏳ Собираю PDF…"
    )
    try:
        if refresh:
            res = await loop.run_in_executor(None, metrics.collect_snapshot)
            note = f"Снято: {res['saved']} из {res['total']}."
        now = int(time.time())
        data = await loop.run_in_executor(None, metrics.report_data, now)
        pdf = await loop.run_in_executor(None, metrics.build_pdf, now)
    finally:
        await wait.delete()
    if pdf is None:
        await message.reply_text("Пока ни у одного пользователя нет групп.")
        return
    head = metrics.summary_lines(data)
    caption = "\n".join(["📊 " + head[0], *head[1:], *([note] if note else [])])
    await message.reply_document(
        document=BytesIO(pdf), filename=metrics.pdf_filename(now),
        caption=caption[:1024], reply_markup=_metrics_kb(),
    )


async def _send_metrics_text(message) -> None:
    """Тот же отчёт текстом (без нового снимка)."""
    loop = asyncio.get_running_loop()
    lines = await loop.run_in_executor(None, metrics.build_report)
    for part in metrics.split_messages(lines):
        await message.reply_text(part)


async def cmd_metrics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/metrics — свежий снимок + PDF-отчёт; /metrics <id группы> — график одной группы."""
    if not _is_admin(update.effective_user.id):
        return
    if context.args:
        try:
            gid = abs(int(context.args[0]))
        except ValueError:
            await update.message.reply_text("Формат: /metrics или /metrics <id группы VK>")
            return
        days = 30
        if len(context.args) > 1 and context.args[1].isdigit():
            days = max(2, min(int(context.args[1]), 365))
        loop = asyncio.get_running_loop()
        chart = await loop.run_in_executor(None, metrics.build_chart, days, None, gid)
        if chart is None:
            await update.message.reply_text("Мало данных для графика этой группы (нужно ≥ 2 дней снимков).")
            return
        await update.message.reply_photo(photo=BytesIO(chart), caption=f"📈 Группа {gid} · {days} дн")
        return
    await _send_metrics_report(update.message, refresh=True)


async def metrics_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_admin(query.from_user.id):
        await query.answer()
        return
    if query.data == "met_refresh":
        await query.answer("Обновляю…")
        await _send_metrics_report(query.message, refresh=True)
        return
    if query.data == "met_text":
        await query.answer()
        await _send_metrics_text(query.message)
        return
    days = int(query.data.rsplit("_", 1)[1])
    await query.answer()
    loop = asyncio.get_running_loop()
    chart = await loop.run_in_executor(None, metrics.build_chart, days)
    if chart is None:
        await query.message.reply_text(
            "Мало данных для графика: снимки копятся раз в сутки, нужно хотя бы 2 дня."
        )
        return
    await query.message.reply_photo(photo=BytesIO(chart), caption=f"📈 Все группы · {days} дн")


async def _metrics_snapshot_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, metrics.collect_snapshot)
    except Exception:
        logger.exception("Не удалось снять метрику групп")


# ─── /stop, /startBot — глобальная пауза публикации ───────────────────────────

async def cmd_stop_publishing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    if not _is_admin(telegram_id):
        return
    scheduler.set_publishing_paused(True)
    await update.message.reply_text(
        "⏸ Публикация остановлена. Уже стоящие в очереди видео публиковаться не "
        "будут, пока не пришлёшь /startBot. Планирование (раскладка новых видео "
        "по слотам) продолжается — просто ничего не будет уходить в VK."
    )


async def cmd_start_publishing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    if not _is_admin(telegram_id):
        return
    scheduler.set_publishing_paused(False)
    await update.message.reply_text("▶️ Публикация возобновлена.")


# ─── /reparse — перепарсинг всех источников-аккаунтов ─────────────────────────

async def cmd_reparse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Прогнать парсер по всем источникам-аккаунтам всех пользователей (только ADMIN_IDS).

    Идёт в фоне: бот отвечает дальше, прогресс — правкой одного сообщения."""
    if not _is_admin(update.effective_user.id):
        return
    if scheduler.is_refreshing_sources():
        await update.message.reply_text("⏳ Парсинг источников уже идёт — дождись его окончания.")
        return
    total = len(db.get_account_sources())
    if not total:
        await update.message.reply_text("Источников-аккаунтов нет — парсить нечего.")
        return
    status = await update.message.reply_text(f"⏳ Перепарсинг {total} источников…")
    context.application.create_task(_run_reparse(status), update=update)


async def _run_reparse(status) -> None:
    added, failed = 0, []

    async def on_result(s, i, total, res, exc):
        nonlocal added
        if exc is None:
            added += res["added"]
        else:
            failed.append(f"• {s['name']} (@{s['account']}): {db.sanitize(str(exc))[:120]}")
        try:
            await status.edit_text(f"⏳ Перепарсинг: {i}/{total}, новых роликов {added}…")
        except Exception:
            pass  # «message is not modified» и т.п. — прогресс не важнее парсинга

    ok = await scheduler.refresh_account_sources(None, on_result=on_result, full=True)
    text = f"✅ Перепарсинг готов: успешно {ok}, новых роликов {added}."
    if failed:
        text += f"\n\n❌ Ошибки ({len(failed)}), подробности — в /errors:\n" + "\n".join(failed[:20])
    try:
        await status.edit_text(text[:4000])
    except Exception:
        await status.reply_text(text[:4000])


# ─── /cancel ──────────────────────────────────────────────────────────────────

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ─── main ─────────────────────────────────────────────────────────────────────

async def _post_init(app) -> None:
    """Вычистить VK-токены, которые старые версии оставляли в bot_state.pickle, и запустить план."""
    dirty = [uid for uid, data in app.user_data.items()
             if data.pop("pending_account_token", None) is not None]
    if dirty:
        app.mark_data_for_update_persistence(user_ids=dirty)
        await app.update_persistence()
        logger.info("Токены удалены из сохранённого состояния у %s пользователей", len(dirty))
    await scheduler.restore_and_schedule(app)
    if WEBAPP_URL:
        await _start_webapp(app)


async def _start_webapp(app) -> None:
    """Поднять панель и повесить её на кнопку меню владельца. Сбой бота не останавливает."""
    try:
        _webapp["runner"] = await webapp_server.start(
            app, TELEGRAM_TOKEN, _webapp_access, WEBAPP_HOST, WEBAPP_PORT)
    except Exception:
        logger.exception("Панель админа не запустилась")
        return
    if not WEBAPP_URL.startswith("https://"):
        logger.warning("WEBAPP_URL должен начинаться с https:// — Telegram не откроет панель")
        return
    if not scheduler.is_owner(scheduler.OWNER_ID):
        logger.warning("OWNER_ID нет в ADMIN_IDS — панель никому не откроется")
        return
    try:
        await app.bot.set_chat_menu_button(
            chat_id=scheduler.OWNER_ID,
            menu_button=MenuButtonWebApp("Панель", WebAppInfo(WEBAPP_URL + "/")))
    except Exception:
        logger.info("Кнопка панели владельцу не поставлена")


_webapp: dict = {}


async def _post_shutdown(app) -> None:
    runner = _webapp.pop("runner", None)
    if runner:
        await runner.cleanup()


def main() -> None:
    if not TELEGRAM_TOKEN:
        raise SystemExit("Не задан TELEGRAM_TOKEN в .env")
    os.umask(0o077)   # базы, состояние и временные ролики — только владельцу процесса

    db.init_db()

    persistence = PicklePersistence(filepath=os.path.join(db.DATA_DIR, "bot_state.pickle"))
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .persistence(persistence)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .concurrent_updates(True)
        .connect_timeout(30.0).read_timeout(30.0).write_timeout(30.0).pool_timeout(30.0)
        .get_updates_connect_timeout(30.0).get_updates_read_timeout(30.0)
        .build()
    )
    scheduler.configure_job_queue(app)

    accounts_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(acc_button, pattern=r"^(acc_add|acc_ask|acc_rename_|acc_token_|acc_del_|acc_switch_|acc_page_\d+|noop$)"),
        ],
        states={
            ACC_NAME:         [MessageHandler(filters.TEXT & ~filters.COMMAND, acc_name)],
            ACC_TOKEN:        [MessageHandler(filters.TEXT & ~filters.COMMAND, acc_token)],
            ACC_RENAME:       [MessageHandler(filters.TEXT & ~filters.COMMAND, acc_rename)],
            ACC_CHANGE_TOKEN: [MessageHandler(filters.TEXT & ~filters.COMMAND, acc_change_token)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        conversation_timeout=300, name="accounts_conv", persistent=False, allow_reentry=True,
    )

    groups_conv = ConversationHandler(
        entry_points=[
            CommandHandler("groups", cmd_groups),
            CallbackQueryHandler(groups_button, pattern=r"^(g_add|g_del_\d+|g_rename_\d+|g_page_\d+|noop$)"),
        ],
        states={
            G_ADD_ID:      [MessageHandler(filters.TEXT & ~filters.COMMAND, groups_add_id)],
            G_ADD_CONFIRM: [CallbackQueryHandler(groups_add_confirm, pattern=r"^g_(confirmname|manualname)$")],
            G_ADD_NAME:    [MessageHandler(filters.TEXT & ~filters.COMMAND, groups_add_name)],
            G_RENAME:      [MessageHandler(filters.TEXT & ~filters.COMMAND, groups_rename)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        conversation_timeout=300, name="groups_conv", persistent=False, allow_reentry=True,
    )

    sources_conv = ConversationHandler(
        entry_points=[
            CommandHandler("sources", cmd_sources),
            CallbackQueryHandler(sources_button, pattern=r"^(src_add|src_del_|src_refresh_|src_start_|src_page_\d+)"),
        ],
        states={
            SRC_NAME:    [MessageHandler(filters.TEXT & ~filters.COMMAND, sources_name)],
            SRC_TYPE:    [CallbackQueryHandler(sources_type, pattern=r"^src_type_(account|youtube|ytvideos)$")],
            SRC_ACCOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, sources_account)],
            SRC_START:   [MessageHandler(filters.TEXT & ~filters.COMMAND, sources_start_save)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        conversation_timeout=300, name="sources_conv", persistent=False, allow_reentry=True,
    )

    rule_edit_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(rule_edit_start, pattern=r"^rule_(nday|slots|desc|dur|btitle|bhint|bbtn)_\d+$"),
            CallbackQueryHandler(bulk_set_start, pattern=r"^blk_set_(nday|dur|desc)$"),
            CallbackQueryHandler(mix_name_start, pattern=r"^mix_(new|name_\d+)$"),
        ],
        states={
            RULE_EDIT_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, rule_edit_save)],
            RULE_DESC_PICK: [CallbackQueryHandler(
                rule_desc_pick,
                pattern=r"^(rule_tpl_\d+|rule_desc_manual|rule_desc_clear)$",
            )],
            BULK_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, bulk_value),
                         CallbackQueryHandler(bulk_value, pattern=r"^blk_tpl_\d+$")],
            MIX_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, mix_name_save)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        conversation_timeout=300, name="rule_edit_conv", persistent=False, allow_reentry=True,
    )

    templates_conv = ConversationHandler(
        entry_points=[
            CommandHandler("templates", cmd_templates),
            CallbackQueryHandler(templates_button, pattern=r"^(t_add|t_del_\d+|t_edit_\d+|t_pg_\d+|noop$)"),
        ],
        states={
            T_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, templates_title)],
            T_BODY:  [MessageHandler(filters.TEXT & ~filters.COMMAND, templates_body)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        per_message=False,
        conversation_timeout=300,
        name="templates_conv",
        persistent=False,
        allow_reentry=True,
    )

    # Группа -1 выполняется раньше основной (0): доступ проверяется до любых команд и кнопок.
    app.add_handler(TypeHandler(Update, access_gate), group=-1)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("rules", cmd_rules))
    app.add_handler(CommandHandler("notify", cmd_notify))
    app.add_handler(CommandHandler("errors", cmd_errors))
    app.add_handler(CommandHandler("admin", cmd_errors))
    app.add_handler(CommandHandler("stop", cmd_stop_publishing))
    app.add_handler(CommandHandler("startBot", cmd_start_publishing))
    app.add_handler(CommandHandler("process", cmd_process))
    app.add_handler(CommandHandler("metrics", cmd_metrics))
    app.add_handler(CommandHandler("reparse", cmd_reparse))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("grant", cmd_grant))
    app.add_handler(CommandHandler("modes", cmd_modes))
    app.add_handler(CommandHandler("ref", cmd_ref))
    app.add_handler(CommandHandler("terms", cmd_terms))
    app.add_handler(CommandHandler("plans", cmd_plans))
    app.add_handler(CallbackQueryHandler(plan_button, pattern=r"^plan_(list|(pick|ask)_[a-z]+)$"))
    app.add_handler(CallbackQueryHandler(terms_button, pattern=r"^terms_ok$"))
    app.add_handler(CommandHandler("paid", cmd_paid))
    app.add_handler(CommandHandler("refund", cmd_refund))
    app.add_handler(CommandHandler("partner", cmd_partner))
    app.add_handler(CallbackQueryHandler(
        ref_button, pattern=r"^ref_(open|cash|cashok|(paid|rej)_\d{1,15})$"))
    app.add_handler(CallbackQueryHandler(banner_button, pattern=r"^bn_(open|toggle|pos|when|color|size|click|prev|refresh)_\d+$"))
    app.add_handler(CallbackQueryHandler(metrics_callback, pattern=r"^met_(refresh|text|chart_\d+)$"))
    app.add_handler(CallbackQueryHandler(stats_callback, pattern=r"^stats_period_"))
    app.add_handler(CallbackQueryHandler(stats_chart_callback, pattern=r"^stats_chart_"))
    app.add_handler(CallbackQueryHandler(errors_callback, pattern=r"^err_"))
    app.add_handler(CallbackQueryHandler(
        process_button, pattern=r"^proc_(ds|set_(off|" + "|".join(video_processor.PRESETS) + r"))$"))
    app.add_handler(MessageHandler(filters.Text(MENU_BUTTON_TEXTS), main_menu_button))
    app.add_handler(accounts_conv)
    app.add_handler(groups_conv)
    app.add_handler(sources_conv)
    app.add_handler(templates_conv)
    app.add_handler(rule_edit_conv)
    app.add_handler(CallbackQueryHandler(notify_button, pattern=r"^ntf_(posts|report|now|off)$"))
    app.add_handler(CallbackQueryHandler(
        bulk_button, pattern=r"^blk_(open|all|none|menu|copy|do_\w+|(t|pg|fpg|from|ok)_\d+)$"))
    app.add_handler(CallbackQueryHandler(
        mix_button, pattern=r"^mix_(open|run|pause|rep|old|set|each|done|del|delok|srcs|grps|s|g)_\d+(_\d+)?$"))
    app.add_handler(CallbackQueryHandler(
        rules_button,
        pattern=r"^(rule_list|rule_add$|rule_one$|rule_gpg_|rule_spg_|rule_page_|rule_src_|rule_grp_|rule_open_|rule_toggle_|rule_order_|rule_repost_|rule_now_|rule_del_)",
    ))

    scheduler.register_jobs(app)
    app.job_queue.run_repeating(
        _cleanup_errors_job, interval=timedelta(days=ERROR_CLEANUP_INTERVAL_DAYS),
        first=timedelta(minutes=1), name="cleanup_errors",
    )
    app.job_queue.run_daily(
        _metrics_snapshot_job,
        time=dtime(hour=METRICS_HOUR, minute=METRICS_MINUTE, tzinfo=MOSCOW_TZ),
        name="metrics_snapshot",
    )
    # Точка отсчёта роста: если свежего снимка нет (первый запуск или бот долго
    # лежал) — снять его вскоре после старта, не дожидаясь вечера.
    age = metrics.last_snapshot_age()
    if age is None or age > 20 * 3600:
        app.job_queue.run_once(_metrics_snapshot_job, when=timedelta(minutes=2),
                               name="metrics_snapshot_start")

    if not ADMIN_IDS:
        logger.warning("ADMIN_IDS пуст — раздел «Обработка видео» (/process) никому не доступен")

    logger.info("Автопостер запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
