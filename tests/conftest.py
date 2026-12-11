"""Fail closed when pytest is started with live configuration."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# Check before importing application modules or collecting any test.
for directory in {Path.cwd(), Path(__file__).resolve().parents[1]}:
    if (directory / ".env").exists():
        raise pytest.UsageError(
            "Unsafe pytest launch: .env exists. Use a separate checkout without .env."
        )

from flypingavia.config import Settings, get_settings


def _configuration_names() -> set[str]:
    names = set()
    for name, field in Settings.model_fields.items():
        names.add(name.casefold())
        if field.validation_alias is not None:
            alias = field.validation_alias
            if isinstance(alias, str):
                names.add(alias.casefold())
            else:
                names.update(
                    item.casefold()
                    for item in getattr(alias, "choices", ())
                    if isinstance(item, str)
                )
    return names


_CONFIG_NAMES = _configuration_names()
_inherited = [
    key for key in os.environ
    if key.casefold() in _CONFIG_NAMES
    and not (key.casefold() == "app_env" and os.environ[key] == "test")
]
if _inherited:
    raise pytest.UsageError(
        "Unsafe pytest launch: inherited application settings: "
        + ", ".join(sorted(_inherited))
        + ". Start tests with a clean environment."
    )


@pytest.fixture(scope="session", autouse=True)
def _isolated_database_root(tmp_path_factory):
    from flypingavia.db import session

    session._test_database_root = tmp_path_factory.getbasetemp().resolve()
    try:
        yield
    finally:
        session._test_database_root = None


@pytest.fixture(autouse=True)
def _default_app_env(monkeypatch, tmp_path):
    """Use a fresh SQLite file by default; restore config even after direct env writes."""
    baseline = {
        key: value for key, value in os.environ.items()
        if key.casefold() in _CONFIG_NAMES
    }
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'default.db').as_posix()}")
    monkeypatch.setenv(
        "WATCH_SHARE_CALLBACK_SECRET",
        "test-watch-share-callback-secret-32chars!!",
    )
    get_settings.cache_clear()
    try:
        yield
    finally:
        # Undo fixture environment changes before restoring the original config.
        monkeypatch.undo()
        for key in list(os.environ):
            if key.casefold() in _CONFIG_NAMES:
                del os.environ[key]
        os.environ.update(baseline)
        get_settings.cache_clear()
