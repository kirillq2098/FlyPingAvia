"""Regression tests: validate paths without connecting to a production database."""
from pathlib import Path

import pytest

from flypingavia.db import session


def test_temporary_database_is_allowed(tmp_path):
    session._guard_test_database(f"sqlite+aiosqlite:///{(tmp_path / 'safe.db').as_posix()}")


@pytest.mark.parametrize("url", [
    "sqlite+aiosqlite:///./data/flypingavia.db",
    "postgresql+asyncpg://localhost/production",
    "sqlite+aiosqlite:///file:live.db?uri=true",
])
def test_unsafe_database_is_rejected(url):
    with pytest.raises(RuntimeError):
        session._guard_test_database(url)


def test_absolute_database_outside_root_is_rejected():
    outside = session._test_database_root.parent / "production.db"
    with pytest.raises(RuntimeError, match="outside pytest"):
        session._guard_test_database(f"sqlite+aiosqlite:///{outside.as_posix()}")


def test_missing_guard_root_fails_closed(monkeypatch):
    monkeypatch.setattr(session, "_test_database_root", None)
    with pytest.raises(RuntimeError, match="not initialized"):
        session._guard_test_database("sqlite+aiosqlite:///:memory:")
