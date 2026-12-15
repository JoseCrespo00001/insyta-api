"""Run the local audit path with real commerce rules and isolated persistence."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Audit, AuditConversation, Conversation, Project, Supervisor
from app.workers import audit as worker


async def test_local_worker_uses_no_provider_and_binds_rule_to_message(monkeypatch):
    scope = {"org_id": uuid4(), "project_id": uuid4()}
    run = Audit(
        id=uuid4(),
        conversation_count=1,
        provider="reglas-local",
        supervisor_id=uuid4(),
        status="running",
        **scope,
    )
    supervisor = Supervisor(id=run.supervisor_id, attached_data={}, **scope)
    conv = Conversation(id=uuid4(), agent_id=uuid4(), **scope)
    turns = [
        {
            "id": uuid4(),
            "public_id": f"msg_{seq}",
            "seq": seq,
            "role": role,
            "content": content,
            "content_anonymized": "[redactado]",
            "timestamp": datetime(2026, 12, 1, tzinfo=UTC),
        }
        for seq, role, content in [
            (2, "user", "¿Hasta cuándo aceptan cambios?"),
            (5, "assistant", "Hasta 48 horas."),
        ]
    ]
    session = AsyncMock(spec=AsyncSession)
    session.get.side_effect = [supervisor, Project(), supervisor, Project(), conv]
    result = Mock()
    result.scalar_one.return_value = AuditConversation(evaluation_snapshot=None)
    session.execute.return_value = result
    txn = Mock(return_value=AsyncMock())
    txn.return_value.__aenter__.return_value = session
    monkeypatch.setattr(worker, "tenant_txn", txn)
    monkeypatch.setattr(
        worker, "_load_audit_conversations", AsyncMock(return_value=(run, [conv.id]))
    )
    monkeypatch.setattr(worker, "_load_messages", AsyncMock(return_value=turns))
    for name in (
        "get_org_llm_key",
        "set_llm_keys",
        "build_router",
        "judge_messages",
        "generate_suggestions",
    ):
        monkeypatch.setattr(worker, name, Mock(side_effect=lambda *a, **kw: pytest.fail("LLM")))
    monkeypatch.setattr(worker, "_persist_message_evals", AsyncMock(return_value=1))
    monkeypatch.setattr(worker, "_persist_conversation_eval", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "update_agent_spc", AsyncMock())
    monkeypatch.setattr(worker, "_compute_report_summary", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "_finish_running_audit", AsyncMock(return_value=False))
    monkeypatch.setattr(get_settings(), "environment", "development")
    monkeypatch.delenv("INSYTA_LOCAL_ONLY", raising=False)
    with pytest.raises(ValueError, match="entorno"):
        await worker._run(run.id, run.org_id)
    monkeypatch.setenv("INSYTA_LOCAL_ONLY", "1")
    with pytest.raises(ValueError, match="supervisor"):
        await worker._run(run.id, run.org_id)
    supervisor.attached_data = {
        "precios": {"saco": 1000},
        "catalogo": {
            "productos": [{"nombre": "saco", "sku": "S1"}],
            "vigencia_demo": {"desde": "2026-01-01", "hasta": "2026-12-31", "moneda": "ARS"},
        },
        "proceso": {"cambios": {"plazo_dias_corridos_desde_recepcion": 10}},
    }
    result = await worker._run(run.id, run.org_id)
    assert result["evaluated"] == result["message_evaluations"] == 1
    [finding] = worker._persist_message_evals.await_args.kwargs["verdicts"]
    assert finding.seq == 5 and finding.label == "error" and "proceso" in finding.note
    fields = worker._persist_conversation_eval.await_args.args[-1]
    assert fields["model_used"] == "comercio-v1" and not fields["tokens_used"]
    assert fields["satisfaction"] is None and fields["tone"] is None
    assert fields["rubric"]["evidence"]["policy"] == "msg_5"
    assert fields["score_final"] is not None
