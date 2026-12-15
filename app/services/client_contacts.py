"""Contact fields for the separate, administrator-only CSV."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import uuid
from collections.abc import Iterable
from typing import Literal

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Conversation
from app.services.report_metrics import is_phone_like

ContactFields = Literal["names", "phones", "both"]
_ALIAS = re.compile(
    r"(?:#?cliente #[0-9a-f]{6}|[0-9a-f]{64}|Grupo · [0-9a-f]{6}|Usuario de Instagram|Sin nombre)",
    re.I,
)


def normalize_contact_phone(value: str | None) -> str | None:
    """Accept a phone field, never fragments extracted from free text."""
    raw = (value or "").strip()
    if not re.fullmatch(r"\+?(?:[0-9]|\([0-9]+\))[0-9 ().-]*[0-9]", raw):
        return None
    if re.fullmatch(r"[0-9]{4}[-.][0-9]{2}[-.][0-9]{2}", raw):
        return None
    digits = re.sub(r"[^0-9]", "", raw)
    if not 8 <= len(digits) <= 15:
        return None
    return "+" + digits if raw.startswith("+") else digits


def _contact_name(value: str | None, external_id: str) -> str:
    name = " ".join((value or "").split()).strip("\ufeff\u200b").strip()
    if (
        name == external_id
        or _ALIAS.fullmatch(name)
        or is_phone_like(name)
        or normalize_contact_phone(name)
    ):
        return ""
    return name


def _contact_phone(value: str | None, external_id: str) -> str:
    phone = normalize_contact_phone(value)
    if not phone:
        return ""
    # Older workers copied a normalized numeric conversation ID to contact_phone.
    # Without provenance the two values are indistinguishable, so omit the number.
    legacy = re.sub(r"[\s().-]", "", external_id)
    return "" if phone == legacy else phone


def safe_contact_cell(value: str) -> str:
    # CSV quoting protects delimiters, but spreadsheet formulas need text mode.
    prefix = unicodedata.normalize("NFKC", value.lstrip().lstrip("\ufeff\u200b").lstrip()[:1])
    return "'" + value if prefix.startswith(("=", "+", "-", "@")) else value


def contacts_csv(
    rows: Iterable[tuple[str, str | None, str | None]], fields: ContactFields
) -> bytes:
    """Rows arrive newest first. Keep the latest available value for each field."""
    names, phones = fields != "phones", fields != "names"
    contacts: dict[str, tuple[str, str]] = {}
    for external_id, raw_name, raw_phone in rows:
        name, phone = contacts.get(external_id, ("", ""))
        if names and not name:
            name = _contact_name(raw_name, external_id)
        if phones and not phone:
            phone = _contact_phone(raw_phone, external_id)
        if name or phone:
            contacts[external_id] = name, phone
    if not contacts:
        return b""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow((["Nombre"] if names else []) + (["Teléfono"] if phones else []))
    for name, phone in contacts.values():
        writer.writerow(
            ([safe_contact_cell(name)] if names else []) + ([safe_contact_cell(phone)] if phones else [])
        )
    return output.getvalue().encode("utf-8-sig")


async def export_contacts(
    session: AsyncSession, project_id: uuid.UUID, fields: ContactFields
) -> bytes:
    rows = await session.execute(
        select(
            Conversation.external_id,
            Conversation.contact_name if fields != "phones" else literal(None),
            Conversation.contact_phone if fields != "names" else literal(None),
        )
        .where(Conversation.project_id == project_id)
        .order_by(
            func.coalesce(Conversation.started_at, Conversation.created_at).desc(),
            Conversation.id.desc(),
        )
    )
    return contacts_csv(rows.tuples(), fields)
