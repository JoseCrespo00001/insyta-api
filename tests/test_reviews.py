"""RF-05, RF-07 and RNF-03. Exercise the HTTP boundary without a database or provider."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.core import db as database
from app.core.auth import CurrentUser, get_current_user
from app.models import Audit, ReviewBoard, ReviewCard, ReviewEntry, User
from app.routers.reviews import router
from app.routers.settings import router as settings_router

URL = "/api/v1/audits/aud_demo/reviews"
TEAM = {"version": 0, "reviewerIds": ["bruno", "carla"]}


class _Session:
    """In-memory rows. Compile SQL to check statement shape, without simulating RLS."""

    def __init__(self):
        self.audit = Audit(id=uuid4(), project_id=uuid4(), org_id=uuid4())
        self.links = [uuid4() for _ in range(3)]
        self.users = [
            User(
                public_id=name,
                supabase_user_id=name,
                role=role,
                full_name=name.title(),
                org_id=self.audit.org_id,
                allowed_project_ids=[str(self.audit.project_id)] if assigned else [],
            )
            for name, role, assigned in [
                ("ana", "owner", False),
                ("bruno", "editor", True),
                ("carla", "viewer", True),
                ("leo", "reader", True),
                ("extra", "viewer", False),
                ("admin", "admin", False),
            ]
        ]
        self.actor = "ana"
        self.board = None
        self.entries = []
        self.cards = {}
        self.locks = []
        self.info = {}

    @asynccontextmanager
    async def begin(self):
        yield self

    def identity(self):
        return CurrentUser(self.actor, "", self.audit.org_id, [], {})

    async def scalar(self, stmt):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if stmt.column_descriptions[0]["entity"] is User:
            return next((user for user in self.users if user.public_id == self.actor), None)
        if stmt.column_descriptions[0]["entity"] is ReviewBoard:
            return self.board
        assert "audits.org_id =" in sql and "projects.org_id =" in sql
        self.locks.append(sql.split(" FOR ")[-1])
        return self.audit

    async def scalars(self, stmt):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if stmt.column_descriptions[0]["entity"] is User:
            assert "users.org_id =" in sql
            return self.users
        assert "audit_conversations.audit_id =" in sql
        return self.entries

    async def execute(self, stmt, params=None):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "set_config" in sql:
            return
        assert "audit_conversations.audit_id =" in sql
        assert "ORDER BY conversations.public_id" in sql
        return [(link, f"conv_{i}", self.cards.get(link)) for i, link in enumerate(self.links)]

    def add(self, row):
        if isinstance(row, ReviewCard):
            self.cards[row.link_id] = row
        elif isinstance(row, ReviewEntry):
            row.created_at = datetime.now(UTC)
            self.entries.append(row)
        else:
            self.board = row

    def add_all(self, rows):
        for row in rows:
            self.add(row)

    async def flush(self):
        pass


@pytest.fixture
def api(monkeypatch):
    db = _Session()
    app = FastAPI()
    app.include_router(router)
    app.include_router(settings_router)
    app.dependency_overrides[database.get_db_with_tenant_context] = lambda: db
    monkeypatch.setattr(database, "async_session_factory", db.begin)
    app.dependency_overrides[get_current_user] = db.identity
    with TestClient(app) as client:
        yield client, db


def test_reader_can_only_inspect_the_board_and_is_not_assignable(api):
    client, db = api
    del client.app.dependency_overrides[database.get_db_with_tenant_context]
    invalid = {"version": 0, "reviewerIds": ["bruno", "leo"]}
    assert client.post(URL + "/distribute", json=invalid).status_code == 422
    board = client.post(URL + "/distribute", json=TEAM).json()
    path = f"{URL}/{board['cards'][0]['id']}"
    recovery = {"version": 1, "assigneeId": "leo", "reason": "Licencia"}
    assert client.patch(path, json=recovery).status_code == 422
    db.actor = "leo"
    current = client.get(URL).json()
    assert current["currentUserId"] == "leo" and not current["canDistribute"]
    assert "leo" not in {m["id"] for m in current["members"]}
    assert current["cards"] == board["cards"]
    assert client.get("/api/v1/settings/llm-keys").status_code == 403
    assert client.post(URL + "/distribute", json=TEAM).status_code == 403
    assert client.patch(path, json={"version": 1, "stage": "doing"}).status_code == 403
    assert client.post(path + "/notes", json={"version": 1, "text": "Nota"}).status_code == 403
    assert client.get(URL).json() == current


def test_distribution_is_stable_idempotent_and_versioned(api):
    client, db = api
    initial = client.get(URL).json()
    assert initial["canDistribute"] and initial["currentUserId"] == "ana"
    assert initial["version"] == 0 and db.board is None and not db.cards
    assert "extra" not in {m["id"] for m in initial["members"]}
    board = client.post(URL + "/distribute", json=TEAM).json()
    assert db.locks == ["SHARE OF audits", "UPDATE OF audits"]
    assert [c["assigneeId"] for c in board["cards"]] == ["bruno", "carla", "bruno"]
    assert client.post(URL + "/distribute", json=TEAM).json() == board
    stale = {"version": 0, "reviewerIds": ["ana"]}
    assert client.post(URL + "/distribute", json=stale).status_code == 409
    assert client.get(URL).json() == board


def test_notes_transfer_and_reopening_survive_redistribution(api):
    client, db = api
    card = client.post(URL + "/distribute", json=TEAM).json()["cards"][0]
    path = f"{URL}/{card['id']}"
    assert client.patch(path, json={"version": 1, "stage": "done"}).status_code == 403
    db.actor = "carla"
    note = {"version": 1, "text": "  Verificar el plazo. "}
    response = client.post(path + "/notes", json=note).json()
    assert not response["canDistribute"]
    assert client.post(path + "/notes", json=note).status_code == 409
    db.actor = "bruno"
    assert client.patch(path, json={"version": 1, "stage": "doing"}).status_code == 409
    assert client.patch(path, json={"version": 2, "assigneeId": "ana"}).status_code == 422
    result = client.patch(path, json={"version": 2, "assigneeId": "carla"}).json()
    assert result["cards"][0]["stage"] == "todo" and result["cards"][0]["started"]
    assert client.patch(path, json={"version": 3, "stage": "done"}).status_code == 403
    db.actor = "ana"
    assert client.post(URL + "/distribute", json=TEAM).json()["cards"] == result["cards"]
    board = client.post(URL + "/distribute", json={"version": 3, "reviewerIds": ["ana"]}).json()
    assert [c["assigneeId"] for c in board["cards"]] == ["carla", "ana", "ana"]
    db.actor = "carla"
    for version, stage in enumerate(["doing", "done", "todo"], 3):
        updated = client.patch(path, json={"version": version, "stage": stage}).json()
        assert updated["cards"][0]["stage"] == stage
    latest = client.get(URL).json()["cards"][0]
    assert latest["started"] and len(latest["notes"]) == 1
    assert latest["notes"][0]["authorName"] == "Carla"
    assert latest["notes"][0]["text"] == "Verificar el plazo."


def test_recorded_recovery_only_by_management(api):
    client, db = api
    card = client.post(URL + "/distribute", json=TEAM).json()["cards"][0]
    path = f"{URL}/{card['id']}"
    db.actor = "bruno"
    assert client.patch(path, json={"version": 1, "stage": "done"}).status_code == 200
    payload = {"version": 2, "assigneeId": "ana", "reason": "Licencia"}
    db.actor = "carla"
    assert client.patch(path, json=payload).status_code == 403
    db.actor = "admin"
    assert client.patch(path, json={**payload, "reason": " "}).status_code == 422
    result = client.patch(path, json=payload).json()["cards"][0]
    assert result["assigneeId"] == "ana" and result["stage"] == "done" and not result["notes"]
    (recovery,) = result["recoveries"]
    assert recovery["authorName"] == "Admin" and recovery["reason"] == "Licencia"
    assert recovery["fromId"] == "bruno" and recovery["toId"] == "ana"


def test_denied_operations_never_persist(api):
    client, db = api
    card = client.get(URL).json()["cards"][0]
    path = f"{URL}/{card['id']}"
    for reviewers in ([], ["bruno", "bruno"], ["extra"], ["other_org"]):
        payload = {"version": 0, "reviewerIds": reviewers}
        assert client.post(URL + "/distribute", json=payload).status_code == 422
    db.actor = "bruno"
    assert client.post(URL + "/distribute", json=TEAM).status_code == 403
    assert (
        client.patch(path, json={"version": 0, "stage": "done", "assigneeId": "bruno"}).status_code
        == 422
    )
    assert client.post(path + "/notes", json={"version": 0, "text": " "}).status_code == 422
    for db.actor in ("extra", "other_org"):
        assert client.get(URL).status_code == 404
        assert client.patch(path, json={"version": 0, "stage": "doing"}).status_code == 404
        assert client.post(path + "/notes", json={"version": 0, "text": "Nota"}).status_code == 404
    assert db.board is None and not db.cards and not db.entries


def test_first_note_then_started_and_closed_cards_keep_their_owners(api):
    client, db = api
    db.actor = "carla"
    cards = client.get(URL).json()["cards"]
    paths = [f"{URL}/{card['id']}" for card in cards]
    note = client.post(paths[0] + "/notes", json={"version": 0, "text": "Consulta"}).json()
    assert note["cards"][0]["assigneeId"] is None
    db.actor = "ana"
    initial = client.post(URL + "/distribute", json={**TEAM, "version": note["version"]}).json()
    for i, (actor, stage) in enumerate([("bruno", "doing"), ("carla", "done")]):
        db.actor = actor
        version = initial["cards"][i]["version"]
        result = client.patch(paths[i], json={"version": version, "stage": stage}).json()
        assert result["cards"][i]["stage"] == stage
    db.actor = "ana"
    payload = {"version": result["version"], "reviewerIds": ["ana"]}
    redistributed = client.post(URL + "/distribute", json=payload).json()["cards"]
    assert [card["assigneeId"] for card in redistributed] == ["bruno", "carla", "ana"]
    assert redistributed[:2] == result["cards"][:2]
    assert redistributed[0]["notes"] == note["cards"][0]["notes"]


def test_removed_member_cannot_annotate_or_receive_a_transfer(api):
    client, db = api
    initial = client.post(URL + "/distribute", json=TEAM).json()
    path = f"{URL}/{initial['cards'][0]['id']}"
    next(u for u in db.users if u.public_id == "carla").allowed_project_ids = []
    db.actor = "carla"
    assert client.post(path + "/notes", json={"version": 1, "text": "Nota"}).status_code == 404
    db.actor = "bruno"
    assert client.patch(path, json={"version": 1, "assigneeId": "carla"}).status_code == 422
    current = client.get(URL).json()
    assert current["reviewerIds"] == ["bruno"]
    assert current["cards"] == initial["cards"]
