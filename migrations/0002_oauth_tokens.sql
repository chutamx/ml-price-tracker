-- Tokens OAuth de integraciones externas (Mercado Libre). Una fila por proveedor.
-- El refresh token de Mercado Libre es de un solo uso: cada renovación lo reemplaza.
CREATE TABLE IF NOT EXISTS oauth_tokens (
    provider TEXT PRIMARY KEY,
    access_token TEXT NOT NULL,
    refresh_token TEXT,
    expires_at TEXT NOT NULL,
    user_id TEXT,
    nickname TEXT,
    updated_at TEXT NOT NULL
);
