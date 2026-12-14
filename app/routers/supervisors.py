"""Supervisores por proyecto con datos de empresa y criterios de auditoría."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user
from app.core.db import get_db_with_tenant_context
from app.models import Project, Supervisor
from app.services.soft_delete import soft_delete_supervisor

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["supervisors"])
_tenant_session = Depends(get_db_with_tenant_context)
_identity = Depends(get_current_user)


class _CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AuditSettingsInput(_CamelModel):
    """Evita ejecutar o guardar una configuración distinta de la solicitada."""

    @model_validator(mode="before")
    @classmethod
    def validate_selection(cls, data: object) -> object:
        if isinstance(data, dict):
            for key in ("flujoId", "flujo_id", "flow_id", "flowId"):
                value = data.get(key)
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                # Un error de validación del modelo devolvería también los adjuntos.
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"El campo {key} ya no está disponible. Quitalo y volvé a intentar.",
                )
        return data


class SupervisorPayload(AuditSettingsInput):
    name: str
    knowledge_base: str | None = None
    attached_data: dict | None = None
    default_objective: str | None = None
    default_emphasis: list[str] | None = None
    default_free_text: str | None = None


class SupervisorOut(_CamelModel):
    id: str
    name: str
    knowledge_base: str | None
    attached_data: dict | None
    attached_keys: list[str]
    default_objective: str | None
    default_emphasis: list[str] | None
    default_free_text: str | None
    created_at: str


def _to_out(sup: Supervisor) -> SupervisorOut:
    return SupervisorOut(
        id=sup.public_id,
        name=sup.name,
        knowledge_base=sup.knowledge_base,
        attached_data=sup.attached_data,
        attached_keys=sorted((sup.attached_data or {}).keys()),
        default_objective=sup.default_objective,
        default_emphasis=sup.default_emphasis,
        default_free_text=sup.default_free_text,
        created_at=sup.created_at.isoformat(),
    )


@router.post(
    "/projects/{project_public_id}/supervisors",
    response_model=SupervisorOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_supervisor(
    project_public_id: str,
    payload: SupervisorPayload,
    current_user: CurrentUser = _identity,
    session: AsyncSession = _tenant_session,
) -> SupervisorOut:
    project_id = (
        await session.execute(
            select(Project.id).where(Project.public_id == project_public_id)
        )
    ).scalar_one_or_none()
    if project_id is None:
        raise HTTPException(status_code=404, detail="Project not found")

    sup_id = uuid.uuid4()
    supervisor = Supervisor(
        id=sup_id,
        public_id=f"sup_{sup_id.hex[:24]}",
        org_id=current_user.org_id,
        project_id=project_id,
        name=payload.name,
        knowledge_base=payload.knowledge_base,
        attached_data=payload.attached_data,
        default_objective=payload.default_objective,
        default_emphasis=payload.default_emphasis,
        default_free_text=payload.default_free_text,
    )
    session.add(supervisor)
    await session.commit()
    logger.info(
        "[SUPERVISORS] Created %s project=%s", supervisor.public_id, project_public_id
    )
    return _to_out(supervisor)


@router.get(
    "/projects/{project_public_id}/supervisors",
    response_model=list[SupervisorOut],
)
async def list_supervisors(
    project_public_id: str,
    session: AsyncSession = _tenant_session,
) -> list[SupervisorOut]:
    project_id = (
        await session.execute(
            select(Project.id).where(Project.public_id == project_public_id)
        )
    ).scalar_one_or_none()
    if project_id is None:
        raise HTTPException(status_code=404, detail="Project not found")

    sups = (
        (
            await session.execute(
                select(Supervisor)
                .where(Supervisor.project_id == project_id)
                .order_by(Supervisor.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_to_out(sup) for sup in sups]


@router.get("/supervisors/{supervisor_public_id}", response_model=SupervisorOut)
async def get_supervisor(
    supervisor_public_id: str,
    session: AsyncSession = _tenant_session,
) -> SupervisorOut:
    sup = (
        await session.execute(
            select(Supervisor).where(Supervisor.public_id == supervisor_public_id)
        )
    ).scalar_one_or_none()
    if sup is None:
        raise HTTPException(status_code=404, detail="Supervisor not found")
    return _to_out(sup)


@router.put("/supervisors/{supervisor_public_id}", response_model=SupervisorOut)
async def update_supervisor(
    supervisor_public_id: str,
    payload: SupervisorPayload,
    session: AsyncSession = _tenant_session,
) -> SupervisorOut:
    sup = (
        await session.execute(
            select(Supervisor).where(Supervisor.public_id == supervisor_public_id)
        )
    ).scalar_one_or_none()
    if sup is None:
        raise HTTPException(status_code=404, detail="Supervisor not found")

    sup.name = payload.name
    sup.knowledge_base = payload.knowledge_base
    sup.attached_data = payload.attached_data
    sup.default_objective = payload.default_objective
    sup.default_emphasis = payload.default_emphasis
    sup.default_free_text = payload.default_free_text
    await session.commit()
    return _to_out(sup)


@router.delete(
    "/supervisors/{supervisor_public_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_supervisor(
    supervisor_public_id: str,
    session: AsyncSession = _tenant_session,
) -> None:
    sup_id = (
        await session.execute(
            select(Supervisor.id).where(Supervisor.public_id == supervisor_public_id)
        )
    ).scalar_one_or_none()
    if sup_id is None:
        raise HTTPException(status_code=404, detail="Supervisor not found")
    await soft_delete_supervisor(session, sup_id)
    await session.commit()
