"""Read endpoints for projects, conversations and conversation detail.

All routes use `get_db_with_tenant_context` so PostgreSQL RLS filters rows by
`(org_id, allowed_project_ids)` set from the JWT. Cross-tenant access surfaces
as 404 (not 403): the row simply does not exist for this caller.

Pagination uses an opaque cursor over UUIDv7 — `created_at` is encoded into the
high bits of the id, so ordering by id descending is monotonic without needing
a separate timestamp tiebreaker.
"""

from __future__ import annotations

import base64
import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, has_project_access
from app.core.db import get_db_with_tenant_context
from app.models import (
    Audit,
    AuditConversation,
    Conversation,
    Evaluation,
    Message,
    MessageEvaluation,
    Project,
    ReviewCard,
    Upload,
    User,
)
from app.services.report_format import eval_to_camel
from app.services.report_metrics import (
    is_phone_like,
    needs_intervention,
    satisfaction_bucket,
    visible_score,
)
from app.services.reputation import client_pseudonym
from app.services.soft_delete import soft_delete_conversations

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["conversations"])

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


class ConversationSummary(BaseModel):
    public_id: str
    external_id: str
    platform: str
    status: str
    started_at: str | None
    score: int | None
    contact_name: str | None = None
    preview: str | None = None
    message_count: int = 0
    upload_group_id: str | None = None
    satisfaction: str | None = None
    resolved: bool | None = None


class ConversationsPage(BaseModel):
    items: list[ConversationSummary]
    next_cursor: str | None


class MessageOut(BaseModel):
    public_id: str
    role: str
    content: str
    content_anonymized: str | None
    timestamp: str
    # Veredicto del judge para este mensaje (última auditoría), si existe.
    label: str | None = None  # ok | warning | error
    issue_type: str | None = None  # alucinacion | error_politica | ...
    severity: str | None = None
    note: str | None = None


class ConversationDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    public_id: str
    external_id: str
    platform: str
    status: str
    started_at: str | None
    contact_name: str | None = None
    contact_phone: str | None = None
    messages: list[MessageOut]
    # ConversationEvaluation (camelCase) que consume ConversationReport del front.
    evaluation: dict | None


def _encode_cursor(value: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(value.bytes).decode().rstrip("=")


def _decode_cursor(value: str) -> uuid.UUID:
    padded = value + "=" * (-len(value) % 4)
    try:
        return uuid.UUID(bytes=base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


async def _resolve_project_id(session: AsyncSession, public_id: str) -> uuid.UUID:
    result = await session.execute(select(Project.id).where(Project.public_id == public_id))
    project_id = result.scalar_one_or_none()
    if project_id is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project_id


@router.get(
    "/projects/{project_public_id}/conversations",
    response_model=ConversationsPage,
)
async def list_project_conversations(
    project_public_id: str,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    session: AsyncSession = Depends(get_db_with_tenant_context),
) -> ConversationsPage:
    project_id = await _resolve_project_id(session, project_public_id)

    stmt = (
        select(
            Conversation.id,
            Conversation.public_id,
            Conversation.external_id,
            Conversation.platform,
            Conversation.status,
            Conversation.started_at,
            Conversation.contact_name,
            Conversation.preview,
            Conversation.message_count,
            Upload.public_id.label("upload_public_id"),
            Evaluation.score,
            Evaluation.score_final,
            Evaluation.satisfaction,
            Evaluation.resolution,
        )
        .outerjoin(Evaluation, Evaluation.conversation_id == Conversation.id)
        .outerjoin(Upload, Upload.id == Conversation.upload_id)
        .where(Conversation.project_id == project_id)
        .order_by(Conversation.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        cursor_uuid = _decode_cursor(cursor)
        stmt = stmt.where(Conversation.id < cursor_uuid)

    rows = (await session.execute(stmt)).all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    items = [
        ConversationSummary(
            public_id=r.public_id,
            # B5: pseudónimo, nunca el identificador crudo (teléfono).
            external_id=client_pseudonym(r.external_id),
            platform=r.platform,
            status=r.status,
            started_at=r.started_at.isoformat() if r.started_at else None,
            score=visible_score(r.score, r.score_final),  # B1: topeado por VETO
            contact_name=_display(r.contact_name, r.external_id),
            preview=r.preview,
            message_count=r.message_count or 0,
            upload_group_id=r.upload_public_id,
            satisfaction=_sat_bucket(r.satisfaction),
            resolved=r.resolution,
        )
        for r in page_rows
    ]
    next_cursor = _encode_cursor(page_rows[-1].id) if has_more and page_rows else None

    return ConversationsPage(items=items, next_cursor=next_cursor)


class GlobalReview(BaseModel):
    audit_id: str
    id: str
    stage: Literal["todo", "doing", "done"]
    version: int
    assignee_id: str | None
    assignee_name: str | None
    previous_assignee: bool
    can_move: bool
    needs_intervention: bool | None
    score: int | None
    topic: str | None


class GlobalGroupConv(BaseModel):
    platform: str
    started_at: str | None
    review: GlobalReview | None
    public_id: str
    external_id: str
    contact_name: str | None = None
    preview: str | None = None
    message_count: int = 0
    score: int | None = None
    satisfaction: str | None = None
    resolved: bool | None = None


class GlobalUploadGroup(BaseModel):
    project_id: str
    id: str
    project_name: str
    filename: str
    loaded_at: str
    conversations: list[GlobalGroupConv]


def _sat_bucket(v: int | None) -> str | None:
    """Bucket de satisfacción (fuente única: report_metrics); None si no evaluada."""
    return satisfaction_bucket(v) if v is not None else None


def _display(contact_name: str | None, external_id: str) -> str:
    """Identidad a mostrar sin PII (B5): el nombre si no parece teléfono, si no el
    pseudónimo estable del cliente. Nunca el teléfono/identificador crudo."""
    if contact_name and not is_phone_like(contact_name):
        return contact_name
    return client_pseudonym(external_id)


def _global_query(org_id: uuid.UUID):
    # Rank links before joining the card: a new run has its own virtual todo,
    # even if the previous review was closed and the new one has no row yet.
    latest = (
        select(
            AuditConversation.id.label("link_id"),
            AuditConversation.conversation_id,
            AuditConversation.project_id,
            AuditConversation.audit_id,
            Audit.public_id.label("audit_public_id"),
            AuditConversation.evaluation_snapshot,
            func.row_number()
            .over(
                partition_by=AuditConversation.conversation_id,
                order_by=(Audit.created_at.desc(), Audit.id.desc()),
            )
            .label("position"),
        )
        .select_from(AuditConversation)
        .join(
            Audit,
            (Audit.id == AuditConversation.audit_id)
            & (Audit.project_id == AuditConversation.project_id)
            & (Audit.org_id == AuditConversation.org_id),
        )
        .where(AuditConversation.org_id == org_id, Audit.status == "active")
        .subquery("latest")
    )
    critical = (
        select(MessageEvaluation.id)
        .where(
            MessageEvaluation.org_id == Conversation.org_id,
            MessageEvaluation.project_id == Conversation.project_id,
            MessageEvaluation.conversation_id == Conversation.id,
            MessageEvaluation.audit_id == latest.c.audit_id,
            MessageEvaluation.severity.in_(("critica", "alta")),
        )
        .correlate(Conversation, latest)
        .exists()
    )
    snapshot = latest.c.evaluation_snapshot
    return (
        select(
            Project.public_id.label("project_public_id"),
            Project.name.label("project_name"),
            Upload.public_id.label("upload_public_id"),
            Upload.filename,
            func.coalesce(Upload.created_at, Conversation.created_at).label("loaded_at"),
            Conversation.public_id,
            Conversation.project_id,
            Conversation.platform,
            Conversation.started_at,
            Conversation.external_id,
            Conversation.contact_name,
            Conversation.preview,
            Conversation.message_count,
            Evaluation.score,
            Evaluation.score_final,
            Evaluation.satisfaction,
            Evaluation.resolution,
            latest.c.link_id,
            latest.c.audit_public_id,
            snapshot["score"].as_integer().label("run_score"),
            snapshot["score_final"].as_integer().label("run_score_final"),
            snapshot["topic"].as_string().label("topic"),
            snapshot["satisfaction"].as_integer().label("run_satisfaction"),
            snapshot["resolution"].as_boolean().label("run_resolution"),
            snapshot["has_veto"].as_boolean().label("has_veto"),
            snapshot["requiere_revision_humana"].as_boolean().label("needs_review"),
            snapshot["segment"].as_string().label("segment"),
            critical.label("critical"),
            ReviewCard.stage,
            ReviewCard.version,
            ReviewCard.assignee_id.is_not(None).label("has_assignee"),
            User.public_id.label("assignee_id"),
            User.full_name,
            User.role,
            User.allowed_project_ids,
            User.supabase_user_id.label("assignee_sub"),
        )
        .select_from(Conversation)
        .join(
            Project,
            (Project.id == Conversation.project_id) & (Project.org_id == Conversation.org_id),
        )
        .outerjoin(
            Upload,
            (Upload.id == Conversation.upload_id)
            & (Upload.project_id == Conversation.project_id)
            & (Upload.org_id == Conversation.org_id),
        )
        .outerjoin(
            latest,
            (latest.c.conversation_id == Conversation.id)
            & (latest.c.project_id == Conversation.project_id)
            & (latest.c.position == 1),
        )
        .outerjoin(
            ReviewCard,
            (ReviewCard.link_id == latest.c.link_id)
            & (ReviewCard.org_id == Conversation.org_id)
            & (ReviewCard.project_id == Conversation.project_id),
        )
        .outerjoin(
            User, (User.public_id == ReviewCard.assignee_id) & (User.org_id == Conversation.org_id)
        )
        .outerjoin(
            Evaluation,
            (Evaluation.conversation_id == Conversation.id)
            & (Evaluation.project_id == Conversation.project_id)
            & (Evaluation.org_id == Conversation.org_id)
            & latest.c.link_id.is_(None),
        )
        .where(
            Conversation.org_id == org_id, Conversation.upload_id.is_(None) | Upload.id.is_not(None)
        )
        .order_by(
            func.coalesce(Upload.created_at, Conversation.created_at).desc(), Conversation.id.desc()
        )
    )


def _global_review(row, actor_sub: str) -> GlobalReview | None:
    if row.link_id is None:
        return None
    # Positive evidence is sufficient even for a historical run. Missing fields
    # cannot establish a clean result and must never inherit another run's score.
    alert = needs_intervention(
        has_veto=bool(row.has_veto),
        needs_review=bool(row.needs_review),
        has_critical_verdict=row.critical,
        problematic=row.segment == "problematico",
    )
    complete = None not in (row.has_veto, row.needs_review, row.segment)
    assigned = bool(row.assignee_id) and has_project_access(row, row.project_id)
    return GlobalReview(
        audit_id=row.audit_public_id,
        id=f"rev_{row.link_id.hex}",
        stage=row.stage or "todo",
        version=row.version or 0,
        assignee_id=row.assignee_id if assigned else None,
        assignee_name=((row.full_name or "").strip() or row.assignee_id) if assigned else None,
        previous_assignee=row.has_assignee and not assigned,
        can_move=assigned and row.role != "reader" and row.assignee_sub == actor_sub,
        needs_intervention=alert if alert or complete else None,
        score=visible_score(row.run_score, row.run_score_final),
        topic=row.topic,
    )


@router.get("/conversations", response_model=list[GlobalUploadGroup])
async def list_all_conversations(
    identity: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_with_tenant_context)],
) -> list[GlobalUploadGroup]:
    """Global summaries in one tenant-scoped read, without loading messages or notes."""
    rows = await session.execute(_global_query(identity.org_id))
    groups: dict[str, GlobalUploadGroup] = {}
    for r in rows:
        group_id = r.upload_public_id or f"sin-carga-{r.project_public_id}"
        if group_id not in groups:
            groups[group_id] = GlobalUploadGroup(
                id=group_id,
                project_id=r.project_public_id,
                project_name=r.project_name,
                filename=(r.filename or "carga.csv") if r.upload_public_id else "Sin carga",
                loaded_at=r.loaded_at.isoformat(),
                conversations=[],
            )
        review = _global_review(r, identity.user_id)
        groups[group_id].conversations.append(
            GlobalGroupConv(
                public_id=r.public_id,
                external_id=client_pseudonym(r.external_id),
                contact_name=_display(r.contact_name, r.external_id),
                preview=r.preview,
                message_count=r.message_count,
                platform=r.platform,
                started_at=r.started_at.isoformat() if r.started_at else None,
                review=review,
                score=review.score if review else visible_score(r.score, r.score_final),
                satisfaction=_sat_bucket(r.run_satisfaction if review else r.satisfaction),
                resolved=r.run_resolution if review else r.resolution,
            )
        )
    return list(groups.values())


@router.get(
    "/conversations/{conversation_public_id}",
    response_model=ConversationDetail,
)
async def get_conversation_detail(
    conversation_public_id: str,
    session: AsyncSession = Depends(get_db_with_tenant_context),
) -> ConversationDetail:
    conv_result = await session.execute(
        select(Conversation).where(Conversation.public_id == conversation_public_id)
    )
    conv = conv_result.scalar_one_or_none()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    messages_result = await session.execute(
        select(Message).where(Message.conversation_id == conv.id).order_by(Message.timestamp.asc())
    )
    messages = messages_result.scalars().all()

    eval_result = await session.execute(
        select(Evaluation).where(Evaluation.conversation_id == conv.id)
    )
    evaluation = eval_result.scalar_one_or_none()

    # Veredictos por mensaje (último por mensaje, de la auditoría más reciente).
    me_rows = (
        (
            await session.execute(
                select(MessageEvaluation)
                .where(MessageEvaluation.conversation_id == conv.id)
                .order_by(MessageEvaluation.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    verdict_by_msg: dict = {}
    for me in me_rows:
        verdict_by_msg[me.message_id] = me  # asc → queda el más reciente

    messages_out: list[MessageOut] = []
    for m in messages:
        v = verdict_by_msg.get(m.id)
        messages_out.append(
            MessageOut(
                # Texto real para el dueño (su data, bajo RLS). La versión
                # anonimizada (content_anonymized) es la que va al LLM.
                public_id=m.public_id,
                role=m.role,
                content=m.content,
                content_anonymized=m.content_anonymized,
                timestamp=m.timestamp.isoformat(),
                label=v.label if v else None,
                issue_type=v.issue_type if v else None,
                severity=v.severity if v else None,
                note=v.note if v else None,
            )
        )

    return ConversationDetail(
        public_id=conv.public_id,
        # B5: pseudónimo + display; nunca el teléfono/identificador crudo.
        external_id=client_pseudonym(conv.external_id),
        platform=conv.platform,
        status=conv.status,
        started_at=conv.started_at.isoformat() if conv.started_at else None,
        contact_name=_display(conv.contact_name, conv.external_id),
        contact_phone=None,  # B5: no exponemos el teléfono crudo
        messages=messages_out,
        evaluation=eval_to_camel(evaluation) if evaluation else None,
    )


@router.delete(
    "/conversations/{conversation_public_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_conversation(
    conversation_public_id: str,
    session: AsyncSession = Depends(get_db_with_tenant_context),
) -> None:
    """Soft-delete de una conversación: setea is_deleted=True en la conversación
    y sus hijos (mensajes, evaluations, verdicts). No borra filas."""
    conv_id = (
        await session.execute(
            select(Conversation.id).where(Conversation.public_id == conversation_public_id)
        )
    ).scalar_one_or_none()
    if conv_id is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    await soft_delete_conversations(session, [conv_id])
    await session.commit()
