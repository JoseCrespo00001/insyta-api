"""GET /api/v1/me — the authenticated user's identity + tenant + org name."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth import CurrentUser, _parse_uuid_list, get_current_user
from app.core.db import tenant_txn
from app.models import Organization, User

router = APIRouter(prefix="/api/v1", tags=["me"])


class MeResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    user_id: str
    email: str
    full_name: str | None
    org_id: uuid.UUID
    org_name: str | None
    role: str
    allowed_project_ids: list[uuid.UUID]


@router.get("/me", response_model=MeResponse)
async def me(current_user: CurrentUser = Depends(get_current_user)) -> MeResponse:
    full_name: str | None = None
    role = "unknown"
    projects = current_user.allowed_project_ids
    org_name: str | None = None
    # Organization names are protected by RLS. Claims alone never imply ownership.
    try:
        async with tenant_txn(current_user.org_id) as session:
            row = (
                await session.execute(
                    select(User.full_name, User.role, User.allowed_project_ids, Organization.name)
                    .join(Organization, Organization.id == User.org_id)
                    .where(
                        User.supabase_user_id == current_user.user_id,
                        User.org_id == current_user.org_id,
                    )
                )
            ).one_or_none()
            if row is not None:
                full_name, role, org_name = row.full_name, row.role, row.name
                projects = _parse_uuid_list(row.allowed_project_ids)
    except (SQLAlchemyError, OSError):
        pass

    return MeResponse(
        user_id=current_user.user_id,
        email=current_user.email,
        full_name=full_name,
        org_id=current_user.org_id,
        org_name=org_name,
        role=role,
        allowed_project_ids=projects,
    )
