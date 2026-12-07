import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
os.environ["ENABLE_SCHEDULER"] = "0"
os.environ["REFRESH_DELAY_SECONDS"] = "0"

from http_client import HttpResult  # noqa: E402
from storage import D1Backend, SQLiteBackend, Storage  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


class FakeHttp:
    """Cliente HTTP falso: mapea URL → (status, body). '*' es el comodín."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def _respond(self, url):
        entry = self.responses.get(url, self.responses.get("*", (404, "")))
        if isinstance(entry, list):  # respuestas secuenciales: se consumen en orden
            entry = entry.pop(0)
        status, body, *rest = entry  # (status, body[, location])
        if isinstance(body, Exception):
            raise body
        text = body if isinstance(body, str) else __import__("json").dumps(body)
        return HttpResult(status, text, url, rest[0] if rest else None)

    async def get(self, url, headers=None, timeout=20.0, follow_redirects=True):
        self.calls.append((url, headers or {}))
        return self._respond(url)

    async def post_form(self, url, data, headers=None):
        self.calls.append((url, {"POST": dict(data)}))
        return self._respond(url)


class FakeD1:
    """Emula la API del binding D1 (prepare/bind/run/batch) sobre sqlite3 en memoria."""

    def __init__(self):
        # check_same_thread=False: TestClient ejecuta la app en otro hilo.
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        for migration in sorted((ROOT / "migrations").glob("*.sql")):
            self.conn.executescript(migration.read_text(encoding="utf-8"))

    def prepare(self, sql):
        db = self

        class Stmt:
            def __init__(self, params=()):
                self.params = params

            def bind(self, *params):
                return Stmt(params)

            async def run(self):
                return db._run(sql, self.params)

        return Stmt()

    def _run(self, sql, params):
        cur = self.conn.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
        self.conn.commit()
        return SimpleNamespace(results=rows, meta=SimpleNamespace(changes=cur.rowcount))

    async def batch(self, statements):
        return [await s.run() for s in statements]

    def __del__(self):
        self.conn.close()


@pytest.fixture(params=["sqlite", "d1"])
async def storage(request, tmp_path):
    if request.param == "sqlite":
        backend = SQLiteBackend(str(tmp_path / "test.db"))
    else:
        backend = D1Backend(FakeD1())
    st = Storage(backend)
    await st.init()
    return st


@pytest.fixture
def product_html():
    return (FIXTURES / "product_page.html").read_text(encoding="utf-8")
