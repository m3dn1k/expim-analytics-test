"""Детерминированный движок расчёта себестоимости по методу FIFO."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass


class InsufficientStockError(ValueError):
    """Возникает при попытке продать больше, чем есть в наличии на дату продажи."""


@dataclass
class BatchState:
    batch_id: int
    purchase_date: str
    unit_cost: float
    remaining_qty: int


def recalculate_fifo(conn: sqlite3.Connection) -> int:
    """Полностью пересчитывает таблицу sale_fifo_allocations в хронологическом порядке.

    Гарантирует:
    - списание строго по FIFO (сначала самые ранние партии);
    - учёт даты поступления (продажа может списывать только партии с purchase_date <= sale_date);
    - корректный пересчёт при добавлении/удалении поступлений задним числом;
    - откат транзакции (через исключение) при нехватке остатка.

    Возвращает количество созданных записей аллокаций.
    """
    conn.execute("DELETE FROM sale_fifo_allocations")

    product_names: dict[int, str] = {
        row["id"]: row["name"]
        for row in conn.execute("SELECT id, name FROM products").fetchall()
    }

    batches_by_product: dict[int, list[BatchState]] = defaultdict(list)
    batch_rows = conn.execute(
        """
        SELECT id, product_id, purchase_date, quantity, unit_cost
        FROM purchase_batches
        ORDER BY purchase_date ASC, id ASC
        """
    ).fetchall()

    for row in batch_rows:
        batches_by_product[row["product_id"]].append(
            BatchState(
                batch_id=row["id"],
                purchase_date=row["purchase_date"],
                unit_cost=float(row["unit_cost"]),
                remaining_qty=int(row["quantity"]),
            )
        )

    sales_rows = conn.execute(
        """
        SELECT id, product_id, sale_date, quantity
        FROM sales
        WHERE status = 'completed'
        ORDER BY sale_date ASC, id ASC
        """
    ).fetchall()

    allocations_to_insert: list[tuple[int, int, int, float, float]] = []

    for sale in sales_rows:
        sale_id = int(sale["id"])
        product_id = int(sale["product_id"])
        sale_date = str(sale["sale_date"])
        needed = int(sale["quantity"])

        available_batches = batches_by_product.get(product_id, [])
        for batch in available_batches:
            if needed <= 0:
                break
            if batch.remaining_qty <= 0:
                continue
            if batch.purchase_date > sale_date:
                # Партии отсортированы по дате: дальнейшие ещё позже
                break

            take = min(needed, batch.remaining_qty)
            total_cost = round(take * batch.unit_cost, 2)
            allocations_to_insert.append(
                (sale_id, batch.batch_id, take, batch.unit_cost, total_cost)
            )
            batch.remaining_qty -= take
            needed -= take

        if needed > 0:
            pname = product_names.get(product_id, f"ID {product_id}")
            raise InsufficientStockError(
                f"Недостаточно остатка по товару «{pname}» на дату {sale_date}: "
                f"не хватает {needed} шт. (проверьте даты и объём поступлений)."
            )

    conn.executemany(
        """
        INSERT INTO sale_fifo_allocations (sale_id, batch_id, quantity, unit_cost, total_cost)
        VALUES (?, ?, ?, ?, ?)
        """,
        allocations_to_insert,
    )
    return len(allocations_to_insert)
