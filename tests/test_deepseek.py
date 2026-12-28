"""Regresiones del piloto sin llamadas externas."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from pydantic import ValidationError

from app.llm import audit_judge, credentials, suggestions
from app.llm.router import (
    DeepSeekProvider,
    FatalLLMError,
    TransientLLMError,
    build_router,
    public_llm_error,
)
from app.routers.audits import AuditPayload, _report_error


def stub_client(monkeypatch, send):
    credentials.set_llm_keys(deepseek="organization-only")
    sdk = MagicMock()
    sdk.return_value.__aenter__.return_value.chat.completions.create = send
    monkeypatch.setattr(openai, "AsyncOpenAI", sdk)
    return sdk


@pytest.mark.asyncio
async def test_deepseek_model_and_cache_usage(monkeypatch):
    provider = build_router("deepseek").primary
    assert isinstance(provider, DeepSeekProvider)
    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=100, prompt_cache_hit_tokens=500)
    response = SimpleNamespace(
        usage=usage,
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="""{"score":80,
        "resolution":true,"satisfaction":4,"tone":"neutral","frustration":false,
        "escalated":false,"efficiency":4,"scope_violation":false,"topic":"Ayuda",
        "summary":"Consulta resuelta"}"""
                )
            )
        ],
    )
    send = AsyncMock(return_value=response)
    sdk = stub_client(monkeypatch, send)
    _, measured = await provider.evaluate([{"role": "user", "content": "Consulta"}])
    sdk.assert_called_once_with(api_key="organization-only", base_url="https://api.deepseek.com")
    opts = send.await_args.kwargs
    assert opts["model"] == credentials.DEEPSEEK_MODEL == "deepseek-flash"
    assert opts["extra_body"] == {"thinking": {"type": "disabled"}}
    assert measured.cache_read_input_tokens == 500
    assert measured.cost_usd in {Decimal("0.000136"), Decimal("0.000137"), Decimal("0.000273")}


@pytest.mark.asyncio
async def test_organization_change_discards_previous_provider():
    credentials.set_llm_keys(deepseek="first")
    credentials.set_llm_keys()
    assert credentials.get_deepseek_key() is None


def test_remote_engine_defaults_to_deepseek_and_rejects_unknown_engines():
    assert AuditPayload().provider == "deepseek"
    assert isinstance(build_router().primary, DeepSeekProvider)
    for bad in ("", "retired", "invalid"):
        with pytest.raises(ValidationError):
            AuditPayload(provider=bad)
        with pytest.raises(FatalLLMError):
            build_router(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "error", "expected"),
    [
        (401, FatalLLMError, "acceso"),
        (402, FatalLLMError, "saldo"),
        (429, TransientLLMError, "límite"),
        (503, TransientLLMError, "HTTP 503"),
    ],
)
async def test_same_provider_preserves_error_without_leaking_body(
    monkeypatch, code, error, expected
):
    raw = "NO-DIVULGAR"
    response = httpx.Response(code, request=httpx.Request("POST", "https://example.test/"))
    send = AsyncMock(side_effect=openai.APIStatusError(raw, response=response, body={"error": raw}))
    sdk = stub_client(monkeypatch, send)
    for task in (
        build_router().evaluate([]),
        audit_judge.judge_messages([]),
        suggestions._complete("system", "user", max_tokens=10, provider="deepseek"),
    ):
        with pytest.raises(error) as caught:
            await task
        message = public_llm_error(caught.value)
        assert "DeepSeek" in message and expected in message
        assert raw not in message and raw not in str(caught.value)
    assert send.await_count == sdk.call_count == 3
    assert all(c.kwargs["base_url"] == credentials.DEEPSEEK_BASE_URL for c in sdk.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", ['{"verdicts":[]}', "[]", "texto privado", '{"verdicts":"privado"}']
)
async def test_missing_or_invalid_judgments_cannot_look_like_zero_problems(monkeypatch, body):
    monkeypatch.setattr(audit_judge, "_deepseek", AsyncMock(return_value=body))
    with pytest.raises(TransientLLMError) as caught:
        await audit_judge.judge_messages([{"role": "assistant", "seq": 1, "content": "hola"}])
    assert "privado" not in public_llm_error(caught.value)


def test_public_errors_never_forward_untrusted_details():
    for kind in (ValueError, FatalLLMError, TransientLLMError):
        assert "privado" not in public_llm_error(kind("privado"))


def test_historical_secondary_failures_do_not_suggest_a_missing_key():
    message = "API key de motor antiguo no configurada (sin fallback a la key de plataforma)"
    safe = _report_error(message)
    assert "causa inicial" in safe and "key" not in safe
    assert (
        _report_error("public:v1:DeepSeek informó saldo insuficiente.")
        == "DeepSeek informó saldo insuficiente."
    )
    assert _report_error(None) is None
    assert "input_value" not in _report_error("ValidationError: input_value=texto")


@pytest.mark.asyncio
async def test_extra_fields_in_message_verdicts_are_never_retained(monkeypatch):
    body = '{"verdicts":[{"seq":1,"label":"warning","extra":["privado"]}],"other":"privado"}'
    monkeypatch.setattr(audit_judge, "_deepseek", AsyncMock(return_value=body))
    result = await audit_judge.judge_messages([{"role": "assistant", "seq": 1, "content": "hola"}])
    assert len(result) == 1 and result[0].label == "warning"
    assert "privado" not in result[0].model_dump_json()

@pytest.mark.asyncio
async def test_invalid_verdict_retries_without_leaking(monkeypatch, caplog):
    send = AsyncMock(side_effect=['{"verdicts":"privado"}', '{"verdicts":[{"seq":1,"label":"ok"}]}'])
    delay = AsyncMock()
    monkeypatch.setattr(audit_judge, "_deepseek", send)
    monkeypatch.setattr(audit_judge.asyncio, "sleep", delay)
    result = await audit_judge.judge_messages([{"role": "assistant", "seq": 1, "content": "privado"}])
    assert len(result) == 1 and result[0].label == "ok" and send.await_count == 2
    delay.assert_awaited_once_with(1)
    first_prompt = send.await_args_list[0].args[0]
    retry_prompt = send.await_args_list[1].args[0]
    assert "La respuesta anterior" not in first_prompt
    assert retry_prompt.startswith(first_prompt)
    assert "Para label usá únicamente" in retry_prompt and "para severity" in retry_prompt
    assert "privado" not in caplog.text and "ValidationError" in caplog.text and "list_type" in caplog.text


@pytest.mark.asyncio
async def test_invalid_verdict_retries_are_bounded(monkeypatch):
    send = AsyncMock(return_value='{"verdicts":"privado"}')
    monkeypatch.setattr(audit_judge, "_deepseek", send)
    monkeypatch.setattr(audit_judge.asyncio, "sleep", AsyncMock())
    with pytest.raises(TransientLLMError):
        await audit_judge.judge_messages([{"role": "assistant", "seq": 1, "content": "hola"}])
    assert send.await_count == 3


def test_invalid_literal_log_is_sanitized(caplog):
    with pytest.raises(TransientLLMError):
        audit_judge._parse('{"verdicts":[{"seq":1,"label":"secret-value","severity":"secret-value"}]}')
    assert "fields=['label', 'severity']" in caplog.text
    assert "secret-value" not in caplog.text
