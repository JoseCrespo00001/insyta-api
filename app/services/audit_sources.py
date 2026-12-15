"""Prepare the same bounded supervisor documents for audits and simulations."""

import json

from app.services.validators.cbu import redact_cbus


def _masked_source(value):
    # Redact before encoding, including line breaks and numeric JSON values.
    if isinstance(value, dict):
        return {redact_cbus(str(key)): _masked_source(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_masked_source(child) for child in value]
    if isinstance(value, str):
        return redact_cbus(value)
    if isinstance(value, int) and abs(value) >= 10**21:
        return "[NÚMERO OCULTO]"
    return value


def _source_json(value, limit: int = 4000) -> tuple[str | None, bool]:
    """Budget whole top-level entries. An ordered process is a single entry."""

    def encode(item):
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    if not isinstance(value, (dict, list)):
        rendered = encode(_masked_source(value))
        return (rendered, False) if len(rendered) <= limit else (None, True)

    mapping = isinstance(value, dict)
    entries = []
    remaining = limit - 2
    partial = False
    for key, item in value.items() if mapping else enumerate(value):
        prefix = encode(redact_cbus(str(key))) + ":" if mapping else ""
        entry = prefix + encode(_masked_source(item))
        size = len(entry) + bool(entries)
        if size > remaining:
            partial = True
            continue
        entries.append(entry)
        remaining -= size
    if partial and not entries:
        return None, True
    content = ",".join(entries)
    return ("{" + content + "}" if mapping else "[" + content + "]"), partial


def format_source_of_truth(
    attached_data: dict | None,
    *,
    documents: dict[str, str] | None = None,
    label_partial: bool = False,
) -> str | None:
    """Serializa la data adjunta del supervisor (precios.json/info.json/…) como
    un bloque de FUENTE DE VERDAD para el judge. El judge NO debe marcar como
    alucinación lo que coincide con estos datos."""
    if not attached_data:
        return None
    # Keep ordinary file names (including spaces) but never allow extra source
    # headers or line/control characters in either the judge or the simulator.
    attached_data = {
        key: value
        for key, value in attached_data.items()
        if key.strip() and key.isprintable() and "[" not in key and "]" not in key
    }
    parts: list[str] = []
    step_sources = sum(
        isinstance(doc, dict) and "pasos_obligatorios" in doc for doc in attached_data.values()
    )
    for key in sorted(attached_data.keys()):
        value = attached_data[key]
        if isinstance(value, dict):
            value = value.copy()
            value.pop("cbu_autorizados", None)
            steps = value.get("pasos_obligatorios")
            if (
                step_sources != 1
                or not isinstance(steps, list)
                or not steps
                or not all(
                    isinstance(step, str) and step.strip() and "\n" not in step and "\r" not in step
                    for step in steps
                )
            ):
                value.pop("pasos_obligatorios", None)
            if not value:
                continue
        try:
            rendered, partial = _source_json(value)
        except (TypeError, ValueError, RecursionError):
            continue
        if rendered is None:
            continue
        if documents is not None:
            # The judge looks up prices by their exact name and receives a separate
            # partial warning. In the simulator the map itself goes to DeepSeek.
            suffix = " (parcial)" if partial and label_partial else ""
            documents[f"{redact_cbus(key)}.json{suffix}"] = rendered
        if partial:
            parts.append("[Fuente parcial. Solo se incluyen entradas completas.]")
        parts.append(f"[{redact_cbus(key)}]\n{rendered}")
    if not parts:
        return None
    return (
        "FUENTE DE VERDAD. Compará datos equivalentes. Una omisión no demuestra una alucinación.\n"
        + "\n\n".join(parts)
    )
