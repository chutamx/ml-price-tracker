-- "state" del OAuth de Mercado Libre: token anti-CSRF de un solo uso guardado en el
-- servidor. Así el callback funciona aunque llegue a otro navegador (p. ej. el navegador
-- interno de la app de Mercado Libre en Android), donde no existe la cookie original.
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
