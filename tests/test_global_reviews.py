"""Global summaries: synthetic rows and PostgreSQL compilation, no database."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import with_loader_criteria

from app.core.auth import CurrentUser
from app.models.base import SoftDeleteMixin
from app.routers.conversations import _global_query, _global_review, list_all_conversations


def row(**values):
    project_id = uuid4()
    return SimpleNamespace(
        **{
            "link_id": uuid4(),
            "audit_public_id": "aud_new",
            "project_id": project_id,
            "project_public_id": "proj_a",
            "project_name": "Demo",
            "upload_public_id": "upl_a",
            "filename": "demo.csv",
            "loaded_at": datetime.now(UTC),
            "public_id": "conv_a",
            "platform": "instagram",
            "started_at": datetime.now(UTC),
            "external_id": "example",
            "contact_name": None,
            "preview": None,
            "message_count": 2,
            "score": 97,
            "score_final": 90,
            "satisfaction": 5,
            "resolution": True,
            "run_score": 84,
            "run_score_final": 20,
            "topic": "Cambios",
            "run_satisfaction": 2,
            "run_resolution": False,
            "has_veto": False,
            "needs_review": False,
            "segment": "neutral",
            "critical": False,
            "stage": "doing",
            "version": 3,
            "has_assignee": True,
            "assignee_id": "usr_demo",
            "full_name": "  Ana  ",
            "role": "viewer",
            "allowed_project_ids": [str(project_id)],
            "assignee_sub": "assigned",
            **values,
        }
    )


@pytest.mark.parametrize(
    ("fields", "alert"),
    [
        ({}, False),
        ({"has_veto": True}, True),
        ({"needs_review": True}, True),
        ({"segment": "problematico"}, True),
        ({"critical": True}, True),
        ({"segment": None}, None),
        ({"has_veto": None, "needs_review": None, "segment": None}, None),
        ({"has_veto": None, "needs_review": None, "segment": None, "critical": True}, True),
    ],
)
def test_intervention_uses_run_evidence_not_score(fields, alert):
    review = _global_review(row(**fields), "assigned")
    assert review.needs_intervention is alert


def test_only_current_assignee_with_access_can_move():
    current = row()
    assert _global_review(current, "assigned").can_move
    assert _global_review(current, "assigned").assignee_name == "Ana"
    other = _global_review(current, "other")
    assert other.assignee_id == "usr_demo"
    assert not other.previous_assignee
    assert not other.can_move
    current.role = "reader"
    assert not _global_review(current, "assigned").can_move


@pytest.mark.parametrize("fields", [{"allowed_project_ids": []}, {"assignee_id": None}])
def test_previous_assignee_is_not_unassigned_or_identifiable(fields):
    removed = _global_review(row(**fields), "assigned")
    assert removed.assignee_id is removed.assignee_name is None
    assert removed.previous_assignee
    assert not removed.can_move


def test_new_run_has_own_virtual_review_and_no_old_score():
    new = row(
        stage=None,
        version=None,
        has_assignee=False,
        assignee_id=None,
        run_score=None,
        run_score_final=None,
        has_veto=None,
        needs_review=None,
        segment=None,
        topic=None,
    )
    review = _global_review(new, "assigned")
    assert review.id == f"rev_{new.link_id.hex}"
    assert review.audit_id == "aud_new"
    assert (review.stage, review.version, review.can_move) == ("todo", 0, False)
    assert review.assignee_id is review.assignee_name is None
    assert not review.previous_assignee
    assert review.score is review.topic is review.needs_intervention is None


@pytest.mark.asyncio
async def test_global_listing_uses_one_read_and_preserves_unaudited_chats():
    session = AsyncMock(spec=AsyncSession)
    identity = CurrentUser("assigned", "synthetic@example.invalid", uuid4(), [], {})
    session.execute.return_value = [
        row(),
        row(public_id="conv_b", link_id=None, started_at=None),
        row(public_id="conv_c", upload_public_id=None, project_public_id="proj_b"),
    ]
    groups = await list_all_conversations(identity, session)
    session.execute.assert_awaited_once()
    assert [g.project_id for g in groups] == ["proj_a", "proj_b"]
    assert groups[1].id == "sin-carga-proj_b"
    audited, unreviewed = groups[0].conversations
    assert unreviewed.review is None and unreviewed.started_at is None
    assert audited.score == audited.review.score == 20
    assert audited.satisfaction == "insatisfecho"
    assert audited.resolved is False
    assert audited.platform == "instagram"
    assert audited.started_at is not None
    assert audited.review.topic == "Cambios"
    assert audited.review.model_dump()["assignee_id"] == "usr_demo"
    assert "assigned" not in groups[0].model_dump_json()


def test_global_sql_ranks_active_runs_before_cards_and_scopes_verdicts():
    org_id = uuid4()
    query = _global_query(org_id).options(
        with_loader_criteria(
            SoftDeleteMixin, lambda cls: cls.is_deleted.is_(False), include_aliases=True
        )
    )
    compiled = query.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    assert (
        "PARTITION BY audit_conversations.conversation_id ORDER BY audits.created_at DESC, audits.id DESC"
        in sql
    )
    assert compiled.params["status_1"] == "active"
    assert compiled.params["position_1"] == 1
    assert org_id in compiled.params.values()
    assert "review_cards.link_id = latest.link_id" in sql
    assert "review_cards.project_id = conversations.project_id" in sql
    assert "users.org_id = conversations.org_id" in sql
    assert "users.public_id AS assignee_id" in sql
    assert "review_cards.assignee_id IS NOT NULL AS has_assignee" in sql
    assert "message_evaluations.audit_id = latest.audit_id" in sql
    assert "message_evaluations.conversation_id = conversations.id" in sql
    assert set(compiled.params["severity_1"]) == {"critica", "alta"}
    assert "latest.link_id IS NULL" in sql
    for table in ("conversations", "audits", "audit_conversations", "message_evaluations"):
        assert f"{table}.is_deleted IS false" in sql
    assert "review_entries" not in sql and "messages.content" not in sql
