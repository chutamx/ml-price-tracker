import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["ENABLE_SCHEDULER"] = "0"
os.environ["REFRESH_DELAY_SECONDS"] = "0"

import tracker  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    """Cada test usa su propia base SQLite y sin token de ML."""
    monkeypatch.setattr(tracker, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("MELI_ACCESS_TOKEN", raising=False)
    tracker.init_db()
    yield


@pytest.fixture
def product_html():
    return (FIXTURES / "product_page.html").read_text(encoding="utf-8")
