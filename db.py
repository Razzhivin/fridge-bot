import os
import sqlite3
from datetime import datetime, timedelta

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fridge.db")
LEGACY_USER_ID = 465246312

EXPIRY_DAYS = {
    "молоко": 5,
    "йогурт": 5,
    "кефир": 5,
    "творог": 7,
    "сыр": 21,
    "масло": 14,
    "сливки": 5,
    "мясо": 3,
    "курица": 3,
    "говядина": 4,
    "рыба": 2,
    "морепродукты": 2,
    "овощи": 7,
    "огурцы": 7,
    "помидоры": 5,
    "морковь": 14,
    "фрукты": 7,
    "яблоки": 14,
    "бананы": 7,
    "хлеб": 3,
    "напитки": 30,
    "сок": 14,
    "вода": 30,
    "бакалея": 180,
    "заморозка": 90,
    "не еда": None,
}

MAX_PURCHASE_AGE = timedelta(days=365)
MANUAL_RECIPE_LIMIT = 2
WEEK = timedelta(days=7)
REMINDER_GRACE = timedelta(minutes=5)


def _db_time(value):
    return value.isoformat(sep=" ", timespec="seconds")


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db():
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            quantity REAL,
            unit TEXT,
            price REAL,
            category TEXT,
            expiry_date TEXT,
            purchase_date TEXT,
            status TEXT DEFAULT 'fresh',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER NOT NULL
        )
    """)
    try:
        c.execute("SELECT purchase_date FROM products LIMIT 1")
    except sqlite3.OperationalError:
        c.execute("ALTER TABLE products ADD COLUMN purchase_date TEXT")
    columns = {row[1] for row in c.execute("PRAGMA table_info(products)")}
    if "user_id" not in columns:
        c.execute("ALTER TABLE products ADD COLUMN user_id INTEGER")
    c.execute("UPDATE products SET user_id = ? WHERE user_id IS NULL", (LEGACY_USER_ID,))
    c.execute("CREATE INDEX IF NOT EXISTS idx_products_user_expiry ON products(user_id, expiry_date)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_products_user_category_expiry ON products(user_id, category, expiry_date)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS notification_log (
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            alert_type TEXT NOT NULL,
            notification_date TEXT NOT NULL,
            sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, product_id, alert_type, notification_date)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_notification_log_user_date ON notification_log(user_id, notification_date)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS usage_counters (
            user_id INTEGER NOT NULL,
            period_type TEXT NOT NULL,
            period_key TEXT NOT NULL,
            used_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, period_type, period_key)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'paid',
            amount INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'XTR',
            payment_id TEXT,
            paid_at TEXT NOT NULL,
            paid_until TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_payments_user_status ON payments(user_id, status)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS start_events (
            user_id INTEGER PRIMARY KEY,
            first_started_at TEXT NOT NULL,
            reminder_sent BOOLEAN NOT NULL DEFAULT 0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS manual_recipe_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            period_start TEXT NOT NULL
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_manual_recipe_period ON manual_recipe_usage(user_id, period_start)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS weekly_reminders (
            user_id INTEGER PRIMARY KEY,
            next_at TEXT NOT NULL,
            sent_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_weekly_reminder_due ON weekly_reminders(next_at)")
    c.execute("""
        INSERT OR IGNORE INTO weekly_reminders (user_id, next_at)
        SELECT user_id, datetime(first_started_at, '+7 days') FROM start_events
    """)
    # A Telegram Stars payment identifies a bot user even if no /start was recorded.
    c.execute("""
        INSERT OR IGNORE INTO weekly_reminders (user_id, next_at)
        SELECT user_id, datetime(MAX(created_at), 'localtime', '+7 days')
        FROM payments
        WHERE currency = 'XTR' AND payment_id <> ''
        GROUP BY user_id
    """)
    conn.commit()
    conn.close()


SUBSCRIPTION_DAYS = 30
SUBSCRIPTION_PRICE = 50


def _has_active_subscription(conn, user_id):
    row = conn.execute(
        "SELECT paid_until FROM payments WHERE user_id = ? AND status = 'paid' AND paid_until > ?",
        (user_id, datetime.now().strftime("%Y-%m-%d")),
    ).fetchone()
    return row is not None


def activate_subscription(user_id, amount=50, currency="XTR", payment_id=None):
    today = datetime.now()
    paid_until = (today.replace(hour=23, minute=59, second=59) + timedelta(days=SUBSCRIPTION_DAYS)).strftime("%Y-%m-%d")
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT INTO payments (user_id, status, amount, currency, payment_id, paid_at, paid_until)
            VALUES (?, 'paid', ?, ?, ?, ?, ?)
        """, (user_id, amount, currency, payment_id, today.strftime("%Y-%m-%d"), paid_until))
        conn.commit()
        return paid_until
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_subscription_status(user_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT id, status, amount, currency, payment_id, paid_at, paid_until FROM payments WHERE user_id = ? ORDER BY paid_at DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "payment_id_db": row[0],
        "status": row[1],
        "amount": row[2],
        "currency": row[3],
        "transaction_id": row[4],
        "paid_at": row[5],
        "paid_until": row[6],
    }


def has_active_subscription(user_id):
    conn = get_connection()
    try:
        return _has_active_subscription(conn, user_id)
    finally:
        conn.close()


def reserve_manual_recipe(user_id, now=None):
    """Reserve a free recipe in an atomic seven-day window."""
    now = now or datetime.now()
    conn = get_connection()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _has_active_subscription(conn, user_id):
                return True, None
            conn.execute(
                "DELETE FROM manual_recipe_usage WHERE user_id = ? AND period_start <= ?",
                (user_id, _db_time(now - WEEK)),
            )
            count, period_start = conn.execute(
                "SELECT COUNT(*), MIN(period_start) FROM manual_recipe_usage WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if count >= MANUAL_RECIPE_LIMIT:
                return False, None
            reservation = conn.execute(
                "INSERT INTO manual_recipe_usage (user_id, period_start) VALUES (?, ?)",
                (user_id, period_start or _db_time(now)),
            )
            return True, reservation.lastrowid
    finally:
        conn.close()


def release_manual_recipe(reservation_id):
    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM manual_recipe_usage WHERE id = ?", (reservation_id,))
    finally:
        conn.close()


def cleanup_expired_subscriptions():
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE payments SET status = 'expired' WHERE status = 'paid' AND paid_until < ?",
            (datetime.now().strftime("%Y-%m-%d"),),
        )
        conn.commit()
    finally:
        conn.close()


def _normalize_purchase_date(purchase_date):
    today = datetime.now().date()
    parsed_date = None

    if purchase_date:
        normalized = str(purchase_date).strip()
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                parsed_date = datetime.strptime(normalized, fmt).date()
                break
            except ValueError:
                continue

    if parsed_date is None or parsed_date > today or today - parsed_date > MAX_PURCHASE_AGE:
        parsed_date = today

    return parsed_date.strftime("%Y-%m-%d")


def add_product(user_id, name, quantity, unit, price, category, purchase_date=None):
    category_key = (category or "").strip().lower()
    days = EXPIRY_DAYS.get(category_key, 7)

    normalized_purchase_date = _normalize_purchase_date(purchase_date)
    base_date = datetime.strptime(normalized_purchase_date, "%Y-%m-%d")

    expiry = None
    if days is not None:
        expiry = (base_date + timedelta(days=days)).strftime("%Y-%m-%d")

    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        INSERT INTO products (name, quantity, unit, price, category, expiry_date, purchase_date, user_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (name, quantity, unit, price, category, expiry, normalized_purchase_date, user_id))
    product_id = c.lastrowid
    conn.commit()
    conn.close()
    return product_id


TOTAL_RECEIPT_LIMIT = 4


def consume_photo_quota(user_id):
    """Атомарно резервирует один чек в общем счётчике (всего 4 бесплатных чека)."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT used_count FROM usage_counters WHERE user_id = ? AND period_type = 'total'",
            (user_id,),
        ).fetchone()
        if row and row[0] >= TOTAL_RECEIPT_LIMIT:
            conn.rollback()
            return False

        conn.execute("""
            INSERT INTO usage_counters (user_id, period_type, period_key, used_count)
            VALUES (?, 'total', 'all', 1)
            ON CONFLICT(user_id, period_type, period_key)
            DO UPDATE SET used_count = used_count + 1
        """, (user_id,))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def can_process_receipt(user_id):
    """Проверяет: активна подписка ИЛИ не исчерпан общий лимит (4 чека)."""
    conn = get_connection()
    try:
        if _has_active_subscription(conn, user_id):
            return True
        row = conn.execute(
            "SELECT used_count FROM usage_counters WHERE user_id = ? AND period_type = 'total'",
            (user_id,),
        ).fetchone()
        total_used = row[0] if row else 0
        return total_used < TOTAL_RECEIPT_LIMIT
    finally:
        conn.close()


def get_fridge(user_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT id, name, quantity, unit, price, category, expiry_date,
               purchase_date, status, created_at
        FROM products
        WHERE user_id = ?
        ORDER BY expiry_date ASC
    """, (user_id,))
    rows = c.fetchall()
    conn.close()
    return rows


def get_expiring(user_id, days=3):
    threshold = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT name, quantity, unit, expiry_date FROM products
        WHERE user_id = ? AND expiry_date IS NOT NULL AND expiry_date <= ? AND category != 'не еда'
        ORDER BY expiry_date ASC
    """, (user_id, threshold))
    rows = c.fetchall()
    conn.close()
    return rows


def get_all_for_cooking(user_id):
    """Возвращает продукты для готовки: скоропортящиеся идут первыми."""
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT name, quantity, unit, category, expiry_date FROM products
                WHERE user_id = ?
                    AND category NOT IN ('не еда', 'хлеб', 'батон', 'выпечка', 'напитки', 'сладости')
        ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date ASC
        """, (user_id,))
    rows = c.fetchall()
    conn.close()
    return rows


def delete_product(user_id, product_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM products WHERE id = ? AND user_id = ?", (product_id, user_id))
    deleted = c.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_expired(user_id):
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM products WHERE user_id = ? AND expiry_date IS NOT NULL AND expiry_date < ?", (user_id, today))
    deleted = c.rowcount
    conn.commit()
    conn.close()
    return deleted


def delete_all(user_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM products WHERE user_id = ?", (user_id,))
    deleted = c.rowcount
    conn.commit()
    conn.close()
    return deleted


def get_expiration_alerts(days=3, user_id=None, notification_date=None):
    """Возвращает ещё не отправленные предупреждения о сроках годности."""
    today = datetime.now().date()
    threshold = today + timedelta(days=days)
    notification_date = notification_date or today.strftime("%Y-%m-%d")

    conn = get_connection()
    c = conn.cursor()
    query = """
        SELECT p.id, p.user_id, p.name, p.quantity, p.unit, p.expiry_date
        FROM products p
        WHERE p.expiry_date IS NOT NULL
          AND p.category != 'не еда'
          AND p.expiry_date <= ?
          AND (? IS NULL OR p.user_id = ?)
          AND NOT EXISTS (
              SELECT 1 FROM notification_log n
              WHERE n.user_id = p.user_id
                AND n.product_id = p.id
                AND n.alert_type = CASE
                    WHEN p.expiry_date < ? THEN 'expired'
                    ELSE 'expiring'
                END
                AND n.notification_date = ?
          )
        ORDER BY p.user_id, p.expiry_date, p.id
    """
    c.execute(query, (threshold.strftime("%Y-%m-%d"), user_id, user_id,
                      today.strftime("%Y-%m-%d"), notification_date))
    rows = c.fetchall()
    conn.close()
    return rows


def mark_expiration_alert_sent(user_id, product_id, alert_type, notification_date=None):
    notification_date = notification_date or datetime.now().strftime("%Y-%m-%d")
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        INSERT OR IGNORE INTO notification_log
            (user_id, product_id, alert_type, notification_date)
        VALUES (?, ?, ?, ?)
    """, (user_id, product_id, alert_type, notification_date))
    conn.commit()
    inserted = c.rowcount
    conn.close()
    return inserted


# ==================== Start events & reminder ====================

def record_start(user_id):
    """Запоминает первого /start пользователя."""
    conn = get_connection()
    try:
        conn.execute("""
            INSERT INTO start_events (user_id, first_started_at, reminder_sent)
            VALUES (?, ?, 0)
            ON CONFLICT(user_id) DO NOTHING
        """, (user_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    finally:
        conn.close()


def record_bot_activity(user_id, now=None):
    now = now or datetime.now()
    conn = get_connection()
    try:
        with conn:
            conn.execute("""
                INSERT INTO weekly_reminders (user_id, next_at) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET next_at = MAX(next_at, excluded.next_at)
            """, (user_id, _db_time(now + WEEK)))
    finally:
        conn.close()


def get_due_weekly_reminders(now=None):
    now = now or datetime.now()
    cutoff = _db_time(now - REMINDER_GRACE)
    week_seconds = int(WEEK.total_seconds())
    conn = get_connection()
    try:
        with conn:
            # Move missed slots forward in whole weeks, preserving the time of day.
            conn.execute("""
                UPDATE weekly_reminders
                SET next_at = datetime(
                    strftime('%s', next_at)
                    + ((strftime('%s', ?) - strftime('%s', next_at)) / ? + 1) * ?,
                    'unixepoch'
                )
                WHERE next_at < ?
            """, (cutoff, week_seconds, week_seconds, cutoff))
            return conn.execute("""
                SELECT user_id FROM weekly_reminders
                WHERE next_at BETWEEN ? AND ?
                  AND NOT EXISTS (SELECT 1 FROM products WHERE products.user_id = weekly_reminders.user_id)
                ORDER BY next_at, user_id
            """, (cutoff, _db_time(now))).fetchall()
    finally:
        conn.close()


def claim_weekly_reminder(user_id, now=None):
    """Reserve this week's send before calling Telegram, including on an uncertain delivery."""
    now = now or datetime.now()
    conn = get_connection()
    try:
        with conn:
            claimed = conn.execute("""
                UPDATE weekly_reminders SET next_at = ?
                WHERE user_id = ? AND next_at BETWEEN ? AND ?
                  AND NOT EXISTS (SELECT 1 FROM products WHERE products.user_id = weekly_reminders.user_id)
                RETURNING sent_count
            """, (_db_time(now + WEEK), user_id, _db_time(now - REMINDER_GRACE), _db_time(now))).fetchone()
            return claimed
    finally:
        conn.close()


def mark_weekly_reminder_sent(user_id):
    conn = get_connection()
    try:
        with conn:
            conn.execute("UPDATE weekly_reminders SET sent_count = sent_count + 1 WHERE user_id = ?", (user_id,))
    finally:
        conn.close()


def is_test_drive_passed(user_id: int) -> bool:
    """
    Проверяет, прошел ли пользователь тест-драйв или загружал ли уже чеки.
    Возвращает True, если тест-драйв пройден или квота чеков уже тратилась.
    """
    conn = get_connection()
    try:
        row_start = conn.execute(
            "SELECT reminder_sent FROM start_events WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        row_counter = conn.execute(
            "SELECT used_count FROM usage_counters WHERE user_id = ? AND period_type = 'total'",
            (user_id,),
        ).fetchone()

        passed_start = row_start[0] if row_start else 0
        used_receipts = row_counter[0] if row_counter else 0

        return (passed_start == 1) or (used_receipts > 0)
    finally:
        conn.close()


def mark_test_drive_passed(user_id: int):
    """Помечает тест-драйв как пройденный."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE start_events SET reminder_sent = 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()
