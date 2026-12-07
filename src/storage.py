"""Persistencia de series de tiempo con dos backends intercambiables.

- ``SQLiteBackend``: archivo SQLite local (uvicorn / desarrollo / tests).
- ``D1Backend``: Cloudflare D1, a través del binding ``env.DB`` del Worker.

Ambos exponen la misma interfaz async mínima (``execute``, ``fetch_all``, ``batch``) y
``Storage`` implementa encima las operaciones de negocio, así que el SQL vive en un solo lugar.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

Statement = tuple[str, tuple[Any, ...]]


class Backend(Protocol):
    async def init(self) -> None: ...
    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int: ...
    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]: ...
    async def batch(self, statements: list[Statement]) -> None: ...


class SQLiteBackend:
    """SQLite local. Las llamadas son síncronas pero muy rápidas para este volumen."""

    def __init__(self, path: str) -> None:
        self.path = path

    def _connect(self) -> Any:
        import sqlite3  # import perezoso: Pyodide (Workers) no trae sqlite3 por defecto

        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    async def init(self) -> None:
        with closing(self._connect()) as conn, conn:
            for migration in sorted(MIGRATIONS_DIR.glob("*.sql")):
                conn.executescript(migration.read_text(encoding="utf-8"))

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with closing(self._connect()) as conn, conn:
            return conn.execute(sql, params).rowcount

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    async def batch(self, statements: list[Statement]) -> None:
        with closing(self._connect()) as conn, conn:
            for sql, params in statements:
                conn.execute(sql, params)


class D1Backend:
    """Cloudflare D1 vía el binding del Worker (``self.env.DB``).

    El esquema lo crean las migraciones (``wrangler d1 migrations apply``), por eso
    ``init`` no hace nada aquí.
    """

    def __init__(self, db: Any) -> None:
        self.db = db

    def _stmt(self, sql: str, params: tuple[Any, ...]) -> Any:
        stmt = self.db.prepare(sql)
        return stmt.bind(*params) if params else stmt

    async def init(self) -> None:
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        result = await self._stmt(sql, params).run()
        try:
            return int(result.meta.changes)
        except (AttributeError, TypeError, ValueError):
            return 0

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        result = await self._stmt(sql, params).run()
        rows = result.results
        if hasattr(rows, "to_py"):
            rows = rows.to_py()
        return [dict(r) for r in rows]

    async def batch(self, statements: list[Statement]) -> None:
        if statements:
            await self.db.batch([self._stmt(sql, params) for sql, params in statements])


# ---------------------------------------------------------------------------
# Operaciones de negocio
# ---------------------------------------------------------------------------

_UPSERT_PRODUCT = """
    INSERT INTO products (id, url, title, currency, created_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
        title = excluded.title,
        url = excluded.url,
        currency = excluded.currency
"""

_INSERT_SNAPSHOT = """
    INSERT INTO price_history (product_id, price, original_price, recorded_at)
    VALUES (?, ?, ?, ?)
"""

_LIST_PRODUCTS = """
    SELECT p.id, p.title, p.url, p.currency, p.created_at,
           (SELECT price FROM price_history h
            WHERE h.product_id = p.id
            ORDER BY h.recorded_at DESC LIMIT 1) AS latest_price,
           (SELECT recorded_at FROM price_history h
            WHERE h.product_id = p.id
            ORDER BY h.recorded_at DESC LIMIT 1) AS last_checked,
           (SELECT COUNT(*) FROM price_history h
            WHERE h.product_id = p.id) AS points
    FROM products p
    ORDER BY p.created_at DESC
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Storage:
    def __init__(self, backend: Backend) -> None:
        self.backend = backend

    async def init(self) -> None:
        await self.backend.init()

    async def save_snapshot(self, product: dict[str, Any], recorded_at: str | None = None) -> None:
        await self.save_snapshots(
            product, [(recorded_at or _now_iso(), product["price"], product.get("original_price"))]
        )

    async def save_snapshots(
        self, product: dict[str, Any], points: list[tuple[str, float, float | None]]
    ) -> None:
        """Inserta el producto (upsert) y varios snapshots en una sola transacción/batch."""
        if not points:
            return
        statements: list[Statement] = [
            (
                _UPSERT_PRODUCT,
                (
                    product["id"],
                    product["url"],
                    product["title"],
                    product["currency"],
                    points[0][0],
                ),
            )
        ]
        statements += [
            (_INSERT_SNAPSHOT, (product["id"], price, orig, dt)) for dt, price, orig in points
        ]
        await self.backend.batch(statements)

    async def get_product(self, product_id: str) -> dict[str, Any] | None:
        rows = await self.backend.fetch_all("SELECT * FROM products WHERE id = ?", (product_id,))
        return rows[0] if rows else None

    async def get_history(self, product_id: str) -> list[dict[str, Any]]:
        return await self.backend.fetch_all(
            """
            SELECT price, original_price, recorded_at
            FROM price_history
            WHERE product_id = ?
            ORDER BY recorded_at ASC
            """,
            (product_id,),
        )

    async def list_products(self) -> list[dict[str, Any]]:
        return await self.backend.fetch_all(_LIST_PRODUCTS)

    async def delete_product(self, product_id: str) -> bool:
        if not await self.get_product(product_id):
            return False
        await self.backend.batch(
            [
                ("DELETE FROM price_history WHERE product_id = ?", (product_id,)),
                ("DELETE FROM products WHERE id = ?", (product_id,)),
            ]
        )
        return True

    # -- Tokens OAuth ---------------------------------------------------------

    async def get_oauth_token(self, provider: str) -> dict[str, Any] | None:
        rows = await self.backend.fetch_all(
            "SELECT * FROM oauth_tokens WHERE provider = ?", (provider,)
        )
        return rows[0] if rows else None

    async def save_oauth_token(self, provider: str, token: dict[str, Any]) -> None:
        await self.backend.execute(
            """
            INSERT INTO oauth_tokens
                (provider, access_token, refresh_token, expires_at, user_id, nickname, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at,
                user_id = COALESCE(excluded.user_id, oauth_tokens.user_id),
                nickname = COALESCE(excluded.nickname, oauth_tokens.nickname),
                updated_at = excluded.updated_at
            """,
            (
                provider,
                token["access_token"],
                token.get("refresh_token"),
                token["expires_at"],
                token.get("user_id"),
                token.get("nickname"),
                _now_iso(),
            ),
        )

    async def delete_oauth_token(self, provider: str) -> bool:
        return (
            await self.backend.execute("DELETE FROM oauth_tokens WHERE provider = ?", (provider,))
            > 0
        )

    # -- state del OAuth (anti-CSRF, un solo uso) -------------------------------

    async def save_oauth_state(self, state: str) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        await self.backend.batch(
            [
                ("DELETE FROM oauth_states WHERE created_at < ?", (cutoff,)),
                ("INSERT INTO oauth_states (state, created_at) VALUES (?, ?)", (state, _now_iso())),
            ]
        )

    async def consume_oauth_state(self, state: str) -> bool:
        """Borra el state y dice si existía: un mismo state no sirve dos veces."""
        return await self.backend.execute("DELETE FROM oauth_states WHERE state = ?", (state,)) > 0
