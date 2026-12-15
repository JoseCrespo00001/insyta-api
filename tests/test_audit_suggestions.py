"""Prompt 2/4: sugerencias accionables — helpers puros (sin DB/LLM).

Cubre S2 (umbral) y la fidelidad de los counts (se re-derivan de stats, no del LLM).
"""

from __future__ import annotations

import uuid
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.suggestions import generate_suggestions, normalize_suggestions
from app.models import Audit
from app.routers.audits import _report_suggestions
from app.routers.improvements import _improvements_payload
from app.services.reputation import client_pseudonym
from app.workers.audit import _persist_improvements, _suggestion_stats


@pytest.mark.asyncio
async def test_suggestions_include_rules_beyond_the_manual_intro(monkeypatch):
    complete = AsyncMock(return_value='{"suggestions":[]}')
    monkeypatch.setattr("app.llm.suggestions._complete", complete)
    manual = "Prueba. " * 250 + "Derivar devoluciones a posventa."
    stats = _suggestion_stats(Counter({"error_politica": 3}), 3)
    await generate_suggestions(stats, {}, company_context=manual)
    assert manual in complete.await_args.args[1]


def test_suggestion_stats_threshold_excludes_otro_includes_fraude():
    counter = Counter({"alucinacion": 5, "otro": 4, "frustracion": 2, "fraude:promesa_pago": 3})
    stats = _suggestion_stats(counter, min_messages=3)
    issues = [s["issue_type"] for s in stats]
    assert issues == ["alucinacion", "fraude:promesa_pago"]  # orden desc por count
    assert "otro" not in issues  # excluido aunque count >= 3 (catch-all inaccionable)
    assert "frustracion" not in issues  # count 2 < 3
    fraude = next(s for s in stats if s["issue_type"] == "fraude:promesa_pago")
    assert fraude["label"] == "promesa pago"  # sin prefijo fraude:, _ → espacio


def test_suggestion_stats_respects_limit():
    counter = Counter({"a": 9, "b": 8, "c": 7, "d": 6})
    assert len(_suggestion_stats(counter, min_messages=1, limit=3)) == 3


def test_normalize_suggestions_counts_are_faithful():
    stats = [{"issue_type": "alucinacion", "label": "alucinacion", "count": 5}]
    # El LLM devuelve un número EQUIVOCADO en la evidencia: el count NO debe salir de ahí.
    items = [
        {
            "issue_type": "alucinacion",
            "evidencia": "aparece en 99 mensajes",  # mentira del LLM
            "causa_probable": "el bot inventa promos inexistentes",
            "parche_prompt": "Solo mencioná promos que existan en promos.json.",
            "como_verificar": "re-auditá filtrando issue_type=alucinacion; esperá 0 nuevos",
        }
    ]
    out = normalize_suggestions(items, stats)
    assert len(out) == 1
    s = out[0]
    assert s["count"] == 5  # de stats (fiel), no el 99 del LLM
    assert s["impact"] == "5 mensajes afectados"
    assert s["title"] == "Reducir casos de alucinacion"
    assert {
        "evidencia",
        "causa_probable",
        "parche_prompt",
        "como_verificar",
    } <= s.keys()
    assert s["detail"] == s["causa_probable"]  # front sin actualizar muestra la causa


def test_normalize_suggestions_defaults_missing_llm_fields():
    stats = [{"issue_type": "alcance", "label": "alcance", "count": 4}]
    out = normalize_suggestions([], stats)  # el LLM no devolvió nada
    s = out[0]
    assert s["count"] == 4
    assert s["evidencia"] == "" and s["parche_prompt"] == ""
    assert s["detail"]  # cae al texto determinístico, no vacío


def test_fallback_threshold_drops_low_count():
    counter = Counter({"alucinacion": 5, "otro": 1})
    stats = _suggestion_stats(counter, min_messages=3)
    titles = [s["title"] for s in normalize_suggestions([], stats)]
    assert any("alucinacion" in t for t in titles)
    assert not any("otro" in t for t in titles)  # 1 < 3 → sin "otro, 1 mensaje"


def test_historical_recommendations_keep_only_report_fields():
    suggestion = {"title": "Revisar", "detail": "Verificar", "impact": "2 casos"}
    run = Audit(suggestions=[{**suggestion, "node_json": "{}", "prompt": "legacy"}])
    assert _report_suggestions(run) == [suggestion]


@pytest.mark.asyncio
async def test_project_improvements_link_only_affected_chats_and_show_run_score():
    session = AsyncMock(spec=AsyncSession)
    first, second, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    stats = _suggestion_stats(Counter({"alcance": 4, "error_politica": 3}), 3)
    suggestions = normalize_suggestions([{"issue_type": "alcance", "evidencia": "A"}], stats)
    await _persist_improvements(
        session,
        project_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        audit_id=run,
        suggestions=suggestions,
        affected={"alcance": {first}, "error_politica": {second}},
    )
    improvements = [call.args[0] for call in session.add.call_args_list]
    assert len(improvements) == 2
    assert improvements[0].why == "A"
    for improvement, call, chat in zip(
        improvements, session.add_all.call_args_list, [first, second], strict=True
    ):
        assert improvement.audit_id == run and improvement.status == "pending"
        (link,) = call.args[0]
        assert link.improvement_id == improvement.id and link.conversation_id == chat

    result = Mock()
    result.all.return_value = [
        SimpleNamespace(
            improvement_id=imp.id,
            public_id=f"conv_{i}",
            external_id="synthetic",
            contact_name="+54 351 000 0000" if i == 0 else "Ana",
            preview="privado",
            score=97,
            score_final=None,
            evaluation_snapshot={"score": 50, "score_final": 20} if i == 0 else None,
        )
        for i, imp in enumerate(improvements)
    ]
    session.execute.return_value = result
    payload = await _improvements_payload(session, improvements)
    query = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "audit_conversations.audit_id = improvements.audit_id" in str(query)
    assert "evaluations." not in str(query)
    assert "conversations.preview" not in str(query)
    chats = [item["conversations"][0] for item in payload]
    assert [chat["score"] for chat in chats] == [20, None]
    pseudonym = client_pseudonym("synthetic")
    assert all(chat["externalId"] == pseudonym and "preview" not in chat for chat in chats)
    assert [chat["contactName"] for chat in chats] == [pseudonym, "Ana"]
    assert set(payload[0]) == {"id", "title", "detail", "impact", "why", "status", "conversations"}
