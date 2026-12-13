"""Synthetic Instagram import, without database, broker or network access."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.workers import processor
from app.workers.parsers import MessageDTO, custom, get_parser

THREAD = "ig-" + "ab12" * 6
NAME = "instagram-inbox.csv"


def csv_bytes(thread):
    return (
        "conversation_id,role,content,timestamp\r\n"
        f'{thread},assistant,"Texto, con\nsalto",2026-01-01T02:00:00Z\r\n'
        f"{thread},user,Hola,2026-01-01T01:00:00Z\r\n"
    ).encode()


@pytest.mark.parametrize(
    ("name", "thread", "expected"),
    [
        (NAME, THREAD, "instagram"),
        (NAME, THREAD.upper().replace("IG-", "ig-"), "instagram"),
        (NAME, THREAD[:-1], "custom_sdk"),
        (NAME, THREAD + "0", "custom_sdk"),
        (NAME, THREAD[:-1] + "g", "custom_sdk"),
        ("other.csv", THREAD, "custom_sdk"),
        ("folder/" + NAME, THREAD, "custom_sdk"),
        (NAME.upper(), THREAD, "custom_sdk"),
    ],
)
def test_both_markers_required(name, thread, expected):
    [conv] = custom.parse(csv_bytes(thread), filename=name)
    assert conv.platform == expected
    assert [(m.role, m.content) for m in conv.messages] == [
        ("user", "Hola"),
        ("assistant", "Texto, con\nsalto"),
    ]
    assert next(get_parser("custom_sdk")(csv_bytes(thread))).platform == "custom_sdk"


@pytest.mark.asyncio
async def test_processor_forwards_filename_and_classifies_per_thread(monkeypatch):
    upload_id, org_id = uuid4(), uuid4()
    meta = {
        "filename": NAME,
        "org_id": str(org_id),
        "project_id": str(uuid4()),
        "agent_id": str(uuid4()),
    }
    payload = csv_bytes(THREAD) + b"other,user,Hola,2026-01-01T01:00:00Z\r\n"
    monkeypatch.setattr(
        processor, "_load_upload_blob", AsyncMock(return_value=(payload, "custom_sdk", meta))
    )
    monkeypatch.setattr(processor, "_set_upload_status", AsyncMock())
    process = AsyncMock(return_value={"new_conversations": 2, "duplicate_conversations": 0})
    monkeypatch.setattr(processor, "process_conversations", process)
    await processor._run(upload_id, org_id)
    assert [c.platform for c in process.await_args.kwargs["parsed"]] == ["instagram", "custom_sdk"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 500, 501, 30000])
async def test_long_thread_batches_have_one_continuous_sequence(monkeypatch, count):
    session = AsyncMock(spec=AsyncSession)
    dto = MessageDTO("user", "Hola", datetime.now(UTC))
    monkeypatch.setattr(processor, "anonymize_batch", lambda texts: ["anon"] * len(texts))
    table = Mock()
    table.insert.return_value.values.side_effect = lambda rows: rows
    monkeypatch.setattr(processor, "Message", SimpleNamespace(__table__=table))
    conv_id = uuid4()
    saved = await processor._persist_messages(
        session, conversation_id=conv_id, project_id=uuid4(), org_id=uuid4(), dtos=[dto] * count
    )
    chunks = [call.args[0] for call in session.execute.await_args_list]
    assert saved == count
    assert [len(chunk) for chunk in chunks] == [min(500, count - i) for i in range(0, count, 500)]
    assert [row["seq"] for chunk in chunks for row in chunk] == list(range(count))
    assert all(row["conversation_id"] == conv_id for chunk in chunks for row in chunk)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_write_fails", [False, True])
async def test_upload_error_does_not_leak_input(monkeypatch, caplog, status_write_fails):
    marker = "synthetic-private-message"
    monkeypatch.setattr(processor, "_run", AsyncMock(side_effect=ValueError(marker)))
    status = AsyncMock(side_effect=RuntimeError(marker) if status_write_fails else None)
    monkeypatch.setattr(processor, "_set_upload_status", status)
    monkeypatch.setattr(processor, "engine", AsyncMock())
    with pytest.raises(RuntimeError) as exc:
        await processor._run_and_dispose(uuid4(), uuid4())
    assert status.await_args.kwargs["status"] == "failed"
    assert status.await_args.kwargs["error_message"] == str(exc.value)
    assert marker not in str(exc.value) + caplog.text
    assert exc.value.__context__ is None
    assert exc.value.__cause__ is None


@pytest.mark.asyncio
async def test_second_batch_failure_reaches_outer_transaction(monkeypatch):
    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = [None, RuntimeError("synthetic batch failure")]
    txn = Mock(return_value=AsyncMock())
    txn.return_value.__aenter__.return_value = session
    txn.return_value.__aexit__.return_value = False
    monkeypatch.setattr(processor, "tenant_txn", txn)
    monkeypatch.setattr(processor, "anonymize_batch", lambda texts: ["anon"] * len(texts))
    monkeypatch.setattr(
        processor,
        "upsert_conversation_idempotent",
        AsyncMock(return_value=(SimpleNamespace(id=uuid4()), True)),
    )
    [conv] = custom.parse(csv_bytes(THREAD), filename=NAME)
    conv.messages *= 501
    with pytest.raises(RuntimeError, match="synthetic batch failure"):
        await processor.process_conversations(
            parsed=[conv], project_id=uuid4(), org_id=uuid4(), agent_id=uuid4()
        )
    txn.assert_called_once()
    assert txn.return_value.__aexit__.await_args.args[0] is RuntimeError
    assert session.execute.await_count == 2
    session.commit.assert_not_awaited()


def test_masking_keeps_same_per_message_output():
    from app.services.anonymizer import anonymize, anonymize_batch

    texts = ["Hola", "test@example.org", "Pedido 1234", "Teléfono: +54 11 5555 1234", "Hola"]
    assert anonymize_batch(texts) == [anonymize(text).text for text in texts]
