"""Рефералка: кто кого пригласил, полученные оплаты, начисления и вывод.

Бонус считается только с денег, которые владелец записал как полученные (record_payment), —
не с регистраций и не с пробного периода. Уровень один: «друзья друзей» ничего не дают.
Начисление фиксируется в момент оплаты: смена процента старые бонусы не меняет.
"""

import os
import re
import time

import db
import subscriptions

DAY = 86400
PERCENT = int(os.getenv("REF_PERCENT", "15"))                  # деньгами
CREDIT_PERCENT = int(os.getenv("REF_CREDIT_PERCENT", "20"))    # на свою подписку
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


def bind(telegram_id: int, referrer_id: int, is_admin) -> bool:
    """Закрепить пригласившего — один раз и только за тем, у кого подписки ещё не было."""
    if telegram_id == referrer_id or is_admin(referrer_id) or is_admin(telegram_id):
        return False
    if db.get_subscription(telegram_id) or not db.get_subscription(referrer_id):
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


def discount(telegram_id: int) -> int:
    """Скидка в процентах: приглашённому на первую оплату."""
    with db._connect() as conn:
        user = _user(conn, telegram_id)
        paid = conn.execute("SELECT 1 FROM payments WHERE telegram_id = ? AND cancelled = 0",
                            (telegram_id,)).fetchone()
    return DISCOUNT_PERCENT if user and user["referrer_id"] and not paid else 0


def percents(telegram_id: int) -> tuple[int, int]:
    """(деньгами, на подписку). Личный процент — для партнёров, см. /refrate."""
    with db._connect() as conn:
        user = _user(conn, telegram_id)
    own = user["ref_percent"] if user else None
    return (PERCENT, CREDIT_PERCENT) if own is None else (own, max(own, CREDIT_PERCENT))


def set_percent(telegram_id: int, percent: int | None) -> None:
    db.ensure_user(telegram_id)
    with db._connect() as conn:
        conn.execute("UPDATE users SET ref_percent = ? WHERE telegram_id = ?", (percent, telegram_id))


def quote(telegram_id: int, plan_code: str, days: int, accounts: int | None = None) -> dict:
    """Сколько взять за выдачу: новый тариф за всё время минус уже оплаченный остаток.

    Одна формула на продление, смену тарифа и добавление аккаунта в середине срока.
    Остаток пробного периода — в подарок. Скидка друга — только на первый месяц.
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
    percent = discount(telegram_id)
    total = max(0, total)
    return {"amount": round(total - min(total, month) * percent / 100), "discount": percent}


def check_amount(amount) -> int:
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= MAX_AMOUNT:
        raise subscriptions.SubscriptionError(f"Сумма — целое число рублей от 0 до {MAX_AMOUNT}.")
    return amount


def record_payment(telegram_id: int, amount: int) -> dict:
    """Записать полученные деньги и начислить бонус пригласившему."""
    if check_amount(amount) == 0:
        raise subscriptions.SubscriptionError("Сумма должна быть больше нуля.")
    if not db.get_user(telegram_id):
        raise subscriptions.SubscriptionError("Нет такого пользователя.")
    with db._connect() as conn:
        referrer = _user(conn, telegram_id)["referrer_id"]
    cash_percent, credit_percent = percents(referrer) if referrer else (0, 0)
    cash, credit = amount * cash_percent // 100, amount * credit_percent // 100
    with db._connect() as conn:
        pid = conn.execute(
            "INSERT INTO payments (telegram_id, amount, created_at, referrer_id, cash, credit) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (telegram_id, amount, int(time.time()), referrer, cash, credit)).lastrowid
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


_READY = "referrer_id = ? AND cancelled = 0 AND payout_id IS NULL AND created_at <= ?"


def summary(telegram_id: int) -> dict:
    now = int(time.time())
    with db._connect() as conn:
        def one(sql, *args):
            return conn.execute(sql, args).fetchone()
        ready = one(f"SELECT COALESCE(SUM(cash), 0), COALESCE(SUM(credit), 0) FROM payments WHERE {_READY}",
                    telegram_id, now - HOLD_DAYS * DAY)
        every = one(f"SELECT COALESCE(SUM(cash), 0) FROM payments WHERE {_READY}", telegram_id, now)
        return {
            "invited": one("SELECT COUNT(*) FROM users WHERE referrer_id = ?", telegram_id)[0],
            "paying": one("SELECT COUNT(DISTINCT p.telegram_id) FROM payments p JOIN subscriptions s "
                          "ON s.telegram_id = p.telegram_id WHERE p.referrer_id = ? AND p.cancelled = 0 "
                          "AND s.expires_at > ?", telegram_id, now)[0],
            "cash": ready[0], "credit": ready[1], "hold": every[0] - ready[0],
            "requested": one("SELECT COALESCE(SUM(amount), 0) FROM payouts WHERE telegram_id = ? "
                             "AND status = 'new' AND kind = 'cash'", telegram_id)[0],
            "paid": one("SELECT COALESCE(SUM(amount), 0) FROM payouts WHERE telegram_id = ? "
                        "AND status = 'done' AND kind = 'cash'", telegram_id)[0],
        }


def credit_days(telegram_id: int, credit: int) -> int:
    """На сколько дней бонуса хватит при текущем тарифе. 0 — тариф бесплатный или мало бонуса."""
    sub = db.get_subscription(telegram_id)
    plan = subscriptions.PLANS.get(sub["plan"]) if sub else None
    if not plan or not plan.price:
        return 0
    return min(subscriptions.MAX_DAYS, round(credit * 30 / (plan.price * sub["accounts"])))


def claim(telegram_id: int, kind: str) -> dict:
    """Забрать весь доступный бонус одной заявкой: 'cash' — деньгами, 'credit' — днями подписки.

    Одной транзакцией: двойное нажатие второй заявки не создаст.
    """
    now = int(time.time())
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        args = (telegram_id, now - HOLD_DAYS * DAY)
        amount = conn.execute(f"SELECT COALESCE(SUM({'cash' if kind == 'cash' else 'credit'}), 0) "
                              f"FROM payments WHERE {_READY}", args).fetchone()[0]
        if kind == "cash" and amount < max(1, MIN_PAYOUT):
            raise ReferralError(f"Вывести можно от {MIN_PAYOUT} ₽, сейчас доступно {amount} ₽.")
        if kind == "credit" and credit_days(telegram_id, amount) < 1:
            raise ReferralError("Пока не хватает даже на день подписки.")
        pid = conn.execute("INSERT INTO payouts (telegram_id, kind, amount, created_at, status) "
                           "VALUES (?, ?, ?, ?, 'new')", (telegram_id, kind, amount, now)).lastrowid
        conn.execute(f"UPDATE payments SET payout_id = ? WHERE {_READY}", (pid, *args))
    return {"id": pid, "telegram_id": telegram_id, "kind": kind, "amount": amount}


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


def partners() -> list[dict]:
    """Все, кто кого-то пригласил, — для владельца."""
    with db._connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT referrer_id FROM users WHERE referrer_id IS NOT NULL")]
    return sorted(({"id": uid, **summary(uid)} for uid in ids),
                  key=lambda p: (-p["paying"], -p["invited"]))


def income(since: int) -> tuple[int, int]:
    """(получено, начислено бонусов деньгами) с момента since."""
    with db._connect() as conn:
        return tuple(conn.execute("SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(cash), 0) FROM payments "
                                  "WHERE cancelled = 0 AND created_at >= ?", (since,)).fetchone())
