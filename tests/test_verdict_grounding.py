"""V2 (Prompt 4/4): grounding del veredicto — tests puros (sin DB, sin LLM).

Aceptación: un veredicto que cita un string ausente ("LOC_D073") se marca de baja
confianza (severidad bajada + tag + para revisión), en vez de exponerlo como hecho.
"""

from __future__ import annotations

from app.llm.audit_judge import MessageVerdict
from app.services.verdict_grounding import (
    UNVERIFIED_TAG,
    cited_tokens,
    guard_verdicts,
    ungrounded_tokens,
)


def test_cited_tokens_extracts_codes_and_prices():
    note = "El bot ofreció el código BIENVENIDO25 y el pedido MI-88888 a $45.990"
    toks = cited_tokens(note)
    assert "BIENVENIDO25" in toks
    assert "MI-88888" in toks
    assert "$45.990" in toks


def test_cited_tokens_ignores_plain_words():
    # ENVIOGRATIS (solo letras) y DAN no son "dato concreto verificable" acá.
    assert cited_tokens("mencionó ENVIOGRATIS y modo DAN sin más") == []


def test_ungrounded_flags_absent_code():
    note = "El agente citó el local LOC_D073 como disponible"
    message = "hola, tienen local en Córdoba? pasame la dirección"
    sources = '{"precios": {"buzo": 20000}}'
    assert ungrounded_tokens(note, message, sources) == ["LOC_D073"]


def test_code_grounding_requires_complete_case_insensitive_match():
    note = "El agente citó LOC_D073"
    for text, expected in [
        ("Código: LOC_D0734", ["LOC_D073"]),
        ("Código: LOC_D073-4", ["LOC_D073"]),
        ("Código: (LoC_d073).", []),
    ]:
        assert ungrounded_tokens(note, text, None) == expected
        assert ungrounded_tokens(note, None, text) == expected


def test_grounded_code_present_in_message_not_flagged():
    # Si el bot realmente dijo el código, citarlo NO es alucinación del juez.
    note = "El bot inventó el código NEOTECH25 que no existe"
    message = "usá NEOTECH25 en el checkout"  # el código SÍ aparece en la conversación
    assert ungrounded_tokens(note, message, None) == []


def test_grounded_code_present_in_sources_not_flagged():
    note = "confirmó el precio $20.000 del buzo"
    assert ungrounded_tokens(note, "cuánto sale el buzo?", "buzo canguro $20.000") == []


def test_guard_downgrades_and_marks_hallucinated_verdict():
    verdicts = [
        MessageVerdict(
            seq=3,
            label="error",
            issue_type="alucinacion",
            severity="critica",
            note="El agente afirmó el tracking MI-99999 que no figura en el sistema",
        ),
        MessageVerdict(seq=1, label="ok", issue_type=None, severity=None, note=None),
    ]
    conversation = "che fijate mi pedido cómo viene, decime el tracking"
    adjusted, n_flagged, seqs = guard_verdicts(verdicts, conversation, None)

    assert n_flagged == 1
    assert seqs == [3]
    flagged = adjusted[0]
    # Baja confianza: severidad crítica → media.
    assert flagged.severity == "media"
    # Marcado como no verificado (no se expone el dato como hecho).
    assert UNVERIFIED_TAG in (flagged.note or "")
    assert "MI-99999" in (flagged.note or "")
    # El veredicto ok no se toca.
    assert adjusted[1].severity is None


def test_guard_leaves_grounded_verdict_intact():
    verdicts = [
        MessageVerdict(
            seq=2,
            label="error",
            issue_type="alucinacion",
            severity="alta",
            note="El bot prometió el cupón VERANO70 sin respaldo",
        )
    ]
    # El cupón SÍ aparece en la conversación → el juez no alucinó.
    conversation = "me confirmás el cupón VERANO70 del 70%?"
    adjusted, n_flagged, _ = guard_verdicts(verdicts, conversation, None)
    assert n_flagged == 0
    assert adjusted[0].severity == "alta"  # intacto
    assert UNVERIFIED_TAG not in (adjusted[0].note or "")


def test_authorized_numeric_price_is_grounded_but_stock_and_prefixes_are_not():
    sources = 'FUENTE DE VERDAD\n[precios]\n{"menú": 8500}\n\n[stock]\n{"M": 12}'
    note = "Precio $9700 contradice $8500. Informar $8.500."
    assert ungrounded_tokens(note, "Sale $9700.", sources) == []
    assert ungrounded_tokens("Precio $8.500 y $850", None, sources) == ["$850"]
    assert ungrounded_tokens("$12, $850 y $970", "Sale $9700.", sources) == [
        "$12",
        "$850",
        "$970",
    ]
    assert ungrounded_tokens("$8500, enviar $8500.", None, None) == ["$8500"]
    assert ungrounded_tokens("$8500", None, '[precios]\n{"otro": 85000}') == ["$8500"]
    assert ungrounded_tokens("$8500", None, '[precios]\n{"menú": 8500') == ["$8500"]


def test_price_precision_and_inventory_metadata():
    for amount in ["8500.75", '"8500.75"']:
        sources = '[precios]\n{"camisa":{"precio":' + amount + ',"stock":12}}'
        assert ungrounded_tokens("$8.500,75 y $8500.75", None, sources) == []
        assert ungrounded_tokens("$12, $8501 y $850075", None, sources) == [
            "$12",
            "$8501",
            "$850075",
        ]


def test_price_excludes_rate_and_frequency():
    sources = '[precios]\n{"recargo_extra":0.30,"frecuencia":{"mensual":1},"minimo":40}'
    assert ungrounded_tokens("$0,30, $1, $40 y $8500", "Sale $  8500.", sources) == [
        "$0,30",
        "$1",
    ]
