-- ============================================================================
-- EXPIM Analytics — Схема базы данных управленческого и товарного учёта (FIFO)
-- Совместима с PostgreSQL 15+ (production) и SQLite 3 (локальный прототип)
-- ============================================================================

-- 1. Мастер-справочник внутренних товаров (Single Source of Truth)
CREATE TABLE IF NOT EXISTS products (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    internal_sku    TEXT NOT NULL UNIQUE,          -- Внутренний артикул (например, EXP-A)
    name            TEXT NOT NULL,                 -- Название товара
    category        TEXT NOT NULL DEFAULT 'Общая', -- Категория
    unit            TEXT NOT NULL DEFAULT 'шт',    -- Единица измерения
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 2. Маппинг внутренних товаров на идентификаторы маркетплейсов (Ozon / WB)
-- Один внутренний товар может иметь разные SKU/nmID/barcodes на разных площадках
CREATE TABLE IF NOT EXISTS product_marketplace_mappings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    marketplace     TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'WB')),
    external_sku    TEXT NOT NULL,                 -- Ozon SKU / WB nmID
    offer_id        TEXT,                          -- Артикул продавца на МП
    barcode         TEXT,                          -- Штрихкод
    UNIQUE (marketplace, external_sku)
);

-- 3. Партии закупок и поступлений товаров (основа для расчёта FIFO)
CREATE TABLE IF NOT EXISTS purchase_batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    purchase_date   TEXT NOT NULL,                 -- YYYY-MM-DD (дата оприходования на склад)
    supplier        TEXT NOT NULL DEFAULT 'Поставщик',
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    unit_cost       REAL NOT NULL CHECK (unit_cost >= 0), -- Себестоимость ед. (в т.ч. landed cost)
    note            TEXT DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 4. Продажи на маркетплейсах (с привязанными расходами для прототипа)
CREATE TABLE IF NOT EXISTS sales (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    external_operation_id   TEXT UNIQUE,           -- Идемпотентный ключ операции из API МП
    sale_date               TEXT NOT NULL,         -- YYYY-MM-DD
    marketplace             TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'WB')),
    product_id              INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    quantity                INTEGER NOT NULL CHECK (quantity > 0),
    unit_price              REAL NOT NULL CHECK (unit_price >= 0),
    commission              REAL NOT NULL DEFAULT 0 CHECK (commission >= 0),
    logistics               REAL NOT NULL DEFAULT 0 CHECK (logistics >= 0),
    advertising             REAL NOT NULL DEFAULT 0 CHECK (advertising >= 0),
    status                  TEXT NOT NULL DEFAULT 'completed', -- completed / returned / cancelled
    created_at              TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 5. Детализация списания себестоимости по партиям (FIFO-аллокации)
-- Полностью детерминированная проекция: пересчитывается при ретро-изменениях
CREATE TABLE IF NOT EXISTS sale_fifo_allocations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id         INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    batch_id        INTEGER NOT NULL REFERENCES purchase_batches(id) ON DELETE RESTRICT,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    unit_cost       REAL NOT NULL CHECK (unit_cost >= 0),
    total_cost      REAL NOT NULL CHECK (total_cost >= 0)
);

-- 6. Возвраты покупателей (задел для боевой системы: возврат на сток или списание в брак)
CREATE TABLE IF NOT EXISTS returns (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id         INTEGER NOT NULL REFERENCES sales(id) ON DELETE RESTRICT,
    return_date     TEXT NOT NULL,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    restockable     INTEGER NOT NULL DEFAULT 1,    -- 1 = вернуть в партию, 0 = брак/утилизация
    reverse_logistics REAL NOT NULL DEFAULT 0,
    reason          TEXT DEFAULT ''
);

-- 7. Прочие финансовые операции МП (хранение, штрафы, приемка, кросс-докинг)
CREATE TABLE IF NOT EXISTS financial_expenses (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    external_operation_id   TEXT UNIQUE,
    expense_date            TEXT NOT NULL,
    marketplace             TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'WB')),
    product_id              INTEGER REFERENCES products(id) ON DELETE SET NULL,
    expense_type            TEXT NOT NULL,         -- storage / penalty / ads_campaign / other
    amount                  REAL NOT NULL,
    description             TEXT DEFAULT ''
);

-- 8. Метаданные приложения и журнал синхронизаций (watermarks / полнота данных)
CREATE TABLE IF NOT EXISTS app_meta (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    marketplace     TEXT NOT NULL,
    started_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at     TEXT,
    period_from     TEXT NOT NULL,
    period_to       TEXT NOT NULL,
    records_fetched INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'running',
    error_message   TEXT
);

-- Индексы для быстрого пересчёта FIFO и аналитических отчётов
CREATE INDEX IF NOT EXISTS idx_batches_product_date ON purchase_batches(product_id, purchase_date, id);
CREATE INDEX IF NOT EXISTS idx_sales_date_mp ON sales(sale_date, marketplace);
CREATE INDEX IF NOT EXISTS idx_sales_product_date ON sales(product_id, sale_date, id);
CREATE INDEX IF NOT EXISTS idx_alloc_sale ON sale_fifo_allocations(sale_id);
CREATE INDEX IF NOT EXISTS idx_alloc_batch ON sale_fifo_allocations(batch_id);
