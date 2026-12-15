"""Bind judge signals to actual turns of this conversation, never model-supplied ids."""

from __future__ import annotations

import json
import re

from app.llm.audit_judge import MessageVerdict
from app.llm.schemas import EvaluationResponse, EvidenceTurns
from app.services.verdict_grounding import UNVERIFIED_TAG

# Conservative second check on the cited customer turn, not a classifier by itself.
_COMMITMENT = re.compile(
    r"\b(?:(?:quiero|quisiera|necesito|voy a|puedo|deseo|me interesa)\s+"
    r"(?:comprar|reservar|contratar|pagar|hacer (?:el|un) pedido|encargar|agendar)(?:lo|la|los|las|me)?"
    r"|(?:me )?lo llevo|me llevo|te compro|res[eé]rvame|reservá|anotame|"
    r"c[oó]mo (?:te )?(?:pago|compro|reservo)|(?:pasame|mandame|enviame) (?:el )?(?:link de pago|alias))\b",
    re.I,
)
# A conditional purchase or an undecided customer needs follow-up, not a positive lead.
_UNCERTAIN = re.compile(
    r"\b(?:si\s+(?!quiero\b|me lo llevo\b)|no (?:s[eé]|estoy segur[oa])\b|"
    r"tal vez\b|quiz[aá]s?\b|a lo mejor\b|depende\b|en caso de\b|siempre y cuando\b)",
    re.I,
)
_WITHDRAWN = re.compile(
    r"\b(?:no (?:lo |la |me |te |ya ){0,3}(?:quiero|quisiera|necesito|voy a|interesa|compro|puedo|deseo|llevo|reservo|pago)"
    r"|desist[oí]|me arrepentí|mejor no|dejalo|no gracias"
    r"|ya (?:lo |la )?(?:compré|pagué|reservé|contraté))\b",
    re.I,
)
_CANCELLATION = re.compile(r"\bcancel[oé]\b", re.I)
_CANCELLATION_CLAUSE_BREAK = re.compile(r"[,.!?;…:\n]|\b(?:pero|sino|aunque|y|e)\b", re.I)
_NEGATION = re.compile(r"\b(?:no|sin|nunca|tampoco|jamás)\b", re.I)
_CONFIRMED = re.compile(
    r"\b(?:pago|pedido|compra|reserva) (?:recibido|confirmad[oa]|realizad[oa]|completad[oa])\b",
    re.I,
)
_COURTESY_WORDS = frozenset(
    "ok okey gracias muchas mil dale saludos de nada sí hola por todo todos usted ustedes tu su ayuda la atención".split()
)


def _courtesy_only(text: str) -> bool:
    return all(word.group().casefold() in _COURTESY_WORDS for word in re.finditer(r"[^\W_]+", text))


def _has_affirmative_confirmation(text: str) -> bool:
    for clause in re.split(r"(?<=[.!?;…])|\n|(?=¿)", text):
        clause = clause.strip()
        if clause.startswith("¿") or clause.endswith("?"):
            continue
        for match in _CONFIRMED.finditer(clause):
            # A reassurance before a comma ("No te preocupes, ...") is independent.
            prefix = clause[: match.start()].rsplit(",", 1)[-1]
            if not _NEGATION.search(prefix):
                return True
    return False


_CANCELLATION_NEGATION = re.compile(
    r"\b(?:no|nunca|tampoco|jamás|ni)\s+"
    r"(?:(?:me|te|se|lo|la|los|las|le|les|ya|aún|todavía|ayer|hoy)\s+)*\Z",
    re.I,
)


def _has_affirmative_cancellation(text: str) -> bool:
    for clause in _CANCELLATION_CLAUSE_BREAK.split(text):
        for match in _CANCELLATION.finditer(clause):
            if not _CANCELLATION_NEGATION.search(clause, 0, match.start()):
                return True
    return False


def ground_evaluation(
    parsed: EvaluationResponse, messages: list[dict], *, policy_turns: set[int]
) -> tuple[EvaluationResponse, dict[str, str]]:
    turns = {m["seq"]: m for m in messages}
    replies = [m["seq"] for m in messages if m["role"] == "assistant"]
    first_reply = min(replies, default=None)
    policy_turns = policy_turns.intersection(replies)
    valid: dict[str, int] = {}
    for key, seq in (parsed.evidence or EvidenceTurns()).model_dump(exclude_none=True).items():
        turn = turns.get(seq)
        if not turn:
            continue
        text = (turn.get("content_anonymized") or turn.get("content") or "").strip()
        if not text:
            continue
        if key in {"intent", "frustration", "satisfaction"}:
            if turn["role"] != "user" or _courtesy_only(text):
                continue
        if key in {"tone", "policy"} and turn["role"] != "assistant":
            continue
        if key == "intent":
            if (
                not _COMMITMENT.search(text)
                or _UNCERTAIN.search(text)
                or any(
                    _has_affirmative_confirmation(content)
                    or (
                        m["role"] == "user"
                        and (_WITHDRAWN.search(content) or _has_affirmative_cancellation(content))
                    )
                    for m in messages
                    for content in [m.get("content_anonymized") or m.get("content") or ""]
                    if m["seq"] >= seq
                )
            ):
                continue
        if key == "frustration" and not parsed.frustration:
            continue
        if key == "satisfaction" and (first_reply is None or seq <= first_reply):
            continue
        if key == "policy" and seq not in policy_turns:
            continue
        if key == "resolution":
            if turn["role"] not in {"user", "assistant"} or _courtesy_only(text):
                continue
            if parsed.resolution and (
                first_reply is None or seq < first_reply or text.endswith("?")
            ):
                continue
        valid[key] = seq

    if policy_turns and "policy" not in valid:
        valid["policy"] = min(policy_turns)
    updates: dict = {"evidence": EvidenceTurns(**valid)}
    requested = (parsed.evidence or EvidenceTurns()).model_dump(exclude_none=True)
    if requested.keys() - valid.keys():
        updates["summary"] = (
            "Hay señales sin respaldo suficiente. Revisá los mensajes antes de concluir."
        )
    if "tone" not in valid:
        updates["tone"] = "neutral"
    if "frustration" not in valid:
        updates["frustration"] = False
    if "resolution" not in valid:
        updates["resolution"] = False
    if "satisfaction" not in valid:
        # Keep the LLM's 1..5 schema. The worker stores NULL for this case.
        updates["satisfaction"] = 3
    return parsed.model_copy(update=updates), {
        key: turns[seq]["public_id"] for key, seq in valid.items()
    }


def _normalize_rule(text: str) -> str:
    return " ".join(text.casefold().strip(" .!?;•-").split())


def _policy_rules(sources: str) -> set[str]:
    """Match whole rules. Never infer a positive rule from part of a negative one."""
    rules = set()

    def collect(value):
        if isinstance(value, str):
            for sentence in re.split(r"[.!?;]\s+|\n", value):
                rules.add(_normalize_rule(sentence))
        elif isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for line in sources.splitlines():
        if line.startswith(("{", "[", '"')):
            try:
                collect(json.loads(line))
            except (ValueError, RecursionError):
                continue
        else:
            collect(line)
    return rules


def cite_sources(
    verdicts: list[MessageVerdict], documents: dict[str, str], verified_turns: set[int]
) -> list[MessageVerdict]:
    """Only cite complete rules or explicit product/price pairs seen by the judge."""
    rules = {name: _policy_rules(text) for name, text in documents.items()}
    catalog = json.loads(documents.get("precios.json", "{}"))
    prices = catalog if isinstance(catalog, dict) else {}
    cited = []
    for v in verdicts:
        note = v.note or ""
        if UNVERIFIED_TAG in note:
            cited.append(v)
            continue
        rule = _normalize_rule(v.policy_basis or "")
        names = [
            name for name, entries in rules.items() if v.seq in verified_turns and rule in entries
        ]
        if "precios.json" not in names and any(
            type(price) is int
            and product.strip()
            and re.search(rf"(?<!\w){re.escape(product)}\s+\${price}(?!\w|[.,]\d)", note, re.I)
            for product, price in prices.items()
        ):
            names.append("precios.json")
        if names:
            note = f"{note} [Fuente: {', '.join(names)}]".strip()
            v = v.model_copy(update={"note": note})
        cited.append(v)
    return cited


def check_policy_sources(
    verdicts: list[MessageVerdict], sources: str
) -> tuple[list[MessageVerdict], set[int], int]:
    """Require a literal rule from the business, never the transcript or audit goal."""
    verified = set()
    checked = []
    missing = 0
    rules = _policy_rules(sources)
    for verdict in verdicts:
        rule = _normalize_rule(verdict.policy_basis or "")
        if len(rule) >= 8 and rule in rules:
            verified.add(verdict.seq)
        elif verdict.issue_type == "error_politica":
            missing += 1
            verdict = MessageVerdict(
                seq=verdict.seq,
                label="warning",
                severity="baja",
                note=f"Falta una regla verificable para contrastar esta respuesta. [{UNVERIFIED_TAG}]",
            )
        checked.append(verdict)
    return checked, verified, missing
