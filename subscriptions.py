"""Подписки: тарифы и состояние доступа. Выдаёт только админ — мини-аппа или /grant.

Лимиты копируются в запись подписки, поэтому правка тарифа здесь не меняет уже выданное.
Записи нет — доступ решает ALLOWED_IDS; запись есть — решает только она (и срок).
"""

import time
from dataclasses import dataclass

import db

DAY = 86400
MAX_DAYS = 366
MAX_ACCOUNTS = 20
WARN_DAYS = 3   # за сколько дней до конца предупреждать


@dataclass(frozen=True)
class Plan:
    title: str
    max_groups: int       # на каждый оплаченный VK-аккаунт
    videos_per_day: int   # роликов в день на одну группу (сумма по всем её правилам)
    price: int = 0        # ₽ за 30 дней и один VK-аккаунт


PLANS = {
    "trial": Plan("Пробный", 1, 3),
    "start": Plan("Старт", 3, 3, 450),
    "main": Plan("Основной", 10, 3, 890),
    "net": Plan("Сетка", 40, 3, 1890),
}


class SubscriptionError(ValueError):
    """Неверный тариф, срок или пользователь — текст можно показать админу."""


def is_active(sub, now: float | None = None) -> bool:
    return bool(sub) and sub["expires_at"] > (time.time() if now is None else now)


def plan_title(code: str) -> str:
    return PLANS[code].title if code in PLANS else code


def grant(telegram_id: int, plan_code: str, days: int, granted_by: int,
          accounts: int | None = None) -> dict:
    """Выдать, продлить или сменить тариф. Дни добавляются к неистёкшему остатку.

    days=0 — только сменить тариф или число аккаунтов у действующей подписки.
    accounts — сколько VK-аккаунтов оплачено (каждый — ещё один такой же тариф);
    None — оставить как было, у новой подписки 1.
    Возвращает {"sub": запись, "shrunk": лимиты стали меньше прежних}.
    """
    plan = PLANS.get(plan_code)
    if not plan:
        raise SubscriptionError("Нет такого тарифа. Есть: " + ", ".join(PLANS))
    if not isinstance(telegram_id, int) or not 0 < telegram_id < 2 ** 52:
        raise SubscriptionError("Неверный Telegram ID.")
    if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_DAYS:
        raise SubscriptionError(f"Срок — от 1 до {MAX_DAYS} дней.")
    old = db.get_subscription(telegram_id)
    if accounts is None:
        accounts = old["accounts"] if old else 1
    if isinstance(accounts, bool) or not isinstance(accounts, int) or not 1 <= accounts <= MAX_ACCOUNTS:
        raise SubscriptionError(f"VK-аккаунтов — от 1 до {MAX_ACCOUNTS}.")
    active = is_active(old)
    if days == 0 and not active:
        raise SubscriptionError("Подписка не действует — укажи срок хотя бы 1 день.")
    base = old["expires_at"] if active else int(time.time())
    db.save_subscription(telegram_id, plan_code, plan.max_groups, plan.videos_per_day,
                         base + days * DAY, granted_by, accounts)
    # Без подписки действуют общие лимиты, они шире любого тарифа — считаем это сужением.
    shrunk = (not old or plan.max_groups < old["max_groups"]
              or plan.videos_per_day < old["videos_per_day"]
              or accounts < old["accounts"])
    return {"sub": db.get_subscription(telegram_id), "shrunk": shrunk}


def revoke(telegram_id: int) -> bool:
    """Отключить сразу. Группы, правила и история остаются. False — подписки не было."""
    if not db.get_subscription(telegram_id):
        return False
    db.expire_subscription(telegram_id)
    return True
