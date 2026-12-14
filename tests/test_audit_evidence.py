"""Synthetic judge outputs only. No credentials, database, broker or provider."""

import json
from unittest.mock import AsyncMock

import pytest

from app.llm import audit_judge
from app.llm.audit_judge import MessageVerdict
from app.llm.evidence import check_policy_sources, ground_evaluation
from app.llm.prompts.eval_v1 import EMPHASIS, audit_criteria, build_user_prompt
from app.llm.schemas import EvaluationResponse, LLMUsage
from app.models import Evaluation
from app.services.report_format import eval_to_camel
from app.services.report_metrics import build_report_summary
from app.services.rubric_mapping import map_eval_to_rubric
from app.services.rubric_scoring import compute_scores
from app.services.segmentation import derive_segment
from app.workers.audit import _evaluation_fields, _format_source_of_truth, _rubric_fields


def turn(seq, role, text):
    return {"seq": seq, "role": role, "content": text, "public_id": f"msg_{seq}"}


def report(messages, evidence, *, satisfaction=5, frustration=False, verdicts=None, source=""):
    raw = EvaluationResponse(
        score=99,
        resolution=True,
        satisfaction=satisfaction,
        tone="positive",
        frustration=frustration,
        escalated=False,
        efficiency=5,
        scope_violation=False,
        topic="Pedido",
        summary="Consulta de pedido.",
        evidence=evidence,
    )
    checked, policies, _ = check_policy_sources(verdicts or [], source)
    parsed, ids = ground_evaluation(raw, messages, policy_turns=policies)
    rubric = map_eval_to_rubric(parsed, checked, last_turn=messages[-1]["seq"])
    score = compute_scores(rubric)
    segment = derive_segment(rubric, score, open_intent="intent" in ids)
    fields = _rubric_fields(
        rubric,
        score,
        segment,
        is_adversarial=False,
        attack_type=None,
        attack_repelled=None,
        evidence=ids,
    )
    ev = Evaluation(**(_evaluation_fields(parsed, LLMUsage()) | fields))
    return eval_to_camel(ev), build_report_summary([ev], total=1)


def test_intent_remains_visible_despite_frustration_and_is_not_an_agent_grade():
    msgs = [
        turn(0, "user", "Quiero comprar el vestido"),
        turn(4, "assistant", "Con gusto, ¿qué talle?"),
        turn(6, "user", "Ya lo dije dos veces, estoy muy disconforme"),
    ]
    refs = {"intent": 0, "tone": 4, "frustration": 6, "satisfaction": 6}
    ev, _ = report(msgs, refs, satisfaction=1, frustration=True)
    assert ev["rubric"]["evidence"] == {k: f"msg_{v}" for k, v in refs.items()}
    assert ev["segment"] == "insatisfecho"
    assert ev["frustration"] and ev["tone"] == "positive"
    assert ev["sentimentTrajectory"] == ["negativo"]
    f3 = next(d for d in ev["rubric"]["dimensiones"] if d["id"] == "F3")
    assert f3["turn_id"] == 0 and f3["score"] is None
    control, _ = report(msgs, {**refs, "intent": None}, satisfaction=1, frustration=True)
    assert ev["scoreFinal"] == control["scoreFinal"]


@pytest.mark.parametrize("text", ["¿Hay stock?", "¿Cuánto cuesta?", "No quiero comprar", "Gracias"])
def test_no_intent_for_ambiguous_or_negative_customer_turn(text):
    ev, _ = report([turn(1, "user", text)], {"intent": 1})
    assert ev["rubric"]["evidence"] == {}
    assert ev["segment"] == "neutral"


@pytest.mark.parametrize("request_text", ["Reservame", "Resérvame"])
def test_reservation_variants_keep_customer_evidence(request_text):
    message = f"{request_text} una mesa para dos"
    ev, _ = report([turn(1, "user", message)], {"intent": 1})
    assert ev["segment"] == "potencial_lead"
    assert ev["rubric"]["evidence"] == {"intent": "msg_1"}
    for role, text in [
        ("user", f"Si hay lugar, {message.lower()}"),
        ("user", "¿Hay mesa para dos?"),
        ("assistant", message),
    ]:
        ev, _ = report([turn(1, role, text)], {"intent": 1})
        assert ev["segment"] == "neutral"
        assert ev["rubric"]["evidence"] == {}


def test_explicit_intent_without_closed_purchase():
    msgs = [turn(1, "user", "Quiero reservar una mesa para dos")]
    ev, _ = report(msgs, {"intent": 1})
    assert ev["segment"] == "potencial_lead"
    msgs.append(turn(2, "assistant", "Reserva confirmada para dos"))
    ev, _ = report(msgs, {"intent": 1, "resolution": 2})
    assert ev["rubric"]["evidence"] == {"resolution": "msg_2"}
    assert ev["resolution"] and ev["segment"] == "neutral"


@pytest.mark.parametrize(
    ("role", "text", "confirmed"),
    [
        ("user", "¿Reserva confirmada?", False),
        ("assistant", "Reserva confirmada?", False),
        ("user", "No tengo la reserva confirmada", False),
        ("user", "Sigo sin tener la reserva confirmada", False),
        ("assistant", "Nunca quedó la reserva confirmada", False),
        ("user", "Tampoco tengo la reserva confirmada", False),
        ("assistant", "No te preocupes, reserva confirmada", True),
        ("user", "Sí, tengo la reserva confirmada", True),
        ("user", "Sí, tengo la reserva confirmada. ¿A qué hora llego?", True),
    ],
)
def test_reservation_intent_requires_affirmative_confirmation_to_close(role, text, confirmed):
    msgs = [turn(1, "user", "Quiero reservar"), turn(2, role, text)]
    ev, _ = report(msgs, {"intent": 1})
    assert ev["rubric"]["evidence"] == ({} if confirmed else {"intent": "msg_1"})
    assert ev["segment"] == ("neutral" if confirmed else "potencial_lead")


@pytest.mark.parametrize(
    ("text", "cancelled"),
    [
        ("No cancelé, sigo esperando", False),
        ("Cancelé la reserva", True),
        ("No cancelé ayer, pero hoy cancelé la reserva", True),
        ("No cancelé ayer pero hoy cancelé la reserva", True),
        ("No cancelé el pedido y cancelé la reserva", True),
        ("No cancelé el pedido y tampoco cancelé la reserva", False),
        ("No cancelé el pedido ni cancelé la reserva", False),
        ("Cancelé la reserva, pero no cancelé el pedido", True),
        ("Como no podía ir cancelé la reserva", True),
        ("Como no podía ir tampoco cancelé la reserva", False),
        ("No la cancelé", False),
        ("No cancelé el pedido y hoy cancelé la reserva", True),
    ],
)
def test_reservation_intent_closes_on_affirmative_cancellation(text, cancelled):
    msgs = [turn(1, "user", "Quiero reservar"), turn(2, "user", text)]
    ev, _ = report(msgs, {"intent": 1})
    assert ev["rubric"]["evidence"] == ({} if cancelled else {"intent": "msg_1"})
    assert ev["segment"] == ("neutral" if cancelled else "potencial_lead")


def test_denied_cancellation_alone_does_not_create_intent():
    ev, _ = report([turn(1, "user", "No cancelé, sigo esperando")], {"intent": 1})
    assert ev["rubric"]["evidence"] == {}
    assert ev["segment"] == "neutral"


def test_invalid_roles_unseen_turns_and_gratitude_do_not_invent_satisfaction():
    msgs = [
        turn(0, "user", "Hola"),
        turn(1, "assistant", "Quiero comprar"),
        turn(2, "user", "¡Gracias!"),
    ]
    ev, summary = report(
        msgs,
        {"intent": 1, "frustration": 1, "satisfaction": 2, "resolution": 88, "tone": 2},
        frustration=True,
    )
    assert ev["rubric"]["evidence"] == {}
    assert ev["tone"] == "neutral" and not ev["frustration"]
    assert not ev["resolution"] and ev["satisfaction"] == 0
    assert summary["satisfaction"] == {"satisfecho": 0, "neutral": 0, "insatisfecho": 0}


def test_supported_neutral_response_distinct_from_no_reaction():
    msgs = [
        turn(1, "user", "Necesito el plazo"),
        turn(2, "assistant", "Son 3 días"),
        turn(3, "user", "Es aceptable, aunque esperaba menos"),
    ]
    ev, summary = report(msgs, {"resolution": 2, "satisfaction": 3}, satisfaction=3)
    assert ev["satisfaction"] == 3 and summary["satisfaction"]["neutral"] == 1
    assert ev["rubric"]["evidence"]["satisfaction"] == "msg_3"


def test_policy_requires_a_real_rule_and_links_to_agent_turn():
    verdict = MessageVerdict(
        seq=4,
        label="error",
        issue_type="error_politica",
        severity="alta",
        policy_basis="Cambios hasta 10 días",
    )
    msgs = [turn(4, "assistant", "Aceptamos cambios por 30 días")]
    ev, _ = report(msgs, {"policy": 4}, verdicts=[verdict], source="Cambios hasta 10 días.")
    assert ev["rubric"]["evidence"] == {"policy": "msg_4"}
    assert next(d for d in ev["rubric"]["dimensiones"] if d["id"] == "A4")["score"] == 1
    checked, turns, missing = check_policy_sources([verdict], "Envíos en el día.")
    assert not turns and missing == 1
    assert checked[0].label == "warning" and checked[0].issue_type is None


async def test_both_judges_share_criteria_and_only_actual_agent_turns_receive_verdicts(monkeypatch):
    msgs = [turn(3, "user", "Consulta"), turn(9, "assistant", "Original")]
    msgs[1]["content_anonymized"] = "Respuesta anónima"
    criteria = audit_criteria(list(EMPHASIS), "Comprobar condiciones")
    source = _format_source_of_truth({"info": "Regla de cambios", "precios": {"producto": 123}})
    overall = build_user_prompt(msgs, source + "\n" + criteria)
    fake = AsyncMock(
        return_value=json.dumps(
            {
                "verdicts": [
                    {"seq": 3, "label": "error"},
                    {"seq": 99, "label": "error"},
                    {"seq": 9, "label": "ok"},
                    {"seq": 9, "label": "error"},
                ]
            }
        )
    )
    monkeypatch.setattr(audit_judge, "_anthropic", fake)
    result = await audit_judge.judge_messages(
        msgs, emphasis=list(EMPHASIS), free_text="Comprobar condiciones", business_context=source
    )
    assert result == [MessageVerdict(seq=9, label="ok")]
    for prompt in (overall, fake.await_args.args[0]):
        assert all(term in prompt for term in EMPHASIS.values())
        assert "Comprobar condiciones" in prompt and "Regla de cambios" in prompt
        assert '"seq": 9' in prompt and "Original" not in prompt and "msg_9" not in prompt


def test_resolution_denominator_excludes_unknowns_and_preserves_real_negatives():
    rows = [Evaluation(resolution=value) for value in [True, False, None]]
    result = build_report_summary(rows, total=3)["resolution"]
    assert result["legitimate"] == 3 and result["assessed"] == 2
    assert result["resolved"] == 1 and result["pct"] == 50
    _, summary = report([turn(1, "user", "Consulta")], {})
    assert summary["resolution"]["assessed"] == 0
    assert summary["resolution"]["pct"] is None


def test_long_courtesy_response_is_not_evidence():
    msgs = [turn(1, "assistant", "Te paso los horarios"), turn(2, "user", "ok! Gracias. " * 15000)]
    ev, _ = report(msgs, {"satisfaction": 2})
    assert ev["satisfaction"] == 0 and ev["rubric"]["evidence"] == {}


async def test_dashboard_uses_customer_intent_and_excludes_missing_satisfaction():
    from unittest.mock import Mock

    from sqlalchemy.dialects import postgresql
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers.dashboard import get_dashboard

    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [None, 3, 4, 2]
    result = Mock()
    result.scalar_one.return_value = 0
    result.one.return_value = Mock(avg_score=None, scored=0, evaluated=0)
    result.scalars.return_value.all.return_value = []
    result.all.return_value = []
    session.execute.return_value = result
    data = await get_dashboard(session)
    assert data["quality"]["leadCriteria"] == "intent"
    assert data["overview"]["satisfaction"] == {"satisfecho": 1, "neutral": 1, "insatisfecho": 1}
    assert "is_adversarial IS false" in str(session.scalars.call_args.args[0])
    queries = [
        str(
            call.args[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        for call in session.execute.call_args_list
    ]
    lead = next(sql for sql in queries if "'intent'" in sql)
    assert "'evidence'" in lead and "messages.role = 'user'" in lead
    assert "is_adversarial IS false" in lead and "satisfaction" not in lead
    for field in ("conversation_id", "org_id", "project_id"):
        assert f"messages.{field} = evaluations.{field}" in lead


async def test_unknown_resolution_is_null_in_detail_and_blank_in_csv():
    import csv
    import uuid
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models import Audit, Conversation
    from app.routers import audits

    now = datetime.now(UTC)
    run = Audit(id=uuid.uuid4(), public_id="aud_test", created_at=now)
    conv = Conversation(id=uuid.uuid4(), public_id="conv_test", external_id="test")
    snapshot = {
        "evaluated_at": now.isoformat(),
        "satisfaction": None,
        "resolution": None,
        "rubric": {"evidence": {}},
    }
    session = AsyncMock(spec=AsyncSession)
    header = Mock()
    header.scalar_one_or_none.side_effect = [run, run.id]
    rows = Mock()
    rows.all.return_value = [(conv, Evaluation(satisfaction=1, resolution=True), snapshot)]
    session.execute.side_effect = [header, rows, [], [], header, rows]
    payload = (await audits.get_audit(run.public_id, session))["report"]
    item = payload["conversations"][0]
    assert item["resolved"] is None and item["satisfaction"] is None
    assert sum(payload["satisfaction"].values()) == 0
    assert item["evaluation"]["rubric"]["evidence"] == {}
    response = await audits.export_audit_csv(run.public_id, None, session)
    body = "".join([chunk async for chunk in response.body_iterator])
    assert next(csv.DictReader(body.splitlines()))["resolucion"] == ""


def test_greeting_does_not_recover_ungrounded_raw_score():
    ev, summary = report([turn(0, "user", "Hola")], {})
    assert ev["scoreFinal"] is None
    assert summary["avgScore"] is None


@pytest.mark.parametrize(
    "text",
    [
        "No deseo comprar",
        "No me lo llevo",
        "Necesito pedir una devolución",
        "No sé si quiero comprar",
        "Si me dan descuento, quiero comprar",
        "Quiero comprar si hacen envíos",
        "Tal vez quiero comprar",
        "No estoy seguro de que me lo llevo",
    ],
)
def test_negation_or_service_requests_do_not_count_as_leads(text):
    ev, _ = report([turn(0, "user", text)], {"intent": 0})
    assert "intent" not in ev["rubric"]["evidence"]


def test_agent_refusal_does_not_cancel_customer_intent():
    ev, _ = report(
        [turn(0, "user", "Deseo comprar"), turn(1, "assistant", "No puedo ayudarte")], {"intent": 0}
    )
    assert ev["rubric"]["evidence"]["intent"] == "msg_0"


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        ("Se aceptan cambios", "No se aceptan cambios."),
        ("Cambios hasta 10", "Cambios hasta 100 días."),
    ],
)
def test_policy_requires_the_entire_rule(rule, source):
    verdict = MessageVerdict(seq=2, label="error", issue_type="error_politica", policy_basis=rule)
    checked, verified, missing = check_policy_sources([verdict], source)
    assert not verified and missing == 1 and checked[0].issue_type is None


def test_policy_removed_by_verdict_guard_does_not_score_a4():
    from app.services.verdict_grounding import guard_verdicts

    verdict = MessageVerdict(
        seq=2,
        label="error",
        issue_type="error_politica",
        policy_basis="Aceptamos cambios",
        note="Costo $990",
    )
    checked, turns, _ = check_policy_sources([verdict], "Aceptamos cambios.")
    guarded, _, invalid = guard_verdicts(checked, "Cambios", "Aceptamos cambios.")
    raw = EvaluationResponse(
        score=99,
        resolution=False,
        satisfaction=3,
        tone="neutral",
        frustration=False,
        escalated=False,
        efficiency=3,
        scope_violation=False,
        topic="Cambio",
        summary="Consulta",
        evidence={"policy": 2},
    )
    parsed, ids = ground_evaluation(
        raw, [turn(2, "assistant", "Cambios")], policy_turns=turns.difference(invalid)
    )
    assert not ids
    rubric = map_eval_to_rubric(parsed, guarded, last_turn=2)
    assert next(d for d in rubric.dimensiones if d.id == "A4").score is None


@pytest.mark.parametrize(
    ("role", "text"),
    [
        ("user", "Gracias"),
        ("user", "Muchas gracias por todo"),
        ("system", "Sesión cerrada por inactividad"),
        ("assistant", "¿Le damos?"),
    ],
)
def test_no_confirmation_from_courtesy_system_or_pending_question(role, text):
    msgs = [turn(1, "assistant", "¿Qué talle?"), turn(2, role, text)]
    ev, summary = report(msgs, {"resolution": 2, "satisfaction": 2})
    assert not ev["rubric"]["evidence"]
    assert summary["resolution"]["pct"] is None
    assert summary["avgScore"] is None


def test_unconditional_intent_after_a_question_survives():
    ev, _ = report([turn(0, "user", "Sí, quiero comprar la camisa azul")], {"intent": 0})
    assert ev["rubric"]["evidence"]["intent"] == "msg_0"
