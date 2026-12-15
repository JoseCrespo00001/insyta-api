"""Simulation is a single explicit request scoped to an audited turn."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import openai
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import db
from app.core.auth import CurrentUser, get_current_user
from app.models import Audit, AuditConversation, Message, MessageEvaluation, Project, User
from app.routers import improvements

URL = "/api/v1/projects/proj_demo/audits/aud_demo/simulate"
BODY = {"conversationId": "conv_demo", "messageId": "msg_demo", "instruction": "Pedí el talle."}


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    app.include_router(improvements.router)
    org_id = uuid4()
    app.dependency_overrides[get_current_user] = lambda: CurrentUser("ana", "", org_id, [], {})
    session = AsyncMock(spec=AsyncSession)
    session.info = {}
    session.__aenter__.return_value = session
    session.scalar.return_value = User(id=uuid4(), org_id=org_id, role="owner")
    monkeypatch.setattr(db, "async_session_factory", lambda: session)
    result = MagicMock()
    result.one_or_none.return_value = SimpleNamespace(
        project_id=uuid4(),
        conversation_id=uuid4(),
        seq=4,
        original="Confirmado.",
        anonymized="Confirmado.",
        company_context="Condición antigua",
        knowledge_base="Preguntar antes de guardar",
        attached_data={"proceso": {"reserva": "requiere talle"}},
        supervisor_id=uuid4(),
        source_id=uuid4(),
        status="active",
    )
    history = [
        SimpleNamespace(role="assistant", content="Hola", content_anonymized="Hola"),
        SimpleNamespace(role="user", content="¿Reservás?", content_anonymized="¿Reservás?"),
    ]
    session.execute.side_effect = [None, None, result, history]
    sdk = MagicMock()
    send = sdk.return_value.__aenter__.return_value.chat.completions.create = AsyncMock()
    send.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content='{"proposed":"¿Qué talle querés?"}'),
            )
        ]
    )
    monkeypatch.setattr(openai, "AsyncOpenAI", sdk)
    return TestClient(app), session, result, history, sdk, send


@pytest.mark.parametrize("role", ["viewer", "reader"])
def test_reviewers_cannot_spend(api, role):
    client, session, *_, sdk, _ = api
    session.scalar.return_value.role = role
    assert client.post(URL, json=BODY).status_code == 403
    sdk.assert_not_called()


@pytest.mark.parametrize("status", ["active", "archived"])
def test_scoped_response(api, monkeypatch, status):
    client, session, result, history, sdk, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    result.one_or_none.return_value.status = status
    history[1].content = "Texto privado. ¿Reservás?"
    response = client.post(URL, json=BODY)
    assert response.status_code == 200
    assert response.json() == {
        "auditId": "aud_demo",
        "conversationId": "conv_demo",
        "messageId": "msg_demo",
        "customer": "Texto privado. ¿Reservás?",
        "original": "Confirmado.",
        "proposed": "¿Qué talle querés?",
        "model": "deepseek-flash",
        "sourceNames": ["Base de conocimiento", "proceso.json"],
    }
    send.assert_awaited_once()
    assert sdk.call_args.kwargs["api_key"] == "org-key"
    assert sdk.call_args.kwargs["max_retries"] == 0
    body = send.call_args.kwargs["messages"][1]["content"]
    for absent in ["Condición antigua", "Texto privado", "Confirmado.", "org-key"]:
        assert absent not in body
    assert json.loads(body) == {
        "instruction": BODY["instruction"],
        "history": [
            {"role": "assistant", "content": "Hola"},
            {"role": "user", "content": "¿Reservás?"},
        ],
        "sources": {
            "Base de conocimiento": "Preguntar antes de guardar",
            "proceso.json": '{"reserva":"requiere talle"}',
        },
    }
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize(
    "fault,status",
    [
        ("bad_id", 404),
        ("running", 409),
        ("missing_supervisor", 409),
        ("no_source", 409),
        ("missing_key", 402),
        ("no_customer", 409),
        ("unprocessed", 409),
        ("blank", 422),
        ("too_long", 422),
        ("extra", 422),
    ],
)
def test_rejected_before_provider(api, monkeypatch, fault, status):
    client, _, result, history, sdk, _ = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: None)
    turn = result.one_or_none.return_value
    body = BODY.copy()
    if fault == "bad_id":
        result.one_or_none.return_value = None
    elif fault == "running":
        turn.status = "running"
    elif fault == "missing_supervisor":
        turn.source_id = None
    elif fault == "no_source":
        turn.attached_data = turn.company_context = turn.knowledge_base = None
    elif fault == "no_customer":
        history.pop()
    elif fault == "unprocessed":
        history[-1].content_anonymized = None
    elif fault == "blank":
        body["instruction"] = "   "
    elif fault == "too_long":
        body["instruction"] = "x" * 4001
    elif fault == "extra":
        body["context"] = "forbidden"
    assert client.post(URL, json=body).status_code == status
    sdk.assert_not_called()


@pytest.mark.parametrize(
    "fault,status",
    [("json", 502), ("error", 502), ("timeout", 504), ("sdk_timeout", 504), ("empty", 502)],
)
def test_provider_failure_no_retry_no_leaks(api, monkeypatch, fault, status):
    client, _, _, _, _, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    if fault == "error":
        from app.llm.router import FatalLLMError

        send.side_effect = FatalLLMError("sensitive")
    elif fault == "sdk_timeout":
        send.side_effect = openai.APITimeoutError(
            request=httpx.Request("POST", "https://example.test")
        )
    elif fault == "timeout":
        send.side_effect = TimeoutError("sensitive")
    else:
        send.return_value.choices[0].message.content = (
            "sensitive" if fault == "json" else '{"proposed":"  "}'
        )
    response = client.post(URL, json=BODY)
    assert response.status_code == status
    assert "sensitive" not in response.text
    send.assert_awaited_once()


@pytest.mark.parametrize("validate", [False, True])
async def test_database_excludes_future_turns_and_crossed_ids(
    db_session, seeded_two_orgs, monkeypatch, validate
):
    seed = seeded_two_orgs
    org, project, chat = seed["org_a"], seed["proj_a"], seed["conv_a"]
    project_public = f"proj_{project.hex[:16]}"
    scope = {"project_id": project, "org_id": org}
    conversation = {**scope, "conversation_id": chat}
    company = await db_session.get(Project, project)
    company.company_context = "Consultar disponibilidad."
    audit = Audit(**scope, public_id="aud_sim", name="Sim", status="active")
    db_session.add(audit)
    for seq, (role, text) in enumerate(
        [("user", "¿Reservás?"), ("assistant", "Confirmado."), ("user", "Mensaje posterior")], 1
    ):
        msg = Message(
            **conversation,
            public_id=f"msg_{seq}",
            seq=seq,
            role=role,
            content=text,
            content_anonymized=text,
            timestamp=datetime.now(UTC),
        )
        db_session.add(msg)
        if seq == 2:
            target = msg
    await db_session.flush()
    link = AuditConversation(**conversation, audit_id=audit.id)
    verdict = MessageEvaluation(
        **conversation,
        public_id="verdict",
        audit_id=audit.id,
        message_id=target.id,
        label="warning",
        note="Nota privada",
    )
    db_session.add_all([link, verdict])
    await db_session.flush()
    send = AsyncMock(return_value="¿Qué talle querés?")
    monkeypatch.setattr(improvements, "simulate_reply", send)
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")

    item = improvements.Assessment(verdict="sin_evidencia", reason="No hay regla aplicable.")
    judge = AsyncMock(return_value=(item, item))
    monkeypatch.setattr(improvements, "judge_replies", judge)

    async def run(tenant=org, message="msg_2"):
        body = improvements.SimulationInput(
            **{**BODY, "conversationId": f"conv_{chat.hex[:16]}", "messageId": message}
        )
        endpoint = improvements.simulate
        if validate:
            body = improvements.ValidationInput(
                **body.model_dump(by_alias=True), criterion="Verificá disponibilidad."
            )
            endpoint = improvements.validate_improvement
        return await endpoint.__wrapped__(
            None,
            project_public,
            "aud_sim",
            body,
            CurrentUser("ana", "", tenant, [], {}),
            db_session,
        )

    with pytest.raises(HTTPException) as denied:
        await run(tenant=seed["org_b"])
    assert denied.value.status_code == 404
    with pytest.raises(HTTPException) as crossed:
        await run(message="msg_3")
    assert crossed.value.status_code == 404
    link.included_in_report = False
    with pytest.raises(HTTPException) as excluded:
        await run()
    assert excluded.value.status_code == 404
    link.included_in_report = True
    send.assert_not_awaited()
    judge.assert_not_awaited()
    reply = await run()
    assert judge.await_count == int(validate)
    if validate:
        assert judge.await_args.kwargs["history"] == send.await_args.kwargs["history"]
    assert reply.original == "Confirmado."
    send.assert_awaited_once_with(
        key="org-key",
        instruction="Pedí el talle.",
        history=[{"role": "user", "content": "¿Reservás?"}],
        sources={"Base de conocimiento": "Consultar disponibilidad."},
    )


def test_partial_documents_are_marked_in_response_and_model(api, monkeypatch):
    client, _, result, _, _, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    turn = result.one_or_none.return_value
    turn.knowledge_base = turn.company_context = None
    turn.attached_data = {
        "política de cambios": {"plazo": "15 días", "anexo": "x" * 4100},
        "otra]\n[encabezado": {"regla": "falsa"},
        "otro\rarchivo": {"regla": "falsa"},
        "otra\x00fuente": {"regla": "falsa"},
    }
    response = client.post(URL, json=BODY)
    assert response.status_code == 200
    label = "política de cambios.json (parcial)"
    assert response.json()["sourceNames"] == [label]
    prompt = json.loads(send.call_args.kwargs["messages"][1]["content"])
    assert prompt["sources"] == {label: '{"plazo":"15 días"}'}


def test_worker_preserves_price_citation_and_excludes_unsafe_headers():
    from app.services.audit_sources import format_source_of_truth

    documents = {}
    source = format_source_of_truth(
        {"precios": {"remera": 500, "anexo": "x" * 4100}, "otro]\n[fraude": "falso"},
        documents=documents,
    )
    assert documents == {"precios.json": '{"remera":500}'}
    assert "Fuente parcial" in source
    assert "fraude" not in source and "falso" not in source


VALIDATE = URL.removesuffix("simulate") + "validate-improvement"
CHECK = {**BODY, "criterion": "Verificar talle antes de reservar."}
FAIL = {
    "verdict": "falla",
    "reason": "Falta talle.",
    "source": "proceso.json",
    "quote": "requiere talle",
}
PASS = {**FAIL, "verdict": "cumple", "reason": "Pregunta por talle."}


def _completion(content):
    message = SimpleNamespace(content=json.dumps(content))
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=message)])


@pytest.mark.parametrize("swapped", [False, True])
def test_validation_blind_pair(api, monkeypatch, swapped):
    client, session, result, history, sdk, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    monkeypatch.setattr("secrets.randbelow", lambda _: int(swapped))
    result.one_or_none.return_value.anonymized = "Original sin identificadores"
    history[1].content = "Consulta sin procesar"
    send.side_effect = [
        send.return_value,
        _completion({"a": PASS, "b": FAIL} if swapped else {"a": FAIL, "b": PASS}),
    ]
    response = client.post(VALIDATE, json=CHECK)
    assert response.status_code == 200
    data = response.json()
    assert data["criterion"] == CHECK["criterion"]
    assert data["before"] == FAIL and data["after"] == PASS
    assert data["original"] == "Confirmado."
    assert data["proposed"] == "¿Qué talle querés?"
    assert data["messageId"] == BODY["messageId"]
    assert len(data["sourceVersion"]) == 64
    assert sdk.call_count == 2
    for call in sdk.call_args_list:
        assert call.kwargs["api_key"] == "org-key" and call.kwargs["max_retries"] == 0
    generate, judge = [json.loads(c.kwargs["messages"][1]["content"]) for c in send.call_args_list]
    assert "Original sin identificadores" not in str(generate)
    assert "Consulta sin procesar" not in str(send.call_args_list)
    assert "Confirmado." not in str(send.call_args_list)
    assert judge["history"] == generate["history"]
    assert judge["sources"] == generate["sources"]
    assert judge["criterion"] == CHECK["criterion"]
    assert set(judge) == {"a", "b", "history", "sources", "criterion"}
    assert judge["a" if swapped else "b"] == data["proposed"]
    assert judge["b" if swapped else "a"] == "Original sin identificadores"
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("role", ["viewer", "reader"])
def test_reviewers_cannot_validate(api, role):
    client, session, *_, sdk, _ = api
    session.scalar.return_value.role = role
    assert client.post(VALIDATE, json=CHECK).status_code == 403
    sdk.assert_not_called()


@pytest.mark.parametrize(
    "fault,status",
    [
        ("blank", 422),
        ("long", 422),
        ("forged_reply", 422),
        ("unprepared", 409),
        ("only_partial", 409),
        ("oversize", 409),
        ("no_key", 402),
    ],
)
def test_validation_preflight(api, monkeypatch, fault, status):
    client, _, result, _, sdk, _ = api
    key = None if fault == "no_key" else "org-key"
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: key)
    turn = result.one_or_none.return_value
    body = CHECK.copy()
    if fault == "blank":
        body["criterion"] = "   "
    elif fault == "long":
        body["criterion"] = "a" * 1001
    elif fault == "forged_reply":
        body["original"] = "Mi texto"
    elif fault == "unprepared":
        turn.anonymized = None
    elif fault == "only_partial":
        turn.knowledge_base = turn.company_context = None
        turn.attached_data["proceso"]["extra"] = "X" * 4100
    elif fault == "oversize":
        turn.anonymized = "X" * 4001
    assert client.post(VALIDATE, json=body).status_code == status
    sdk.assert_not_called()


@pytest.mark.parametrize(
    "issue",
    [
        {"source": None},
        {"quote": None},
        {"quote": "Inventada"},
        {"source": "ajeno.json"},
        {"source": "copia.json (parcial)"},
        {"quote": "requiere"},
        {"verdict": "sin_evidencia"},
    ],
)
def test_unverified_citation_never_becomes_a_decision(api, monkeypatch, issue):
    client, _, result, _, _, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    result.one_or_none.return_value.attached_data["copia"] = {
        "reserva": "requiere talle",
        "extra": "X" * 4100,
    }
    item = {**PASS, **issue}
    send.side_effect = [send.return_value, _completion({"a": item, "b": item})]
    response = client.post(VALIDATE, json=CHECK)
    assert response.status_code == 200
    for key in ("before", "after"):
        assessment = response.json()[key]
        assert assessment["verdict"] == "sin_evidencia"
        assert assessment["source"] is None and assessment["quote"] is None


@pytest.mark.parametrize(
    "issue,status,calls",
    [
        ([_completion({"proposed": ""})], 502, 1),
        ([_completion({"proposed": "Hola"}), SimpleNamespace(choices=[])], 502, 2),
        ([_completion({"proposed": "Hola"}), TimeoutError("private")], 504, 2),
        ([_completion({"proposed": "Hola"}), _completion({"a": PASS})], 502, 2),
    ],
)
def test_validation_provider_failures_are_not_verdicts(api, monkeypatch, issue, status, calls):
    client, _, _, _, _, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    send.side_effect = issue
    response = client.post(VALIDATE, json=CHECK)
    assert response.status_code == status
    assert "private" not in response.text and "org-key" not in response.text
    assert send.await_count == calls


def test_verification_requires_full_values_and_matching_product():
    from app.llm.evidence import verified_quote

    docs = {
        "precios.json": '{"Jean S":2500,"Jean M":2500}',
        "pago.json": '{"transferencias":{"plazo":150,"regla":"Nunca confirmar sin verificar."}}',
    }
    history = [{"role": "user", "content": "¿Cuánto cuesta Jean M?"}]
    assert verified_quote("precios.json", '"Jean M":2500', docs, history)
    assert not verified_quote("precios.json", '"Jean S":2500', docs, history)
    assert not verified_quote("precios.json", '"Jean M":250', docs, history)
    assert verified_quote("pago.json", '"plazo":150', docs, history)
    assert not verified_quote("pago.json", '"plazo":15', docs, history)
    assert not verified_quote("pago.json", "confirmar sin verificar.", docs, history)


def test_identical_answers_never_improve_or_regress(api, monkeypatch):
    client, _, result, _, _, send = api
    monkeypatch.setattr(improvements, "get_org_llm_key", lambda *_: "org-key")
    turn = result.one_or_none.return_value
    turn.original = turn.anonymized = "Falta  el talle."
    send.side_effect = [
        _completion({"proposed": "  Falta el\ntalle."}),
        _completion({"a": FAIL, "b": PASS}),
    ]
    response = client.post(VALIDATE, json=CHECK)
    assert response.status_code == 200
    before, after = response.json()["before"], response.json()["after"]
    assert before == after
    assert before["verdict"] == "sin_evidencia"
    assert "idénticas" in before["reason"]


@pytest.mark.parametrize(
    "query,expected",
    [
        ("¿Cuánto cuesta Jean M?", "Jean M"),
        ("Quiero el Jean M, no el Jean S", None),
        ("¿Cuánto cuestan el Jean M y el Jean S?", None),
        ("No quiero el Jean S", None),
        ("El Jean S no me sirve", None),
        ("Descarté el Jean M", None),
        ("Ahora en talle M", None),
        ("¿Y el M?", None),
        ("¿Y el Jean XL?", None),
        ("Jean 44", None),
        ("Jean en 42", None),
        ("Jean talle: 42", None),
        ("Jean 42 o 44", None),
        ("Jean 42", "Jean 42"),
        ("Jean XXL", None),
        ("Jean XS", None),
        ("Jean XXXS", None),
        ("Jean 42 o XXXXXL", None),
        ("Jean 42 o talle grande", None),
        ("Jean S o jean s, ¿cuánto sale?", "Jean S"),
    ],
)
def test_price_uses_only_an_unambiguous_current_product(query, expected):
    from app.llm.evidence import verified_quote

    catalog = {"Jean": 2500, "Jean M": 3000, "Jean S": 2500, "Jean 42": 3500}
    docs = {"precios.json": json.dumps(catalog, separators=(",", ":"))}
    history = [
        {"role": "user", "content": "Quiero el Jean S"},
        {"role": "assistant", "content": "¿Seguro?"},
        {"role": "user", "content": query},
    ]
    for key, value in catalog.items():
        quote = f'"{key}":{value}'
        assert verified_quote("precios.json", quote, docs, history) is (key == expected)
