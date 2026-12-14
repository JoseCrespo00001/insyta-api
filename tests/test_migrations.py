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
            "audits",
            "audit_conversations",
            "message_evaluations",
            "improvements",
            "improvement_conversations",
        }
        assert expected.issubset(tables), tables
        assert tables.isdisjoint({"flows", "flow_versions"})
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


@pytest.mark.asyncio
async def test_retire_graph_preserves_history():
    engine = create_async_engine(_test_target())
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        await engine.dispose()
        pytest.skip("PostgreSQL test DB unavailable")

    try:
        proc = _alembic(["downgrade", "ins249_invitations"])
        assert proc.returncode == 0, proc.stderr
        async with engine.begin() as conn:
            await conn.execute(
                text("""
                DO $$
                DECLARE o uuid; p uuid; f uuid; a uuid; s uuid; g uuid; c uuid; m uuid;
                BEGIN
                    INSERT INTO organizations(public_id,slug,name) VALUES ('o26','o26','QA') RETURNING id INTO o;
                    INSERT INTO projects(public_id,org_id,slug,name) VALUES ('p26',o,'p26','QA') RETURNING id INTO p;
                    INSERT INTO flows(public_id,project_id,org_id,name,flow_json)
                        VALUES ('f26',p,o,'QA','{}') RETURNING id INTO f;
                    INSERT INTO flow_versions(public_id,flow_id,project_id,org_id,version_number,label,flow_json)
                        VALUES ('v26',f,p,o,1,'QA','{}');
                    INSERT INTO supervisors(public_id,project_id,org_id,flow_id,name,knowledge_base)
                        VALUES ('s26',p,o,f,'QA','Manual') RETURNING id INTO s;
                    INSERT INTO audits(public_id,org_id,project_id,flow_id,supervisor_id,name,status)
                        VALUES ('a26',o,p,f,s,'QA','active') RETURNING id INTO a;
                    UPDATE audits SET suggestions='[{"title": "QA", "node_json": "old", "prompt": "old"}, {"parche_prompt": "ok"}]' WHERE id=a;
                    INSERT INTO agents(public_id,project_id,org_id,slug,name,platform)
                        VALUES ('g26',p,o,'g26','QA','custom_sdk') RETURNING id INTO g;
                    INSERT INTO conversations(public_id,project_id,org_id,agent_id,external_id,platform)
                        VALUES ('c26',p,o,g,'test','custom_sdk') RETURNING id INTO c;
                    INSERT INTO audit_conversations(audit_id,conversation_id,org_id,project_id,evaluation_snapshot)
                        VALUES (a,c,o,p,'{"score": 82}');
                    INSERT INTO improvements(public_id,org_id,project_id,flow_id,audit_id,title,detail,impact,why)
                        VALUES ('i26',o,p,f,a,'Avisar','Detalle','Alto','Razón') RETURNING id INTO m;
                    INSERT INTO improvement_conversations(improvement_id,conversation_id,org_id,project_id)
                        VALUES (m,c,o,p);
                END $$
            """)
            )
        denied = _alembic(["upgrade", "head"])
        assert denied.returncode and "recoverable backup" in denied.stderr
        proc = _alembic(["-x", "graphs_backup=verified", "upgrade", "head"])
        assert proc.returncode == 0, proc.stderr
        async with engine.begin() as conn:
            row = await conn.execute(
                text("""
                SELECT i.title, a.public_id, s.knowledge_base, p.public_id, a.suggestions, ac.evaluation_snapshot
                FROM improvements i JOIN audits a ON a.id=i.audit_id
                JOIN supervisors s ON a.supervisor_id=s.id JOIN projects p ON p.id=i.project_id
                JOIN improvement_conversations ic ON ic.improvement_id=i.id
                JOIN audit_conversations ac ON ac.audit_id=a.id AND ac.conversation_id=ic.conversation_id
                WHERE i.public_id='i26'
            """)
            )
            assert tuple(row.one()) == (
                "Avisar",
                "a26",
                "Manual",
                "p26",
                [{"title": "QA"}, {"parche_prompt": "ok"}],
                {"score": 82},
            )
            assert not await conn.scalar(
                text("""
                SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
                AND (table_name IN ('flows','flow_versions') OR column_name='flow_id'
                    OR (table_name='improvements' AND column_name IN ('node_json','prompt')))
            """)
            )
            await conn.execute(text("DELETE FROM organizations WHERE public_id='o26'"))
    finally:
        await engine.dispose()
