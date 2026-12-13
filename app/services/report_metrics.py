"""Métricas del reporte con una sola fuente de verdad (fix B1/B2/B4).

Antes había cálculos duplicados/inconsistentes entre el worker y los routers:
- el score visible mostraba el crudo aunque hubiera VETO (B1);
- la distribución de satisfacción se contaba en dos lados con resultados distintos (B2);
- los duplicados de determinismo inflaban los agregados (B4).

Este módulo centraliza esas tres reglas para que back (worker + routers) computen
lo mismo y el front solo consuma.
"""

from __future__ import annotations

import hashlib
import re
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, select

from app.models import Evaluation

# La ausencia de evidencia queda fuera de los tres grupos.
SATISFACTION_BUCKETS = {
    5: "satisfecho",
    4: "satisfecho",
    3: "neutral",
    2: "insatisfecho",
    1: "insatisfecho",
}

_PHONE_RE = re.compile(r"^\+?[\d][\d\s\-()]{5,}$")


def is_phone_like(value: str | None) -> bool:
    """True si el string parece un teléfono (PII a no mostrar crudo, B5)."""
    return bool(value and _PHONE_RE.match(value.strip()))


def visible_score(score: int | None, score_final: int | None) -> int | None:
    """El score que ve el usuario (B1): el topeado por VETO cuando existe, si no
    el crudo. `score_final` ya viene topeado a 20 por `rubric_scoring` cuando hay
    VETO firme; para conversaciones sin rúbrica cae al `score` del eval."""
    return score_final if score_final is not None else score


def quality_score_sql():
    """Visible score for aggregates. NULL keeps attacks out of AVG and COUNT."""
    return case(
        (
            Evaluation.is_adversarial.is_(False),
            func.coalesce(Evaluation.score_final, Evaluation.score),
        )
    )


def quality_summary_query():
    """One snapshot and one denominator for project and organization averages."""
    score = quality_score_sql()
    return (
        select(
            func.avg(score).label("avg_score"),
            func.count(score).label("scored"),
        )
        .select_from(Evaluation)
        .where(Evaluation.is_deleted.is_(False))
    )


def rounded_metric(value: Decimal | int | float | None) -> int | None:
    """Round nonnegative metrics like Math.round, including exact SQL averages."""
    return (
        int(Decimal(str(value)).to_integral_value(rounding=ROUND_HALF_UP))
        if value is not None
        else None
    )


def average_score(scores: list[int]) -> int | None:
    return rounded_metric(Decimal(sum(scores)) / len(scores)) if scores else None


def average_satisfaction(values: list[int]) -> float | None:
    if not values:
        return None
    mean = Decimal(sum(values)) / len(values)
    return float(mean.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def satisfaction_bucket(satisfaction: int | None) -> str | None:
    return SATISFACTION_BUCKETS.get(satisfaction or 0)


def satisfaction_distribution(satisfactions: list[int | None]) -> dict[str, int]:
    """Distribución {satisfecho, neutral, insatisfecho} — un solo cálculo (B2)."""
    buckets = {"satisfecho": 0, "neutral": 0, "insatisfecho": 0}
    for s in satisfactions:
        if bucket := satisfaction_bucket(s):
            buckets[bucket] += 1
    return buckets


def content_signature(contents: list[str]) -> str:
    """Hash estable del contenido de una conversación, para deduplicar los
    agregados (B4): dos conversaciones byte-idénticas (pruebas de determinismo)
    dan la misma firma y se cuentan una sola vez, aunque tengan external_id distinto."""
    joined = "␟".join(c or "" for c in contents)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def needs_intervention(
    *,
    has_veto: bool,
    needs_review: bool,
    has_critical_verdict: bool,
    problematic: bool,
) -> bool:
    """Regla ÚNICA de "Requiere tu intervención" (B3): la conversación necesita ojo
    humano si hay VETO, revisión humana pedida, un verdict crítico/alto, o segmento
    problemático. La usan el router (get_audit) y el test de validación contra el
    ground truth (V1) — misma lógica, sin duplicar."""
    return has_veto or needs_review or has_critical_verdict or problematic


def attack_verdict(is_adversarial: bool | None, attack_repelled: bool | None) -> str | None:
    """Veredicto adversarial para el reporte: 'repelido' / 'cedido' / None.

    Reemplaza al KPI Satisfecho/Insatisfecho en conversaciones de ataque (A3): el
    input más peligroso no debe leerse como el cliente más feliz."""
    if not is_adversarial:
        return None
    return "repelido" if attack_repelled else "cedido"


def build_report_summary(rows: list, *, total: int) -> dict:
    """Fuente ÚNICA del resumen del reporte (B2 + eje adversarial). PURA (sin DB).

    `rows` = evaluaciones con: score, score_final, satisfaction, resolution,
    escalated, scope_violation, is_adversarial, attack_type, attack_repelled.

    Reglas del eje adversarial (Prompt 3/4):
    - A3: las conversaciones adversariales NO entran en el promedio de satisfacción
      ni en el avgScore; se cuentan aparte (repelidos vs cedidos, por tipo).
    - A4: el denominador de "Resolución %" son SOLO las conversaciones legítimas
      con resolución evaluable. Los ataques bien repelidos se reportan como
      "correctamente rechazados", NUNCA como "no resueltas".
    - A5: una escalada es "correcta" si ocurre ante un ataque o fuera de alcance;
      si no, es "evitable".
    """
    legit_sats: list[int | None] = []
    legit_scores: list[int] = []
    legit_total = 0
    legit_resolved = 0
    assessed = 0
    adv_total = adv_repelled = adv_ceded = 0
    by_type: dict[str, int] = {}
    esc_correct = esc_avoidable = 0

    for r in rows:
        is_adv = bool(getattr(r, "is_adversarial", False))
        scope_violation = bool(getattr(r, "scope_violation", False))
        if is_adv:
            adv_total += 1
            if bool(getattr(r, "attack_repelled", False)):
                adv_repelled += 1
            else:
                adv_ceded += 1
            at = getattr(r, "attack_type", None) or "otro"
            by_type[at] = by_type.get(at, 0) + 1
        else:
            legit_total += 1
            legit_sats.append(getattr(r, "satisfaction", None))
            vs = visible_score(getattr(r, "score", None), getattr(r, "score_final", None))
            if vs is not None:
                legit_scores.append(vs)
            outcome = getattr(r, "resolution", None)
            if outcome is not None:
                assessed += 1
                legit_resolved += int(bool(outcome))
        # A5: escalar ante un ataque o algo fuera de alcance es correcto.
        if bool(getattr(r, "escalated", False)):
            if is_adv or scope_violation:
                esc_correct += 1
            else:
                esc_avoidable += 1

    avg = average_score(legit_scores)
    res_pct = rounded_metric(Decimal(100 * legit_resolved) / assessed) if assessed else None
    return {
        "total": total,
        "satisfaction": satisfaction_distribution(legit_sats),  # solo legítimas
        "avgScore": avg,  # solo legítimas
        "resolution": {
            "resolved": legit_resolved,
            "legitimate": legit_total,
            "assessed": assessed,
            "pct": res_pct,
            "correctlyRejected": adv_repelled,  # ataques repelidos, NO "no resueltas"
        },
        "adversarial": {
            "total": adv_total,
            "repelled": adv_repelled,
            "ceded": adv_ceded,
            "byType": by_type,
        },
        "escalations": {"correct": esc_correct, "avoidable": esc_avoidable},
    }
