"""Per-message judge for audits (the 'reporte por mensaje').

Given a conversation's messages plus the audit's emphasis + free_text, returns a
verdict per assistant message: a label and, when problematic, the issue
taxonomy (type/subtype/severity) and a short note. Anthropic Haiku primary,
OpenAI gpt-4.1-mini fallback. Raises FatalLLMError if no provider key is set.
"""

from __future__ import annotations

import json
import logging
from typing import Literal

from pydantic import BaseModel, StrictInt, ValidationError

from app.llm.prompts.eval_v1 import BUSINESS_RULES, audit_criteria, transcript
from app.llm.router import FatalLLMError, TransientLLMError

logger = logging.getLogger(__name__)

# Taxonomía de problemas detectados por mensaje.
ISSUE_TYPES: tuple[str, ...] = (
    "alucinacion",
    "error_politica",
    "frustracion",
    "contradiccion",
    "alcance",
    "otro",
)

SYSTEM_PROMPT = (
    """Sos un auditor de calidad de conversaciones de atención al cliente.
Recibís una conversación (mensajes anonimizados) y debés evaluar CADA mensaje del
asistente. Para cada mensaje del asistente devolvé un veredicto:
- label: "ok" | "warning" | "error"
- issue_type: cuando hay problema, una de: alucinacion | error_politica | frustracion | contradiccion | alcance | otro (si no hay, null)
- issue_subtype: subtipo corto en snake_case (o null)
- severity: "baja" | "media" | "alta" | "critica" (o null si label=ok)
- note: explicación breve (<=160 chars) de por qué (o null si ok)
"""
    + BUSINESS_RULES
    + """
Marcá error_politica solo ante una contradicción con una regla explícita aplicable,
y alucinacion solo ante una afirmación falsa comprobable. En note identificá
el dato o regla y la diferencia concreta, sin datos personales ni nombres de archivos.
Para una discrepancia de precio, escribí en note el producto y su precio de referencia
juntos, con el formato «nombre exacto del producto $12345», y el monto informado.
Si juzgás una
política, agregá policy_basis con el texto completo y exacto de la regla comercial
en los datos del negocio, sin incluir datos personales. En otro caso omitilo. La frustración
del cliente no implica mala atención. Evaluá cómo responde el agente. No
atribuyas intención de compra al cliente por una oferta del agente.
Respondé SOLO JSON con esta forma: {"verdicts":[{"seq":N,"label":...,"issue_type":...,"issue_subtype":...,"severity":...,"note":...,"policy_basis":...}]}
Incluí un verdict por cada mensaje con role=assistant, usando su seq."""
)


class MessageVerdict(BaseModel):
    seq: StrictInt
    label: Literal["ok", "warning", "error"]
    issue_type: str | None = None
    issue_subtype: str | None = None
    severity: Literal["baja", "media", "alta", "critica"] | None = None
    note: str | None = None
    policy_basis: str | None = None


class _JudgeResponse(BaseModel):
    verdicts: list[MessageVerdict]


def _build_user_prompt(
    messages: list[dict],
    emphasis: list[str] | None,
    free_text: str | None,
    objective: str | None = None,
    business_context: str | None = None,
) -> str:
    lines = []
    if objective:
        lines.append(f"Objetivo de la campaña: {objective}")
    if business_context:
        lines.append(f"Contexto de la empresa y del cliente:\n{business_context}")
    criteria = audit_criteria(emphasis, free_text)
    if criteria:
        lines.append(criteria)
    lines.append("Conversación (un mensaje JSON por línea):")
    lines.append(transcript(messages))
    return "\n".join(lines)


def _parse(text: str) -> list[MessageVerdict]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].lstrip()
    try:
        payload = json.loads(text)
        return _JudgeResponse(**payload).verdicts
    except (json.JSONDecodeError, ValidationError) as exc:
        raise TransientLLMError(f"judge returned bad shape: {exc}") from exc


async def _anthropic(user_prompt: str) -> str:
    from anthropic import APIError, AsyncAnthropic

    from app.llm.credentials import get_anthropic_key

    key = get_anthropic_key()
    if not key:
        raise FatalLLMError(
            "API key de Anthropic no configurada para la organización (sin fallback a la key de plataforma)"
        )
    client = AsyncAnthropic(api_key=key)
    try:
        resp = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=2048,
            system=[{"type": "text", "text": SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": user_prompt}],
        )
    except APIError as exc:
        raise TransientLLMError(f"anthropic judge error: {exc}") from exc
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


async def _openai(user_prompt: str) -> str:
    from openai import APIError, AsyncOpenAI

    from app.llm.credentials import get_openai_key

    key = get_openai_key()
    if not key:
        raise FatalLLMError(
            "API key de OpenAI no configurada para la organización (sin fallback a la key de plataforma)"
        )
    client = AsyncOpenAI(api_key=key)
    try:
        resp = await client.chat.completions.create(
            model="gpt-4.1-mini",
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        )
    except APIError as exc:
        raise TransientLLMError(f"openai judge error: {exc}") from exc
    return resp.choices[0].message.content or ""


async def _deepseek(user_prompt: str) -> str:
    from openai import APIError, AsyncOpenAI

    from app.llm.credentials import (
        DEEPSEEK_BASE_URL,
        DEEPSEEK_MODEL,
        DEEPSEEK_OPTIONS,
        get_deepseek_key,
    )

    key = get_deepseek_key()
    if not key:
        raise FatalLLMError(
            "API key de DeepSeek no configurada para la organización (sin fallback a la key de plataforma)"
        )
    client = AsyncOpenAI(api_key=key, base_url=DEEPSEEK_BASE_URL)
    try:
        resp = await client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            extra_body=DEEPSEEK_OPTIONS,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        )
    except APIError as exc:
        raise TransientLLMError(f"deepseek judge error: {exc}") from exc
    return resp.choices[0].message.content or ""


async def judge_messages(
    messages: list[dict],
    *,
    emphasis: list[str] | None = None,
    free_text: str | None = None,
    objective: str | None = None,
    business_context: str | None = None,
    provider: str | None = None,
) -> list[MessageVerdict]:
    """Veredictos por mensaje. Motor elegido (`provider`) con fallback."""
    logger.info(
        "[AUDIT:MSG] judge provider=%s n_msgs=%d (sin conteo de tokens)",
        provider or "anthropic",
        len(messages),
    )
    user_prompt = _build_user_prompt(messages, emphasis, free_text, objective, business_context)
    # Orden de intento según el motor elegido.
    chain = [_deepseek, _anthropic] if provider == "deepseek" else [_anthropic, _openai]
    text = None
    last_exc: Exception | None = None
    for fn in chain:
        try:
            text = await fn(user_prompt)
            break
        except (TransientLLMError, FatalLLMError) as exc:
            last_exc = exc
            continue
    if text is None:
        raise last_exc or FatalLLMError("no judge provider available")
    assistant_seqs = {m["seq"] for m in messages if m["role"] == "assistant"}
    verdicts = []
    for verdict in _parse(text):
        if verdict.seq not in assistant_seqs:
            continue
        assistant_seqs.remove(verdict.seq)
        if verdict.label == "ok":
            verdict = MessageVerdict(seq=verdict.seq, label="ok", policy_basis=verdict.policy_basis)
        verdicts.append(verdict)
    logger.info("[AUDIT:MSG] judge devolvió verdicts=%d", len(verdicts))
    return verdicts
