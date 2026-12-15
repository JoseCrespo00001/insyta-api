"""RF-06. Unit checks with the real report and CSV handlers, without a provider or DB."""

import csv
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.schemas import EvaluationResponse, LLMUsage
from app.models import Audit, AuditConversation, Conversation, Evaluation, MessageEvaluation
from app.routers import audits
from app.workers import audit as worker


def test_pending_run_does_not_reuse_legacy_result():
    legacy = Evaluation(score=13)
    assert audits._read_result(None, legacy) is legacy
    assert audits._read_result({}, legacy) is None


@pytest.mark.asyncio
async def test_two_runs_same_conversation_preserve_report_and_export():
    conv = Conversation(
        id=uuid.uuid4(),
        public_id="conv_fake",
        platform="instagram",
        started_at=datetime.now(UTC),
        external_id="synthetic",
        org_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )
    session = AsyncMock(spec=AsyncSession)
    history = []
    for score in (17, 89):
        run = Audit(id=uuid.uuid4(), public_id=f"aud_{score}", created_at=datetime.now(UTC))
        link = AuditConversation(audit_id=run.id, conversation_id=conv.id)
        parsed = EvaluationResponse(
            score=score,
            resolution=score > 50,
            satisfaction=3,
            tone="neutral",
            frustration=False,
            escalated=False,
            efficiency=3,
            scope_violation=False,
            topic="envío",
            summary=f"resultado {score}",
        )
        usage = LLMUsage(
            input_tokens=10,
            output_tokens=2,
            cost_usd=Decimal("0.001"),
            model="simulated",
            latency_ms=4,
        )
        fields = worker._evaluation_fields(parsed, usage)
        fields.update(score_final=score, segment="neutral")
        inserted = Mock()
        inserted.scalar_one_or_none.return_value = None if history else uuid.uuid4()
        session.execute.return_value = inserted
        first = await worker._persist_conversation_eval(session, link, conv, fields)
        assert first == (not history)
        snapshot = json.loads(json.dumps(link.evaluation_snapshot))
        session.scalars.return_value = [snapshot]
        run.report_summary = await worker._compute_report_summary(session, run.id, 1)
        params = session.scalars.call_args.args[0].compile().params
        assert run.id in params.values()
        history.append((run, snapshot, score))

    for run, snapshot, score in (history[0], history[1], history[0]):
        header = Mock()
        header.scalar_one_or_none.side_effect = [run, run.id]
        rows = Mock()
        rows.all.return_value = [(conv, Evaluation(score=99), snapshot)]
        verdict = MessageEvaluation(conversation_id=conv.id, label="ok")
        session.execute.side_effect = [header, rows, [(verdict, "msg_fake")], [], header, rows]
        detail = await audits.get_audit(run.public_id, session)
        assert detail["supportsImprovementValidation"] is True
        report = detail["report"]
        query = session.execute.call_args_list[-3].args[0].compile(dialect=postgresql.dialect())
        assert run.id in query.params.values()
        assert "evaluation_snapshot IS NULL" in str(query)
        item = report["conversations"][0]
        assert item["score"] == report["avgScore"] == score
        assert item["evaluation"]["summary"] == f"resultado {score}"
        assert item["messageEvaluations"][0]["messageId"] == "msg_fake"
        assert item["platform"] == "instagram"
        assert item["startedAt"] == conv.started_at.isoformat()
        response = await audits.export_audit_csv(run.public_id, None, session)
        body = "".join([chunk async for chunk in response.body_iterator])
        row = next(csv.DictReader(body.splitlines()))
        assert row["score"] == str(score)
        assert row["resumen"] == f"resultado {score}"


@pytest.mark.asyncio
async def test_dispatch_only_after_commit(monkeypatch):
    session = AsyncMock(spec=AsyncSession)
    project, org = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(audits, "_resolve_project", AsyncMock(return_value=(project, org)))
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: "simulated")
    rows = Mock()
    rows.all.return_value = [SimpleNamespace(id=uuid.uuid4())]
    session.execute.return_value = rows
    sent = []

    def send(task, args):
        session.commit.assert_awaited_once()
        sent.append((task, args))

    monkeypatch.setattr(audits.celery_app, "send_task", send)
    payload = audits.AuditPayload(provider="deepseek", conversation_ids=["conv_fake"])
    await audits.create_audit.__wrapped__(None, "proj_fake", payload, session)
    assert session.add.call_args.args[0].name == "Auditoría de conversaciones"
    link = session.add_all.call_args.args[0][0]
    assert sent == [("app.workers.audit.run_audit", [str(link.audit_id), str(org)])]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "archived", "failed"])
async def test_finished_run_redelivery_avoids_provider(monkeypatch, status):
    run = Audit(id=uuid.uuid4(), org_id=uuid.uuid4(), status=status)
    txn = Mock(return_value=AsyncMock())
    monkeypatch.setattr(worker, "tenant_txn", txn)
    monkeypatch.setattr(
        worker, "_load_audit_conversations", AsyncMock(return_value=(run, [uuid.uuid4()]))
    )
    router = Mock(side_effect=AssertionError("unexpected provider initialization"))
    monkeypatch.setattr(worker, "build_router", router)
    result = await worker._run(run.id, run.org_id)
    assert result["evaluated"] == 0
    router.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_failure_is_recorded_in_new_transaction(monkeypatch):
    session = AsyncMock(spec=AsyncSession)
    project, org = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(audits, "_resolve_project", AsyncMock(return_value=(project, org)))
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: "simulated")
    rows = Mock()
    rows.all.return_value = [SimpleNamespace(id=uuid.uuid4())]
    session.execute.return_value = rows
    txn = Mock(return_value=AsyncMock())
    monkeypatch.setattr(audits, "tenant_txn", txn)
    dispatch = Mock(side_effect=ConnectionError("synthetic queue failure"))
    monkeypatch.setattr(audits.celery_app, "send_task", dispatch)
    payload = audits.AuditPayload(provider="deepseek", conversation_ids=["conv_fake"])
    with pytest.raises(audits.HTTPException) as exc:
        await audits.create_audit.__wrapped__(None, "proj_fake", payload, session)
    assert exc.value.status_code == 503
    session.commit.assert_awaited_once()
    dispatch.assert_called_once()
    txn.assert_called_once_with(org, [project])
    recovery = txn.return_value.__aenter__.return_value
    stmt = recovery.execute.call_args.args[0]
    assert stmt.compile().params["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "failed"])
async def test_terminal_transition_requires_running_and_returned_row(status):
    session = AsyncMock(spec=AsyncSession)
    run_id = uuid.uuid4()
    result = Mock()
    result.scalar_one_or_none.side_effect = [run_id, None]
    session.execute.return_value = result
    assert await worker._finish_running_audit(session, run_id, status=status)
    assert not await worker._finish_running_audit(session, run_id, status=status)
    for call in session.execute.call_args_list:
        stmt = call.args[0].compile(dialect=postgresql.dialect())
        assert "WHERE audits.id =" in str(stmt)
        assert "AND audits.status =" in str(stmt)
        assert "RETURNING audits.id" in str(stmt)
        assert stmt.params["status"] == status
        assert "running" in stmt.params.values()
        assert run_id in stmt.params.values()


@pytest.mark.asyncio
async def test_only_winning_delivery_emits_improvements_and_notifications(monkeypatch):
    # Two workers both read running before either closes it. Simulate the two
    # possible PostgreSQL RETURNING results without a broker, database or LLM.
    run = Audit(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        status="running",
        conversation_count=0,
    )
    session = AsyncMock(spec=AsyncSession)
    txn = Mock(return_value=AsyncMock())
    txn.return_value.__aenter__.return_value = session
    session.get.return_value = SimpleNamespace(
        project_id=run.project_id, public_id="proj", company_context=None
    )
    result = Mock()
    result.scalar_one_or_none.side_effect = [run.id, None]
    session.execute.return_value = result
    monkeypatch.setattr(worker, "tenant_txn", txn)
    monkeypatch.setattr(worker, "_load_audit_conversations", AsyncMock(return_value=(run, [])))
    monkeypatch.setattr(worker, "get_org_llm_key", lambda *_: "simulated")
    monkeypatch.setattr(worker, "set_llm_keys", Mock())
    monkeypatch.setattr(worker, "build_router", Mock())
    monkeypatch.setattr(worker, "_compute_report_summary", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "generate_suggestions", AsyncMock(return_value=[{"title": "test"}]))
    improvements, notifications = AsyncMock(), AsyncMock()
    monkeypatch.setattr(worker, "_persist_improvements", improvements)
    monkeypatch.setattr(worker, "create_notification", notifications)
    for _ in range(2):
        await worker._run(run.id, run.org_id)
    improvements.assert_awaited_once()
    assert [call.kwargs["kind"] for call in notifications.await_args_list] == [
        "audit",
        "improvement",
    ]


def test_late_failure_cannot_replace_success(monkeypatch):
    txn = Mock(return_value=AsyncMock())
    session = txn.return_value.__aenter__.return_value
    result = Mock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    monkeypatch.setattr(worker, "tenant_txn", txn)
    monkeypatch.setattr(worker, "engine", AsyncMock())
    monkeypatch.setattr(worker, "_run_and_dispose", AsyncMock(side_effect=RuntimeError("late")))
    run_id = str(uuid.uuid4())
    assert worker.run_audit.run(run_id, str(uuid.uuid4())) == {
        "audit_id": run_id,
        "status": "skipped",
    }
    assert session.execute.call_args.args[0].compile().params["status"] == "failed"


@pytest.mark.asyncio
async def test_supervisor_defaults_applied_to_selected_project_only(monkeypatch):
    from app.models import Supervisor

    session = AsyncMock(spec=AsyncSession)
    project, org = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(audits, "_resolve_project", AsyncMock(return_value=(project, org)))
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: "simulated")
    send = Mock()
    monkeypatch.setattr(audits.celery_app, "send_task", send)
    payload = audits.AuditPayload(
        supervisor_id="sup_test", conversation_ids=["conv_test"], free_text="Criterios propios"
    )
    result = Mock()
    result.scalar_one_or_none.side_effect = [
        None,
        Supervisor(
            id=uuid.uuid4(),
            project_id=project,
            default_objective="ventas",
            default_emphasis=["tono"],
            default_free_text="Criterios sugeridos",
        ),
    ]
    result.all.return_value = [SimpleNamespace(id=uuid.uuid4())]
    session.execute.return_value = result
    with pytest.raises(audits.HTTPException) as exc:
        await audits.create_audit.__wrapped__(None, "proj_test", payload, session)
    assert exc.value.status_code == 404
    query = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert project in query.params.values()
    send.assert_not_called()
    await audits.create_audit.__wrapped__(None, "proj_test", payload, session)
    run = session.add.call_args.args[0]
    assert run.supervisor_id is not None
    assert run.objective == "ventas"
    assert run.emphasis == ["tono"]
    assert run.free_text == "Criterios propios"
    send.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["conv_missing", "conv_valid"])
async def test_reject_partial_or_duplicate_selection_before_dispatch(monkeypatch, other):
    session = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(
        audits, "_resolve_project", AsyncMock(return_value=(uuid.uuid4(), uuid.uuid4()))
    )
    monkeypatch.setattr(audits, "get_org_llm_key", lambda *_: "simulated")
    rows = Mock()
    rows.all.return_value = [SimpleNamespace(id=uuid.uuid4())]
    session.execute.return_value = rows
    dispatch = Mock()
    monkeypatch.setattr(audits.celery_app, "send_task", dispatch)
    payload = audits.AuditPayload(conversation_ids=["conv_valid", other])
    with pytest.raises(audits.HTTPException) as exc:
        await audits.create_audit.__wrapped__(None, "proj_test", payload, session)
    assert exc.value.status_code == 422
    session.add.assert_not_called()
    dispatch.assert_not_called()
