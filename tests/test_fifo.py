"""Автотесты бизнес-логики FIFO, контрольных цифр ТЗ, API и экспорта отчётов."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.db import get_connection, init_schema, seed_tz_default
from app.fifo import InsufficientStockError, recalculate_fifo
from app.reporting import build_dashboard_report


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
        assert s["margin_pct"] == pytest.approx(23.33, abs=0.01)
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


def test_api_endpoints_dataset_switch_and_excel_export(isolated_db: Path):
    """Проверка FastAPI: дашборд, добавление продажи, переключение демо-набора и валидность Excel."""
    from app.main import app

    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "EXPIM Analytics" in r_idx.text

        r_dash = client.get("/api/dashboard")
        assert r_dash.status_code == 200
        assert r_dash.json()["summary"]["profit"] == 1610.0

        prod_a_id = r_dash.json()["products"][0]["id"]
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

        r_xlsx = client.get("/api/export/excel")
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
