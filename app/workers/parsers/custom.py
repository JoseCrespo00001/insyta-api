"""Custom SDK CSV parser — same canonical columns as WATI but emitted by the
Insyta SDK directly. Kept as a separate module so the platform identifier
stays consistent end-to-end.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from app.workers.parsers.base import PARSERS, ConversationDTO
from app.workers.parsers.wati import parse as _wati_parse

_INSTAGRAM_ID = re.compile(r"ig-[0-9a-fA-F]{24}")


def parse(file_bytes: bytes, *, filename: str = "") -> Iterator[ConversationDTO]:
    """Label only threads matching both markers of the browser's inbox export."""
    for conv in _wati_parse(file_bytes):
        conv.platform = (
            "instagram"
            if filename == "instagram-inbox.csv" and _INSTAGRAM_ID.fullmatch(conv.external_id)
            else "custom_sdk"
        )
        yield conv


PARSERS["custom_sdk"] = parse
