"""Project CRUD.

POST /api/v1/projects creates a project under the caller's org. RLS enforces
org isolation; uniqueness is `(org_id, slug)`. The slug is derived from the name
when not provided (the dashboard's new-project dialog only sends a name).
"""

from __future__ import annotations

import logging
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user
from app.core.db import get_db_with_tenant_context
from app.models import Agent, Conversation, Evaluation, Project
from app.services.report_metrics import quality_summary_query, rounded_metric
from app.services.soft_delete import soft_delete_project

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["projects"])
_tenant_session = Depends(get_db_with_tenant_context)
_identity = Depends(get_current_user)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or f"project-{uuid.uuid4().hex[:8]}"


class ProjectCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {"name": "Bot Ventas Q1", "description": "Sales WhatsApp bot"}
        }
    )

    name: str = Field(..., min_length=1, max_length=200)
    slug: str | None = Field(default=None, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    description: str | None = Field(default=None, max_length=2000)


class ProjectCreateResponse(BaseModel):
    public_id: str = Field(serialization_alias="publicId")
    name: str
    slug: str

    model_config = ConfigDict(populate_by_name=True)


class ProjectListItem(BaseModel):
    public_id: str = Field(serialization_alias="publicId")
    name: str
    agent_count: int = Field(serialization_alias="agentCount")
    conversation_count: int = Field(serialization_alias="conversationCount")
    score: int | None
    scored_conversations: int = Field(serialization_alias="scoredConversations")
    updated_at: str = Field(serialization_alias="updatedAt")
    company_context: str | None = Field(default=None, serialization_alias="companyContext")

    model_config = ConfigDict(populate_by_name=True)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    company_context: str | None = Field(default=None, max_length=8000)

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


@router.get("/projects", response_model=list[ProjectListItem])
async def list_projects(
    session: AsyncSession = _tenant_session,
) -> list[ProjectListItem]:
    projects = (
        (await session.execute(select(Project).order_by(Project.created_at.desc()))).scalars().all()
    )
    return [await _project_item(session, project) for project in projects]


async def _project_item(session: AsyncSession, project: Project) -> ProjectListItem:
    # Use the same aggregates for the list and the result of a metadata edit.
    row = (
        await session.execute(
            quality_summary_query()
            .where(Evaluation.project_id == project.id)
            .add_columns(
                select(func.count(Agent.id))
                .where(Agent.project_id == project.id)
                .scalar_subquery()
                .label("agents"),
                select(func.count(Conversation.id))
                .where(Conversation.project_id == project.id)
                .scalar_subquery()
                .label("conversations"),
            )
        )
    ).one()
    return ProjectListItem(
        public_id=project.public_id,
        name=project.name,
        agent_count=row.agents,
        conversation_count=row.conversations,
        score=rounded_metric(row.avg_score),
        scored_conversations=row.scored,
        updated_at=project.updated_at.isoformat(),
        company_context=project.company_context,
    )


@router.patch("/projects/{project_public_id}", response_model=ProjectListItem)
async def update_project(
    project_public_id: str,
    payload: ProjectUpdate,
    session: AsyncSession = _tenant_session,
) -> ProjectListItem:
    project = (
        await session.execute(select(Project).where(Project.public_id == project_public_id))
    ).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    data = payload.model_dump(exclude_unset=True)
    if data.get("name"):
        project.name = data["name"]
    if "description" in data:
        project.description = data["description"]
    if "company_context" in data:
        project.company_context = data["company_context"]
    await session.flush()
    await session.refresh(project, ["updated_at"])
    return await _project_item(session, project)


@router.delete("/projects/{project_public_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_public_id: str,
    session: AsyncSession = _tenant_session,
) -> None:
    """Soft-delete del proyecto y todo lo suyo (agentes, conversaciones,
    auditorías, uploads, mejoras): setea is_deleted=True en toda la cascada. No
    borra filas — la data queda en la DB y las lecturas la filtran."""
    project = await session.scalar(
        select(Project).where(Project.public_id == project_public_id).with_for_update()
    )
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    # The unique organization/slug constraint includes archived rows. Use a
    # reserved prefix outside ProjectCreate's alphabet so the name is reusable.
    project.slug = f"_deleted_{project.id.hex}"
    await soft_delete_project(session, project.id)
    await session.commit()


@router.post(
    "/projects",
    response_model=ProjectCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project(
    payload: ProjectCreate,
    current_user: CurrentUser = _identity,
    session: AsyncSession = _tenant_session,
) -> ProjectCreateResponse:
    if session.info.get("member_role") in {"member", "editor", "viewer", "reader"}:
        raise HTTPException(status_code=403, detail="Solo administración puede crear proyectos")
    slug = payload.slug or _slugify(payload.name)
    public_id = f"proj_{uuid.uuid4().hex[:24]}"

    project = Project(
        public_id=public_id,
        org_id=current_user.org_id,
        slug=slug,
        name=payload.name,
        description=payload.description,
    )
    session.add(project)
    try:
        await session.flush()
    except IntegrityError as exc:
        logger.info(
            "[PROJECTS] Duplicate slug org_id=%s slug=%s",
            current_user.org_id,
            slug,
        )
        raise HTTPException(
            status_code=409,
            detail=f"Project slug '{slug}' already exists in this organization",
        ) from exc

    logger.info(
        "[PROJECTS] Created public_id=%s org_id=%s slug=%s",
        public_id,
        current_user.org_id,
        slug,
    )
    return ProjectCreateResponse(public_id=public_id, name=payload.name, slug=slug)
