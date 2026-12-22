-- ============================================================================
-- Боевые SQL-запросы управленческой отчётности EXPIM Analytics
-- Используются напрямую в app/reporting.py
-- ============================================================================

-- name: pnl_by_product_marketplace
-- 1. Управленческий P&L в разрезе товаров и маркетплейсов за выбранный период
WITH sale_cogs AS (
    SELECT
        sale_id,
        ROUND(SUM(total_cost), 2) AS fifo_cogs
    FROM sale_fifo_allocations
    GROUP BY sale_id
)
SELECT
    p.id AS product_id,
    p.internal_sku,
    p.name AS product_name,
    p.category,
    s.marketplace,
    COUNT(s.id) AS orders_count,
    SUM(s.quantity) AS units_sold,
    ROUND(SUM(s.quantity * s.unit_price), 2) AS revenue,
    ROUND(SUM(COALESCE(sc.fifo_cogs, 0)), 2) AS cogs,
    ROUND(SUM(s.commission), 2) AS commission,
    ROUND(SUM(s.logistics), 2) AS logistics,
    ROUND(SUM(s.advertising), 2) AS advertising,
    ROUND(SUM(s.commission + s.logistics + s.advertising), 2) AS total_expenses,
    ROUND(
        SUM(s.quantity * s.unit_price)
        - SUM(COALESCE(sc.fifo_cogs, 0))
        - SUM(s.commission + s.logistics + s.advertising),
        2
    ) AS profit,
    CASE
        WHEN SUM(s.quantity * s.unit_price) > 0 THEN
            ROUND(
                (
                    SUM(s.quantity * s.unit_price)
                    - SUM(COALESCE(sc.fifo_cogs, 0))
                    - SUM(s.commission + s.logistics + s.advertising)
                ) * 100.0 / SUM(s.quantity * s.unit_price),
                2
            )
        ELSE 0.0
    END AS margin_pct
FROM sales s
JOIN products p ON p.id = s.product_id
LEFT JOIN sale_cogs sc ON sc.sale_id = s.id
WHERE s.status = 'completed'
  AND (:date_from IS NULL OR s.sale_date >= :date_from)
  AND (:date_to IS NULL OR s.sale_date <= :date_to)
  AND (:marketplace IS NULL OR s.marketplace = :marketplace)
GROUP BY p.id, p.internal_sku, p.name, p.category, s.marketplace
ORDER BY profit DESC, revenue DESC;

-- name: inventory_fifo_batches
-- 2. Ведомость товарных остатков в разрезе закупочных партий (оценка по FIFO)
WITH batch_used AS (
    SELECT
        batch_id,
        SUM(quantity) AS allocated_qty,
        ROUND(SUM(total_cost), 2) AS allocated_cost
    FROM sale_fifo_allocations
    GROUP BY batch_id
)
SELECT
    pb.id AS batch_id,
    pb.purchase_date,
    p.id AS product_id,
    p.internal_sku,
    p.name AS product_name,
    p.category,
    pb.supplier,
    pb.quantity AS received_qty,
    COALESCE(bu.allocated_qty, 0) AS allocated_qty,
    (pb.quantity - COALESCE(bu.allocated_qty, 0)) AS remaining_qty,
    ROUND(pb.unit_cost, 2) AS unit_cost,
    ROUND(pb.quantity * pb.unit_cost, 2) AS received_value,
    ROUND((pb.quantity - COALESCE(bu.allocated_qty, 0)) * pb.unit_cost, 2) AS remaining_value,
    pb.note
FROM purchase_batches pb
JOIN products p ON p.id = pb.product_id
LEFT JOIN batch_used bu ON bu.batch_id = pb.id
ORDER BY p.internal_sku ASC, pb.purchase_date ASC, pb.id ASC;

-- name: sales_with_fifo_detail
-- 3. Детализированный реестр продаж с расчётом FIFO-себестоимости и прибыли по каждой операции
WITH sale_cogs AS (
    SELECT
        a.sale_id,
        ROUND(SUM(a.total_cost), 2) AS fifo_cogs,
        GROUP_CONCAT(
            a.quantity || ' шт × ' || CAST(ROUND(a.unit_cost, 2) AS TEXT) || ' ₽ (' || pb.purchase_date || ')',
            ' + '
        ) AS fifo_breakdown
    FROM sale_fifo_allocations a
    JOIN purchase_batches pb ON pb.id = a.batch_id
    GROUP BY a.sale_id
)
SELECT
    s.id AS sale_id,
    s.sale_date,
    s.marketplace,
    p.id AS product_id,
    p.internal_sku,
    p.name AS product_name,
    s.quantity,
    ROUND(s.unit_price, 2) AS unit_price,
    ROUND(s.quantity * s.unit_price, 2) AS revenue,
    COALESCE(sc.fifo_cogs, 0) AS cogs,
    ROUND(s.commission, 2) AS commission,
    ROUND(s.logistics, 2) AS logistics,
    ROUND(s.advertising, 2) AS advertising,
    ROUND(s.commission + s.logistics + s.advertising, 2) AS total_expenses,
    ROUND(
        (s.quantity * s.unit_price)
        - COALESCE(sc.fifo_cogs, 0)
        - (s.commission + s.logistics + s.advertising),
        2
    ) AS profit,
    CASE
        WHEN (s.quantity * s.unit_price) > 0 THEN
            ROUND(
                (
                    (s.quantity * s.unit_price)
                    - COALESCE(sc.fifo_cogs, 0)
                    - (s.commission + s.logistics + s.advertising)
                ) * 100.0 / (s.quantity * s.unit_price),
                2
            )
        ELSE 0.0
    END AS margin_pct,
    COALESCE(sc.fifo_breakdown, '') AS fifo_breakdown
FROM sales s
JOIN products p ON p.id = s.product_id
LEFT JOIN sale_cogs sc ON sc.sale_id = s.id
WHERE s.status = 'completed'
  AND (:date_from IS NULL OR s.sale_date >= :date_from)
  AND (:date_to IS NULL OR s.sale_date <= :date_to)
  AND (:marketplace IS NULL OR s.marketplace = :marketplace)
ORDER BY s.sale_date DESC, s.id DESC;
