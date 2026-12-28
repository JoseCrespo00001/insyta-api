"""Per-message judge for audits (the 'reporte por mensaje').

Given a conversation's messages plus the audit's emphasis + free_text, returns a
verdict per assistant message: a label and, when problematic, the issue
taxonomy (type/subtype/severity) and a short note.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from pydantic import BaseModel, StrictInt, ValidationError

from app.llm.prompts.eval_v1 import BUSINESS_RULES, audit_criteria, transcript
from app.llm.router import TransientLLMError, deepseek_completion, require_deepseek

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

class _InvalidVerdictsError(TransientLLMError):
    pass


def _parse(text: str) -> list[MessageVerdict]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].lstrip()
    try:
        return _JudgeResponse.model_validate(json.loads(text)).verdicts
    except (json.JSONDecodeError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            logger.warning("[AUDIT:MSG] invalid verdict fields=%s", sorted({loc for error in exc.errors(include_input=False, include_context=False, include_url=False) for loc in error["loc"] if loc in ("label", "severity")}))
        logger.warning("[AUDIT:MSG] invalid verdict response kind=%s types=%s", type(exc).__name__, sorted({e["type"] for e in exc.errors(include_input=False, include_context=False, include_url=False)}) if isinstance(exc, ValidationError) else [])
        raise _InvalidVerdictsError(
            "DeepSeek devolvió veredictos de mensajes con formato inválido.", public=True
        ) from None


async def _deepseek(user_prompt: str) -> str:
    response = await deepseek_completion(SYSTEM_PROMPT, user_prompt)
    return response.choices[0].message.content


async def _judge_messages_once(
    messages: list[dict],
    *,
    emphasis: list[str] | None = None,
    free_text: str | None = None,
    objective: str | None = None,
    business_context: str | None = None,
    provider: str | None = None,
    retry: bool = False,
) -> list[MessageVerdict]:
    require_deepseek(provider)
    logger.info("[AUDIT:MSG] judge provider=deepseek n_msgs=%d", len(messages))
    user_prompt = _build_user_prompt(messages, emphasis, free_text, objective, business_context)
    if retry:
        user_prompt += ('\nLa respuesta anterior fue inválida o incompleta. Repetí el JSON completo. Para label usá únicamente "ok", "warning" o "error"; para severity, "baja", "media", "alta", "critica" o null (sin comillas). Incluí un veredicto por cada mensaje del asistente, con su seq.')
    text = await _deepseek(user_prompt)
    assistant_seqs = {m["seq"] for m in messages if m["role"] == "assistant"}
    verdicts = []
    for verdict in _parse(text):
        if verdict.seq not in assistant_seqs:
            continue
        assistant_seqs.remove(verdict.seq)
        if verdict.label == "ok":
            verdict = MessageVerdict(seq=verdict.seq, label="ok", policy_basis=verdict.policy_basis)
        verdicts.append(verdict)
    if assistant_seqs:
        raise _InvalidVerdictsError(
            "DeepSeek devolvió una evaluación de mensajes incompleta.", public=True
        )
    logger.info("[AUDIT:MSG] judge devolvió verdicts=%d", len(verdicts))
    return verdicts

async def judge_messages(messages: list[dict], *, emphasis: list[str] | None = None, free_text: str | None = None, objective: str | None = None, business_context: str | None = None, provider: str | None = None) -> list[MessageVerdict]:
    for attempt in range(3):
        try:
            return await _judge_messages_once(messages, emphasis=emphasis, free_text=free_text, objective=objective, business_context=business_context, provider=provider, retry=attempt > 0)
        except _InvalidVerdictsError:
            if attempt == 2:
                raise
            logger.warning("[AUDIT:MSG] invalid verdict response; retry=%d", attempt + 1)
            await asyncio.sleep(2 ** attempt)
