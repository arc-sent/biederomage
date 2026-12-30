"""Рефералка: кто кого пригласил, скидка за друзей, партнёры с выплатами и записи об оплатах.

Два вида:
  - обычная — у всех: каждый платящий друг даёт STEP_PERCENT к скидке на свою подписку;
  - партнёр — назначает только владелец (users.ref_percent): процент деньгами, без скидки.

Против накруток (свои вторые аккаунты):
  - друг засчитан, только если заплатил, прошло HOLD_DAYS, подписка жива и ролики выходят;
  - его группы VK не должны встречаться у других пользователей бота (история помнит и удалённые);
  - все скидки за всё время — не больше BUDGET_PERCENT от денег, которые принесли друзья.
    Поэтому завести и оплатить фальшивого друга всегда дороже, чем полученная скидка.
Уровень один. Доли фиксируются в момент оплаты: смена настроек старое не меняет.
"""

import os
import re
import time

import db
import subscriptions

DAY = 86400
PERCENT = int(os.getenv("REF_PERCENT", "15"))                  # партнёру деньгами
STEP_PERCENT = int(os.getenv("REF_STEP_PERCENT", "5"))        # скидка за одного друга
MAX_PERCENT = int(os.getenv("REF_MAX_PERCENT", "20"))          # и её потолок
BUDGET_PERCENT = int(os.getenv("REF_BUDGET_PERCENT", "20"))    # потолок скидок от денег друзей
DISCOUNT_PERCENT = int(os.getenv("REF_DISCOUNT_PERCENT", "15"))  # другу на первый месяц
MIN_PAYOUT = int(os.getenv("REF_MIN_PAYOUT", "1000"))
HOLD_DAYS = int(os.getenv("REF_HOLD_DAYS", "7"))               # на случай возврата
MAX_AMOUNT = 1_000_000

_START_RE = re.compile(r"/start(?:@\w+)? ref_([0-9]{1,15})")


class ReferralError(ValueError):
    """Нельзя выполнить — текст можно показать пользователю."""


def referrer_from_start(text: str | None) -> int | None:
    found = _START_RE.fullmatch((text or "").strip())
    return int(found[1]) if found else None


def link(bot_username: str, telegram_id: int) -> str:
    return f"https://t.me/{bot_username}?start=ref_{telegram_id}"


def bind(telegram_id: int, referrer_id: int, is_admin) -> bool:
    """Закрепить пригласившего — один раз и только за тем, у кого подписки ещё не было."""
    if telegram_id == referrer_id or is_admin(referrer_id) or is_admin(telegram_id):
        return False
    if db.get_subscription(telegram_id) or not can_invite(referrer_id):
        return False
    with db._connect() as conn:
        conn.execute("INSERT OR IGNORE INTO users (telegram_id) VALUES (?)", (telegram_id,))
        return conn.execute(
            "UPDATE users SET referrer_id = ? WHERE telegram_id = ? AND referrer_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM users r WHERE r.telegram_id = ? AND r.referrer_id = ?)",
            (referrer_id, telegram_id, referrer_id, telegram_id)).rowcount > 0


def _user(conn, telegram_id: int):
    return conn.execute("SELECT referrer_id, ref_percent FROM users WHERE telegram_id = ?",
                        (telegram_id,)).fetchone()


# ─── Партнёры ─────────────────────────────────────────────────────────────────

def partner_percent(telegram_id: int) -> int | None:
    """Процент деньгами; None — обычная рефералка (скидка)."""
    with db._connect() as conn:
        user = _user(conn, telegram_id)
    return user["ref_percent"] if user else None


def referrer_of(telegram_id: int) -> int | None:
    with db._connect() as conn:
        user = _user(conn, telegram_id)
    return user["referrer_id"] if user else None


def set_partner(telegram_id: int, percent: int | None) -> None:
    """Назначить партнёра или вернуть обычную рефералку (None). Заработанное остаётся за ним."""
    if percent is not None and (isinstance(percent, bool) or not isinstance(percent, int) or not 1 <= percent <= 50):
        raise ReferralError("Процент партнёра — целое число от 1 до 50.")
    db.ensure_user(telegram_id)
    with db._connect() as conn:
        conn.execute("UPDATE users SET ref_percent = ? WHERE telegram_id = ?", (percent, telegram_id))


def can_invite(telegram_id: int) -> bool:
    return db.get_subscription(telegram_id) is not None or partner_percent(telegram_id) is not None


# ─── Друзья ───────────────────────────────────────────────────────────────────

_GROUPS = ("(SELECT telegram_id, ABS(vk_group_id) AS gid FROM vk_groups "
           "UNION SELECT telegram_id, ABS(vk_group_id) FROM post_history)")


def shared_with(telegram_id: int) -> list[int]:
    """Кто ещё в боте ведёт (или вёл) те же группы VK, — вероятно, тот же человек."""
    with db._connect() as conn:
        return [r[0] for r in conn.execute(
            f"SELECT DISTINCT b.telegram_id FROM {_GROUPS} a JOIN {_GROUPS} b ON a.gid = b.gid "
            "WHERE a.telegram_id = ? AND b.telegram_id != a.telegram_id ORDER BY 1", (telegram_id,))]


def friends(telegram_id: int) -> dict[str, list[int]]:
    """Приглашённые по состояниям: active — дают скидку, wait — оплатили, но ещё не засчитаны,
    cheat — те же группы VK, что у другого пользователя, idle — не платят."""
    now = int(time.time())
    result: dict[str, list[int]] = {"active": [], "wait": [], "cheat": [], "idle": []}
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT u.telegram_id AS id, s.expires_at > ? AS alive, "
            "(SELECT MIN(created_at) FROM payments p WHERE p.telegram_id = u.telegram_id AND cancelled = 0 "
            " AND referrer_id = u.referrer_id) AS paid, "
            "EXISTS (SELECT 1 FROM post_history h WHERE h.telegram_id = u.telegram_id) AS posts "
            "FROM users u LEFT JOIN subscriptions s ON s.telegram_id = u.telegram_id "
            "WHERE u.referrer_id = ? ORDER BY u.telegram_id", (now, telegram_id)).fetchall()
    for r in rows:
        if shared_with(r["id"]):
            state = "cheat"
        elif not r["paid"] or not r["alive"]:
            state = "idle"
        elif r["paid"] > now - HOLD_DAYS * DAY or not r["posts"]:
            state = "wait"
        else:
            state = "active"
        result[state].append(r["id"])
    return result


def own_discount(telegram_id: int) -> tuple[int, int]:
    """(скидка за друзей в процентах, сколько рублей скидок ещё можно дать)."""
    if partner_percent(telegram_id) is not None:
        return 0, 0
    people = friends(telegram_id)
    percent = min(MAX_PERCENT, STEP_PERCENT * len(people["active"]))
    bad, now = people["cheat"], int(time.time())
    with db._connect() as conn:
        earned = conn.execute(
            "SELECT COALESCE(SUM(credit), 0) FROM payments WHERE referrer_id = ? AND cancelled = 0 "
            f"AND created_at <= ? {_not_in(bad)}", (telegram_id, now - HOLD_DAYS * DAY, *bad)).fetchone()[0]
        spent = conn.execute("SELECT COALESCE(SUM(discount), 0) FROM payments WHERE telegram_id = ? "
                             "AND cancelled = 0", (telegram_id,)).fetchone()[0]
    return percent, max(0, earned - spent)


def _not_in(ids: list[int]) -> str:
    return f"AND telegram_id NOT IN ({','.join('?' * len(ids))})" if ids else ""


def is_first_payment(telegram_id: int) -> bool:
    """Приглашённый ещё не платил: ему положена скидка на первый месяц."""
    with db._connect() as conn:
        user = _user(conn, telegram_id)
        paid = conn.execute("SELECT 1 FROM payments WHERE telegram_id = ? AND cancelled = 0",
                            (telegram_id,)).fetchone()
    return bool(user and user["referrer_id"] and not paid)


# ─── Оплаты ───────────────────────────────────────────────────────────────────

def quote(telegram_id: int, plan_code: str, days: int, accounts: int | None = None) -> dict:
    """Сколько взять за выдачу: новый тариф за всё время минус уже оплаченный остаток.

    Одна формула на продление, смену тарифа и добавление аккаунта в середине срока.
    Остаток пробного периода — в подарок. Скидка (первая по приглашению или своя за друзей,
    что больше) — только на один месяц из оплачиваемых. Скидки не складываются.
    Возвращает amount и full (со скидкой и без), discount в рублях, own — сколько из неё
    списать со скидок за друзей, warning — похоже на второй аккаунт того же человека.
    """
    plan = subscriptions.PLANS.get(plan_code)
    if not plan:
        raise subscriptions.SubscriptionError("Нет такого тарифа. Есть: " + ", ".join(subscriptions.PLANS))
    old = db.get_subscription(telegram_id)
    accounts = accounts or (old["accounts"] if old else 1)
    month = plan.price * accounts
    total = month * days / 30
    old_plan = subscriptions.PLANS.get(old["plan"]) if subscriptions.is_active(old) else None
    if old_plan and old_plan.price:
        left = (old["expires_at"] - time.time()) / DAY
        total += (month - old_plan.price * old["accounts"]) * left / 30
    full = round(max(0, total))
    base, own = min(full, month), 0
    twins = shared_with(telegram_id)
    warning = f"Те же группы VK у id {', '.join(map(str, twins[:3]))}: похоже на тот же человек." if twins else ""
    first = base * DISCOUNT_PERCENT // 100 if is_first_payment(telegram_id) and not twins else 0
    percent, budget = own_discount(telegram_id)
    by_friends = min(base * percent // 100, budget)
    if by_friends > first:
        own = by_friends
    value = max(first, own)
    return {"amount": full - value, "full": full, "discount": value, "own": own, "warning": warning}


def check_amount(amount) -> int:
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= MAX_AMOUNT:
        raise subscriptions.SubscriptionError(f"Сумма — целое число рублей от 0 до {MAX_AMOUNT}.")
    return amount


def record_payment(telegram_id: int, amount: int, discount: int = 0) -> dict:
    """Записать полученные деньги и долю пригласившего. discount — своя скидка за друзей в рублях."""
    check_amount(discount)
    if check_amount(amount) == 0:
        raise subscriptions.SubscriptionError("Сумма должна быть больше нуля.")
    if not db.get_user(telegram_id):
        raise subscriptions.SubscriptionError("Нет такого пользователя.")
    with db._connect() as conn:
        referrer = _user(conn, telegram_id)["referrer_id"]
    percent = partner_percent(referrer) if referrer else None
    cash = amount * percent // 100 if percent is not None else 0
    credit = amount * BUDGET_PERCENT // 100 if referrer and percent is None else 0
    with db._connect() as conn:
        pid = conn.execute(
            "INSERT INTO payments (telegram_id, amount, created_at, referrer_id, cash, credit, discount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (telegram_id, amount, int(time.time()), referrer, cash, credit, discount)).lastrowid
    return {"id": pid, "referrer": referrer, "cash": cash, "credit": credit}


def cancel_payment(payment_id: int) -> dict:
    """Возврат: снять бонус. Если он уже выплачен или запрошен — отказ."""
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
        if not row:
            raise ReferralError("Нет такого платежа.")
        if row["cancelled"]:
            raise ReferralError("Этот платёж уже отменён.")
        if row["payout_id"]:
            raise ReferralError("Бонус с этого платежа уже выведен или стоит в заявке на вывод.")
        conn.execute("UPDATE payments SET cancelled = 1 WHERE id = ?", (payment_id,))
        return dict(row)


def get_payments(telegram_id: int, limit: int = 10) -> list:
    with db._connect() as conn:
        return conn.execute("SELECT * FROM payments WHERE telegram_id = ? ORDER BY id DESC LIMIT ?",
                            (telegram_id, limit)).fetchall()


# ─── Выплаты партнёрам ────────────────────────────────────────────────────────

_READY = "referrer_id = ? AND cancelled = 0 AND payout_id IS NULL AND cash > 0 AND created_at <= ?"


def summary(telegram_id: int) -> dict:
    now, people = int(time.time()), friends(telegram_id)
    bad = people["cheat"]
    percent, budget = own_discount(telegram_id)
    with db._connect() as conn:
        def total(sql, *args):
            return conn.execute(f"SELECT COALESCE(SUM({sql}", args).fetchone()[0]
        ready = total(f"cash), 0) FROM payments WHERE {_READY} {_not_in(bad)}",
                      telegram_id, now - HOLD_DAYS * DAY, *bad)
        every = total(f"cash), 0) FROM payments WHERE {_READY} {_not_in(bad)}", telegram_id, now, *bad)
        requested, paid = (total("amount), 0) FROM payouts WHERE telegram_id = ? AND status = ?",
                                 telegram_id, status) for status in ("new", "done"))
    return {"partner": partner_percent(telegram_id), "invited": sum(map(len, people.values())),
            **{k: len(v) for k, v in people.items()}, "percent": percent, "budget": budget,
            "cash": ready, "hold": every - ready, "requested": requested, "paid": paid}


def claim(telegram_id: int) -> dict:
    """Забрать весь доступный заработок одной заявкой. Двойное нажатие второй не создаст."""
    now, bad = int(time.time()), friends(telegram_id)["cheat"]
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        where, args = f"{_READY} {_not_in(bad)}", (telegram_id, now - HOLD_DAYS * DAY, *bad)
        amount = conn.execute(f"SELECT COALESCE(SUM(cash), 0) FROM payments WHERE {where}", args).fetchone()[0]
        if amount < max(1, MIN_PAYOUT):
            raise ReferralError(f"Вывести можно от {MIN_PAYOUT} ₽, сейчас доступно {amount} ₽.")
        pid = conn.execute("INSERT INTO payouts (telegram_id, kind, amount, created_at, status) "
                           "VALUES (?, 'cash', ?, ?, 'new')", (telegram_id, amount, now)).lastrowid
        conn.execute(f"UPDATE payments SET payout_id = ? WHERE {where}", (pid, *args))
    return {"id": pid, "telegram_id": telegram_id, "amount": amount}


def finish(payout_id: int, done: bool) -> dict | None:
    """Закрыть заявку: выплачена или отклонена (бонус вернётся). None — уже закрыта."""
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM payouts WHERE id = ? AND status = 'new'", (payout_id,)).fetchone()
        if not row:
            return None
        conn.execute("UPDATE payouts SET status = ? WHERE id = ?", ("done" if done else "rejected", payout_id))
        if not done:
            conn.execute("UPDATE payments SET payout_id = NULL WHERE payout_id = ?", (payout_id,))
        return dict(row)


def pending_payouts() -> list:
    with db._connect() as conn:
        return conn.execute("SELECT * FROM payouts WHERE status = 'new' ORDER BY id").fetchall()


def inviters() -> list[dict]:
    """Партнёры и все, кто кого-то пригласил, — для владельца."""
    with db._connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT referrer_id FROM users WHERE referrer_id IS NOT NULL "
            "UNION SELECT telegram_id FROM users WHERE ref_percent IS NOT NULL")]
    return sorted(({"id": uid, **summary(uid)} for uid in ids),
                  key=lambda p: (p["partner"] is None, -p["active"], -p["invited"]))


def income(since: int) -> tuple[int, int]:
    """(получено, начислено бонусов деньгами) с момента since."""
    with db._connect() as conn:
        return tuple(conn.execute("SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(cash), 0) FROM payments "
                                  "WHERE cancelled = 0 AND created_at >= ?", (since,)).fetchone())
