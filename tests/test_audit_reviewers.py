"""Create audits and distribute reviews through HTTP, without a DB, Celery or LLM."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user
from app.core.config import get_settings
from app.core.db import get_db_with_tenant_context
from app.models import Audit, ReviewBoard, ReviewCard, User
from app.routers import audits, supervisors

BASE = "/api/v1/projects/proj_demo"
PAYLOAD = {"conversationIds": ["c", "a", "b"], "reviewerIds": ["one", "two"]}


@pytest.fixture
def api(monkeypatch):
    project, org = uuid4(), uuid4()
    actor = CurrentUser("auth-admin", "", org, [], {})
    db = AsyncMock(spec=AsyncSession)
    db.sources = {}
    db.scalars.return_value = [
        User(
            public_id=uid,
            full_name=name,
            supabase_user_id="auth-" + uid,
            org_id=org,
            role=role,
            allowed_project_ids=[str(project)] if allowed else [],
        )
        for uid, name, role, allowed in (
            ("admin", "Admin", "admin", False),
            ("one", "Ana", "editor", True),
            ("two", None, "viewer", True),
            ("read", "Leo", "reader", True),
            ("other", "Other", "viewer", False),
        )
    ]
    rows = [SimpleNamespace(public_id=uid, id=uuid4()) for uid in ["c", "a", "b"]]
    events = []

    async def execute(stmt):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        result = Mock()
        if "FROM projects" in sql:
            result.one_or_none.return_value = SimpleNamespace(id=project, org_id=org)
        elif "FROM supervisors" in sql:
            result.scalar_one_or_none.return_value = SimpleNamespace(
                id=uuid4(),
                attached_data=db.sources,
                default_objective=None,
                default_emphasis=[],
                default_free_text="",
            )
        elif "FROM conversations" in sql:
            assert "conversations.org_id =" in sql and "conversations.project_id =" in sql
            result.all.return_value = rows
        else:
            assert "ORDER BY conversations.public_id" in sql
            links = db.add_all.call_args.args[0]
            names = {r.id: r.public_id for r in rows}
            return sorted(
                [(link.id, names[link.conversation_id], None) for link in links],
                key=lambda item: item[1],
            )
        return result

    async def scalar(stmt):
        if stmt.column_descriptions[0]["entity"] is Audit:
            return db.add.call_args.args[0]
        return None

    db.execute.side_effect = execute
    db.scalar.side_effect = scalar
    db.commit.side_effect = lambda: events.append("commit")
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: True)
    monkeypatch.setattr(audits.celery_app, "send_task", lambda *a, **kw: events.append("queue"))
    app = FastAPI()
    app.include_router(audits.router)
    app.include_router(supervisors.router)
    app.dependency_overrides[get_db_with_tenant_context] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    with TestClient(app) as client:
        yield client, db, events


def test_project_reviewers_use_public_ids_and_project_access(api):
    client, db, _ = api
    assert client.get(BASE + "/reviewers").json() == {
        "currentUserId": "admin",
        "canDistribute": True,
        "readers": [{"id": "read", "name": "Leo"}],
        "members": [
            {"id": "admin", "name": "Admin"},
            {"id": "one", "name": "Ana"},
            {"id": "two", "name": "two"},
        ],
    }
    assert "users.org_id =" in str(db.scalars.call_args.args[0])
    db.scalars.return_value[0].role = "viewer"
    assert client.get(BASE + "/reviewers").status_code == 404
    db.add.assert_not_called()


def test_reader_can_see_team_but_cannot_be_assigned(api):
    client, db, _ = api
    actor = db.scalars.return_value[0]
    actor.role = "reader"
    actor.allowed_project_ids = db.scalars.return_value[1].allowed_project_ids
    roster = client.get(BASE + "/reviewers").json()
    assert not roster["canDistribute"]
    assert roster["currentUserId"] == actor.public_id
    assert [u["id"] for u in roster["members"]] == ["one", "two"]
    assert [u["id"] for u in roster["readers"]] == ["admin", "read"]


def test_local_rules_require_development_and_all_three_sources(api, monkeypatch):
    client, db, events = api
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: pytest.fail("unexpected key lookup"))
    payload = {**PAYLOAD, "provider": "reglas-local"}
    path = BASE + "/audits"
    monkeypatch.setenv("INSYTA_LOCAL_ONLY", "1")
    monkeypatch.setattr(get_settings(), "environment", "production")
    assert client.post(path, json=payload).status_code == 403
    monkeypatch.setattr(get_settings(), "environment", "development")
    monkeypatch.delenv("INSYTA_LOCAL_ONLY")
    assert client.post(path, json=payload).status_code == 403
    monkeypatch.setenv("INSYTA_LOCAL_ONLY", "1")
    assert client.post(path, json=payload).status_code == 422
    payload["supervisorId"] = "sup_local"
    db.sources = {"precios": {"saco": 1}, "proceso": {"version": 1}}
    assert client.post(path, json=payload).status_code == 422
    db.sources["catalogo"] = {"productos": [{"nombre": "saco"}]}
    invalid = {**payload, "conversationIds": ["a", "b", "c", "missing"]}
    assert client.post(path, json=invalid).status_code == 422
    assert not events
    assert client.post(path, json=payload).status_code == 202
    assert events == ["commit", "queue"]
    assert db.add.call_args_list[0].args[0].provider == "reglas-local"
    db.get.assert_not_awaited()


def test_distribution_commits_once_before_dispatch_and_each_run_owns_its_cards(api):
    client, db, events = api
    for _ in range(2):
        response = client.post(BASE + "/audits", json=PAYLOAD)
        assert response.status_code == 202
    assert events == ["commit", "queue"] * 2
    rows = [call.args[0] for call in db.add.call_args_list]
    boards = [row for row in rows if isinstance(row, ReviewBoard)]
    assert len({board.audit_id for board in boards}) == 2
    assert all(board.reviewer_ids == ["one", "two"] and board.version == 1 for board in boards)
    cards = [row for row in rows if isinstance(row, ReviewCard)]
    assert len({c.link_id for c in cards}) == 6
    assert [c.assignee_id for c in cards] == ["one", "two", "one"] * 2
    assert all(c.stage == "todo" and not c.started and c.version == 1 for c in cards)
    assert cards[0].link_id == db.add_all.call_args_list[0].args[0][1].id


@pytest.mark.parametrize(
    "reviewers", [["one", "one"], ["other"], ["missing"], ["auth-one"], ["one", "read"]]
)
def test_invalid_team_never_commits_or_dispatches(api, reviewers):
    client, _, events = api
    result = client.post(BASE + "/audits", json={**PAYLOAD, "reviewerIds": reviewers})
    assert result.status_code == 422
    assert not events


@pytest.mark.parametrize(
    "ids", [["a", "b", "missing"], ["a", "b", "c", "missing"], ["a", "b", "c", "a"]]
)
def test_no_partial_distribution_when_requested_conversations_differ(api, ids):
    client, _, events = api
    result = client.post(BASE + "/audits", json={**PAYLOAD, "conversationIds": ids})
    assert result.status_code == 422
    assert not events


def test_non_admin_can_create_without_distribution_but_cannot_assign(api):
    client, db, events = api
    actor = db.scalars.return_value[0]
    actor.role = "editor"
    actor.allowed_project_ids = db.scalars.return_value[1].allowed_project_ids
    assert not client.get(BASE + "/reviewers").json()["canDistribute"]
    assert client.post(BASE + "/audits", json=PAYLOAD).status_code == 403
    assert not events
    for extra in ({}, {"reviewerIds": []}):
        payload = {"conversationIds": PAYLOAD["conversationIds"], **extra}
        assert client.post(BASE + "/audits", json=payload).status_code == 202
    assert events == ["commit", "queue"] * 2
    assert all(isinstance(call.args[0], Audit) for call in db.add.call_args_list)


@pytest.mark.parametrize("key", ["flujoId", "flujo_id", "flow_id", "flowId"])
def test_unavailable_selection_rejected_before_save_or_dispatch(api, key):
    client, db, events = api
    for method, path, data in [
        ("POST", BASE + "/audits", PAYLOAD),
        ("POST", BASE + "/supervisors", {"name": "Equipo"}),
        ("PUT", "/api/v1/supervisors/sup_test", {"name": "Equipo"}),
    ]:
        response = client.request(method, path, json={**data, key: "id_privado"})
        assert response.status_code == 422
        assert key in response.json()["detail"]
        assert "id_privado" not in response.text
    db.execute.assert_not_awaited()
    db.add.assert_not_called()
    assert not events
    assert key not in client.get("/openapi.json").text


@pytest.mark.parametrize("value", [None, "", " "])
def test_empty_legacy_selection_preserves_audit_and_supervisor_settings(api, value):
    client, _, events = api
    empty = {"flujoId": value, "flujo_id": value, "flow_id": value}
    response = client.post(BASE + "/audits", json={**PAYLOAD, **empty})
    assert response.status_code == 202
    assert events == ["commit", "queue"]
    current = {"name": "Equipo", "knowledgeBase": "Ejemplo"}
    payload = supervisors.SupervisorPayload.model_validate({**current, **empty})
    assert payload.model_dump(by_alias=True, exclude_none=True) == current
