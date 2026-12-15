"""Evaluación remota con DeepSeek y credenciales de la organización."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from pydantic import ValidationError

from app.llm.credentials import (
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    DEEPSEEK_OPTIONS,
    get_deepseek_key,
)
from app.llm.prompts.eval_v1 import (
    PROMPT_VERSION,
    SYSTEM_PROMPT_V1,
    build_user_prompt,
)
from app.llm.schemas import EvaluationResponse, LLMUsage
from app.observability.tracing import current_span_id, llm_span, record_llm_usage

PRICING = {
    # Peak USD/M, https://api-docs.deepseek.com/quick_start/pricing/
    DEEPSEEK_MODEL: {
        "input": Decimal("0.30"),
        "cache_write": Decimal("0.30"),
        "cache_read": Decimal("0.006"),
        "output": Decimal("1.20"),
    },
}


class _LLMError(Exception):
    def __init__(self, message: str, *, public: bool = False) -> None:
        super().__init__(message)
        self.public_message = message if public else None


class TransientLLMError(_LLMError):
    """La misma solicitud podría funcionar más adelante."""


class LLMTimeoutError(TransientLLMError):
    """Timeout informado por el SDK antes de agotar el plazo total."""


class FatalLLMError(_LLMError):
    """La organización debe corregir la configuración o la solicitud."""


def public_llm_error(exc: Exception) -> str:
    """Nunca propagar textos del SDK, del modelo o de validación al reporte."""
    if isinstance(exc, _LLMError) and exc.public_message:
        return exc.public_message
    if isinstance(exc, TransientLLMError):
        return "DeepSeek no pudo completar la evaluación. Volvé a intentar más tarde."
    return "No se pudo completar la auditoría. Revisá la configuración del proyecto."


def require_deepseek(provider: str | None) -> None:
    if provider not in (None, "deepseek"):
        raise FatalLLMError("Motor no disponible. Creá una auditoría con DeepSeek.", public=True)


def _provider_error(code: int | None) -> _LLMError:
    if code is None:
        return TransientLLMError(
            "No se pudo conectar con DeepSeek. Reintentá más tarde.", public=True
        )
    if code in (401, 403):
        return FatalLLMError(
            "DeepSeek rechazó el acceso. Revisá la clave y los permisos en Perfil.", public=True
        )
    if code == 402:
        return FatalLLMError("DeepSeek informó saldo insuficiente. Revisá tu cuenta.", public=True)
    if code == 429:
        return TransientLLMError(
            "Se alcanzó el límite de solicitudes de DeepSeek. Reintentá más tarde.", public=True
        )
    if code in (408, 409) or code >= 500:
        return TransientLLMError(
            f"DeepSeek no está disponible (HTTP {code}). Reintentá más tarde.", public=True
        )
    return FatalLLMError(f"DeepSeek rechazó la solicitud (HTTP {code}).", public=True)


async def deepseek_completion(
    system: str, user: str, *, max_tokens: int | None = None, retry: bool = True
):
    """Una sola ruta para evaluación, veredictos y recomendaciones."""
    from openai import APIError, APIStatusError, APITimeoutError, AsyncOpenAI

    key = get_deepseek_key()
    if not key:
        raise FatalLLMError(
            "Falta la API key de DeepSeek. Configurala en Perfil → Proveedores de IA.", public=True
        )
    try:
        async with AsyncOpenAI(
            api_key=key, base_url=DEEPSEEK_BASE_URL, **({} if retry else {"max_retries": 0})
        ) as client:
            response = await client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                extra_body=DEEPSEEK_OPTIONS,
                temperature=0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                **({"max_tokens": max_tokens} if max_tokens is not None else {}),
            )
    except APITimeoutError:
        raise LLMTimeoutError(
            "DeepSeek tardó demasiado en responder. Reintentá más tarde.", public=True
        ) from None
    except APIStatusError as exc:
        raise _provider_error(exc.status_code) from None
    except APIError:
        raise _provider_error(None) from None
    except json.JSONDecodeError:
        raise TransientLLMError(
            "DeepSeek devolvió una respuesta con formato inválido.", public=True
        ) from None

    choices = getattr(response, "choices", None)
    content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
    if not isinstance(content, str) or not content.strip():
        raise TransientLLMError("DeepSeek devolvió una respuesta vacía.", public=True)
    return response


class LLMProvider(Protocol):
    name: str

    async def evaluate(
        self, messages: list[dict[str, str]], context: str | None = None
    ) -> tuple[EvaluationResponse, LLMUsage]: ...


class DeepSeekProvider:
    name = "deepseek"
    model = DEEPSEEK_MODEL

    async def evaluate(
        self, messages: list[dict[str, str]], context: str | None = None
    ) -> tuple[EvaluationResponse, LLMUsage]:
        user_prompt = build_user_prompt(messages, context)
        with llm_span(self.name, self.model) as span:
            started = time.monotonic()
            resp = await deepseek_completion(SYSTEM_PROMPT_V1, user_prompt)
            latency_ms = int((time.monotonic() - started) * 1000)
            text = resp.choices[0].message.content or ""
            usage = self._build_usage(resp, latency_ms)
            usage.phoenix_span_id = current_span_id()
            record_llm_usage(span, usage)
            return _parse_evaluation(text, allow_extra_fields=True), usage

    def _build_usage(self, resp: Any, latency_ms: int) -> LLMUsage:
        u = resp.usage
        input_tokens = getattr(u, "prompt_tokens", 0) or 0
        output_tokens = getattr(u, "completion_tokens", 0) or 0
        cached = (
            getattr(u, "prompt_cache_hit_tokens", 0)
            or getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0)
            or 0
        )
        cost = _calc_cost(
            self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read=cached,
            cache_write=0,
        )
        return LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=0,
            cost_usd=cost,
            model=self.model,
            latency_ms=latency_ms,
        )


def _calc_cost(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_write: int,
) -> Decimal:
    rates = PRICING.get(model)
    if rates is None:
        return Decimal("0")
    fresh_input = max(0, input_tokens - cache_read - cache_write)
    cost = (
        (Decimal(fresh_input) * rates["input"])
        + (Decimal(cache_write) * rates["cache_write"])
        + (Decimal(cache_read) * rates["cache_read"])
        + (Decimal(output_tokens) * rates["output"])
    ) / Decimal("1000000")
    if model == DEEPSEEK_MODEL:
        now = datetime.now(UTC)
        # Estimate only. The provider also applies holiday discounts.
        if now.weekday() >= 5 or now.hour not in (1, 2, 3, 6, 7, 8, 9):
            cost /= 2
    return cost.quantize(Decimal("0.000001"))


def _parse_evaluation(text: str, *, allow_extra_fields: bool = False) -> EvaluationResponse:
    """El detalle de una validación puede contener texto del cliente."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].lstrip()
    try:
        payload = json.loads(text)
        try:
            return EvaluationResponse.model_validate(payload, strict=True)
        except ValidationError as exc:
            # Tolerar solo claves adicionales de la raíz en la respuesta del proveedor.
            # Si falta un dato, hay un tipo inválido o un error anidado, falla la corrida.
            if not allow_extra_fields or not all(
                error["type"] == "extra_forbidden" and len(error["loc"]) == 1
                for error in exc.errors(include_input=False)
            ):
                raise
            known = {
                key: value
                for key, value in payload.items()
                if key in EvaluationResponse.model_fields
            }
            return EvaluationResponse.model_validate(known, strict=True)
    except (json.JSONDecodeError, ValidationError):
        raise TransientLLMError(
            "DeepSeek devolvió una evaluación con formato inválido.", public=True
        ) from None


class LLMRouter:
    def __init__(self, primary: LLMProvider | None = None) -> None:
        self.primary = primary or DeepSeekProvider()
        self.prompt_version = PROMPT_VERSION

    async def evaluate(
        self, messages: list[dict[str, str]], context: str | None = None
    ) -> tuple[EvaluationResponse, LLMUsage]:
        return await self.primary.evaluate(messages, context)


def build_router(provider: str | None = None) -> LLMRouter:
    require_deepseek(provider)
    return LLMRouter()
