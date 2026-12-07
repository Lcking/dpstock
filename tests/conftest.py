"""
Shared pytest fixtures for isolated database tests.
Prevents tests from writing sqlite WAL/SHM files into data/.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from database.db_factory import DatabaseFactory

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "migrations"
DATA_DIR = REPO_ROOT / "data"

INTEGRATION_MIGRATIONS = [
    "004_create_watchlist_tables.sql",
    "006_recreate_judgments_table.sql",
    "008_create_user_tables.sql",
    "013_add_watchlist_item_weight.sql",
]


def cleanup_test_sqlite_artifacts_in_data_dir() -> list[str]:
    """Remove leftover test sqlite files from repo data/ (legacy pollution)."""
    if not DATA_DIR.exists():
        return []

    removed: list[str] = []
    for path in DATA_DIR.iterdir():
        if not path.name.startswith("test_"):
            continue
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:
            pass
    return removed


@pytest.hookimpl(trylast=False)
def pytest_sessionstart(session):
    cleanup_test_sqlite_artifacts_in_data_dir()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    cleanup_test_sqlite_artifacts_in_data_dir()


@pytest.fixture(autouse=True)
def isolate_default_db_path(tmp_path, monkeypatch):
    """Route accidental DB writes away from repo data/ during tests."""
    db_path = tmp_path / "pytest_default.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    DatabaseFactory._db_path = str(db_path)


def apply_migrations(db_path: Path, migration_names: list[str]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for migration_name in migration_names:
            sql = (MIGRATIONS_DIR / migration_name).read_text(encoding="utf-8")
            conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Initialize DatabaseFactory against a temp sqlite file with core schema."""
    db_path = tmp_path / "test.db"
    apply_migrations(db_path, INTEGRATION_MIGRATIONS)
    DatabaseFactory.initialize(str(db_path))
    return db_path


@pytest.fixture
def seo_database(isolated_db, monkeypatch):
    """Keep startup migrations, archive reads and SEO stats on the same test DB."""
    from services.archive_service import ArchiveService

    db_path = str(isolated_db)
    initialize_archive = ArchiveService.__init__

    def initialize_isolated_archive(self, db_path=db_path):
        initialize_archive(self, db_path=db_path)

    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.setattr(ArchiveService, "__init__", initialize_isolated_archive)
    return isolated_db
