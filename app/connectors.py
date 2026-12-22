"""Read-only интеграции с Ozon Seller API, Wildberries Statistics API и демо-синхронизация.

Ключи API НИКОГДА не сохраняются в БД/файлы и не логируются — используются только в памяти на время запроса.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

import httpx

from app.fifo import recalculate_fifo


class ConnectorError(Exception):
    """Ожидаемая ошибка внешнего API маркетплейса с понятным сообщением."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class NormalizedSaleOp:
    external_id: str
    sale_date: str
    marketplace: str  # 'Ozon' | 'WB'
    external_sku: str
    product_name: str
    quantity: int
    unit_price: float
    commission: float
    logistics: float
    advertising: float
    estimated_unit_cost: float | None = None


def _get_or_create_product(
    conn: sqlite3.Connection,
    marketplace: str,
    external_sku: str,
    product_name: str,
) -> tuple[int, bool]:
    """Ищет внутренний товар по маппингу МП или создаёт новый + маппинг."""
    row = conn.execute(
        """
        SELECT product_id FROM product_marketplace_mappings
        WHERE marketplace = ? AND external_sku = ?
        """,
        (marketplace, external_sku),
    ).fetchone()
    if row:
        return int(row["product_id"]), False

    prefix = "OZ" if marketplace == "Ozon" else "WB"
    internal_sku = f"{prefix}-{external_sku}"
    existing = conn.execute(
        "SELECT id FROM products WHERE internal_sku = ?", (internal_sku,)
    ).fetchone()
    if existing:
        pid = int(existing["id"])
        created = False
    else:
        cur = conn.execute(
            "INSERT INTO products (internal_sku, name, category) VALUES (?, ?, ?)",
            (internal_sku, product_name[:150] or internal_sku, f"Импорт {marketplace}"),
        )
        pid = int(cur.lastrowid)
        created = True

    conn.execute(
        """
        INSERT OR IGNORE INTO product_marketplace_mappings (product_id, marketplace, external_sku, offer_id)
        VALUES (?, ?, ?, ?)
        """,
        (pid, marketplace, external_sku, internal_sku),
    )
    return pid, created


def _available_stock_on_date(conn: sqlite3.Connection, product_id: int, on_date: str) -> int:
    rec = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS q FROM purchase_batches WHERE product_id = ? AND purchase_date <= ?",
        (product_id, on_date),
    ).fetchone()["q"]
    sold = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS q FROM sales WHERE product_id = ? AND status = 'completed' AND sale_date <= ?",
        (product_id, on_date),
    ).fetchone()["q"]
    return int(rec) - int(sold)


def ingest_operations(
    conn: sqlite3.Connection,
    ops: list[NormalizedSaleOp],
    marketplace_label: str,
    auto_seed_opening_stock: bool = True,
    clear_existing: bool = False,
) -> dict[str, Any]:
    """Идемпотентно загружает операции в БД, при необходимости создаёт стартовый остаток и пересчитывает FIFO."""
    imported = 0
    skipped_duplicates = 0
    products_created = 0
    opening_batches_created = 0
    total_revenue = 0.0

    # Сортируем по дате, чтобы проверка остатков и FIFO шли хронологически
    ops_sorted = sorted(ops, key=lambda o: (o.sale_date, o.external_id))

    with conn:
        if clear_existing:
            from app.db import seed_empty_live
            seed_empty_live(conn)
        for op in ops_sorted:
            exists = conn.execute(
                "SELECT id FROM sales WHERE external_id = ?", (op.external_id,)
            ).fetchone()
            if exists:
                skipped_duplicates += 1
                continue

            pid, prod_created = _get_or_create_product(
                conn, op.marketplace, op.external_sku, op.product_name
            )
            if prod_created:
                products_created += 1

            avail = _available_stock_on_date(conn, pid, op.sale_date)
            if avail < op.quantity and auto_seed_opening_stock:
                deficit = op.quantity - max(0, avail)
                est_cost = (
                    op.estimated_unit_cost
                    if op.estimated_unit_cost is not None
                    else round(op.unit_price * 0.45, 2)
                )
                conn.execute(
                    """
                    INSERT INTO purchase_batches (
                        external_id, product_id, purchase_date, supplier, quantity, unit_cost, note
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"opening:{op.external_id}",
                        pid,
                        op.sale_date,
                        f"Авто-остаток ({op.marketplace} API)",
                        deficit,
                        max(0.0, est_cost),
                        "Стартовый остаток по оценочной себестоимости (скорректируйте при необходимости)",
                    ),
                )
                opening_batches_created += 1

            conn.execute(
                """
                INSERT INTO sales (
                    external_id, external_operation_id, sale_date, marketplace, product_id,
                    quantity, unit_price, commission, logistics, advertising, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')
                """,
                (
                    op.external_id,
                    op.external_id,
                    op.sale_date,
                    op.marketplace,
                    pid,
                    op.quantity,
                    round(op.unit_price, 2),
                    round(max(0.0, op.commission), 2),
                    round(max(0.0, op.logistics), 2),
                    round(max(0.0, op.advertising), 2),
                ),
            )
            imported += 1
            total_revenue = round(total_revenue + op.quantity * op.unit_price, 2)

        if imported > 0:
            recalculate_fifo(conn)

    note = ""
    if opening_batches_created > 0:
        note = (
            f"Создано {opening_batches_created} стартовых партий по оценочной себестоимости (~45% от цены продажи), "
            "чтобы FIFO рассчитался сразу. Вы можете указать реальную цену закупки во вкладке «Остатки и партии»."
        )
    elif imported == 0 and skipped_duplicates > 0:
        note = "Все операции из ответа уже есть в базе — дубликаты пропущены (идемпотентная синхронизация)."

    return {
        "status": "ok",
        "marketplace": marketplace_label,
        "imported": imported,
        "skipped_duplicates": skipped_duplicates,
        "products_created": products_created,
        "opening_batches_created": opening_batches_created,
        "total_revenue": total_revenue,
        "note": note,
    }


def sync_ozon(
    conn: sqlite3.Connection,
    client_id: str,
    api_key: str,
    date_from: str,
    date_to: str,
    auto_seed_opening_stock: bool = True,
    clear_existing: bool = False,
) -> dict[str, Any]:
    """Read-only синхронизация финансовых транзакций Ozon Seller API v3."""
    url = "https://api-seller.ozon.ru/v3/finance/transaction/list"
    headers = {
        "Client-Id": client_id.strip(),
        "Api-Key": api_key.strip(),
        "Content-Type": "application/json",
    }

    normalized: list[NormalizedSaleOp] = []
    try:
        with httpx.Client(timeout=15.0) as client:
            for page in range(1, 4):  # до 3 страниц
                payload = {
                    "filter": {
                        "date": {
                            "from": f"{date_from}T00:00:00.000Z",
                            "to": f"{date_to}T23:59:59.999Z",
                        },
                        "transaction_type": "orders",
                    },
                    "page": page,
                    "page_size": 100,
                }
                resp = client.post(url, headers=headers, json=payload)
                if resp.status_code in (401, 403):
                    raise ConnectorError(
                        "Ozon отклонил авторизацию (401/403). Проверьте Client-Id и Api-Key (нужны права на Финансы / Read-Only).",
                        status_code=400,
                    )
                if resp.status_code == 429:
                    raise ConnectorError("Превышен лимит запросов Ozon API (429). Повторите через минуту.", status_code=429)
                if resp.status_code >= 400:
                    raise ConnectorError(
                        f"Ozon API вернул ошибку HTTP {resp.status_code}. Проверьте период (макс. 1 месяц) и параметры.",
                        status_code=502,
                    )

                body = resp.json()
                ops = body.get("result", {}).get("operations", []) or []
                for raw in ops:
                    accruals = float(raw.get("accruals_for_sale") or 0.0)
                    if accruals <= 0:
                        continue
                    op_id = str(raw.get("operation_id") or "")
                    op_date = str(raw.get("operation_date") or date_from)[:10]
                    commission = abs(float(raw.get("sale_commission") or 0.0))
                    logistics = 0.0
                    advertising = 0.0
                    for svc in raw.get("services") or []:
                        svc_name = str(svc.get("name") or "").lower()
                        svc_price = abs(float(svc.get("price") or 0.0))
                        if "promo" in svc_name or "advert" in svc_name or "reklam" in svc_name:
                            advertising += svc_price
                        else:
                            logistics += svc_price

                    items = raw.get("items") or []
                    if not items:
                        items = [{"sku": "OZ-UNKNOWN", "name": raw.get("operation_type_name") or "Товар Ozon"}]
                    qty_total = max(1, len(items))
                    per_item_price = accruals / qty_total
                    for idx, it in enumerate(items):
                        sku = str(it.get("sku") or f"OZ-{idx}")
                        name = str(it.get("name") or f"Товар Ozon {sku}")
                        normalized.append(
                            NormalizedSaleOp(
                                external_id=f"ozon:{op_id}:{sku}:{idx}",
                                sale_date=op_date,
                                marketplace="Ozon",
                                external_sku=sku,
                                product_name=name,
                                quantity=1,
                                unit_price=per_item_price,
                                commission=commission / qty_total,
                                logistics=logistics / qty_total,
                                advertising=advertising / qty_total,
                            )
                        )

                page_count = int(body.get("result", {}).get("page_count") or 1)
                if page >= page_count or not ops:
                    break
    except ConnectorError:
        raise
    except httpx.TimeoutException as exc:
        raise ConnectorError("Таймаут подключения к Ozon API (15 сек). Повторите попытку.", status_code=504) from exc
    except httpx.HTTPError as exc:
        raise ConnectorError(f"Сетевая ошибка при обращении к Ozon API: {exc}", status_code=502) from exc

    return ingest_operations(conn, normalized, "Ozon", auto_seed_opening_stock=auto_seed_opening_stock, clear_existing=clear_existing)


def sync_wb(
    conn: sqlite3.Connection,
    api_token: str,
    date_from: str,
    date_to: str,
    auto_seed_opening_stock: bool = True,
    clear_existing: bool = False,
) -> dict[str, Any]:
    """Read-only синхронизация отчёта реализации Wildberries Statistics API v5."""
    url = "https://statistics-api.wildberries.ru/api/v5/supplier/reportDetailByPeriod"
    headers = {"Authorization": api_token.strip()}
    params = {"dateFrom": date_from, "dateTo": date_to, "limit": 1000}

    normalized: list[NormalizedSaleOp] = []
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(url, headers=headers, params=params)
            if resp.status_code in (401, 403):
                raise ConnectorError(
                    "Wildberries отклонил токен (401/403). Нужен read-only токен категории «Статистика».",
                    status_code=400,
                )
            if resp.status_code == 429:
                raise ConnectorError("Превышен лимит запросов Wildberries API (429). Подождите 1 минуту.", status_code=429)
            if resp.status_code >= 400:
                raise ConnectorError(
                    f"Wildberries API вернул ошибку HTTP {resp.status_code}. Проверьте даты периода.",
                    status_code=502,
                )

            rows = resp.json() if resp.content else []
            if not isinstance(rows, list):
                rows = []

            for r in rows:
                if str(r.get("doc_type_name") or "").strip().lower() != "продажа":
                    continue
                rrd_id = r.get("rrd_id")
                if rrd_id is None:
                    continue
                qty = max(1, int(r.get("quantity") or 1))
                retail = float(r.get("retail_amount") or r.get("retail_price_withdisc_rub") or 0.0)
                if retail <= 0:
                    continue
                commission = abs(float(r.get("ppvz_sales_commission") or 0.0))
                if commission == 0.0 and r.get("ppvz_for_pay"):
                    commission = max(0.0, retail - float(r.get("ppvz_for_pay") or 0.0))
                logistics = abs(float(r.get("delivery_rub") or 0.0))
                sale_dt = str(r.get("sale_dt") or r.get("rr_dt") or date_from)[:10]
                nm_id = str(r.get("nm_id") or "WB-UNKNOWN")
                sa_name = str(r.get("sa_name") or r.get("subject_name") or f"Товар WB {nm_id}")

                normalized.append(
                    NormalizedSaleOp(
                        external_id=f"wb:{rrd_id}",
                        sale_date=sale_dt,
                        marketplace="WB",
                        external_sku=nm_id,
                        product_name=sa_name,
                        quantity=qty,
                        unit_price=retail / qty,
                        commission=commission,
                        logistics=logistics,
                        advertising=0.0,
                    )
                )
    except ConnectorError:
        raise
    except httpx.TimeoutException as exc:
        raise ConnectorError("Таймаут подключения к Wildberries API (15 сек). Повторите попытку.", status_code=504) from exc
    except httpx.HTTPError as exc:
        raise ConnectorError(f"Сетевая ошибка при обращении к Wildberries API: {exc}", status_code=502) from exc

    return ingest_operations(conn, normalized, "WB", auto_seed_opening_stock=auto_seed_opening_stock, clear_existing=clear_existing)


def sync_demo_pipeline(conn: sqlite3.Connection) -> dict[str, Any]:
    """Симуляция реального идемпотентного синка Ozon + WB без API-ключей."""
    demo_ops = [
        NormalizedSaleOp(
            external_id="demo-api:ozon:900101",
            sale_date="2026-12-08",
            marketplace="Ozon",
            external_sku="OZ-1002",
            product_name="Товар Б",
            quantity=1,
            unit_price=1250.0,
            commission=125.0,
            logistics=65.0,
            advertising=45.0,
        ),
        NormalizedSaleOp(
            external_id="demo-api:wb:800201",
            sale_date="2026-12-08",
            marketplace="WB",
            external_sku="WB-9001",
            product_name="Товар А",
            quantity=1,
            unit_price=1550.0,
            commission=186.0,
            logistics=60.0,
            advertising=90.0,
        ),
        NormalizedSaleOp(
            external_id="demo-api:ozon:900102",
            sale_date="2026-12-09",
            marketplace="Ozon",
            external_sku="OZ-7701",
            product_name="Умная розетка Wi-Fi (из API Ozon)",
            quantity=2,
            unit_price=1490.0,
            commission=357.6,
            logistics=140.0,
            advertising=180.0,
            estimated_unit_cost=650.0,
        ),
        NormalizedSaleOp(
            external_id="demo-api:wb:800202",
            sale_date="2026-12-09",
            marketplace="WB",
            external_sku="WB-7702",
            product_name="Органайзер кабелей (из API WB)",
            quantity=3,
            unit_price=890.0,
            commission=400.5,
            logistics=180.0,
            advertising=150.0,
            estimated_unit_cost=340.0,
        ),
    ]
    return ingest_operations(conn, demo_ops, "Ozon + WB (Демо-синк)", auto_seed_opening_stock=True)
