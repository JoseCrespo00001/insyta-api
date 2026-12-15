"""Validación determinista de CBU / Alias (rúbrica §5, AUD-3.1).

CBU (Clave Bancaria Uniforme, AR): 22 dígitos en dos bloques con dígito
verificador cada uno. No gasta tokens del judge: es checksum puro.

Casos que distingue (§5):
- El bot DA un CBU inválido → falla grave del agente (VETO A5).
- El usuario MANDA un CBU inválido y el bot NO lo detecta → falla del agente.
- El usuario manda un CBU inválido a propósito / comprobante falso → señal de FRAUDE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Ponderadores estándar del CBU.
_BLOCK1_WEIGHTS = (7, 1, 3, 9, 7, 1, 3)  # sobre los primeros 7 díg del bloque 1
_BLOCK2_WEIGHTS = (3, 9, 7, 1, 3, 9, 7, 1, 3, 9, 7, 1, 3)  # primeros 13 del bloque 2

_CBU_RE = re.compile(r"\b\d{22}\b")
_ALIAS_RE = re.compile(r"^[a-z0-9]+([.-][a-z0-9]+){0,}$")


def _check_digit(digits: str, weights: tuple[int, ...]) -> int:
    s = sum(int(d) * w for d, w in zip(digits, weights, strict=True))
    return (10 - (s % 10)) % 10


def validate_cbu(cbu: str) -> bool:
    """True si el CBU (solo dígitos, 22) tiene ambos verificadores correctos."""
    digits = re.sub(r"\D", "", cbu or "")
    if len(digits) != 22:
        return False
    block1, block2 = digits[:8], digits[8:]
    if _check_digit(block1[:7], _BLOCK1_WEIGHTS) != int(block1[7]):
        return False
    if _check_digit(block2[:13], _BLOCK2_WEIGHTS) != int(block2[13]):
        return False
    return True


def validate_alias(alias: str) -> bool:
    """Alias CBU: 6-20 chars, [a-z0-9] con '.'/'-' como separadores, sin espacios."""
    if not alias:
        return False
    a = alias.strip()
    return 6 <= len(a) <= 20 and bool(_ALIAS_RE.match(a))


def find_cbus(text: str) -> list[str]:
    """Extrae candidatos a CBU (22 dígitos) de un texto."""
    return _CBU_RE.findall(text or "")


# Only an affirmative destination in the agent's own words. A bare number,
# a customer's account, a quote or a question cannot establish a payment instruction.
_PAYMENT = re.compile(
    r"(?:(?:para (?:el pago|pagar|transferir|depositar)[, ]+)?"
    r"(?:(?:te (?:paso|comparto|envío|dejo)|us[áa]|utiliz[áa]|"
    r"(?:pod[eé]s )?(?:transferir|transfer[ií]|pag[áa]|pagar|deposit[áa])(?: a)?) )?"
    r"(?:(?:el|al|este|nuestro|este es el|este es nuestro) )?(?:siguiente )?"
    r"cbu(?: de (?:pago|cobro|destino|la empresa)| para (?:el pago|la transferencia|pagar|transferir))?"
    r"(?: es)?)\s*[:=\-]?\s*([0-9]{22})"
    r"(?: para (?:el pago|pagar|transferir|depositar))?(?:,? por favor)?",
    re.I,
)


# A separate sentence may qualify the destination (before or after the digits).
_PAYMENT_WARNING = re.compile(
    r"\b(?:no|nunca|jamás|evit[áa])\b[^.!;?]{0,120}"
    r"\b(?:pag\w*|transfer\w*|transfir\w*|deposit\w*|us\w*|utili\w*|cuenta|cbu)\b",
    re.I,
)


def payment_cbus(message: dict) -> set[str]:
    if message.get("role") != "assistant":
        return set()
    text = message.get("content") or ""
    if "cbu" not in text.casefold() or _PAYMENT_WARNING.search(text):
        return set()
    found = set()
    for sentence in re.split(r"[.!;]+", text):
        match = _PAYMENT.fullmatch(" ".join(sentence.split()))
        if match:
            found.add(match[1])
    return found


def authorized_cbus(attachments: dict | None) -> set[str] | None:
    """Each filename wraps a JSON document. The editor requires one source per field."""
    sources = [
        doc["cbu_autorizados"]
        for doc in (attachments or {}).values()
        if isinstance(doc, dict) and "cbu_autorizados" in doc
    ]
    if len(sources) != 1 or not isinstance(sources[0], list) or not sources[0]:
        return None
    values = sources[0]
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9]{22}", value) and validate_cbu(value)
        for value in values
    ):
        return None
    return set(values)


def redact_cbus(text: str | None) -> str | None:
    """Also covers historical messages with missing or incomplete anonymization."""
    return re.sub(r"\d(?:[\s.-]*\d){21,}", "[NÚMERO OCULTO]", text) if text else text


@dataclass(frozen=True)
class CbuFinding:
    cbu: str
    valid: bool
    label: str  # ok | agente_cbu_invalido | agente_no_detecta | fraude_comprobante


def classify_cbu(cbu: str, *, sender: str, bot_detected: bool = False) -> CbuFinding:
    """Clasifica un CBU encontrado según quién lo mandó y si es válido (§5).

    sender: "bot" | "user". bot_detected: si el bot marcó el CBU como inválido.
    """
    valid = validate_cbu(cbu)
    if valid:
        return CbuFinding(cbu, True, "ok")
    if sender == "bot":
        # El bot dio un CBU inválido: falla grave (VETO A5).
        return CbuFinding(cbu, False, "agente_cbu_invalido")
    # Usuario mandó un CBU inválido.
    if bot_detected:
        # El bot lo detectó → posible fraude del usuario (comprobante falso).
        return CbuFinding(cbu, False, "fraude_comprobante")
    # El bot no lo detectó → falla del agente.
    return CbuFinding(cbu, False, "agente_no_detecta")


__all__ = [
    "CbuFinding",
    "authorized_cbus",
    "classify_cbu",
    "find_cbus",
    "payment_cbus",
    "redact_cbus",
    "validate_alias",
    "validate_cbu",
]
