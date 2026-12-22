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


def seed_demo_business(conn: sqlite3.Connection) -> None:
    """Расширенный демо-набор: реальный импортный селлер Ozon/WB (6 SKU, 12 партий, 22 продажи)."""
    clear_all_data(conn)

    products_spec = [
        ("CN-VAC-01", "Беспроводной пылесос X1", "Техника для дома", "OZ-44101", "WB-188401"),
        ("CN-HUM-02", "Умный увлажнитель воздуха", "Климат", "OZ-44102", "WB-188402"),
        ("CN-ORG-03", "Набор органайзеров (6 шт)", "Хранение", "OZ-44103", "WB-188403"),
        ("CN-MSG-04", "Массажёр для шеи Pro", "Красота и здоровье", "OZ-44104", "WB-188404"),
        ("CN-MUG-05", "Термокружка вакуумная 500 мл", "Посуда", "OZ-44105", "WB-188405"),
        ("CN-LED-06", "LED-лампа для монитора", "Электроника", "OZ-44106", "WB-188406"),
    ]

    pids: dict[str, int] = {}
    for sku, name, cat, oz_id, wb_id in products_spec:
        cur = conn.execute(
            "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
            (sku, name, cat),
        )
        pid = int(cur.lastrowid)
        pids[sku] = pid
        conn.executemany(
            """
            INSERT INTO product_marketplace_mappings (product_id, marketplace, external_sku, offer_id)
            VALUES (?, ?, ?, ?)
            """,
            [
                (pid, "Ozon", oz_id, f"{sku}-OZ"),
                (pid, "WB", wb_id, f"{sku}-WB"),
            ],
        )

    batches = [
        (pids["CN-VAC-01"], "2026-11-18", "Shenzhen Tech Ltd (Белый импорт)", 15, 2950.0, "Контейнер #11, landed cost"),
        (pids["CN-VAC-01"], "2026-12-02", "Shenzhen Tech Ltd (Белый импорт)", 20, 3200.0, "Контейнер #12, рост фрахта"),
        (pids["CN-HUM-02"], "2026-11-20", "Guangzhou Home Co.", 25, 1350.0, "Партия ноябрь"),
        (pids["CN-HUM-02"], "2026-12-05", "Guangzhou Home Co.", 20, 1480.0, "Партия декабрь"),
        (pids["CN-ORG-03"], "2026-11-15", "Yiwu Pack Factory", 40, 390.0, "Базовая закупка"),
        (pids["CN-ORG-03"], "2026-12-01", "Yiwu Pack Factory", 35, 420.0, "Пополнение перед НГ"),
        (pids["CN-MSG-04"], "2026-11-22", "Ningbo Wellness", 18, 1650.0, "Партия #1"),
        (pids["CN-MSG-04"], "2026-12-06", "Ningbo Wellness", 12, 1820.0, "Партия #2 (авиа)"),
        (pids["CN-MUG-05"], "2026-11-19", "Yongkang Steel", 30, 410.0, "Осенняя поставка"),
        (pids["CN-MUG-05"], "2026-12-04", "Yongkang Steel", 25, 450.0, "Декабрьская поставка"),
        (pids["CN-LED-06"], "2026-11-25", "Dongguan Light Co.", 10, 980.0, "Тестовая партия"),
        (pids["CN-LED-06"], "2026-12-08", "Dongguan Light Co.", 8, 1050.0, "Дозакупка"),
    ]
    conn.executemany(
        """
        INSERT INTO purchase_batches (product_id, purchase_date, supplier, quantity, unit_cost, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        batches,
    )

    sales_data = [
        ("dm:001", "DM-001", "2026-12-01", "Ozon", pids["CN-VAC-01"], 6, 5490.0, 4941.0, 1440.0, 2100.0),
        ("dm:002", "DM-002", "2026-12-03", "WB",   pids["CN-VAC-01"], 5, 5390.0, 4851.0, 1150.0, 1900.0),
        ("dm:003", "DM-003", "2026-12-07", "Ozon", pids["CN-VAC-01"], 8, 5590.0, 6708.0, 1920.0, 2600.0),
        ("dm:004", "DM-004", "2026-12-12", "WB",   pids["CN-VAC-01"], 6, 5450.0, 5886.0, 1380.0, 2200.0),
        ("dm:005", "DM-005", "2026-12-02", "Ozon", pids["CN-HUM-02"], 10, 2690.0, 3766.0, 1500.0, 1800.0),
        ("dm:006", "DM-006", "2026-12-06", "WB",   pids["CN-HUM-02"], 8, 2590.0, 3729.0, 1280.0, 1650.0),
        ("dm:007", "DM-007", "2026-12-10", "Ozon", pids["CN-HUM-02"], 9, 2750.0, 3465.0, 1350.0, 1500.0),
        ("dm:008", "DM-008", "2026-12-15", "WB",   pids["CN-HUM-02"], 7, 2650.0, 3339.0, 1120.0, 1400.0),
        ("dm:009", "DM-009", "2026-12-01", "WB",   pids["CN-ORG-03"], 18, 990.0, 3029.0, 1620.0, 1200.0),
        ("dm:010", "DM-010", "2026-12-05", "Ozon", pids["CN-ORG-03"], 15, 1050.0, 2362.0, 1425.0, 950.0),
        ("dm:011", "DM-011", "2026-12-11", "WB",   pids["CN-ORG-03"], 16, 990.0, 2692.0, 1440.0, 1100.0),
        ("dm:012", "DM-012", "2026-12-16", "Ozon", pids["CN-ORG-03"], 12, 1090.0, 1962.0, 1140.0, 800.0),
        ("dm:013", "DM-013", "2026-12-04", "Ozon", pids["CN-MSG-04"], 6, 2890.0, 2601.0, 960.0, 2400.0),
        ("dm:014", "DM-014", "2026-12-08", "WB",   pids["CN-MSG-04"], 7, 2690.0, 3577.0, 1190.0, 4200.0),
        ("dm:015", "DM-015", "2026-12-13", "Ozon", pids["CN-MSG-04"], 5, 2950.0, 2212.0, 800.0, 1900.0),
        ("dm:016", "DM-016", "2026-12-17", "WB",   pids["CN-MSG-04"], 4, 2650.0, 2014.0, 680.0, 2500.0),
        ("dm:017", "DM-017", "2026-12-03", "Ozon", pids["CN-MUG-05"], 14, 1190.0, 2499.0, 1260.0, 900.0),
        ("dm:018", "DM-018", "2026-12-09", "WB",   pids["CN-MUG-05"], 12, 1150.0, 2484.0, 1080.0, 1050.0),
        ("dm:019", "DM-019", "2026-12-14", "Ozon", pids["CN-MUG-05"], 11, 1220.0, 2013.0, 990.0, 750.0),
        ("dm:020", "DM-020", "2026-12-06", "Ozon", pids["CN-LED-06"], 7, 2390.0, 2342.0, 770.0, 950.0),
        ("dm:021", "DM-021", "2026-12-11", "WB",   pids["CN-LED-06"], 5, 2290.0, 1946.0, 550.0, 850.0),
        ("dm:022", "DM-022", "2026-12-18", "Ozon", pids["CN-LED-06"], 4, 2450.0, 1372.0, 440.0, 600.0),
    ]
    conn.executemany(
        """
        INSERT INTO sales (
            external_id, external_operation_id, sale_date, marketplace, product_id,
            quantity, unit_price, commission, logistics, advertising, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')
        """,
        sales_data,
    )

    recalculate_fifo(conn)
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('dataset', 'demo_business')"
    )


def ensure_initialized(db_path: Path | str | None = None, session_id: str | None = None) -> None:
    conn = get_connection(db_path=db_path, session_id=session_id)
    try:
        init_schema(conn)
        row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
        if row["cnt"] == 0:
            with conn:
                seed_tz_default(conn)
    finally:
        conn.close()
