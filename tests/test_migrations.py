"""Alembic migration round-trip test (EQUIP-103).

Drives `alembic upgrade head` -> `alembic downgrade base` -> `alembic upgrade
head` against the docker-compose Postgres. Skips cleanly if the DB is not
available so CI without docker doesn't break.
"""

from __future__ import annotations

import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import TEST_DATABASE_URL

REPO_ROOT = Path(__file__).resolve().parents[1]


def _alembic_available() -> bool:
    return shutil.which("alembic") is not None or (REPO_ROOT / ".venv" / "bin" / "alembic").exists()


def _test_target() -> str:
    # env.py prefers the migration URL, even when DATABASE_URL is set.
    target = make_url(TEST_DATABASE_URL)
    if (
        target.drivername != "postgresql+asyncpg"
        or target.host not in {"localhost", "127.0.0.1", "::1", "postgres", "db"}
        or target.database != "insyta_test"
        or target.query
    ):
        raise RuntimeError("Alembic tests require a dedicated local insyta_test database")
    return TEST_DATABASE_URL


def _alembic(args: list[str]) -> subprocess.CompletedProcess[str]:
    bin_path = REPO_ROOT / ".venv" / "bin" / "alembic"
    cmd = [str(bin_path) if bin_path.exists() else "alembic", *args]
    url = _test_target()
    env = {
        **os.environ,
        "DATABASE_URL": url,
        "MIGRATION_DATABASE_URL": url,
        "TEST_DATABASE_URL": url,
        "ENVIRONMENT": "test",
        "JWT_SECRET": os.urandom(32).hex(),
        "ALLOW_REMOTE_MIGRATION": "0",
        "INSYTA_LOCAL_ONLY": "1",
    }
    return subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False, env=env)


@pytest.mark.asyncio
async def test_db_reachable():
    eng = create_async_engine(_test_target(), pool_pre_ping=True)
    try:
        async with eng.connect() as conn:
            r = await conn.execute(text("SELECT 1"))
            assert r.scalar_one() == 1
    except Exception:
        pytest.skip("PostgreSQL test DB unavailable")
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_alembic_round_trip():
    if not _alembic_available():
        pytest.skip("alembic not on PATH and not installed in .venv")

    # Ensure DB exists.
    eng = create_async_engine(_test_target(), pool_pre_ping=True)
    try:
        async with eng.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        pytest.skip("PostgreSQL test DB unavailable")
    finally:
        await eng.dispose()

    # 1. Down to base.
    proc = _alembic(["downgrade", "base"])
    assert proc.returncode == 0, proc.stderr or proc.stdout

    # 2. Up to head.
    proc = _alembic(["upgrade", "head"])
    assert proc.returncode == 0, proc.stderr or proc.stdout

    # 3. Down to base again (round-trip).
    proc = _alembic(["downgrade", "base"])
    assert proc.returncode == 0, proc.stderr or proc.stdout

    # 4. Up to head once more so the rest of the suite has a populated schema.
    proc = _alembic(["upgrade", "head"])
    assert proc.returncode == 0, proc.stderr or proc.stdout

    # Verify expected tables exist after final upgrade.
    eng = create_async_engine(_test_target(), pool_pre_ping=True)
    try:
        async with eng.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname='public' AND tablename != 'alembic_version'"
                )
            )
            tables = {row[0] for row in result.all()}
        expected = {
            "organizations",
            "projects",
            "agents",
            "uploads",
            "conversations",
            "messages",
            "evaluations",
            "users",
            "flows",
            "audits",
            "audit_conversations",
            "message_evaluations",
            "improvements",
            "improvement_conversations",
        }
        assert expected.issubset(tables), tables
    finally:
        await eng.dispose()


def test_migration_guard_overrides_inherited_url(monkeypatch):
    url = "postgresql+asyncpg://localhost:5433/insyta_test"
    monkeypatch.setattr(__name__ + ".TEST_DATABASE_URL", url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql+asyncpg://db/insyta")
    monkeypatch.setenv("ALLOW_REMOTE_MIGRATION", "1")

    def simulate(cmd, *, env, **kwargs):
        assert env["DATABASE_URL"] == env["MIGRATION_DATABASE_URL"] == url
        assert env["ALLOW_REMOTE_MIGRATION"] == "0"
        assert env["ENVIRONMENT"] == "test"
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", simulate)
    assert _alembic(["downgrade", "base"]).returncode == 0


@pytest.mark.parametrize(
    "target",
    ["db/insyta", "external.invalid/insyta_test", "localhost/insyta_test?host=db"],
)
def test_migration_guard_rejects_wrong_database(monkeypatch, target):
    monkeypatch.setattr(__name__ + ".TEST_DATABASE_URL", "postgresql+asyncpg://" + target)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected command"))
    with pytest.raises(RuntimeError, match="dedicated local"):
        _alembic(["downgrade", "base"])


@pytest.mark.parametrize("misconfigured", [True, False])
def test_migration_guard_no_ini_fallback(monkeypatch, misconfigured):
    from types import SimpleNamespace

    from alembic import context

    from app.core import config

    def settings():
        if misconfigured:
            raise ValueError("missing settings")
        return SimpleNamespace(
            migration_database_url=None,
            database_url="postgresql+asyncpg://localhost/insyta",
            environment="test",
        )

    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://localhost/insyta_test")
    monkeypatch.setattr(config, "get_settings", settings)
    monkeypatch.setattr(context, "config", SimpleNamespace(config_file_name=None), raising=False)
    with pytest.raises(RuntimeError, match="test database"):
        runpy.run_path(str(REPO_ROOT / "migrations/env.py"))
