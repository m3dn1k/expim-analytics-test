"""Инициализация SQLite, изоляция per-session БД (TTL 2ч) и сидирование наборов данных."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

from app.fifo import recalculate_fifo

BASE_DIR = Path(__file__).resolve().parent.parent
SQL_DIR = BASE_DIR / "sql"
DEFAULT_DB_PATH = BASE_DIR / "data" / "expim.db"
DEFAULT_SESSIONS_DIR = Path("/tmp/expim_sessions")
SESSION_TTL_SECONDS = 7200  # 2 часа
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

_last_cleanup_ts: float = 0.0


def get_sessions_dir() -> Path:
    env_dir = os.environ.get("EXPIM_SESSIONS_DIR")
    return Path(env_dir) if env_dir else DEFAULT_SESSIONS_DIR


def is_valid_session_id(session_id: str | None) -> bool:
    return bool(session_id and SESSION_ID_RE.match(session_id))


def generate_session_id() -> str:
    return secrets.token_urlsafe(24)


def cleanup_expired_sessions(force: bool = False) -> int:
    """Удаляет SQLite-файлы сессий старше SESSION_TTL_SECONDS (лениво, не чаще раза в 60с)."""
    global _last_cleanup_ts
    now = time.time()
    if not force and (now - _last_cleanup_ts) < 60:
        return 0
    _last_cleanup_ts = now

    sdir = get_sessions_dir()
    if not sdir.exists():
        return 0

    removed = 0
    cutoff = now - SESSION_TTL_SECONDS
    for p in sdir.glob("*.db"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def get_session_db_path(session_id: str) -> Path:
    """Возвращает путь к изолированной SQLite-БД для валидного session_id."""
    if not is_valid_session_id(session_id):
        raise ValueError("Invalid session_id")
    sdir = get_sessions_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    return sdir / f"{session_id}.db"


def wipe_session_db(session_id: str | None) -> bool:
    """Физически удаляет SQLite-файл указанной сессии."""
    if not is_valid_session_id(session_id):
        return False
    db_file = get_sessions_dir() / f"{session_id}.db"
    if db_file.exists():
        db_file.unlink(missing_ok=True)
        return True
    return False


def get_db_path(session_id: str | None = None) -> Path:
    env_path = os.environ.get("EXPIM_DB_PATH")
    if env_path:
        return Path(env_path)
    if session_id and is_valid_session_id(session_id):
        return get_session_db_path(session_id)
    return DEFAULT_DB_PATH


def get_connection(db_path: Path | str | None = None, session_id: str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else get_db_path(session_id=session_id)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Безопасная миграция колонки external_id для существующих БД v1.0."""
    for table in ("sales", "purchase_batches"):
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "external_id" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN external_id TEXT")
            conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_external_id ON {table}(external_id)")


def init_schema(conn: sqlite3.Connection) -> None:
    schema_sql = (SQL_DIR / "schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    _migrate_columns(conn)


def clear_all_data(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM sale_fifo_allocations")
    conn.execute("DELETE FROM returns")
    conn.execute("DELETE FROM financial_expenses")
    conn.execute("DELETE FROM sales")
    conn.execute("DELETE FROM purchase_batches")
    conn.execute("DELETE FROM product_marketplace_mappings")
    conn.execute("DELETE FROM products")
    conn.execute("DELETE FROM sqlite_sequence")


def seed_tz_default(conn: sqlite3.Connection) -> None:
    """Точные тестовые данные из ТЗ EXPIM (контрольные цифры 6900 / 4000 / 1290 / 1610)."""
    clear_all_data(conn)

    cur = conn.execute(
        "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
        ("EXP-A", "Товар А", "Базовый ассортимент"),
    )
    prod_a = cur.lastrowid

    cur = conn.execute(
        "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
        ("EXP-B", "Товар Б", "Базовый ассортимент"),
    )
    prod_b = cur.lastrowid

    conn.executemany(
        """
        INSERT INTO product_marketplace_mappings (product_id, marketplace, external_sku, offer_id, barcode)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (prod_a, "Ozon", "OZ-1001", "EXP-A-OZ", "4600000010011"),
            (prod_a, "WB", "WB-9001", "EXP-A-WB", "4600000010011"),
            (prod_b, "Ozon", "OZ-1002", "EXP-B-OZ", "4600000010028"),
            (prod_b, "WB", "WB-9002", "EXP-B-WB", "4600000010028"),
        ],
    )

    conn.executemany(
        """
        INSERT INTO purchase_batches (product_id, purchase_date, supplier, quantity, unit_cost, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (prod_a, "2026-12-01", "Партия #1 (ТЗ)", 1, 800.0, "Первая закупка по ТЗ"),
            (prod_a, "2026-12-03", "Партия #2 (ТЗ)", 3, 1000.0, "Вторая закупка по ТЗ"),
            (prod_b, "2026-12-04", "Партия #3 (ТЗ)", 5, 600.0, "Закупка Товара Б по ТЗ"),
        ],
    )

    conn.executemany(
        """
        INSERT INTO sales (
            external_id, external_operation_id, sale_date, marketplace, product_id,
            quantity, unit_price, commission, logistics, advertising, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')
        """,
        [
            ("tz:oz:001", "TZ-OZ-001", "2026-12-05", "Ozon", prod_a, 2, 1500.0, 300.0, 100.0, 150.0),
            ("tz:wb:002", "TZ-WB-002", "2026-12-06", "WB", prod_a, 1, 1500.0, 150.0, 50.0, 100.0),
            ("tz:oz:003", "TZ-OZ-003", "2026-12-07", "Ozon", prod_b, 2, 1200.0, 240.0, 120.0, 80.0),
        ],
    )

    recalculate_fifo(conn)
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('dataset', 'tz_default')"
    )


def seed_empty_live(conn: sqlite3.Connection) -> None:
    """Чистый лист «Мой кабинет»: 0 товаров, 0 закупок, 0 продаж (для реального кабинета Ozon/WB)."""
    clear_all_data(conn)
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('dataset', 'empty_live')"
    )


def seed_demo_business(conn: sqlite3.Connection) -> None:
    """Демо-бизнес: детерминированная годовая история 2026 (6 импортных SKU, 72 партии, 144 продажи Ozon/WB)."""
    clear_all_data(conn)

    # sku, name, category, ozon_id, wb_id, base_cost, base_price, base_units/мес, drr_ozon, drr_wb
    products_spec = [
        ("CN-VAC-01", "Беспроводной пылесос X1", "Техника для дома", "OZ-44101", "WB-188401", 2900.0, 5490.0, 10, 0.07, 0.08),
        ("CN-HUM-02", "Умный увлажнитель воздуха", "Климат", "OZ-44102", "WB-188402", 1350.0, 2690.0, 14, 0.06, 0.07),
        ("CN-ORG-03", "Набор органайзеров (6 шт)", "Хранение", "OZ-44103", "WB-188403", 390.0, 1050.0, 26, 0.06, 0.07),
        ("CN-MSG-04", "Массажёр для шеи Pro", "Красота и здоровье", "OZ-44104", "WB-188404", 1650.0, 2890.0, 9, 0.12, 0.34),
        ("CN-MUG-05", "Термокружка вакуумная 500 мл", "Посуда", "OZ-44105", "WB-188405", 410.0, 1190.0, 20, 0.05, 0.06),
        ("CN-LED-06", "LED-лампа для монитора", "Электроника", "OZ-44106", "WB-188406", 980.0, 2390.0, 8, 0.07, 0.08),
    ]
    # сезонность: весна/осень/декабрь выше, лето спокойнее
    season = [0.85, 0.9, 1.1, 1.2, 1.0, 0.75, 0.7, 0.8, 1.1, 1.2, 1.15, 1.4]

    batches: list[tuple] = []
    sales_rows: list[tuple] = []
    sale_no = 0
    for idx, (sku, name, cat, oz_id, wb_id, cost, price, units, drr_oz, drr_wb) in enumerate(products_spec):
        cur = conn.execute(
            "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
            (sku, name, cat),
        )
        pid = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO product_marketplace_mappings (product_id, marketplace, external_sku, offer_id)
            VALUES (?, ?, ?, ?)
            """,
            [(pid, "Ozon", oz_id, f"{sku}-OZ"), (pid, "WB", wb_id, f"{sku}-WB")],
        )

        for m in range(1, 13):
            qty_month = max(2, round(units * season[m - 1]))
            q_oz = (qty_month + 1) // 2
            q_wb = qty_month - q_oz
            # Партия в начале месяца; себестоимость плавно растёт + колеблется (курс CNY / фрахт)
            unit_cost = round(cost * (1 + 0.012 * (m - 1)) * (1 + 0.03 * ((m + idx) % 3 - 1)), 2)
            if sku == "CN-LED-06":
                purchase_qty = qty_month + (2 if m == 1 else 0)  # в декабре остаётся ~2 шт → алерт out-of-stock
            else:
                purchase_qty = qty_month + 1 + (qty_month // 5)
            p_day = 5 if m == 1 else 2
            batches.append((pid, f"2026-{m:02d}-{p_day:02d}", "Поставщик Китай (белый импорт)", purchase_qty, unit_cost, f"Партия {m:02d}/2026"))

            month_price = round(price * (1 + 0.006 * (m - 1)) * (0.97 if m in (6, 7) else 1.0), 2)
            for mp, q, drr, day0 in (("Ozon", q_oz, drr_oz, 8), ("WB", q_wb, drr_wb, 14)):
                if q <= 0:
                    continue
                day = day0 + idx * 2
                if m == 12:
                    day = min(day, 18)
                sale_no += 1
                revenue = q * month_price
                commission = round(revenue * (0.17 if mp == "Ozon" else 0.19), 2)
                logistics = round(q * (95.0 + cost * 0.04), 2)
                advertising = round(revenue * drr, 2)
                sales_rows.append((
                    f"dm:{sale_no:03d}", f"DM-{sale_no:03d}", f"2026-{m:02d}-{day:02d}", mp, pid,
                    q, month_price, commission, logistics, advertising,
                ))

    conn.executemany(
        """
        INSERT INTO purchase_batches (product_id, purchase_date, supplier, quantity, unit_cost, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        batches,
    )
    conn.executemany(
        """
        INSERT INTO sales (
            external_id, external_operation_id, sale_date, marketplace, product_id,
            quantity, unit_price, commission, logistics, advertising, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')
        """,
        sales_rows,
    )

    recalculate_fifo(conn)
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('dataset', 'demo_business')"
    )


def switch_dataset(conn: sqlite3.Connection, dataset: str) -> None:
    if dataset == "demo_business":
        seed_demo_business(conn)
    elif dataset == "empty_live":
        seed_empty_live(conn)
    else:
        seed_tz_default(conn)


def ensure_initialized(db_path: Path | str | None = None, session_id: str | None = None) -> None:
    conn = get_connection(db_path=db_path, session_id=session_id)
    try:
        init_schema(conn)
        row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
        meta = conn.execute("SELECT value FROM app_meta WHERE key = 'dataset'").fetchone()
        if row["cnt"] == 0 and not (meta and meta["value"] == "empty_live"):
            with conn:
                seed_tz_default(conn)
    finally:
        conn.close()
