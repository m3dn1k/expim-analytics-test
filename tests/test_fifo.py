"""Автотесты бизнес-логики FIFO, контрольных цифр ТЗ, УСН, SQL range FIFO, изоляции сессий и интеграций."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.db import get_connection, init_schema, seed_tz_default
from app.fifo import InsufficientStockError, recalculate_fifo
from app.reporting import build_dashboard_report, load_named_queries


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_expim.db"
    monkeypatch.setenv("EXPIM_DB_PATH", str(db_file))
    conn = get_connection(db_file)
    init_schema(conn)
    with conn:
        seed_tz_default(conn)
    conn.close()
    return db_file


def test_tz_default_exact_control_numbers(isolated_db: Path):
    """Проверка точных контрольных цифр из ТЗ EXPIM до копейки."""
    conn = get_connection(isolated_db)
    try:
        report = build_dashboard_report(conn)
        s = report["summary"]

        assert s["revenue"] == 6900.0
        assert s["cogs"] == 4000.0
        assert s["commission"] == 690.0
        assert s["logistics"] == 270.0
        assert s["advertising"] == 330.0
        assert s["total_expenses"] == 1290.0
        assert s["profit"] == 1610.0
        assert s["tax_amount"] == 0.0
        assert s["net_profit_after_tax"] == 1610.0
        assert s["margin_pct"] == pytest.approx(23.33, abs=0.01)
        assert s["drr_pct"] == pytest.approx(4.78, abs=0.01)
        assert s["roi_pct"] == pytest.approx(40.25, abs=0.01)
        assert s["inventory_units"] == 4
        assert s["inventory_value"] == 2800.0

        by_key = {
            (r["product_name"], r["marketplace"]): r
            for r in report["by_product_marketplace"]
        }
        assert by_key[("Товар А", "Ozon")]["cogs"] == 1800.0
        assert by_key[("Товар А", "Ozon")]["profit"] == 650.0
        assert by_key[("Товар А", "WB")]["cogs"] == 1000.0
        assert by_key[("Товар А", "WB")]["profit"] == 200.0
        assert by_key[("Товар Б", "Ozon")]["cogs"] == 1200.0
        assert by_key[("Товар Б", "Ozon")]["profit"] == 760.0
    finally:
        conn.close()


def test_fifo_splits_across_two_batches_correctly(isolated_db: Path):
    """Продажа 2 шт Товара А на Ozon 05.12 должна списаться из 2 партий: 1×800 + 1×1000."""
    conn = get_connection(isolated_db)
    try:
        report = build_dashboard_report(conn)
        ozon_a_sale = next(
            s for s in report["sales"]
            if s["product_name"] == "Товар А" and s["marketplace"] == "Ozon"
        )
        allocs = ozon_a_sale["allocations"]
        assert len(allocs) == 2
        assert allocs[0]["quantity"] == 1 and allocs[0]["unit_cost"] == 800.0
        assert allocs[1]["quantity"] == 1 and allocs[1]["unit_cost"] == 1000.0
        assert ozon_a_sale["cogs"] == 1800.0
    finally:
        conn.close()


def test_retroactive_purchase_recalculates_fifo(isolated_db: Path):
    """Добавление поступления задним числом (02.12 по 700 ₽) должно пересчитать FIFO всех более поздних продаж."""
    conn = get_connection(isolated_db)
    try:
        prod_a = conn.execute("SELECT id FROM products WHERE internal_sku = 'EXP-A'").fetchone()["id"]
        with conn:
            conn.execute(
                """
                INSERT INTO purchase_batches (product_id, purchase_date, supplier, quantity, unit_cost)
                VALUES (?, '2026-12-02', 'Ретро-партия', 2, 700.0)
                """,
                (prod_a,),
            )
            recalculate_fifo(conn)

        report = build_dashboard_report(conn)
        assert report["summary"]["cogs"] == 3400.0
        assert report["summary"]["profit"] == 2210.0
        assert report["summary"]["inventory_units"] == 6
        assert report["summary"]["inventory_value"] == 4800.0
    finally:
        conn.close()


def test_overselling_raises_and_rolls_back(isolated_db: Path):
    """Нельзя продать больше доступного остатка на дату продажи."""
    conn = get_connection(isolated_db)
    try:
        prod_a = conn.execute("SELECT id FROM products WHERE internal_sku = 'EXP-A'").fetchone()["id"]
        with pytest.raises(InsufficientStockError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO sales (sale_date, marketplace, product_id, quantity, unit_price)
                    VALUES ('2026-12-08', 'Ozon', ?, 5, 1500.0)
                    """,
                    (prod_a,),
                )
                recalculate_fifo(conn)

        report = build_dashboard_report(conn)
        assert report["summary"]["revenue"] == 6900.0
        assert report["summary"]["inventory_units"] == 4
    finally:
        conn.close()


def test_period_and_marketplace_filtering(isolated_db: Path):
    """Фильтрация по периоду и площадке корректно пересчитывает P&L."""
    conn = get_connection(isolated_db)
    try:
        wb_only = build_dashboard_report(conn, marketplace="WB")
        assert wb_only["summary"]["revenue"] == 1500.0
        assert wb_only["summary"]["cogs"] == 1000.0
        assert wb_only["summary"]["profit"] == 200.0

        dec6_to_7 = build_dashboard_report(conn, date_from="2026-12-06", date_to="2026-12-07")
        assert dec6_to_7["summary"]["revenue"] == 3900.0
        assert dec6_to_7["summary"]["profit"] == 960.0
    finally:
        conn.close()


def test_tax_regimes_usn6_and_usn15(isolated_db: Path):
    """Проверка расчёта налогов УСН 6% и УСН 15%."""
    conn = get_connection(isolated_db)
    try:
        r6 = build_dashboard_report(conn, tax_regime="usn6")["summary"]
        assert r6["tax_amount"] == 414.0  # 6900 * 6%
        assert r6["net_profit_after_tax"] == 1196.0  # 1610 - 414

        r15 = build_dashboard_report(conn, tax_regime="usn15")["summary"]
        assert r15["tax_amount"] == 241.5  # max(69, 1610 * 15% = 241.5)
        assert r15["net_profit_after_tax"] == 1368.5
    finally:
        conn.close()


def test_sql_fifo_range_matching_and_valuation_layers(isolated_db: Path):
    """Чистый SQL-запрос fifo_range_matching (оконные функции) должен дать ровно 4000 ₽ на tz_default."""
    conn = get_connection(isolated_db)
    try:
        queries = load_named_queries()
        rows = conn.execute(queries["fifo_range_matching"]).fetchall()
        total_sql_fifo = round(sum(float(r["fifo_cost"]) for r in rows), 2)
        assert total_sql_fifo == 4000.0

        report = build_dashboard_report(conn)
        layers = report["valuation_layers"]
        # 3 партии (in) + 4 аллокации FIFO (out) = 7 слоёв стоимости
        assert len(layers) == 7
        assert layers[-1]["cumulative_qty"] == 4
        assert layers[-1]["cumulative_value"] == 2800.0
    finally:
        conn.close()


def test_api_endpoints_dataset_switch_and_excel_export(isolated_db: Path):
    """Проверка FastAPI: дашборд, продажа, экспорт Excel/CSV, демо-синк и заголовки безопасности."""
    from app.main import app

    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "EXPIM Analytics" in r_idx.text
        assert r_idx.headers.get("x-robots-tag") == "noindex, nofollow"

        r_dash = client.get("/api/dashboard")
        assert r_dash.status_code == 200
        assert r_dash.headers.get("cache-control") == "no-store"
        assert r_dash.json()["summary"]["profit"] == 1610.0

        # Демо-синхронизация (идемпотентность: 1-й раз импортирует 4, 2-й раз пропускает 4 дубля)
        s1 = client.post("/api/integrations/demo-sync")
        assert s1.status_code == 200
        assert s1.json()["imported"] == 4
        assert s1.json()["skipped_duplicates"] == 0

        s2 = client.post("/api/integrations/demo-sync")
        assert s2.status_code == 200
        assert s2.json()["imported"] == 0
        assert s2.json()["skipped_duplicates"] == 4

        # Сброс к данным ТЗ
        assert client.post("/api/dataset/switch", json={"dataset": "tz_default"}).status_code == 200

        prod_a_id = client.get("/api/dashboard").json()["products"][0]["id"]
        r_bad = client.post(
            "/api/sales",
            json={
                "product_id": prod_a_id,
                "sale_date": "2026-12-08",
                "marketplace": "Ozon",
                "quantity": 99,
                "unit_price": 1500,
            },
        )
        assert r_bad.status_code == 400

        r_ok = client.post(
            "/api/sales",
            json={
                "product_id": prod_a_id,
                "sale_date": "2026-12-08",
                "marketplace": "Ozon",
                "quantity": 1,
                "unit_price": 1600,
                "commission": 160,
                "logistics": 80,
                "advertising": 60,
            },
        )
        assert r_ok.status_code == 201
        r_dash2 = client.get("/api/dashboard").json()
        assert r_dash2["summary"]["profit"] == 1610.0 + (1600 - 1000 - 300)
        assert r_dash2["summary"]["inventory_units"] == 3

        r_xlsx = client.get("/api/export/excel?tax_regime=usn6")
        assert r_xlsx.status_code == 200
        wb = load_workbook(io.BytesIO(r_xlsx.content))
        assert wb.sheetnames == [
            "Управленческий P&L",
            "Товары и МП",
            "Остатки FIFO",
            "Операции и FIFO",
        ]

        r_csv = client.get("/api/export/csv?kind=inventory")
        assert r_csv.status_code == 200
        assert "Товар А" in r_csv.content.decode("utf-8-sig")

        assert client.post("/api/dataset/switch", json={"dataset": "demo_business"}).status_code == 200
        demo = client.get("/api/dashboard").json()
        assert demo["dataset"] == "demo_business"
        assert len(demo["products"]) == 6
        assert demo["summary"]["revenue"] > 100000

        assert client.post("/api/dataset/switch", json={"dataset": "tz_default"}).status_code == 200
        reset = client.get("/api/dashboard").json()
        assert reset["summary"]["profit"] == 1610.0


def test_per_session_db_isolation_and_wipe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Две разные браузерные сессии имеют физически изолированные SQLite-БД; wipe удаляет файл с диска."""
    from app.main import app

    monkeypatch.delenv("EXPIM_DB_PATH", raising=False)
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setenv("EXPIM_SESSIONS_DIR", str(sessions_dir))

    with TestClient(app) as client_a, TestClient(app) as client_b:
        # Оба стартуют с чистыми данными ТЗ
        assert client_a.get("/api/dashboard").json()["summary"]["revenue"] == 6900.0
        assert client_b.get("/api/dashboard").json()["summary"]["revenue"] == 6900.0

        sid_a = client_a.cookies.get("expim_session")
        sid_b = client_b.cookies.get("expim_session")
        assert sid_a and sid_b and sid_a != sid_b
        assert (sessions_dir / f"{sid_a}.db").exists()
        assert (sessions_dir / f"{sid_b}.db").exists()

        # Клиент А запускает демо-синк -> его выручка растёт, а у Клиента Б остаётся 6900!
        sync_res = client_a.post("/api/integrations/demo-sync")
        assert sync_res.status_code == 200
        assert client_a.get("/api/dashboard").json()["summary"]["revenue"] > 6900.0
        assert client_b.get("/api/dashboard").json()["summary"]["revenue"] == 6900.0

        # Клиент А нажимает «Очистить сессию» -> старый файл удалён с диска, выдана новая cookie и чистый tz_default
        wipe_res = client_a.post("/api/session/wipe")
        assert wipe_res.status_code == 200
        assert not (sessions_dir / f"{sid_a}.db").exists()
        new_sid_a = client_a.cookies.get("expim_session")
        assert new_sid_a and new_sid_a != sid_a
        assert client_a.get("/api/dashboard").json()["summary"]["revenue"] == 6900.0



def test_demo_year_history_and_empty_live(isolated_db: Path):
    """demo_business: годовая история (месяц < квартал < год); empty_live: пустая база; tz_default цел."""
    from app.db import seed_demo_business, seed_empty_live

    conn = get_connection(isolated_db)
    try:
        with conn:
            seed_demo_business(conn)
        month = build_dashboard_report(conn, date_from="2026-11-18", date_to="2026-12-18")["summary"]["revenue"]
        quarter = build_dashboard_report(conn, date_from="2026-09-18", date_to="2026-12-18")["summary"]["revenue"]
        year_rep = build_dashboard_report(conn, date_from="2025-12-18", date_to="2026-12-18")
        assert 0 < month < quarter < year_rep["summary"]["revenue"]
        assert year_rep["filters"]["min_sale_date"] <= "2026-01-31"
        assert len(year_rep["sales"]) >= 70
        assert year_rep["summary"]["inventory_units"] > 0
        assert any(r["profit"] < 0 for r in year_rep["by_product_marketplace"])

        with conn:
            seed_empty_live(conn)
        empty = build_dashboard_report(conn)
        assert empty["dataset"] == "empty_live"
        assert empty["summary"]["revenue"] == 0.0
        assert empty["summary"]["inventory_units"] == 0
        assert empty["products"] == []

        with conn:
            seed_tz_default(conn)
        s = build_dashboard_report(conn)["summary"]
        assert (s["revenue"], s["cogs"], s["total_expenses"], s["profit"]) == (6900.0, 4000.0, 1290.0, 1610.0)
        assert s["margin_pct"] == pytest.approx(23.33, abs=0.01)
    finally:
        conn.close()
