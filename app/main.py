"""FastAPI приложение EXPIM Analytics (SaaS-прототип управленческой аналитики)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from app.db import (
    BASE_DIR,
    ensure_initialized,
    get_connection,
    seed_demo_business,
    seed_tz_default,
)
from app.exports import build_csv_report, build_excel_report
from app.fifo import InsufficientStockError, recalculate_fifo
from app.reporting import build_dashboard_report

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_initialized()
    yield


app = FastAPI(
    title="EXPIM Analytics",
    description="Прототип внутренней системы управленческой аналитики (FIFO, Ozon/WB, P&L)",
    version="1.0.0",
    lifespan=lifespan,
)


# ── Pydantic-схемы запросов ──────────────────────────────────────────────────

class ProductCreate(BaseModel):
    internal_sku: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=160)
    category: str = Field(default="Новый товар", max_length=100)
    ozon_sku: str = Field(default="", max_length=64)
    wb_sku: str = Field(default="", max_length=64)


class PurchaseCreate(BaseModel):
    product_id: int | None = None
    new_product_name: str | None = None
    new_product_sku: str | None = None
    purchase_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    quantity: int = Field(..., gt=0)
    unit_cost: float = Field(..., ge=0)
    supplier: str = Field(default="Поставщик", max_length=120)
    note: str = Field(default="", max_length=250)


class SaleCreate(BaseModel):
    product_id: int
    sale_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    marketplace: Literal["Ozon", "WB"]
    quantity: int = Field(..., gt=0)
    unit_price: float = Field(..., ge=0)
    commission: float = Field(default=0.0, ge=0)
    logistics: float = Field(default=0.0, ge=0)
    advertising: float = Field(default=0.0, ge=0)


class DatasetSwitch(BaseModel):
    dataset: Literal["tz_default", "demo_business"]


# ── Веб-интерфейс ────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def serve_index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=index_path.read_text(encoding="utf-8"))


# ── API: Health & Dashboard ──────────────────────────────────────────────────

@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "expim-analytics"}


@app.get("/api/dashboard")
def get_dashboard(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
):
    conn = get_connection()
    try:
        return build_dashboard_report(
            conn,
            date_from=date_from,
            date_to=date_to,
            marketplace=marketplace,
        )
    finally:
        conn.close()


# ── API: Товары, Поступления, Продажи ────────────────────────────────────────

@app.get("/api/products")
def list_products():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/products", status_code=201)
def create_product(payload: ProductCreate):
    conn = get_connection()
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
                (payload.internal_sku.strip(), payload.name.strip(), payload.category.strip()),
            )
            pid = int(cur.lastrowid)
            if payload.ozon_sku.strip():
                conn.execute(
                    "INSERT INTO product_marketplace_mappings (product_id, marketplace, external_sku) VALUES (?, 'Ozon', ?)",
                    (pid, payload.ozon_sku.strip()),
                )
            if payload.wb_sku.strip():
                conn.execute(
                    "INSERT INTO product_marketplace_mappings (product_id, marketplace, external_sku) VALUES (?, 'WB', ?)",
                    (pid, payload.wb_sku.strip()),
                )
        return {"id": pid, "internal_sku": payload.internal_sku, "name": payload.name}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Не удалось создать товар: {exc}") from exc
    finally:
        conn.close()


@app.post("/api/purchases", status_code=201)
def create_purchase(payload: PurchaseCreate):
    conn = get_connection()
    try:
        with conn:
            pid = payload.product_id
            if pid is None:
                if not payload.new_product_name or not payload.new_product_name.strip():
                    raise HTTPException(
                        status_code=400,
                        detail="Выберите существующий товар или укажите название нового товара.",
                    )
                sku = (
                    payload.new_product_sku.strip()
                    if payload.new_product_sku and payload.new_product_sku.strip()
                    else f"SKU-{abs(hash(payload.new_product_name)) % 10000:04d}"
                )
                cur = conn.execute(
                    "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
                    (sku, payload.new_product_name.strip(), "Новый товар"),
                )
                pid = int(cur.lastrowid)

            cur = conn.execute(
                """
                INSERT INTO purchase_batches (product_id, purchase_date, supplier, quantity, unit_cost, note)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    payload.purchase_date,
                    payload.supplier.strip() or "Поставщик",
                    payload.quantity,
                    payload.unit_cost,
                    payload.note.strip(),
                ),
            )
            batch_id = int(cur.lastrowid)
            recalculate_fifo(conn)

        return {"id": batch_id, "product_id": pid, "status": "ok"}
    except InsufficientStockError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ошибка добавления поступления: {exc}") from exc
    finally:
        conn.close()


@app.delete("/api/purchases/{batch_id}")
def delete_purchase(batch_id: int):
    conn = get_connection()
    try:
        with conn:
            exists = conn.execute(
                "SELECT id FROM purchase_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Партия не найдена")
            conn.execute("DELETE FROM sale_fifo_allocations")
            conn.execute("DELETE FROM purchase_batches WHERE id = ?", (batch_id,))
            recalculate_fifo(conn)
        return {"status": "deleted", "id": batch_id}
    except InsufficientStockError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Нельзя удалить партию — она уже задействована в продажах. {exc}",
        ) from exc
    finally:
        conn.close()


@app.post("/api/sales", status_code=201)
def create_sale(payload: SaleCreate):
    conn = get_connection()
    try:
        with conn:
            prod = conn.execute(
                "SELECT id FROM products WHERE id = ?", (payload.product_id,)
            ).fetchone()
            if not prod:
                raise HTTPException(status_code=404, detail="Товар не найден")

            cur = conn.execute(
                """
                INSERT INTO sales (
                    sale_date, marketplace, product_id, quantity, unit_price,
                    commission, logistics, advertising, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completed')
                """,
                (
                    payload.sale_date,
                    payload.marketplace,
                    payload.product_id,
                    payload.quantity,
                    payload.unit_price,
                    payload.commission,
                    payload.logistics,
                    payload.advertising,
                ),
            )
            sale_id = int(cur.lastrowid)
            recalculate_fifo(conn)
        return {"id": sale_id, "status": "ok"}
    except InsufficientStockError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ошибка добавления продажи: {exc}") from exc
    finally:
        conn.close()


@app.delete("/api/sales/{sale_id}")
def delete_sale(sale_id: int):
    conn = get_connection()
    try:
        with conn:
            exists = conn.execute(
                "SELECT id FROM sales WHERE id = ?", (sale_id,)
            ).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Продажа не найдена")
            conn.execute("DELETE FROM sales WHERE id = ?", (sale_id,))
            recalculate_fifo(conn)
        return {"status": "deleted", "id": sale_id}
    finally:
        conn.close()


# ── API: Переключение наборов данных (ТЗ / Демо-бизнес) ──────────────────────

@app.post("/api/dataset/switch")
def switch_dataset(payload: DatasetSwitch):
    conn = get_connection()
    try:
        with conn:
            if payload.dataset == "demo_business":
                seed_demo_business(conn)
            else:
                seed_tz_default(conn)
        return {"status": "ok", "dataset": payload.dataset}
    finally:
        conn.close()


# ── API: Экспорт отчётов (Excel / CSV) ───────────────────────────────────────

@app.get("/api/export/excel")
def export_excel(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
):
    conn = get_connection()
    try:
        content = build_excel_report(conn, date_from, date_to, marketplace)
    finally:
        conn.close()

    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="expim_pnl_fifo_report.xlsx"'
        },
    )


@app.get("/api/export/csv")
def export_csv(
    kind: Literal["operations", "inventory"] = Query(default="operations"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
):
    conn = get_connection()
    try:
        content = build_csv_report(conn, kind, date_from, date_to, marketplace)
    finally:
        conn.close()

    filename = "expim_inventory_fifo.csv" if kind == "inventory" else "expim_operations_fifo.csv"
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── API: Документация (Задания 1 и 3 + SQL для просмотра прямо в SaaS) ───────

@app.get("/api/docs")
def get_docs():
    docs_dir = BASE_DIR / "docs"
    sql_dir = BASE_DIR / "sql"

    def read_safe(path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.exists() else ""

    return {
        "architecture": read_safe(docs_dir / "01_architecture.md"),
        "operations": read_safe(docs_dir / "03_operations.md"),
        "schema_sql": read_safe(sql_dir / "schema.sql"),
        "reporting_sql": read_safe(sql_dir / "reporting_queries.sql"),
    }
