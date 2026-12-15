"""Project improvements, review status and on-demand reply simulations."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user
from app.core.db import get_db_with_tenant_context
from app.core.ratelimit import limiter
from app.llm.credentials import DEEPSEEK_MODEL
from app.llm.simulation import Assessment, judge_replies, simulate_reply
from app.models import (
    Audit,
    AuditConversation,
    Conversation,
    Improvement,
    ImprovementConversation,
    Message,
    MessageEvaluation,
    Organization,
    Project,
    Supervisor,
)
from app.services.audit_sources import format_source_of_truth
from app.services.llm_keys import get_org_llm_key, missing_key_detail
from app.services.report_metrics import is_phone_like, visible_score
from app.services.reputation import client_pseudonym
from app.services.validators.cbu import redact_cbus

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


class SimulationInput(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, str_strip_whitespace=True, extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)
    instruction: str = Field(min_length=1, max_length=4000)


class SimulationResult(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
    audit_id: str
    conversation_id: str
    message_id: str
    customer: str
    original: str
    proposed: str
    model: str
    source_names: list[str]


class ValidationInput(SimulationInput):
    criterion: str = Field(min_length=1, max_length=1000)


class ValidationResult(SimulationResult):
    criterion: str
    before: Assessment
    after: Assessment
    source_version: str


@dataclass(repr=False)
class _Turn:
    customer: str
    original: str
    anonymized: str | None
    history: list[dict]
    sources: dict[str, str]
    key: str

    async def simulate(self, audit_id: str, payload: SimulationInput) -> SimulationResult:
        proposed = await simulate_reply(
            key=self.key,
            instruction=payload.instruction,
            history=self.history,
            sources=self.sources,
        )
        return SimulationResult(
            audit_id=audit_id,
            conversation_id=payload.conversation_id,
            message_id=payload.message_id,
            customer=self.customer,
            original=self.original,
            proposed=proposed,
            model=DEEPSEEK_MODEL,
            source_names=list(self.sources),
        )


async def _load_turn(
    project_public_id: str,
    audit_public_id: str,
    payload: SimulationInput,
    identity: CurrentUser,
    session: AsyncSession,
) -> _Turn:
    stmt = (
        select(
            Project.id.label("project_id"),
            Project.company_context,
            Audit.status,
            Audit.supervisor_id,
            Supervisor.id.label("source_id"),
            Supervisor.knowledge_base,
            Supervisor.attached_data,
            Conversation.id.label("conversation_id"),
            Message.seq,
            Message.content.label("original"),
            Message.content_anonymized.label("anonymized"),
        )
        .select_from(Project)
        .join(Audit, Audit.project_id == Project.id)
        .join(AuditConversation, AuditConversation.audit_id == Audit.id)
        .join(Conversation, Conversation.id == AuditConversation.conversation_id)
        .join(Message, Message.conversation_id == Conversation.id)
        .join(
            MessageEvaluation,
            and_(
                MessageEvaluation.message_id == Message.id,
                MessageEvaluation.audit_id == Audit.id,
                MessageEvaluation.conversation_id == Conversation.id,
            ),
        )
        .outerjoin(
            Supervisor,
            and_(
                Supervisor.id == Audit.supervisor_id,
                Supervisor.project_id == Project.id,
                Supervisor.org_id == Project.org_id,
            ),
        )
        .where(
            Project.org_id == identity.org_id,
            Project.public_id == project_public_id,
            Audit.public_id == audit_public_id,
            Audit.org_id == Project.org_id,
            AuditConversation.included_in_report.is_(True),
            Conversation.public_id == payload.conversation_id,
            Message.public_id == payload.message_id,
            Message.role == "assistant",
            MessageEvaluation.label.in_(("warning", "error")),
        )
    )
    for entity in (AuditConversation, Conversation, Message, MessageEvaluation):
        stmt = stmt.where(entity.org_id == Project.org_id, entity.project_id == Project.id)

    turn = (await session.execute(stmt)).one_or_none()
    if turn is None:
        raise HTTPException(404, "El mensaje no pertenece a los hallazgos de esta auditoría.")
    if turn.status not in {"active", "archived"}:
        raise HTTPException(409, "Elegí una auditoría terminada.")
    if turn.supervisor_id and not turn.source_id:
        raise HTTPException(409, "El supervisor de la auditoría ya no está disponible.")

    sources = {}
    knowledge = (turn.knowledge_base or "").strip() or (turn.company_context or "").strip()
    if knowledge:
        sources["Base de conocimiento"] = redact_cbus(knowledge)
    format_source_of_truth(turn.attached_data, documents=sources, label_partial=True)
    if not sources:
        raise HTTPException(409, "La auditoría necesita fuentes del negocio para simular.")

    rows = await session.execute(
        select(Message.role, Message.content, Message.content_anonymized)
        .where(
            Message.org_id == identity.org_id,
            Message.project_id == turn.project_id,
            Message.conversation_id == turn.conversation_id,
            Message.seq < turn.seq,
            Message.role.in_(("user", "assistant")),
        )
        .order_by(Message.seq)
    )
    history = []
    customer = None
    for row in rows:
        if row.role == "user":
            customer = row.content
        if not (row.content_anonymized or "").strip():
            raise HTTPException(409, "El historial no está preparado para simular.")
        history.append({"role": row.role, "content": redact_cbus(row.content_anonymized)})
    if not customer or not customer.strip() or not turn.original.strip():
        raise HTTPException(409, "Falta la consulta del cliente o la respuesta original.")
    key = get_org_llm_key(await session.get(Organization, identity.org_id), "deepseek")
    if not key:
        raise HTTPException(402, missing_key_detail("deepseek"))

    # Return the connection to the pool before waiting for the remote provider.
    await session.commit()
    return _Turn(customer, turn.original, turn.anonymized, history, sources, key)


@router.post("/projects/{project_public_id}/audits/{audit_public_id}/simulate")
@limiter.limit("10/minute")
async def simulate(
    request: Request,
    project_public_id: str,
    audit_public_id: str,
    payload: SimulationInput,
    identity: Annotated[CurrentUser, Depends(get_current_user)],
    session: AsyncSession = _tenant_session,
) -> SimulationResult:
    """Replay one flagged reply using the current sources and only earlier turns."""
    turn = await _load_turn(project_public_id, audit_public_id, payload, identity, session)
    return await turn.simulate(audit_public_id, payload)


@router.post("/projects/{project_public_id}/audits/{audit_public_id}/validate-improvement")
@limiter.limit("10/minute")
async def validate_improvement(
    request: Request,
    project_public_id: str,
    audit_public_id: str,
    payload: ValidationInput,
    identity: Annotated[CurrentUser, Depends(get_current_user)],
    session: AsyncSession = _tenant_session,
) -> ValidationResult:
    """Compare one flagged reply with a simulation against the same current documents."""
    turn = await _load_turn(project_public_id, audit_public_id, payload, identity, session)
    if not turn.anonymized or not turn.anonymized.strip():
        raise HTTPException(409, "La respuesta original no está preparada para validar.")
    if len(turn.anonymized) > 4000:
        raise HTTPException(409, "La respuesta supera el límite de 4000 caracteres para validar.")
    if all(name.endswith(" (parcial)") for name in turn.sources):
        raise HTTPException(409, "Necesitás al menos una fuente completa para validar.")
    result = await turn.simulate(audit_public_id, payload)
    before, after = await judge_replies(
        key=turn.key,
        history=turn.history,
        sources=turn.sources,
        criterion=payload.criterion,
        original=turn.anonymized,
        proposed=result.proposed,
    )
    # Identical replies cannot demonstrate an improvement or regression.
    if before.verdict != after.verdict and any(
        result.proposed.split() == text.split()
        for text in (turn.original, redact_cbus(turn.anonymized))
    ):
        before = after = Assessment(
            verdict="sin_evidencia",
            reason="El evaluador dio resultados distintos a respuestas idénticas.",
        )
    canonical = json.dumps(turn.sources, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return ValidationResult(
        **result.model_dump(),
        criterion=payload.criterion,
        before=before,
        after=after,
        source_version=hashlib.sha256(canonical.encode()).hexdigest(),
    )
