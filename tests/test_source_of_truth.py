"""AUD-1.4: _format_source_of_truth serializa la data adjunta para el judge."""

from __future__ import annotations

from app.llm.audit_judge import MessageVerdict
from app.llm.evidence import check_policy_sources, cite_sources
from app.services.verdict_grounding import UNVERIFIED_TAG
from app.workers.audit import _format_source_of_truth


def test_citations_require_a_complete_rule_or_product_and_price_pair():
    documents = {"Base de conocimiento": "Los cambios requieren comprobante."}
    rule = "Derivar a posventa ante defectos."
    data = {
        "proceso": {"pasos_obligatorios": [rule]},
        "precios": {"prenda M": 12500, "prenda L": 15000},
        "info": {"oculto": "a" * 4100},
    }
    source = _format_source_of_truth(data, documents=documents)
    assert "info.json" not in documents
    verdicts = [
        MessageVerdict(seq=1, label="error", policy_basis=rule, note="No derivó."),
        MessageVerdict(seq=2, label="error", policy_basis="Derivar a posventa"),
        MessageVerdict(seq=3, label="ok", policy_basis="Los cambios requieren comprobante"),
        MessageVerdict(seq=4, label="error", note="Precio de prenda M $12500, cobró $15000."),
        MessageVerdict(seq=5, label="error", note="prenda M $15000"),
        MessageVerdict(seq=6, label="error", note="prenda M $125000"),
        MessageVerdict(seq=7, label="error", policy_basis=rule, note=f"[{UNVERIFIED_TAG}]"),
    ]
    checked, turns, _ = check_policy_sources(
        verdicts, documents["Base de conocimiento"] + "\n" + source
    )
    cited = cite_sources(checked, documents, turns)
    assert cited[0].note == "No derivó. [Fuente: proceso.json]"
    assert cited[2].note == "[Fuente: Base de conocimiento]"
    assert cited[3].note.endswith("[Fuente: precios.json]")
    for i in (1, 4, 5, 6):
        assert cited[i] == verdicts[i]


def test_none_and_empty_return_none():
    assert _format_source_of_truth(None) is None
    assert _format_source_of_truth({}) is None


def test_serializes_prices_as_source_of_truth():
    block = _format_source_of_truth({"precios": {"limpieza_profunda_50m2": 45000, "moneda": "ARS"}})
    assert block is not None
    assert "FUENTE DE VERDAD" in block
    assert "45000" in block
    assert "[precios]" in block
    # instrucción anti falso-positivo de alucinación
    assert "alucinación" in block.lower()


def test_multiple_files_sorted():
    block = _format_source_of_truth({"info": {"nombre": "AquaClean"}, "precios": {"x": 1}})
    assert block is not None
    assert block.index("[info]") < block.index("[precios]")
