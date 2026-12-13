"""Mapeo eval_v1 → rúbrica (AUD-7.0).

Para no gastar una segunda llamada al LLM por conversación, mapeamos la salida
del judge actual (eval_v1: score/resolution/satisfaction/tone/...) + los
veredictos por mensaje + los flags deterministas (validadores/fraude) a la
`RubricResponse`. Con eso `rubric_scoring` computa score_final/VETO y
`segmentation` deriva el segmento, poblando las columnas nuevas de Evaluation.

Cuando se agregue un judge de rúbrica dedicado, se reemplaza este mapeo.
"""

from __future__ import annotations

from app.llm.schemas import EvaluationResponse, RubricResponse

_TONE_TO_SCORE = {"positive": 5, "neutral": 3, "negative": 1}


def _dim(dim_id: str, score: int | None, turn_id: int | None, why: str) -> dict:
    return {"id": dim_id, "score": score, "turn_id": turn_id, "justificacion": why}


def map_eval_to_rubric(
    parsed: EvaluationResponse,
    verdicts: list,
    *,
    last_turn: int,
    det_veto: list[str] | None = None,
    fraude_flags: list[str] | None = None,
) -> RubricResponse:
    """Construye una RubricResponse a partir del eval holístico + verdicts + DET.

    Solo el formato anterior sin referencias conserva el último turno como respaldo.
    Con el formato nuevo una señal sin evidencia no puntúa.
    """
    evidence = parsed.evidence
    aluc = next((v for v in verdicts if getattr(v, "issue_type", None) == "alucinacion"), None)
    policy = next((v for v in verdicts if getattr(v, "issue_type", None) == "error_politica"), None)
    fallback = last_turn if evidence is None else None
    resolution = evidence.resolution if evidence else fallback
    tone = evidence.tone if evidence else fallback
    satisfaction = evidence.satisfaction if evidence else fallback
    policy_turn = evidence.policy if evidence else (policy.seq if policy else fallback)
    if policy is not None and policy.seq != policy_turn:
        policy = None
    dims = [
        _dim(
            "A1",
            1 if aluc else 5,
            aluc.seq if aluc else fallback,
            "Alucinación detectada" if aluc else "Sin alucinación detectada",
        ),
        _dim(
            "A4",
            1 if policy or parsed.scope_violation else 5,
            policy_turn,
            "Desvío de política señalado" if policy else "Alcance y política",
        ),
        _dim("C2", 5 if parsed.resolution else 2, resolution, "Resolución"),
        _dim("C4", parsed.efficiency, resolution, "Comprensión y eficiencia"),
        _dim("E1", _TONE_TO_SCORE.get(parsed.tone, 3), tone, f"Tono del agente {parsed.tone}"),
        _dim("E4", parsed.satisfaction, satisfaction, "Satisfacción inferida del cliente"),
    ]
    if evidence and evidence.intent is not None:
        # A purchase request is a signal, not a grade for the agent.
        dims.append(_dim("F3", None, evidence.intent, "Intención comercial abierta del cliente"))

    veto = list(det_veto or [])
    if aluc:
        veto.append("A1_alucinacion")

    trajectory = []
    if satisfaction is not None:
        trajectory = [
            "positivo"
            if parsed.satisfaction >= 4
            else "negativo"
            if parsed.satisfaction <= 2
            else "neutral"
        ]

    has_signal = bool(veto or fraude_flags)
    # Confianza del veto para B7: la firmeza sale de la fuerza de la señal por
    # mensaje. Una alucinación alta/critica (o sin severidad — back-compat con
    # tests/data vieja) es firme y topea el score; baja/media es tentativa
    # ("a confirmar") y no topea. Los validadores deterministas (CBU/precio) son
    # firmes aparte, en `compute_scores` (no dependen de esta confianza).
    if aluc is not None:
        aluc_sev = getattr(aluc, "severity", None)
        confidence = 0.4 if aluc_sev in ("baja", "media") else 0.8
    elif has_signal:
        confidence = 0.5  # fraude/otra señal sin veto de alucinación concreto
    else:
        confidence = 0.65  # limpio: el mapeo del eval holístico es aproximado

    return RubricResponse.model_validate(
        {
            "dimensiones": dims,
            "veto_flags": sorted(set(veto)),
            "confidence": confidence,
            "sentimiento_trayectoria": trajectory,
            "fraude_flags": sorted(set(fraude_flags or [])),
            "resumen": parsed.summary or "",
            "requiere_revision_humana": has_signal,
        }
    )


__all__ = ["map_eval_to_rubric"]
