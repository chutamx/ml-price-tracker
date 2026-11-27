-- Esquema inicial. Lo aplica `wrangler d1 migrations apply` en Cloudflare D1
-- y SQLiteBackend.init() en local (fuente única de verdad del esquema).
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    currency TEXT DEFAULT 'MXN',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    price REAL NOT NULL,
    original_price REAL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_prod_date
    ON price_history(product_id, recorded_at);
