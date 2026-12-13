"""Regresiones del piloto sin llamadas externas."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.llm import credentials
from app.llm.router import DeepSeekProvider, build_router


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
    monkeypatch.setattr(
        provider,
        "_client",
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=send))),
    )
    _, measured = await provider.evaluate([{"role": "user", "content": "Consulta"}])
    opts = send.await_args.kwargs
    assert opts["model"] == credentials.DEEPSEEK_MODEL == "deepseek-flash"
    assert opts["extra_body"] == {"thinking": {"type": "disabled"}}
    assert measured.cache_read_input_tokens == 500
    assert measured.cost_usd in {Decimal("0.000136"), Decimal("0.000137"), Decimal("0.000273")}


@pytest.mark.asyncio
async def test_organization_change_discards_previous_provider():
    credentials.set_llm_keys(deepseek="first")
    credentials.set_llm_keys(anthropic="second")
    assert credentials.get_deepseek_key() is None
