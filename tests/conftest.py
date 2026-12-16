from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="session")
def session_factory(tmp_path_factory):
    from db import get_session_factory, init_database

    db_path = tmp_path_factory.mktemp("db") / "test.sqlite3"
    init_database(f"sqlite:///{db_path}")
    return get_session_factory()
