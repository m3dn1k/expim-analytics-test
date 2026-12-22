"""FastAPI приложение EXPIM Analytics v2.0 (изолированные сессии, Ozon/WB read-only API, УСН, FIFO)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.connectors import ConnectorError, sync_demo_pipeline, sync_ozon, sync_wb
from app.db import (
    seed_empty_live,
    BASE_DIR,
    SESSION_TTL_SECONDS,
    cleanup_expired_sessions,
    ensure_initialized,
    generate_session_id,
    get_connection,
    is_valid_session_id,
    seed_demo_business,
    seed_tz_default,
    wipe_session_db,
)
from app.exports import build_csv_report, build_excel_report
from app.fifo import InsufficientStockError, recalculate_fifo
from app.reporting import build_dashboard_report

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE_NAME = "expim_session"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.environ.get("EXPIM_DB_PATH"):
        ensure_initialized()
    else:
        cleanup_expired_sessions(force=True)
    yield


app = FastAPI(
    title="EXPIM Analytics",
    description="Прототип внутренней системы управленческой аналитики (FIFO, Ozon/WB, P&L, v2.0)",
    version="2.0.0",
    lifespan=lifespan,
)


def _is_https(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )


def _set_session_cookie(response: Response, request: Request, session_id: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )


@app.middleware("http")
async def session_and_security_middleware(request: Request, call_next):
    """Изолирует БД per-session через HttpOnly cookie + выставляет защитные заголовки."""
    use_sessions = not bool(os.environ.get("EXPIM_DB_PATH"))
    session_id: str | None = None
    needs_cookie = False

    if use_sessions:
        raw_sid = request.cookies.get(SESSION_COOKIE_NAME)
        if is_valid_session_id(raw_sid):
            session_id = raw_sid
        else:
            session_id = generate_session_id()
            needs_cookie = True
            cleanup_expired_sessions()
        ensure_initialized(session_id=session_id)

    request.state.session_id = session_id
    request.state.new_session_id = None

    response: Response = await call_next(request)

    # Защитные заголовки (запрет индексации и кэширования API)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"

    if use_sessions:
        override_sid = getattr(request.state, "new_session_id", None)
        if override_sid:
            _set_session_cookie(response, request, override_sid)
        elif needs_cookie and session_id:
            _set_session_cookie(response, request, session_id)

    return response


def _should_clear(conn, flag: bool) -> bool:
    if not flag:
        return False
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'dataset'").fetchone()
    return (row["value"] if row else "tz_default") in ("tz_default", "demo_business")


def _conn_for(request: Request):
    return get_connection(session_id=getattr(request.state, "session_id", None))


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
    dataset: Literal["tz_default", "demo_business", "empty_live"]


class OzonSyncRequest(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=64)
    api_key: str = Field(..., min_length=1, max_length=256)
    date_from: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    auto_seed_opening_stock: bool = True
    clear_demo_before_sync: bool = True


class WbSyncRequest(BaseModel):
    api_token: str = Field(..., min_length=1, max_length=2048)
    date_from: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    auto_seed_opening_stock: bool = True
    clear_demo_before_sync: bool = True


# ── Веб-интерфейс ────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def serve_index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=index_path.read_text(encoding="utf-8"))


# ── API: Health, Session & Dashboard ─────────────────────────────────────────

@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "expim-analytics", "version": "2.0.0"}


@app.post("/api/session/wipe")
def wipe_session(request: Request):
    """Физически удаляет изолированную БД текущей сессии и создаёт чистую."""
    old_sid = getattr(request.state, "session_id", None)
    if os.environ.get("EXPIM_DB_PATH"):
        conn = _conn_for(request)
        try:
            with conn:
                seed_tz_default(conn)
        finally:
            conn.close()
        return {"status": "wiped", "message": "Данные сброшены к чистому состоянию ТЗ."}

    wipe_session_db(old_sid)
    new_sid = generate_session_id()
    ensure_initialized(session_id=new_sid)
    request.state.session_id = new_sid
    request.state.new_session_id = new_sid
    return {
        "status": "wiped",
        "message": "Изолированная сессия полностью очищена, старая БД удалена с диска.",
    }


@app.get("/api/dashboard")
def get_dashboard(
    request: Request,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
    tax_regime: Literal["none", "usn6", "usn15"] = Query(default="none"),
):
    conn = _conn_for(request)
    try:
        return build_dashboard_report(
            conn,
            date_from=date_from,
            date_to=date_to,
            marketplace=marketplace,
            tax_regime=tax_regime,
        )
    finally:
        conn.close()


# ── API: Интеграции Ozon / WB (Read-Only, ключи не сохраняются) ──────────────

@app.post("/api/integrations/ozon/sync")
def integrations_ozon_sync(request: Request, payload: OzonSyncRequest):
    conn = _conn_for(request)
    try:
        return sync_ozon(
            conn,
            client_id=payload.client_id,
            api_key=payload.api_key,
            date_from=payload.date_from,
            date_to=payload.date_to,
            auto_seed_opening_stock=payload.auto_seed_opening_stock,
            clear_existing=_should_clear(conn, payload.clear_demo_before_sync),
        )
    except ConnectorError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except InsufficientStockError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@app.post("/api/integrations/wb/sync")
def integrations_wb_sync(request: Request, payload: WbSyncRequest):
    conn = _conn_for(request)
    try:
        return sync_wb(
            conn,
            api_token=payload.api_token,
            date_from=payload.date_from,
            date_to=payload.date_to,
            auto_seed_opening_stock=payload.auto_seed_opening_stock,
            clear_existing=_should_clear(conn, payload.clear_demo_before_sync),
        )
    except ConnectorError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except InsufficientStockError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@app.post("/api/integrations/demo-sync")
def integrations_demo_sync(request: Request):
    conn = _conn_for(request)
    try:
        return sync_demo_pipeline(conn)
    except InsufficientStockError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


# ── API: Товары, Поступления, Продажи ────────────────────────────────────────

@app.get("/api/products")
def list_products(request: Request):
    conn = _conn_for(request)
    try:
        rows = conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/products", status_code=201)
def create_product(request: Request, payload: ProductCreate):
    conn = _conn_for(request)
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
def create_purchase(request: Request, payload: PurchaseCreate):
    conn = _conn_for(request)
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
def delete_purchase(request: Request, batch_id: int):
    conn = _conn_for(request)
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
def create_sale(request: Request, payload: SaleCreate):
    conn = _conn_for(request)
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
def delete_sale(request: Request, sale_id: int):
    conn = _conn_for(request)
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
def switch_dataset(request: Request, payload: DatasetSwitch):
    conn = _conn_for(request)
    try:
        with conn:
            if payload.dataset == "demo_business":
                seed_demo_business(conn)
            elif payload.dataset == "empty_live":
                seed_empty_live(conn)
            else:
                seed_tz_default(conn)
        return {"status": "ok", "dataset": payload.dataset}
    finally:
        conn.close()


# ── API: Экспорт отчётов (Excel / CSV) ───────────────────────────────────────

@app.get("/api/export/excel")
def export_excel(
    request: Request,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
    tax_regime: Literal["none", "usn6", "usn15"] = Query(default="none"),
):
    conn = _conn_for(request)
    try:
        content = build_excel_report(conn, date_from, date_to, marketplace, tax_regime=tax_regime)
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
    request: Request,
    kind: Literal["operations", "inventory"] = Query(default="operations"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    marketplace: str | None = Query(default=None),
):
    conn = _conn_for(request)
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


# ── API: Документация ────────────────────────────────────────────────────────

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
