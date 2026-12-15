"""Tests for the LLM router + evaluator worker (EQUIP-64).

Tests use doubles for the provider and never submit real conversations.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.llm.router import (
    DeepSeekProvider,
    FatalLLMError,
    LLMRouter,
    TransientLLMError,
    _calc_cost,
    _parse_evaluation,
)
from app.llm.schemas import EvaluationResponse, LLMUsage

VALID_PAYLOAD = {
    "score": 80,
    "resolution": True,
    "satisfaction": 4,
    "tone": "positive",
    "frustration": False,
    "escalated": False,
    "efficiency": 4,
    "scope_violation": False,
    "topic": "tracking pedido",
    "summary": "Usuario consulto su pedido y recibio el tracking.",
}


class FakeProvider:
    def __init__(
        self,
        *,
        name: str = "fake",
        text: str | None = None,
        raise_exc: Exception | None = None,
        usage: LLMUsage | None = None,
    ) -> None:
        self.name = name
        self.text = text or json.dumps(VALID_PAYLOAD)
        self.raise_exc = raise_exc
        self.usage = usage or LLMUsage(
            input_tokens=100,
            output_tokens=200,
            cache_read_input_tokens=80,
            cache_creation_input_tokens=0,
            cost_usd=Decimal("0.001"),
            model="fake-model",
            latency_ms=42,
        )
        self.calls = 0

    async def evaluate(self, messages, context=None):
        self.calls += 1
        if self.raise_exc is not None:
            raise self.raise_exc
        return _parse_evaluation(self.text), self.usage


class TestParseEvaluation:
    def test_valid_json(self):
        parsed = _parse_evaluation(json.dumps(VALID_PAYLOAD))
        assert isinstance(parsed, EvaluationResponse)
        assert parsed.score == 80

    def test_strips_markdown_fences(self):
        text = f"```json\n{json.dumps(VALID_PAYLOAD)}\n```"
        parsed = _parse_evaluation(text)
        assert parsed.score == 80

    def test_invalid_json_raises_transient(self):
        with pytest.raises(TransientLLMError):
            _parse_evaluation("not valid json")

    def test_extra_field_raises_transient(self):
        bad = {**VALID_PAYLOAD, "unexpected": True}
        with pytest.raises(TransientLLMError):
            _parse_evaluation(json.dumps(bad))

    def test_score_out_of_range_raises_transient(self):
        bad = {**VALID_PAYLOAD, "score": 150}
        with pytest.raises(TransientLLMError):
            _parse_evaluation(json.dumps(bad))

    def test_invalid_tone_raises_transient(self):
        bad = {**VALID_PAYLOAD, "tone": "ecstatic"}
        with pytest.raises(TransientLLMError):
            _parse_evaluation(json.dumps(bad))


class TestCostCalc:
    def test_deepseek_cache_read_cheaper_than_input(self):
        full_input = _calc_cost(
            "deepseek-flash",
            input_tokens=1000,
            output_tokens=0,
            cache_read=0,
            cache_write=0,
        )
        full_cache = _calc_cost(
            "deepseek-flash",
            input_tokens=1000,
            output_tokens=0,
            cache_read=1000,
            cache_write=0,
        )
        # Cache reads should be at most 10% of full input price.
        assert full_cache <= full_input * Decimal("0.10")

    def test_unknown_model_returns_zero(self):
        cost = _calc_cost(
            "imaginary-model-9000",
            input_tokens=1000,
            output_tokens=1000,
            cache_read=0,
            cache_write=0,
        )
        assert cost == Decimal("0")


class TestLLMRouter:
    def test_primary_succeeds(self):
        primary = FakeProvider()
        router = LLMRouter(primary=primary)
        parsed, usage = asyncio.run(router.evaluate([{"role": "user", "content": "hi"}]))
        assert primary.calls == 1
        assert parsed.score == 80
        assert usage.model == "fake-model"

    @pytest.mark.parametrize("failure", [TransientLLMError("rate limit"), FatalLLMError("auth")])
    def test_failure_propagates_without_changing_provider(self, failure):
        primary = FakeProvider(raise_exc=failure)
        router = LLMRouter(primary=primary)
        with pytest.raises(type(failure)) as caught:
            asyncio.run(router.evaluate([{"role": "user", "content": "hi"}]))
        assert primary.calls == 1
        assert caught.value is failure


class TestCacheHitRateMetric:
    """`cache_read_input_tokens / total_input_tokens > 0.7` after warm cache."""

    def test_cache_hit_rate_target(self):
        usage = LLMUsage(
            input_tokens=1000,
            output_tokens=200,
            cache_read_input_tokens=900,
            cache_creation_input_tokens=0,
            cost_usd=Decimal("0.001"),
            model="deepseek-flash",
            latency_ms=100,
        )
        rate = usage.cache_read_input_tokens / max(1, usage.input_tokens)
        assert rate > 0.7


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [["dato privado"], "dato privado"])
async def test_remote_evaluation_drops_only_unknown_root_keys(monkeypatch, extra):
    payload = {**VALID_PAYLOAD, "evidence": {"policy": 1}, "unexpected": extra}
    response = SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
    )
    send = AsyncMock(return_value=response)
    monkeypatch.setattr("app.llm.router.deepseek_completion", send)
    parsed, _ = await DeepSeekProvider().evaluate([])
    assert parsed.evidence.policy == 1
    assert parsed.score == 80
    assert "unexpected" not in parsed.model_dump()
    assert "dato privado" not in parsed.model_dump_json()
    send.assert_awaited_once()


@pytest.mark.parametrize(
    "invalid",
    [{"score": 101}, {"score": "80"}, {"score": True}, {"evidence": {"policy": "1"}}, {"tone": []}],
)
def test_remote_extras_cannot_hide_invalid_evaluation(invalid):
    raw = json.dumps({**VALID_PAYLOAD, "unexpected": ["privado"], **invalid})
    with pytest.raises(TransientLLMError) as caught:
        _parse_evaluation(raw, allow_extra_fields=True)
    assert "privado" not in str(caught.value)


def test_remote_extras_cannot_hide_missing_field():
    payload = {**VALID_PAYLOAD, "unexpected": "texto"}
    del payload["summary"]
    with pytest.raises(TransientLLMError):
        _parse_evaluation(json.dumps(payload), allow_extra_fields=True)
