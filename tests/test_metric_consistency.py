"""Synthetic scores only. Check every consumer against the same rows."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.db import set_tenant_context
from app.models import Agent, Conversation, Evaluation, Organization, Project
from app.routers.clients import get_client, get_clients
from app.routers.dashboard import get_dashboard
from app.routers.projects import ProjectUpdate, list_projects, update_project
from app.routers.score import get_project_score
from app.services.report_metrics import (
    average_satisfaction,
    average_score,
    build_report_summary,
    rounded_metric,
    visible_score,
)
from app.services.reputation import hash_user_key

COMMERCIAL = [(15, 4), (15, 8), (95, 100), (85, 100)]


@pytest.mark.parametrize(
    ("pairs", "expected"),
    [
        (COMMERCIAL, 53),
        ([(20, 62), (50, 69)], 66),
        ([(95, 20), (85, None)], 53),
        ([(92, 0)], 0),
        ([], None),
    ],
)
def test_score_of_each_visible_conversation_matches_report(pairs, expected):
    rows = [Evaluation(score=raw, score_final=final) for raw, final in pairs]
    displayed = [visible_score(r.score, r.score_final) for r in rows]
    assert average_score(displayed) == expected
    rows.extend([Evaluation(score=None), Evaluation(score=99, is_adversarial=True)])
    assert build_report_summary(rows, total=len(rows))["avgScore"] == expected


def test_half_points_round_up_for_sql_means_ratings_and_percentages():
    assert rounded_metric(Decimal("52.50")) == 53
    assert rounded_metric(Decimal("52.49")) == 52
    assert rounded_metric(None) is None
    assert average_satisfaction([3, 3, 3, 4]) == 3.3
    rows = [Evaluation(resolution=i == 0) for i in range(8)]
    assert build_report_summary(rows, total=8)["resolution"]["pct"] == 13


async def test_cohorts_profile_navigation_and_metadata_edits(db_session):
    """Rollback-only PostgreSQL fixture. No worker, uploaded messages or provider."""
    session = db_session
    org = uuid4()
    await set_tenant_context(session, org_id=org, allowed_project_ids=[])
    session.add(Organization(id=org, public_id=f"org_{org.hex}", name="Demo", slug=org.hex))
    await session.flush()
    projects = [
        Project(
            id=uuid4(), public_id=f"proj_{uuid4().hex}", org_id=org, name=name, slug=uuid4().hex
        )
        for name in ("Ventas", "Otro", "Sin evaluar")
    ]
    session.add_all(projects)
    await session.flush()
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids = sorted(uuid4() for _ in range(7))

    async def add(project, raw, final, index, *, attack=False):
        agent = Agent(
            id=uuid4(),
            public_id=f"agt_{uuid4().hex}",
            org_id=org,
            project_id=project.id,
            name="Demo",
            slug=uuid4().hex,
            platform="custom_sdk",
        )
        session.add(agent)
        await session.flush()
        # The last two starts are tied. One falls back to created_at. The
        # earlier start with a later import date must not outrank either one.
        started = base + timedelta(days=index) if index != 5 else None
        created = base + timedelta(days=4 if index == 5 else 100)
        chat = Conversation(
            id=ids[index],
            public_id=f"conv_{ids[index].hex}",
            project_id=project.id,
            org_id=org,
            agent_id=agent.id,
            platform="custom_sdk",
            external_id="same",
            started_at=started,
            created_at=created,
        )
        session.add(chat)
        await session.flush()
        session.add(
            Evaluation(
                public_id=f"ev_{uuid4().hex}",
                org_id=org,
                project_id=project.id,
                agent_id=agent.id,
                conversation_id=chat.id,
                score=raw,
                score_final=final,
                satisfaction=None if raw is None else (1 if attack else 4),
                is_adversarial=attack,
            )
        )
        await session.flush()

    sales, other, empty = projects
    for i, (raw, final) in enumerate(COMMERCIAL):
        await add(sales, raw, final, i)
    await add(sales, 99, 99, 4, attack=True)
    await add(sales, None, None, 5)
    await add(other, 23, None, 6)
    if await session.scalar(
        text(
            "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='insyta_app') AND (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)"
        )
    ):
        await session.execute(text("SET LOCAL ROLE insyta_app"))
        limited = True
    else:
        limited = False
    dash = await get_dashboard(session)
    assert dash["quality"]["leadCriteria"] == "intent"
    if limited:
        assert dash["overview"]["avgScore"] == 47
        assert dash["overview"]["scoredConversations"] == 5
        assert dash["overview"]["conversationsEvaluated"] == 7
    summary = {p["publicId"]: p for p in dash["projectSummaries"]}
    assert summary[sales.public_id]["score"] == 53
    assert summary[sales.public_id]["scoredConversations"] == 4
    assert summary[sales.public_id]["conversations"] == 6
    assert summary[empty.public_id]["score"] is None
    assert summary[empty.public_id]["scoredConversations"] == 0
    score = await get_project_score(sales.public_id, session)
    assert (score.score, score.evaluation_count) == (53, 4)
    item = next(p for p in await list_projects(session) if p.public_id == sales.public_id)
    edited = await update_project(sales.public_id, ProjectUpdate(name="Actualizado"), session)
    for project in (item, edited):
        assert project.score == 53 and project.scored_conversations == 4
        assert project.conversation_count == 6 and project.agent_count == 6
    clients = await get_clients(sales.public_id, session)
    profile = await get_client(sales.public_id, hash_user_key("same"), session)
    assert profile["latestConversationId"] == f"conv_{ids[5].hex}"
    assert profile["avgScore"] == clients[0]["avgScore"] == 53
    assert profile["avgSatisfaction"] == clients[0]["avgSatisfaction"] == 4
