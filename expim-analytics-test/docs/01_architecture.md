# Задание №1. Архитектура системы и структура данных

## 1. Общая модульная архитектура

Чтобы система могла поэтапно расти от управленческой аналитики до полноценной ERP-платформы (закупки, склад, финансы, автоматизация, ИИ-агенты) **без переделки ядра**, закладывается принцип **модульного монолита с разделением на слои Raw / Core / Projections (Marts)** и событийной шиной внутри ядра.

```mermaid
flowchart TB
    subgraph EXT["Внешние источники"]
        OZ["Ozon Seller API"]
        WB["Wildberries API"]
        IMP["Закупки / Импорт / ВЭД<br/>(ГТД, фрахт, инвойсы)"]
    end

    subgraph ING["Слой интеграций (Connectors)"]
        C_OZ["Ozon Adapter<br/>(Retry, RateLimit, Watermark)"]
        C_WB["WB Adapter<br/>(Retry, RateLimit, Watermark)"]
        RAW[("Raw Staging JSONB<br/>сырые ответы API + hash")]
    end

    subgraph CORE["Единое ядро данных (PostgreSQL)"]
        MDM["Мастер-данные<br/>products + marketplace_mappings"]
        LEDGER["Операционный контур<br/>purchase_batches, sales, returns, expenses"]
        FIFO["Детерминированный FIFO-движок<br/>sale_fifo_allocations (пересчёт с точки изменений)"]
        BUS[["Внутренняя шина событий<br/>(Outbox / Event Bus)"]]
    end

    subgraph MARTS["Аналитический слой (Витрины)"]
        MV["Материализованные витрины<br/>daily_pnl_mart, inventory_snapshot"]
        EXPORT["Сервис отчётов<br/>Excel P&L, CSV, PDF"]
    end

    subgraph MODULES["Подключаемые модули без переработки ядра"]
        UI["SaaS Веб-дашборд собственника"]
        WMS["Модуль Склад / WMS"]
        FIN["Модуль Финансы / ДДС / Налоги"]
        AI["ИИ-агенты и ассистенты<br/>(алерты, прогноз остатков, чат по P&L)"]
    end

    OZ --> C_OZ --> RAW
    WB --> C_WB --> RAW
    IMP --> LEDGER
    RAW -->|"Нормализация + Идемпотентный Upsert"| LEDGER
    MDM --> LEDGER
    LEDGER --> FIFO
    FIFO --> MV
    LEDGER --> BUS
    MV --> UI
    MV --> EXPORT
    BUS -.-> WMS
    BUS -.-> FIN
    MV -.-> AI
    BUS -.-> AI
```

---

## 2. Основные сущности и структура БД (ER-диаграмма)

Ключевой принцип: **внутренний каталог товаров (`products`) полностью отделён от идентификаторов площадок** (`product_marketplace_mappings`), а **FIFO-аллокации (`sale_fifo_allocations`) являются производной детерминированной проекцией**, которую всегда можно безопасно пересчитать при ретро-обновлении данных маркетплейса.

```mermaid
erDiagram
    PRODUCTS ||--o{ PRODUCT_MARKETPLACE_MAPPINGS : "маппинг SKU"
    PRODUCTS ||--o{ PURCHASE_BATCHES : "закупается партиями"
    PRODUCTS ||--o{ SALES : "продаётся на МП"
    PRODUCTS ||--o{ FINANCIAL_EXPENSES : "несёт расходы"
    SALES ||--o{ SALE_FIFO_ALLOCATIONS : "списывает по FIFO"
    PURCHASE_BATCHES ||--o{ SALE_FIFO_ALLOCATIONS : "источник партии"
    SALES ||--o{ RETURNS : "возвраты"

    PRODUCTS {
        int id PK
        string internal_sku UK
        string name
        string category
    }
    PRODUCT_MARKETPLACE_MAPPINGS {
        int id PK
        int product_id FK
        string marketplace
        string external_sku UK
        string offer_id
        string barcode
    }
    PURCHASE_BATCHES {
        int id PK
        int product_id FK
        date purchase_date
        string supplier
        int quantity
        numeric unit_cost
    }
    SALES {
        int id PK
        string external_operation_id UK
        date sale_date
        string marketplace
        int product_id FK
        int quantity
        numeric unit_price
        numeric commission
        numeric logistics
        numeric advertising
        string status
    }
    SALE_FIFO_ALLOCATIONS {
        int id PK
        int sale_id FK
        int batch_id FK
        int quantity
        numeric unit_cost
        numeric total_cost
    }
    RETURNS {
        int id PK
        int sale_id FK
        date return_date
        int quantity
        bool restockable
        numeric reverse_logistics
    }
    FINANCIAL_EXPENSES {
        int id PK
        string external_operation_id UK
        date expense_date
        string marketplace
        int product_id FK
        string expense_type
        numeric amount
    }
```

> Полный SQL DDL с индексами, ограничениями целостности и комментариями вынесен в файл `sql/schema.sql`.

---

## 3. Как связаны поступления, товары, продажи и финансы

1. **Маппинг разных ID на Ozon и WB:**
   - Внутри системы каждый товар имеет один `products.id` и `internal_sku` (например, `EXP-A`).
   - Таблица `product_marketplace_mappings` хранит связку `(marketplace, external_sku) -> product_id` (например, `Ozon: OZ-1001` и `WB: WB-9001` ведут к `EXP-A`).
   - При загрузке продаж из API коннектор резолвит внешний идентификатор в `product_id`. Если пришёл неизвестный SKU — запись попадает в карантин/очередь разбора, не ломая загрузку остальных данных.

2. **Связь партий и продаж через FIFO (`sale_fifo_allocations`):**
   - Каждая закупка создаёт партию `purchase_batches` с датой `purchase_date` и ценой закупки `unit_cost` (в бою — полная `landed_cost`: товар + доставка + таможня).
   - При расчёте FIFO продажи сортируются хронологически `(sale_date, id)`, партии — по `(purchase_date, id)`. Продажа списывает доступный остаток из самых ранних партий с `purchase_date <= sale_date`.
   - Результат сохраняется в `sale_fifo_allocations (sale_id, batch_id, quantity, unit_cost, total_cost)`. Благодаря этому **одна продажа может списаться сразу из 2–3 партий по разным ценам**, и собственник в 1 клик видит точную формулу расчёта.

3. **Ретро-обновления маркетплейсов и возвраты:**
   - Маркетплейсы регулярно пересчитывают комиссии, логистику, штрафы и возвраты за прошлые 7–30 дней.
   - При ретро-изменении обновляется первичная запись (или добавляется корректирующая проводка с `source_hash`), и запускается **инкрементальный пересчёт FIFO только по затронутому `product_id`** начиная с даты самой ранней изменённой операции.
   - Возвраты в таблице `returns` имеют флаг `restockable`: годный товар возвращается в остаток (или создаёт возвратную партию по себестоимости исходной аллокации), а брак списывается в убыток.

---

## 4. Организация интеграции с API Ozon и Wildberries

- **Паттерн «Коннектор → Raw Staging → Нормализация»:**
  - Для каждой площадки пишется отдельный адаптер (`OzonAdapter`, `WBAdapter`), реализующий единый интерфейс `MarketplaceConnector`.
  - Сырые JSON-ответы сначала сохраняются в `raw_api_events` с метаданными (`fetched_at`, `period`, `payload_hash`). Это позволяет перепарсить данные без повторного похода в API при смене бизнес-логики.
- **Идемпотентность:** каждая операция имеет уникальный ключ `(marketplace, external_operation_id)` — повторная загрузка делает `ON CONFLICT DO UPDATE` только при изменении `payload_hash`.
- **Ограничения API:** используются токен-бакеты (rate-limiter под лимиты Ozon/WB), экспоненциальный backoff на `429/5xx`, а загрузка идёт скользящим окном (последние 14–30 дней + финальный отчёт реализации).

---

## 5. Подключение новых модулей без переработки ядра

1. **Единый источник правды (Single Source of Truth):** все будущие модули читают `products`, `purchase_batches` и витрины из единого ядра, не дублируя справочники.
2. **Паттерн Transactional Outbox / Event Bus:** при изменении данных ядро публикует доменные события (`BatchReceived`, `SaleSynced`, `StockBelowThreshold`, `FifoRecalculated`).
   - **Модуль «Склад / Закупки»** подписывается на `StockBelowThreshold` и автоматически формирует черновик заказа поставщику.
   - **Модуль «Финансы / Налоги»** читает витрину P&L и добавляет сверху налоги (УСН/НДС), ФОТ и ДДС (календарь выплат МП).
   - **ИИ-агенты** подключаются поверх read-only API / SQL-витрин и событий: формируют утренние дайджесты собственнику в Telegram, находят аномалии по ДРР/логистике и отвечают на вопросы вида *«Почему просела маржа по товару X на WB за последнюю неделю?»* со ссылками на конкретные операции.

---

## 6. Обоснование выбора стека для прототипа и продакшена

- **Прототип:** `Python + FastAPI + SQLite + чистый HTML/Tailwind/Chart.js + openpyxl` — запуск за 10 секунд без сборки, реальный SQL, мгновенный пересчёт FIFO, экспорт в Excel/CSV и минимальный порог входа для проверки.
- **Production-переход:** замена строки подключения SQLite на **PostgreSQL 15+** (схема в `sql/schema.sql` уже совместима), добавление **Celery / Temporal** для фоновых синк-джобов Ozon/WB и **Redis** для кэша дашбордов. Ядро бизнес-логики переписывать не потребуется.