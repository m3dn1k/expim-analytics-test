"""Экспорт управленческих отчётов в Excel (.xlsx) и CSV."""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.reporting import build_dashboard_report

HEADER_FILL = PatternFill("solid", fgColor="1E293B")
SUBHEADER_FILL = PatternFill("solid", fgColor="EEF2FF")
TOTAL_FILL = PatternFill("solid", fgColor="F1F5F9")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
BOLD_FONT = Font(name="Calibri", size=11, bold=True, color="0F172A")
TITLE_FONT = Font(name="Calibri", size=14, bold=True, color="0F172A")
REGULAR_FONT = Font(name="Calibri", size=10, color="1E293B")
THIN_BORDER = Border(
    left=Side(style="thin", color="CBD5E1"),
    right=Side(style="thin", color="CBD5E1"),
    top=Side(style="thin", color="CBD5E1"),
    bottom=Side(style="thin", color="CBD5E1"),
)

RUB_FMT = '#,##0.00" ₽"'
INT_FMT = "#,##0"
PCT_FMT = "0.00%"


def _style_table_header(ws, row_idx: int, num_cols: int) -> None:
    for col in range(1, num_cols + 1):
        cell = ws.cell(row=row_idx, column=col)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = THIN_BORDER
    ws.row_dimensions[row_idx].height = 24


def _autofit_columns(ws, min_width: int = 12, max_width: int = 44) -> None:
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = "" if cell.value is None else str(cell.value)
            if val.startswith("="):
                val = "123 456.00 ₽"
            max_len = max(max_len, len(val))
        ws.column_dimensions[col_letter].width = max(min_width, min(max_width, max_len + 4))


def build_excel_report(
    conn: sqlite3.Connection,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
    tax_regime: str = "none",
) -> bytes:
    """Генерирует 4-листовой управленческий Excel-отчёт P&L + FIFO."""
    data = build_dashboard_report(conn, date_from, date_to, marketplace, tax_regime=tax_regime)
    s = data["summary"]
    wb = Workbook()

    tax_labels = {"none": "Без налога (ТЗ)", "usn6": "УСН 6% (доходы)", "usn15": "УСН 15% (доходы − расходы)"}

    # ── Лист 1: Управленческий P&L ───────────────────────────────────────────
    ws1 = wb.active
    ws1.title = "Управленческий P&L"
    ws1["A1"] = "EXPIM Analytics — Управленческий отчёт P&L (FIFO)"
    ws1["A1"].font = TITLE_FONT

    period_label = f"{date_from or 'начало'} — {date_to or 'конец'}"
    mp_label = marketplace or "Все площадки (Ozon + WB)"
    ws1["A2"] = (
        f"Период: {period_label} | Площадка: {mp_label} | "
        f"Налоги: {tax_labels.get(tax_regime, tax_regime)} | Сформирован: {datetime.now().strftime('%d.%m.%Y %H:%M')}"
    )
    ws1["A2"].font = Font(name="Calibri", size=10, italic=True, color="475569")

    ws1.append([])
    ws1.append(["Показатель", "Значение", "Комментарий"])
    _style_table_header(ws1, 4, 3)

    kpi_rows = [
        ("Выручка (продажи)", s["revenue"], RUB_FMT, f"Продано единиц: {s['units_sold']} шт"),
        ("Себестоимость (FIFO)", s["cogs"], RUB_FMT, "Списание строго по хронологии партий"),
        ("Комиссия маркетплейсов", s["commission"], RUB_FMT, "Комиссия Ozon / WB"),
        ("Логистика маркетплейсов", s["logistics"], RUB_FMT, "Доставка и обработка"),
        ("Реклама и продвижение", s["advertising"], RUB_FMT, f"ДРР: {s['drr_pct']:.2f}% от выручки"),
        ("Итого расходы МП", s["total_expenses"], RUB_FMT, "Комиссия + Логистика + Реклама"),
        ("Чистая прибыль", s["profit"], RUB_FMT, f"ROI на FIFO: {s['roi_pct']:.1f}%"),
        ("Маржинальность", s["margin_pct"] / 100.0, PCT_FMT, "Чистая прибыль / Выручка"),
        ("Остатки на складе (₽)", s["inventory_value"], RUB_FMT, f"Всего на складе: {s['inventory_units']} шт"),
    ]
    if tax_regime != "none":
        kpi_rows.extend([
            (f"Налог ({tax_labels.get(tax_regime)})", s["tax_amount"], RUB_FMT, "Расчётный налог за период"),
            ("Прибыль после налога", s["net_profit_after_tax"], RUB_FMT, f"Чистая маржа после налога: {s['net_margin_after_tax_pct']:.2f}%"),
        ])

    for idx, (label, val, num_fmt, note) in enumerate(kpi_rows, start=5):
        is_bold = label in ("Выручка (продажи)", "Чистая прибыль", "Маржинальность", "Прибыль после налога")
        ws1.cell(row=idx, column=1, value=label).font = BOLD_FONT if is_bold else REGULAR_FONT
        c_val = ws1.cell(row=idx, column=2, value=val)
        c_val.number_format = num_fmt
        c_val.font = BOLD_FONT if is_bold else REGULAR_FONT
        ws1.cell(row=idx, column=3, value=note).font = REGULAR_FONT
        for col in range(1, 4):
            ws1.cell(row=idx, column=col).border = THIN_BORDER
            if label in ("Чистая прибыль", "Прибыль после налога"):
                ws1.cell(row=idx, column=col).fill = SUBHEADER_FILL

    mp_start = 5 + len(kpi_rows) + 2
    ws1.cell(row=mp_start, column=1, value="Сравнение по маркетплейсам").font = BOLD_FONT
    mp_header_row = mp_start + 1
    mp_headers = ["Площадка", "Заказов", "Шт", "Выручка", "FIFO COGS", "Расходы МП", "Прибыль", "Маржа"]
    for col, h in enumerate(mp_headers, start=1):
        ws1.cell(row=mp_header_row, column=col, value=h)
    _style_table_header(ws1, mp_header_row, len(mp_headers))

    for r_idx, mp in enumerate(data["by_marketplace"], start=mp_header_row + 1):
        vals = [
            mp["marketplace"], mp["orders_count"], mp["units_sold"],
            mp["revenue"], mp["cogs"], mp["total_expenses"], mp["profit"], mp["margin_pct"] / 100.0,
        ]
        fmts = [None, INT_FMT, INT_FMT, RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, PCT_FMT]
        for col, (v, fmt) in enumerate(zip(vals, fmts), start=1):
            c = ws1.cell(row=r_idx, column=col, value=v)
            c.font = REGULAR_FONT
            c.border = THIN_BORDER
            if fmt:
                c.number_format = fmt
    _autofit_columns(ws1)

    # ── Лист 2: Товары и МП ──────────────────────────────────────────────────
    ws2 = wb.create_sheet("Товары и МП")
    headers2 = [
        "SKU", "Товар", "Площадка", "Продано шт",
        "Выручка", "Себестоимость FIFO", "Комиссия",
        "Логистика", "Реклама", "Всего расходы МП", "Прибыль", "Маржа", "ДРР", "ROI FIFO"
    ]
    ws2.append(headers2)
    _style_table_header(ws2, 1, len(headers2))

    for r_idx, row in enumerate(data["by_product_marketplace"], start=2):
        vals = [
            row["internal_sku"], row["product_name"], row["marketplace"], row["units_sold"],
            row["revenue"], row["cogs"], row["commission"],
            row["logistics"], row["advertising"], row["total_expenses"],
            row["profit"], row["margin_pct"] / 100.0, row["drr_pct"] / 100.0, row["roi_pct"] / 100.0,
        ]
        fmts = [None, None, None, INT_FMT, RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, PCT_FMT, PCT_FMT, PCT_FMT]
        for col, (v, fmt) in enumerate(zip(vals, fmts), start=1):
            c = ws2.cell(row=r_idx, column=col, value=v)
            c.font = REGULAR_FONT
            c.border = THIN_BORDER
            if fmt:
                c.number_format = fmt

    if data["by_product_marketplace"]:
        last_row = len(data["by_product_marketplace"]) + 1
        tot_row = last_row + 1
        ws2.cell(row=tot_row, column=1, value="ИТОГО").font = BOLD_FONT
        for col in range(4, 12):
            col_l = get_column_letter(col)
            c = ws2.cell(row=tot_row, column=col, value=f"=SUM({col_l}2:{col_l}{last_row})")
            c.font = BOLD_FONT
            c.number_format = INT_FMT if col == 4 else RUB_FMT
        ws2.cell(row=tot_row, column=12, value=f"=IF(E{tot_row}>0,K{tot_row}/E{tot_row},0)").number_format = PCT_FMT
        ws2.cell(row=tot_row, column=13, value=f"=IF(E{tot_row}>0,I{tot_row}/E{tot_row},0)").number_format = PCT_FMT
        ws2.cell(row=tot_row, column=14, value=f"=IF(F{tot_row}>0,K{tot_row}/F{tot_row},0)").number_format = PCT_FMT
        for col in range(1, 15):
            ws2.cell(row=tot_row, column=col).font = BOLD_FONT
            ws2.cell(row=tot_row, column=col).fill = TOTAL_FILL
            ws2.cell(row=tot_row, column=col).border = THIN_BORDER
    _autofit_columns(ws2)

    # ── Лист 3: Остатки по партиям FIFO ──────────────────────────────────────
    ws3 = wb.create_sheet("Остатки FIFO")
    headers3 = [
        "ID партии", "Дата поступления", "SKU", "Товар", "Поставщик",
        "Поступило шт", "Списано FIFO шт", "Остаток шт", "Цена закупки", "Стоимость остатка"
    ]
    ws3.append(headers3)
    _style_table_header(ws3, 1, len(headers3))

    for r_idx, b in enumerate(data["inventory_batches"], start=2):
        vals = [
            b["batch_id"], b["purchase_date"], b["internal_sku"], b["product_name"], b["supplier"],
            b["received_qty"], b["allocated_qty"], b["remaining_qty"], b["unit_cost"], b["remaining_value"],
        ]
        fmts = [INT_FMT, None, None, None, None, INT_FMT, INT_FMT, INT_FMT, RUB_FMT, RUB_FMT]
        for col, (v, fmt) in enumerate(zip(vals, fmts), start=1):
            c = ws3.cell(row=r_idx, column=col, value=v)
            c.font = REGULAR_FONT
            c.border = THIN_BORDER
            if fmt:
                c.number_format = fmt

    if data["inventory_batches"]:
        last_row = len(data["inventory_batches"]) + 1
        tot_row = last_row + 1
        ws3.cell(row=tot_row, column=1, value="ИТОГО").font = BOLD_FONT
        for col in (6, 7, 8, 10):
            col_l = get_column_letter(col)
            c = ws3.cell(row=tot_row, column=col, value=f"=SUM({col_l}2:{col_l}{last_row})")
            c.font = BOLD_FONT
            c.number_format = RUB_FMT if col == 10 else INT_FMT
        for col in range(1, 11):
            ws3.cell(row=tot_row, column=col).fill = TOTAL_FILL
            ws3.cell(row=tot_row, column=col).border = THIN_BORDER
    _autofit_columns(ws3)

    # ── Лист 4: Операции и детализация FIFO ──────────────────────────────────
    ws4 = wb.create_sheet("Операции и FIFO")
    headers4 = [
        "ID", "Дата продажи", "Площадка", "SKU", "Товар",
        "Кол-во", "Цена ед.", "Выручка", "FIFO COGS",
        "Комиссия", "Логистика", "Реклама", "Прибыль", "Маржа", "Разбивка по партиям FIFO"
    ]
    ws4.append(headers4)
    _style_table_header(ws4, 1, len(headers4))

    for r_idx, op in enumerate(data["sales"], start=2):
        vals = [
            op["sale_id"], op["sale_date"], op["marketplace"], op["internal_sku"], op["product_name"],
            op["quantity"], op["unit_price"], op["revenue"], op["cogs"],
            op["commission"], op["logistics"], op["advertising"], op["profit"],
            op["margin_pct"] / 100.0, op["fifo_breakdown"],
        ]
        fmts = [
            INT_FMT, None, None, None, None,
            INT_FMT, RUB_FMT, RUB_FMT, RUB_FMT,
            RUB_FMT, RUB_FMT, RUB_FMT, RUB_FMT, PCT_FMT, None,
        ]
        for col, (v, fmt) in enumerate(zip(vals, fmts), start=1):
            c = ws4.cell(row=r_idx, column=col, value=v)
            c.font = REGULAR_FONT
            c.border = THIN_BORDER
            if fmt:
                c.number_format = fmt
    _autofit_columns(ws4)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_csv_report(
    conn: sqlite3.Connection,
    kind: str = "operations",
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = None,
) -> bytes:
    """Генерирует UTF-8 BOM CSV (корректно открывается в Excel на Windows)."""
    data = build_dashboard_report(conn, date_from, date_to, marketplace)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")

    if kind == "inventory":
        writer.writerow([
            "ID партии", "Дата поступления", "SKU", "Товар", "Поставщик",
            "Поступило шт", "Списано FIFO шт", "Остаток шт", "Цена закупки ₽", "Стоимость остатка ₽"
        ])
        for b in data["inventory_batches"]:
            writer.writerow([
                b["batch_id"], b["purchase_date"], b["internal_sku"], b["product_name"], b["supplier"],
                b["received_qty"], b["allocated_qty"], b["remaining_qty"], b["unit_cost"], b["remaining_value"],
            ])
    else:
        writer.writerow([
            "ID", "Дата продажи", "Площадка", "SKU", "Товар", "Кол-во",
            "Цена ед. ₽", "Выручка ₽", "FIFO COGS ₽", "Комиссия ₽",
            "Логистика ₽", "Реклама ₽", "Прибыль ₽", "Маржа %", "Партии FIFO"
        ])
        for op in data["sales"]:
            writer.writerow([
                op["sale_id"], op["sale_date"], op["marketplace"], op["internal_sku"], op["product_name"],
                op["quantity"], op["unit_price"], op["revenue"], op["cogs"], op["commission"],
                op["logistics"], op["advertising"], op["profit"], op["margin_pct"], op["fifo_breakdown"],
            ])

    return buf.getvalue().encode("utf-8-sig")
