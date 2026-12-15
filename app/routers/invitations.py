"""Single-use links for joining one project. Only the digest is persisted."""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (
    CurrentUser,
    TokenIdentity,
    get_current_user,
    get_token_identity,
    has_project_access,
)
from app.core.db import async_session_factory, get_db_with_tenant_context, set_tenant_context
from app.core.ratelimit import limiter
from app.models import Organization, Project, ProjectInvitation, User
from app.routers.auth import lock_identity

router = APIRouter(prefix="/api/v1", tags=["invitations"])
Session = Annotated[AsyncSession, Depends(get_db_with_tenant_context)]
Actor = Annotated[CurrentUser, Depends(get_current_user)]
Identity = Annotated[TokenIdentity, Depends(get_token_identity)]
PATH = "/projects/{project_public_id}/invitations"


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class NewInvitation(_Camel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        address = value.strip().lower()
        local, _, domain = address.partition("@")
        labels = domain.split(".")
        if (
            not re.fullmatch(r"[a-z0-9_+%'-]+(?:\.[a-z0-9_+%'-]+)*", local)
            or len(local) > 64
            or len(labels) < 2
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
            )
        ):
            raise ValueError("Correo inválido.")
        return address


class Invitation(_Camel):
    id: UUID
    email: str
    created_at: datetime
    expires_at: datetime
    status: Literal["pending", "accepted", "expired"]


class Contact(_Camel):
    id: str
    email: str
    role: str


class Invitations(_Camel):
    invitations: list[Invitation]
    contacts: list[Contact]


class Created(Invitation):
    token: str


class Acceptance(_Camel):
    token: SecretStr


class Joined(_Camel):
    org_id: UUID
    project_id: str
    role: str


class Membership(_Camel):
    org_id: UUID
    name: str
    role: str


class Memberships(_Camel):
    current_org_id: UUID
    organizations: list[Membership]


def _summary(row: ProjectInvitation, recipient: Contact | None = None) -> Invitation:
    return Invitation(
        id=row.id,
        email=recipient.email if row.accepted_at and recipient else row.email,
        created_at=row.created_at,
        expires_at=row.expires_at,
        status="accepted"
        if row.accepted_at
        else "expired"
        if row.expires_at <= datetime.now(UTC)
        else "pending",
    )


async def _admin_project(session: AsyncSession, actor: CurrentUser, public_id: str) -> UUID:
    if session.info.get("member_role") not in {"owner", "admin"}:
        raise HTTPException(403, "Solo la administración puede gestionar invitaciones.")
    project_id = await session.scalar(
        select(Project.id).where(Project.public_id == public_id, Project.org_id == actor.org_id)
    )
    if not project_id:
        raise HTTPException(404, "Proyecto no encontrado.")
    await session.execute(
        text("SELECT set_config('app.invitation_admin', :sub, true)"), {"sub": actor.user_id}
    )
    return project_id


@router.get(PATH)
async def list_invitations(project_public_id: str, session: Session, actor: Actor) -> Invitations:
    project = await _admin_project(session, actor, project_public_id)
    invitations = await session.scalars(
        select(ProjectInvitation)
        .where(ProjectInvitation.org_id == actor.org_id, ProjectInvitation.project_id == project)
        .order_by(ProjectInvitation.created_at.desc())
    )
    members = await session.scalars(
        select(User).where(User.org_id == actor.org_id).order_by(User.email)
    )
    contacts = {
        member.id: Contact(id=member.public_id, email=member.email, role=member.role)
        for member in members
        if has_project_access(member, project)
    }
    return Invitations(
        invitations=[
            _summary(
                row, contacts.get(row.accepted_by_user_id) if row.accepted_by_user_id else None
            )
            for row in invitations
        ],
        contacts=list(contacts.values()),
    )


@router.post(PATH, status_code=201)
@limiter.limit("20/minute")
async def create_invitation(
    request: Request,
    response: Response,
    project_public_id: str,
    payload: NewInvitation,
    session: Session,
    actor: Actor,
) -> Created:
    project = await _admin_project(session, actor, project_public_id)
    # Two concurrent clicks must not create two usable links.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:recipient, 1))"),
        {"recipient": f"{project}:{payload.email}"},
    )
    members = await session.scalars(
        select(User).where(User.org_id == actor.org_id, func.lower(User.email) == payload.email)
    )
    if actor.email.lower() == payload.email or any(has_project_access(u, project) for u in members):
        raise HTTPException(409, "La cuenta ya tiene acceso al proyecto.")
    now = datetime.now(UTC)
    pending = await session.scalar(
        select(ProjectInvitation.id).where(
            ProjectInvitation.org_id == actor.org_id,
            ProjectInvitation.project_id == project,
            ProjectInvitation.email == payload.email,
            ProjectInvitation.accepted_at.is_(None),
            ProjectInvitation.expires_at > now,
        )
    )
    if pending:
        raise HTTPException(409, "Ya hay una invitación vigente para ese correo.")
    token = secrets.token_urlsafe(32)
    invite = ProjectInvitation(
        id=uuid4(),
        org_id=actor.org_id,
        project_id=project,
        inviter_id=session.info["member_id"],
        email=payload.email,
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        created_at=now,
        expires_at=now + timedelta(hours=48),
    )
    session.add(invite)
    await session.flush()
    response.headers["Cache-Control"] = "no-store"
    return Created(**_summary(invite).model_dump(), token=token)


@router.post("/invitations/accept")
@limiter.limit("20/minute")
async def accept_invitation(request: Request, payload: Acceptance, identity: Identity) -> Joined:
    token = payload.token.get_secret_value()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise HTTPException(404, "Invitación inválida.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    async with async_session_factory.begin() as session:
        await lock_identity(session, identity.user_id)
        await session.execute(
            text("SELECT set_config('app.invitation_hash', :digest, true)"), {"digest": digest}
        )
        invite = await session.scalar(
            select(ProjectInvitation)
            .where(ProjectInvitation.token_hash == digest)
            .with_for_update()
        )
        if not invite:
            raise HTTPException(404, "Invitación inválida.")
        now = datetime.now(UTC)
        if invite.accepted_at or invite.expires_at <= now:
            raise HTTPException(410, "La invitación venció o ya se usó.")
        if identity.email.lower() != invite.email:
            raise HTTPException(403, "Ingresá con el correo invitado.")
        if not identity.email_verified and not await session.scalar(
            text("SELECT public.insyta_email_confirmed(:subject, :email)"),
            {"subject": identity.user_id, "email": invite.email},
        ):
            raise HTTPException(403, "Confirmá el correo de tu cuenta.")
        await set_tenant_context(
            session, org_id=invite.org_id, allowed_project_ids=[invite.project_id]
        )
        project = await session.scalar(
            select(Project.public_id)
            .join(User, User.org_id == Project.org_id)
            .where(
                Project.id == invite.project_id,
                Project.org_id == invite.org_id,
                User.id == invite.inviter_id,
                User.role.in_(["owner", "admin"]),
            )
            .with_for_update(read=True)
        )
        if not project:
            raise HTTPException(410, "Invitación no disponible.")
        member = await session.scalar(
            select(User)
            .where(User.org_id == invite.org_id, User.supabase_user_id == identity.user_id)
            .with_for_update()
        )
        if member is None:
            conflict = await session.scalar(
                select(User.id).where(
                    User.org_id == invite.org_id, func.lower(User.email) == invite.email
                )
            )
            if conflict:
                raise HTTPException(409, "El correo ya está vinculado a otra cuenta.")
            primary = await session.scalar(
                select(User.id).where(
                    User.supabase_user_id == identity.user_id, User.is_primary.is_(True)
                )
            )
            uid = uuid4()
            member = User(
                id=uid,
                public_id=f"usr_{uid.hex[:24]}",
                supabase_user_id=identity.user_id,
                email=invite.email,
                full_name=identity.full_name,
                org_id=invite.org_id,
                role="viewer",
                allowed_project_ids=[str(invite.project_id)],
                is_primary=primary is None,
            )
            session.add(member)
            # Insert the membership before updating the invitation's foreign key.
            await session.flush()
        elif member.role == "reader":
            raise HTTPException(403, "La cuenta solo tiene permiso de lectura.")
        elif not has_project_access(member, invite.project_id):
            member.allowed_project_ids = [
                *(member.allowed_project_ids or []),
                str(invite.project_id),
            ]
        if identity.full_name and not (member.full_name or "").strip():
            member.full_name = identity.full_name
        invite.accepted_by_user_id = member.id
        invite.accepted_at = now
        await session.flush()
        return Joined(org_id=invite.org_id, project_id=project, role=member.role)


@router.get("/auth/organizations")
async def organizations(actor: Actor) -> Memberships:
    async with async_session_factory.begin() as session:
        rows = (
            await session.execute(
                select(User.org_id, User.role)
                .where(User.supabase_user_id == actor.user_id)
                .order_by(User.is_primary.desc(), User.created_at, User.id)
            )
        ).all()
        if not any(row.org_id == actor.org_id for row in rows):
            raise HTTPException(403, "Organización no disponible.")
        memberships = []
        for row in rows:
            # RLS requires one org at a time; only IDs from this subject's memberships.
            await session.execute(
                text("SELECT set_config('app.current_org', :org, true)"), {"org": str(row.org_id)}
            )
            name = await session.scalar(
                select(Organization.name).where(Organization.id == row.org_id)
            )
            if name:
                memberships.append(Membership(org_id=row.org_id, name=name, role=row.role))
    return Memberships(current_org_id=actor.org_id, organizations=memberships)
