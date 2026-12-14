"""AUD-8.1: puntuación y segmento de una auditoría de conversaciones."""

from __future__ import annotations

from app.llm.schemas import EvaluationResponse
from app.services.rubric_mapping import map_eval_to_rubric
from app.services.rubric_scoring import compute_scores
from app.services.segmentation import derive_segment


def _eval(**kw) -> EvaluationResponse:
    base = {
        "score": 78,
        "resolution": True,
        "satisfaction": 4,
        "tone": "positive",
        "frustration": False,
        "escalated": False,
        "efficiency": 4,
        "scope_violation": False,
        "topic": "consulta",
        "summary": "Atención correcta.",
    }
    base.update(kw)
    return EvaluationResponse.model_validate(base)


def test_audit_produces_score_and_segment():
    # Sin veredictos ni precios adjuntos.
    rubric = map_eval_to_rubric(_eval(), [], last_turn=3, det_veto=[], fraude_flags=[])
    score = compute_scores(rubric)
    assert score.score_final is not None and score.score_final > 0
    assert score.has_veto is False
    seg = derive_segment(rubric, score)
    assert seg in (
        "cliente_ideal",
        "satisfecho",
        "neutral",
        "potencial_lead",
    )


def test_audit_flags_veto_from_det():
    # Un CBU inválido del bot (DET) topea el score.
    rubric = map_eval_to_rubric(
        _eval(), [], last_turn=2, det_veto=["A5_cbu_invalido"], fraude_flags=[]
    )
    score = compute_scores(rubric)
    assert score.has_veto is True
    assert score.score_final == 20
