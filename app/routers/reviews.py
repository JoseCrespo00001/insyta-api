"""Shared Kanban scoped to a single audit. Only mutations materialize review rows."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, has_project_access
from app.core.db import get_db_with_tenant_context
from app.models import (
    Audit,
    AuditConversation,
    Conversation,
    Project,
    ReviewBoard,
    ReviewCard,
    ReviewEntry,
    User,
)

router = APIRouter(prefix="/api/v1/audits/{audit_public_id}/reviews", tags=["reviews"])
Stage = Literal["todo", "doing", "done"]


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class Member(_Camel):
    id: str
    name: str


class Note(_Camel):
    author_id: str
    author_name: str
    text: str
    created_at: datetime


class Recovery(_Camel):
    author_name: str
    from_id: str
    to_id: str
    reason: str
    created_at: datetime


class Card(_Camel):
    id: str
    conversation_id: str
    assignee_id: str | None
    stage: Stage
    version: int
    started: bool
    notes: list[Note] = Field(default_factory=list)
    recoveries: list[Recovery] = Field(default_factory=list)


class Reviewers(_Camel):
    current_user_id: str
    can_distribute: bool
    members: list[Member]


class ProjectReviewers(Reviewers):
    readers: list[Member]


class Board(Reviewers):
    version: int
    reviewer_ids: list[str]
    cards: list[Card]


class _Versioned(_Camel):
    version: int = Field(ge=0, strict=True)


class Distribution(_Versioned):
    reviewer_ids: list[str] = Field(min_length=1)


class Change(_Versioned):
    stage: Stage | None = None
    assignee_id: str | None = None
    reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
        | None
    ) = None

    @model_validator(mode="after")
    def require_one_action(self):
        if (self.stage is None) == (self.assignee_id is None) or (self.reason and self.stage):
            raise ValueError("Elegí un cambio de estado o una reasignación.")
        return self


class NewNote(_Versioned):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def _name(user: User) -> str:
    return (user.full_name or "").strip() or user.public_id


async def _project_members(
    session: AsyncSession, identity: CurrentUser, project_id: UUID, org_id: UUID
) -> tuple[User, dict[str, User], list[User]]:
    if identity.org_id != org_id:
        raise HTTPException(404, "Proyecto no encontrado.")
    users = await session.scalars(
        select(User).where(User.org_id == org_id).order_by(User.full_name, User.public_id)
    )
    authorized = [u for u in users if has_project_access(u, project_id)]
    actor = next((u for u in authorized if u.supabase_user_id == identity.user_id), None)
    if actor is None:
        raise HTTPException(404, "Proyecto no encontrado.")
    members = {u.public_id: u for u in authorized if u.role != "reader"}
    readers = [u for u in authorized if u.role == "reader"]
    return actor, members, readers


def _can_distribute(actor: User) -> bool:
    return actor.role in {"owner", "admin"}


def _reviewers(actor: User, members: dict[str, User]) -> Reviewers:
    return Reviewers(
        current_user_id=actor.public_id,
        can_distribute=_can_distribute(actor),
        members=[Member(id=u.public_id, name=_name(u)) for u in members.values()],
    )


async def project_reviewers(
    session: AsyncSession, identity: CurrentUser, project_id: UUID, org_id: UUID
) -> ProjectReviewers:
    actor, members, readers = await _project_members(session, identity, project_id, org_id)
    return ProjectReviewers(
        **_reviewers(actor, members).model_dump(),
        readers=[Member(id=u.public_id, name=_name(u)) for u in readers],
    )


def _check_version(actual: int, expected: int) -> None:
    if actual != expected:
        raise HTTPException(409, "La revisión cambió. Actualizá el tablero antes de continuar.")


@dataclass
class _Context:
    session: AsyncSession
    board: ReviewBoard
    actor: User
    members: dict[str, User]
    cards: dict[str, ReviewCard]
    conversations: dict[UUID, str]

    @property
    def can_distribute(self) -> bool:
        return _can_distribute(self.actor)

    def card(self, review_id: str, version: int) -> ReviewCard:
        card = self.cards.get(review_id)
        if card is None:
            raise HTTPException(404, "Revisión no encontrada.")
        _check_version(card.version, version)
        return card

    def distribute(self, payload: Distribution) -> None:
        if not self.can_distribute:
            raise HTTPException(403, "Solo la administración puede repartir revisiones.")
        team = payload.reviewer_ids
        if len(set(team)) != len(team) or not set(team).issubset(self.members):
            raise HTTPException(422, "Elegí integrantes distintos con acceso al proyecto.")
        # A retry remains a no-op even after transfers, notes or stage changes.
        if set(team) == set(self.board.reviewer_ids):
            return
        _check_version(self.board.version, payload.version)
        pending = (card for card in self.cards.values() if not card.started)
        for index, card in enumerate(pending):
            assignee = team[index % len(team)]
            if card.assignee_id != assignee:
                card.assignee_id = assignee
                card.version += 1
                self.session.add(card)
        self.board.reviewer_ids = team
        self.board.version += 1
        self.session.add(self.board)

    def change(self, review_id: str, payload: Change) -> ReviewEntry | None:
        card = self.card(review_id, payload.version)
        mine = card.assignee_id == self.actor.public_id
        entry = None
        if payload.reason:
            if not self.can_distribute:
                raise HTTPException(403, "Solo la administración puede recuperar revisiones.")
            if mine or not card.assignee_id or payload.assignee_id not in self.members:
                raise HTTPException(422, "Elegí una tarjeta ajena y un integrante del proyecto.")
            entry = self.entry(card, payload.reason, to_id=payload.assignee_id)
        elif not mine:
            raise HTTPException(403, "Solo el responsable puede cambiar esta revisión.")
        elif payload.assignee_id is not None:
            if card.stage == "done":
                raise HTTPException(422, "Reabrí la revisión antes de pasarla.")
            if (
                payload.assignee_id not in self.board.reviewer_ids
                or payload.assignee_id not in self.members
            ):
                raise HTTPException(422, "Elegí a otro integrante del reparto.")
        if payload.stage is not None:
            if card.stage == payload.stage:
                return None
            card.stage = payload.stage
        else:
            if payload.assignee_id == card.assignee_id:
                raise HTTPException(422, "Elegí otro responsable.")
            card.assignee_id = payload.assignee_id
        # Returning to 'todo' does not make a started or transferred card redistributable.
        card.started = True
        self.touch(card)
        return entry

    def entry(self, card: ReviewCard, text: str, *, to_id: str | None = None) -> ReviewEntry:
        return ReviewEntry(
            org_id=card.org_id,
            project_id=card.project_id,
            link_id=card.link_id,
            version=card.version + 1,
            author_id=self.actor.public_id,
            author_name=_name(self.actor),
            text=text,
            from_id=card.assignee_id if to_id else None,
            to_id=to_id,
        )

    def touch(self, card: ReviewCard) -> None:
        card.version += 1
        self.board.version += 1
        self.session.add_all([card, self.board])

    async def response(self, entry: ReviewEntry | None = None) -> Board:
        if entry is not None:
            # A note can be the first write to an unassigned card.
            await self.session.flush()
            self.session.add(entry)
        await self.session.flush()
        cards = {
            row.link_id: Card(
                id=key,
                conversation_id=self.conversations[row.link_id],
                assignee_id=row.assignee_id,
                version=row.version,
                stage=row.stage,
                started=row.started,
            )
            for key, row in self.cards.items()
        }
        entries = await self.session.scalars(
            select(ReviewEntry)
            .join(AuditConversation, AuditConversation.id == ReviewEntry.link_id)
            .where(
                AuditConversation.audit_id == self.board.audit_id,
                ReviewEntry.org_id == self.board.org_id,
                ReviewEntry.project_id == self.board.project_id,
            )
            .order_by(ReviewEntry.link_id, ReviewEntry.version)
        )
        for item in entries:
            card = cards.get(item.link_id)
            if card is None:
                continue
            if item.to_id is None:
                card.notes.append(
                    Note(
                        author_id=item.author_id,
                        author_name=item.author_name,
                        text=item.text,
                        created_at=item.created_at,
                    )
                )
            else:
                card.recoveries.append(
                    Recovery(
                        author_name=item.author_name,
                        from_id=item.from_id,
                        to_id=item.to_id,
                        reason=item.text,
                        created_at=item.created_at,
                    )
                )
        return Board(
            version=self.board.version,
            **_reviewers(self.actor, self.members).model_dump(),
            reviewer_ids=[uid for uid in self.board.reviewer_ids if uid in self.members],
            cards=list(cards.values()),
        )


async def _load(
    audit_public_id: str,
    request: Request,
    identity: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_with_tenant_context)],
) -> _Context:
    # This row already exists even for the first distribution. Lock before reading
    # versions, and hold through the tenant transaction. Shared reads see a coherent board.
    audit = await session.scalar(
        select(Audit)
        .join(Project, Project.id == Audit.project_id)
        .where(
            Audit.public_id == audit_public_id,
            Audit.org_id == identity.org_id,
            Project.org_id == identity.org_id,
        )
        .with_for_update(of=Audit, read=request.method == "GET")
    )
    if audit is None:
        raise HTTPException(404, "Auditoría no encontrada.")
    actor, members, _ = await _project_members(session, identity, audit.project_id, audit.org_id)

    scope = {"org_id": audit.org_id, "project_id": audit.project_id}
    board = await session.scalar(select(ReviewBoard).filter_by(audit_id=audit.id, **scope))
    if board is None:
        board = ReviewBoard(audit_id=audit.id, version=0, reviewer_ids=[], **scope)

    rows = await session.execute(
        select(AuditConversation.id, Conversation.public_id, ReviewCard)
        .join(Conversation, Conversation.id == AuditConversation.conversation_id)
        .outerjoin(
            ReviewCard,
            (ReviewCard.link_id == AuditConversation.id)
            & (ReviewCard.org_id == audit.org_id)
            & (ReviewCard.project_id == audit.project_id),
        )
        .where(
            AuditConversation.audit_id == audit.id,
            AuditConversation.org_id == audit.org_id,
            AuditConversation.project_id == audit.project_id,
            Conversation.org_id == audit.org_id,
            Conversation.project_id == audit.project_id,
        )
        .order_by(Conversation.public_id)
    )
    cards, conversations = {}, {}
    for link_id, conversation_id, card in rows:
        conversations[link_id] = conversation_id
        cards[f"rev_{link_id.hex}"] = card or ReviewCard(
            link_id=link_id,
            stage="todo",
            started=False,
            version=0,
            **scope,
        )
    return _Context(session, board, actor, members, cards, conversations)


async def distribute_new_audit(
    session: AsyncSession,
    identity: CurrentUser,
    request: Request,
    audit_public_id: str,
    reviewer_ids: list[str],
    conversation_ids: list[str],
) -> None:
    # Reuse the board's access checks, card order and assignment rules before commit.
    ctx = await _load(audit_public_id, request, identity, session)
    if len(ctx.cards) != len(conversation_ids) or set(ctx.conversations.values()) != set(
        conversation_ids
    ):
        raise HTTPException(422, "Revisá las conversaciones seleccionadas para el reparto.")
    ctx.distribute(Distribution(version=0, reviewer_ids=reviewer_ids))


Context = Annotated[_Context, Depends(_load)]


@router.get("")
async def get_reviews(ctx: Context) -> Board:
    return await ctx.response()


@router.post("/distribute")
async def distribute(payload: Distribution, ctx: Context) -> Board:
    ctx.distribute(payload)
    return await ctx.response()


@router.patch("/{review_id}")
async def change_review(review_id: str, payload: Change, ctx: Context) -> Board:
    return await ctx.response(ctx.change(review_id, payload))


@router.post("/{review_id}/notes")
async def add_note(review_id: str, payload: NewNote, ctx: Context) -> Board:
    card = ctx.card(review_id, payload.version)
    entry = ctx.entry(card, payload.text)
    ctx.touch(card)
    return await ctx.response(entry)
