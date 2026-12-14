"""List project improvements and update their review status."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db_with_tenant_context
from app.models import (
    AuditConversation,
    Conversation,
    Improvement,
    ImprovementConversation,
    Project,
)
from app.services.report_metrics import is_phone_like, visible_score
from app.services.reputation import client_pseudonym

router = APIRouter(prefix="/api/v1", tags=["improvements"])
_tenant_session = Depends(get_db_with_tenant_context)

_ALLOWED_STATUS = {"pending", "approved", "rejected", "applied", "measured"}


class StatusUpdate(BaseModel):
    status: str


async def _improvements_payload(
    session: AsyncSession, improvements: list[Improvement]
) -> list[dict]:
    """Attach the affected conversations to each improvement."""
    if not improvements:
        return []
    imp_ids = [imp.id for imp in improvements]
    # Affected conversations per improvement (with score for context).
    rows = (
        await session.execute(
            select(
                ImprovementConversation.improvement_id,
                Conversation.public_id,
                Conversation.external_id,
                Conversation.contact_name,
                AuditConversation.evaluation_snapshot,
            )
            .join(
                Conversation,
                Conversation.id == ImprovementConversation.conversation_id,
            )
            .join(Improvement, Improvement.id == ImprovementConversation.improvement_id)
            .outerjoin(
                AuditConversation,
                and_(
                    AuditConversation.audit_id == Improvement.audit_id,
                    AuditConversation.conversation_id == Conversation.id,
                ),
            )
            .where(ImprovementConversation.improvement_id.in_(imp_ids))
        )
    ).all()
    convs_by_imp: dict = {}
    for r in rows:
        # Sin evidencia de esta auditoría, se desconoce el puntaje del chat.
        snapshot = r.evaluation_snapshot or {}
        pseudonym = client_pseudonym(r.external_id)
        name = r.contact_name if not is_phone_like(r.contact_name) else None
        convs_by_imp.setdefault(r.improvement_id, []).append(
            {
                "id": r.public_id,
                "externalId": pseudonym,
                "contactName": name or pseudonym,
                "score": visible_score(snapshot.get("score"), snapshot.get("score_final")),
            }
        )
    return [
        {
            "id": imp.public_id,
            "title": imp.title,
            "detail": imp.detail,
            "impact": imp.impact,
            "why": imp.why,
            "status": imp.status,
            "conversations": convs_by_imp.get(imp.id, []),
        }
        for imp in improvements
    ]


@router.get("/projects/{project_public_id}/improvements", response_model=list[dict])
async def list_project_improvements(
    project_public_id: str,
    session: AsyncSession = _tenant_session,
) -> list[dict]:
    project_id = (
        await session.execute(
            select(Project.id).where(Project.public_id == project_public_id)
        )
    ).scalar_one_or_none()
    if project_id is None:
        raise HTTPException(status_code=404, detail="Project not found")
    improvements = (
        (
            await session.execute(
                select(Improvement)
                .where(Improvement.project_id == project_id)
                .order_by(Improvement.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return await _improvements_payload(session, list(improvements))


@router.patch("/improvements/{improvement_public_id}", response_model=dict)
async def update_improvement_status(
    improvement_public_id: str,
    payload: StatusUpdate,
    session: AsyncSession = _tenant_session,
) -> dict:
    if payload.status not in _ALLOWED_STATUS:
        raise HTTPException(status_code=422, detail="Invalid status")
    imp = (
        await session.execute(
            select(Improvement).where(Improvement.public_id == improvement_public_id)
        )
    ).scalar_one_or_none()
    if imp is None:
        raise HTTPException(status_code=404, detail="Improvement not found")
    imp.status = payload.status
    await session.flush()
    return {"id": imp.public_id, "status": imp.status}
