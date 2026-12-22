"""Модуль управленческой отчётности: реальные SQL-запросы, налоги УСН, ДРР/ROI, слои стоимости и прогноз остатков."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
QUERIES_FILE = BASE_DIR / "sql" / "reporting_queries.sql"


def load_named_queries() -> dict[str, str]:
    """Читает именованные SQL-запросы (разделённые маркерами '-- name: <key>')."""
    text = QUERIES_FILE.read_text(encoding="utf-8")
    parts = re.split(r"^--\s*name:\s*([a-zA-Z0-9_]+)\s*$", text, flags=re.MULTILINE)
    queries: dict[str, str] = {}
    for i in range(1, len(parts), 2):
        name = parts[i].strip()
        sql = parts[i + 1].strip()
        queries[name] = sql
    return queries


def _clean_filter(val: str | None) -> str | None:
    if val is None:
        return None
    v = val.strip()
    if not v or v.lower() in ("all", "все"):
        return None
    return v


def _calc_tax(revenue: float, profit: float, tax_regime: str) -> float:
    if tax_regime == "usn6":
        return round(max(0.0, revenue) * 0.06, 2)
    if tax_regime == "usn15":
        return round(max(max(0.0, revenue) * 0.01, max(0.0, profit) * 0.15), 2)
    return 0.0


def _build_valuation_layers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Хронологический журнал слоёв стоимости (Stock Valuation Layers, как в Odoo/ERPNext)."""
    in_rows = conn.execute(
        """
        SELECT
            pb.id AS ref_id,
            pb.purchase_date AS event_date,
            p.internal_sku,
            p.name AS product_name,
            pb.supplier AS source,
            pb.quantity AS qty_delta,
            ROUND(pb.unit_cost, 2) AS unit_cost,
            ROUND(pb.quantity * pb.unit_cost, 2) AS value_delta
        FROM purchase_batches pb
        JOIN products p ON p.id = pb.product_id
        """
    ).fetchall()

    out_rows = conn.execute(
        """
        SELECT
            a.id AS ref_id,
            s.id AS sale_id,
            s.sale_date AS event_date,
            s.marketplace,
            p.internal_sku,
            p.name AS product_name,
            a.batch_id,
            a.quantity AS qty_used,
            ROUND(a.unit_cost, 2) AS unit_cost,
            ROUND(a.total_cost, 2) AS cost_used
        FROM sale_fifo_allocations a
        JOIN sales s ON s.id = a.sale_id
        JOIN products p ON p.id = s.product_id
        """
    ).fetchall()

    events: list[dict[str, Any]] = []
    for r in in_rows:
        events.append(
            {
                "event_date": r["event_date"],
                "sort_kind": 0,
                "ref_id": int(r["ref_id"]),
                "movement_type": "in",
                "label": f"Поступление (партия #{r['ref_id']})",
                "source": r["source"],
                "sale_id": None,
                "internal_sku": r["internal_sku"],
                "product_name": r["product_name"],
                "qty_delta": int(r["qty_delta"]),
                "unit_cost": float(r["unit_cost"]),
                "value_delta": float(r["value_delta"]),
            }
        )
    for r in out_rows:
        events.append(
            {
                "event_date": r["event_date"],
                "sort_kind": 1,
                "ref_id": int(r["ref_id"]),
                "movement_type": "out",
                "label": f"Списание FIFO (продажа #{r['sale_id']}, {r['marketplace']}, партия #{r['batch_id']})",
                "source": r["marketplace"],
                "sale_id": int(r["sale_id"]),
                "internal_sku": r["internal_sku"],
                "product_name": r["product_name"],
                "qty_delta": -int(r["qty_used"]),
                "unit_cost": float(r["unit_cost"]),
                "value_delta": -float(r["cost_used"]),
            }
        )

    events.sort(key=lambda e: (e["event_date"], e["sort_kind"], e["ref_id"]))

    cum_qty = 0
    cum_val = 0.0
    for ev in events:
        cum_qty += ev["qty_delta"]
        cum_val = round(cum_val + ev["value_delta"], 2)
        ev["cumulative_qty"] = cum_qty
        ev["cumulative_value"] = cum_val
        ev.pop("sort_kind", None)

    return events


def build_dashboard_report(
    conn: sqlite3.Connection,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
    tax_regime: str = "none",
) -> dict[str, Any]:
    if tax_regime not in ("none", "usn6", "usn15"):
        tax_regime = "none"

    queries = load_named_queries()
    params = {
        "date_from": _clean_filter(date_from),
        "date_to": _clean_filter(date_to),
        "marketplace": _clean_filter(marketplace),
    }

    # 1. P&L по товарам и маркетплейсам (SQL)
    pnl_rows = [
        dict(r)
        for r in conn.execute(queries["pnl_by_product_marketplace"], params).fetchall()
    ]
    for r in pnl_rows:
        r["drr_pct"] = round(r["advertising"] / r["revenue"] * 100.0, 2) if r["revenue"] > 0 else 0.0
        r["roi_pct"] = round(r["profit"] / r["cogs"] * 100.0, 2) if r["cogs"] > 0 else 0.0

    # 2. Остатки по партиям FIFO (SQL)
    batch_rows = [
        dict(r)
        for r in conn.execute(queries["inventory_fifo_batches"]).fetchall()
    ]

    # 3. Детализированные продажи с FIFO (SQL)
    sales_rows = [
        dict(r)
        for r in conn.execute(queries["sales_with_fifo_detail"], params).fetchall()
    ]

    # Аллокации по каждой продаже
    alloc_rows = conn.execute(
        """
        SELECT
            a.sale_id,
            a.batch_id,
            pb.purchase_date,
            pb.supplier,
            a.quantity,
            ROUND(a.unit_cost, 2) AS unit_cost,
            ROUND(a.total_cost, 2) AS total_cost
        FROM sale_fifo_allocations a
        JOIN purchase_batches pb ON pb.id = a.batch_id
        ORDER BY a.sale_id ASC, pb.purchase_date ASC, a.id ASC
        """
    ).fetchall()
    alloc_by_sale: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for a in alloc_rows:
        alloc_by_sale[int(a["sale_id"])].append(dict(a))

    for s in sales_rows:
        s["allocations"] = alloc_by_sale.get(int(s["sale_id"]), [])

    # Маппинги SKU по товарам
    mp_rows = conn.execute(
        """
        SELECT product_id, marketplace, external_sku, offer_id
        FROM product_marketplace_mappings
        ORDER BY product_id, marketplace
        """
    ).fetchall()
    mp_by_product: dict[int, dict[str, str]] = defaultdict(dict)
    for m in mp_rows:
        mp_by_product[int(m["product_id"])][m["marketplace"]] = m["external_sku"]

    # Агрегация KPI
    revenue = round(sum(r["revenue"] for r in pnl_rows), 2)
    cogs = round(sum(r["cogs"] for r in pnl_rows), 2)
    commission = round(sum(r["commission"] for r in pnl_rows), 2)
    logistics = round(sum(r["logistics"] for r in pnl_rows), 2)
    advertising = round(sum(r["advertising"] for r in pnl_rows), 2)
    total_expenses = round(commission + logistics + advertising, 2)
    profit = round(revenue - cogs - total_expenses, 2)
    margin_pct = round((profit / revenue * 100.0), 2) if revenue > 0 else 0.0
    drr_pct = round((advertising / revenue * 100.0), 2) if revenue > 0 else 0.0
    roi_pct = round((profit / cogs * 100.0), 2) if cogs > 0 else 0.0

    tax_amount = _calc_tax(revenue, profit, tax_regime)
    net_profit_after_tax = round(profit - tax_amount, 2)
    net_margin_after_tax_pct = (
        round((net_profit_after_tax / revenue * 100.0), 2) if revenue > 0 else 0.0
    )

    units_sold = sum(int(r["units_sold"]) for r in pnl_rows)
    inventory_units = sum(int(b["remaining_qty"]) for b in batch_rows)
    inventory_value = round(sum(float(b["remaining_value"]) for b in batch_rows), 2)

    # Агрегация по товарам
    prod_agg: dict[int, dict[str, Any]] = {}
    for r in pnl_rows:
        pid = int(r["product_id"])
        if pid not in prod_agg:
            prod_agg[pid] = {
                "product_id": pid,
                "internal_sku": r["internal_sku"],
                "product_name": r["product_name"],
                "category": r["category"],
                "units_sold": 0,
                "revenue": 0.0,
                "cogs": 0.0,
                "commission": 0.0,
                "logistics": 0.0,
                "advertising": 0.0,
                "total_expenses": 0.0,
                "profit": 0.0,
                "margin_pct": 0.0,
                "drr_pct": 0.0,
                "roi_pct": 0.0,
            }
        item = prod_agg[pid]
        item["units_sold"] += int(r["units_sold"])
        item["revenue"] = round(item["revenue"] + r["revenue"], 2)
        item["cogs"] = round(item["cogs"] + r["cogs"], 2)
        item["commission"] = round(item["commission"] + r["commission"], 2)
        item["logistics"] = round(item["logistics"] + r["logistics"], 2)
        item["advertising"] = round(item["advertising"] + r["advertising"], 2)
        item["total_expenses"] = round(item["total_expenses"] + r["total_expenses"], 2)
        item["profit"] = round(item["profit"] + r["profit"], 2)

    by_product = list(prod_agg.values())
    for item in by_product:
        item["margin_pct"] = round(item["profit"] / item["revenue"] * 100.0, 2) if item["revenue"] > 0 else 0.0
        item["drr_pct"] = round(item["advertising"] / item["revenue"] * 100.0, 2) if item["revenue"] > 0 else 0.0
        item["roi_pct"] = round(item["profit"] / item["cogs"] * 100.0, 2) if item["cogs"] > 0 else 0.0
    by_product.sort(key=lambda x: x["profit"], reverse=True)

    # Агрегация по маркетплейсам
    mp_agg: dict[str, dict[str, Any]] = {}
    for r in pnl_rows:
        mp = r["marketplace"]
        if mp not in mp_agg:
            mp_agg[mp] = {
                "marketplace": mp,
                "orders_count": 0,
                "units_sold": 0,
                "revenue": 0.0,
                "cogs": 0.0,
                "commission": 0.0,
                "logistics": 0.0,
                "advertising": 0.0,
                "total_expenses": 0.0,
                "profit": 0.0,
                "margin_pct": 0.0,
            }
        item = mp_agg[mp]
        item["orders_count"] += int(r["orders_count"])
        item["units_sold"] += int(r["units_sold"])
        item["revenue"] = round(item["revenue"] + r["revenue"], 2)
        item["cogs"] = round(item["cogs"] + r["cogs"], 2)
        item["commission"] = round(item["commission"] + r["commission"], 2)
        item["logistics"] = round(item["logistics"] + r["logistics"], 2)
        item["advertising"] = round(item["advertising"] + r["advertising"], 2)
        item["total_expenses"] = round(item["total_expenses"] + r["total_expenses"], 2)
        item["profit"] = round(item["profit"] + r["profit"], 2)

    by_marketplace = list(mp_agg.values())
    for item in by_marketplace:
        item["margin_pct"] = round(item["profit"] / item["revenue"] * 100.0, 2) if item["revenue"] > 0 else 0.0
    by_marketplace.sort(key=lambda x: x["revenue"], reverse=True)

    # Расчёт активного периода продаж для скорости (Days of Stock)
    date_bounds = conn.execute(
        "SELECT MIN(sale_date) AS min_date, MAX(sale_date) AS max_date FROM sales WHERE status = 'completed'"
    ).fetchone()
    active_days = 1
    if date_bounds and date_bounds["min_date"] and date_bounds["max_date"]:
        try:
            d1 = date.fromisoformat(date_bounds["min_date"])
            d2 = date.fromisoformat(date_bounds["max_date"])
            active_days = max(1, (d2 - d1).days + 1)
        except ValueError:
            active_days = 1

    total_sold_by_prod = {
        int(r["product_id"]): int(r["qty"])
        for r in conn.execute(
            "SELECT product_id, SUM(quantity) AS qty FROM sales WHERE status = 'completed' GROUP BY product_id"
        ).fetchall()
    }

    # Остатки по товарам + Days of Stock
    inv_prod: dict[int, dict[str, Any]] = {}
    for b in batch_rows:
        pid = int(b["product_id"])
        if pid not in inv_prod:
            inv_prod[pid] = {
                "product_id": pid,
                "internal_sku": b["internal_sku"],
                "product_name": b["product_name"],
                "category": b["category"],
                "ozon_sku": mp_by_product[pid].get("Ozon", "—"),
                "wb_sku": mp_by_product[pid].get("WB", "—"),
                "received_qty": 0,
                "allocated_qty": 0,
                "remaining_qty": 0,
                "remaining_value": 0.0,
                "avg_remaining_cost": 0.0,
                "sales_velocity_per_day": 0.0,
                "days_of_stock": None,
                "stock_status": "no_sales",
            }
        item = inv_prod[pid]
        item["received_qty"] += int(b["received_qty"])
        item["allocated_qty"] += int(b["allocated_qty"])
        item["remaining_qty"] += int(b["remaining_qty"])
        item["remaining_value"] = round(item["remaining_value"] + float(b["remaining_value"]), 2)

    inventory_by_product = list(inv_prod.values())
    for item in inventory_by_product:
        item["avg_remaining_cost"] = (
            round(item["remaining_value"] / item["remaining_qty"], 2)
            if item["remaining_qty"] > 0
            else 0.0
        )
        sold_all = total_sold_by_prod.get(item["product_id"], 0)
        vel = round(sold_all / active_days, 2) if sold_all > 0 else 0.0
        item["sales_velocity_per_day"] = vel
        if vel > 0:
            dos = round(item["remaining_qty"] / vel, 1)
            item["days_of_stock"] = dos
            if dos < 7:
                item["stock_status"] = "critical"
            elif dos <= 21:
                item["stock_status"] = "warning"
            else:
                item["stock_status"] = "ok"
        else:
            item["days_of_stock"] = None
            item["stock_status"] = "no_sales"

    # Умные сигналы для собственника
    alerts: list[dict[str, str]] = []
    if by_product:
        best = max(by_product, key=lambda x: x["profit"])
        alerts.append(
            {
                "type": "success",
                "title": f"Лидер прибыли: {best['product_name']}",
                "detail": (
                    f"Принёс {best['profit']:,.0f} ₽ чистой прибыли "
                    f"(маржа {best['margin_pct']:.1f}%, ROI {best['roi_pct']:.0f}%)."
                ).replace(",", " "),
            }
        )

    unprofitable = [r for r in pnl_rows if r["profit"] < 0]
    if unprofitable:
        worst = min(unprofitable, key=lambda x: x["profit"])
        exp_share = round(worst["total_expenses"] / worst["revenue"] * 100.0, 1) if worst["revenue"] > 0 else 0.0
        alerts.append(
            {
                "type": "danger",
                "title": f"Убыточный канал: {worst['product_name']} ({worst['marketplace']})",
                "detail": (
                    f"Убыток {worst['profit']:,.0f} ₽: расходы МП {exp_share}% от выручки "
                    f"(ДРР {worst['drr_pct']:.1f}%). Рекомендуется снизить ставки рекламы."
                ).replace(",", " "),
            }
        )
    elif pnl_rows:
        highest_exp = max(
            pnl_rows,
            key=lambda x: (x["total_expenses"] / x["revenue"]) if x["revenue"] > 0 else 0.0,
        )
        exp_share = (
            round(highest_exp["total_expenses"] / highest_exp["revenue"] * 100.0, 1)
            if highest_exp["revenue"] > 0
            else 0.0
        )
        alerts.append(
            {
                "type": "warning",
                "title": f"Макс. доля расходов МП: {highest_exp['product_name']} ({highest_exp['marketplace']})",
                "detail": (
                    f"Расходы площадки {exp_share}% от выручки (ДРР {highest_exp['drr_pct']:.1f}%): "
                    f"{highest_exp['total_expenses']:,.0f} ₽ из {highest_exp['revenue']:,.0f} ₽."
                ).replace(",", " "),
            }
        )

    low_stock = [
        p for p in inventory_by_product
        if p["stock_status"] == "critical" or p["remaining_qty"] <= 2
    ]
    if low_stock:
        names = ", ".join(
            f"{p['product_name']} ({p['remaining_qty']} шт"
            + (f", ~{p['days_of_stock']:.0f} дн" if p["days_of_stock"] is not None else "")
            + ")"
            for p in low_stock[:3]
        )
        alerts.append(
            {
                "type": "warning",
                "title": "Риск out-of-stock (низкий запас)",
                "detail": f"Требуется пополнение: {names}. При обнулении остатка карточка теряет выдачу.",
            }
        )

    meta_row = conn.execute("SELECT value FROM app_meta WHERE key = 'dataset'").fetchone()
    dataset = meta_row["value"] if meta_row else "tz_default"

    products_list = [
        {
            **dict(p),
            "ozon_sku": mp_by_product[int(p["id"])].get("Ozon", ""),
            "wb_sku": mp_by_product[int(p["id"])].get("WB", ""),
        }
        for p in conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
    ]

    valuation_layers = _build_valuation_layers(conn)

    return {
        "dataset": dataset,
        "filters": {
            "date_from": params["date_from"],
            "date_to": params["date_to"],
            "marketplace": params["marketplace"],
            "tax_regime": tax_regime,
            "min_sale_date": date_bounds["min_date"] if date_bounds else None,
            "max_sale_date": date_bounds["max_date"] if date_bounds else None,
        },
        "summary": {
            "revenue": revenue,
            "cogs": cogs,
            "commission": commission,
            "logistics": logistics,
            "advertising": advertising,
            "total_expenses": total_expenses,
            "profit": profit,
            "margin_pct": margin_pct,
            "drr_pct": drr_pct,
            "roi_pct": roi_pct,
            "tax_regime": tax_regime,
            "tax_amount": tax_amount,
            "net_profit_after_tax": net_profit_after_tax,
            "net_margin_after_tax_pct": net_margin_after_tax_pct,
            "units_sold": units_sold,
            "inventory_units": inventory_units,
            "inventory_value": inventory_value,
        },
        "alerts": alerts,
        "by_product_marketplace": pnl_rows,
        "by_product": by_product,
        "by_marketplace": by_marketplace,
        "inventory_by_product": inventory_by_product,
        "inventory_batches": batch_rows,
        "valuation_layers": valuation_layers,
        "sales": sales_rows,
        "products": products_list,
    }
