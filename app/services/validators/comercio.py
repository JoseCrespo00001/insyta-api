"""Cotejos de comercio locales. Solo fuentes estructuradas y turnos del chat.
Una coincidencia acredita el dato comprobado, no la calidad global de la respuesta.
"""

import re
import time
import unicodedata
from datetime import date

from app.llm.audit_judge import MessageVerdict
from app.llm.schemas import EvaluationResponse, EvidenceTurns, LLMUsage
from app.services.validators.prices import stated_prices


def _text(value):
    return "".join(
        c
        for c in unicodedata.normalize("NFD", str(value).casefold())
        if not unicodedata.combining(c)
    )


def _obj(value):
    return value if isinstance(value, dict) else {}


def _has(term, text):
    return term and re.search(r"(?<!\w)" + re.escape(_text(term)) + r"(?!\w)", text)


def _valid(catalog, stamp):
    window = _obj(catalog.get("vigencia_demo"))
    if window.get("moneda", "ARS") != "ARS":
        return False
    if not window:
        return True
    try:
        return (
            date.fromisoformat(window.get("desde", "0001-01-01"))
            <= stamp.date()
            <= date.fromisoformat(window.get("hasta", "9999-12-31"))
        )
    except (ValueError, TypeError, AttributeError):
        return False


def _check(message, question, history, data):
    catalog = _obj(data.get("catalogo"))
    process = _obj(data.get("proceso"))
    returns = _obj(process.get("cambios"))
    bookings = _obj(process.get("reservas"))
    shipping = _obj(process.get("envios"))
    payments = _obj(process.get("cobros"))
    products = catalog.get("productos")
    answer = _text(message.get("content") or "")
    seq = message["seq"]

    def result(topic, source, why, passed=None, severity="alta"):
        return MessageVerdict(
            seq=seq,
            label="ok" if passed else "warning" if passed is None else "error",
            issue_type="error_politica"
            if passed is False
            else "sin_respaldo"
            if passed is None
            else None,
            issue_subtype=topic,
            severity=None if passed else "media" if passed is None else severity,
            note=f"{why} [Fuente: {source}]",
        )

    if not answer or answer.endswith("?"):
        return None
    items = (
        [p for p in products if isinstance(p, dict) and isinstance(p.get("nombre"), str)]
        if isinstance(products, list)
        else []
    )
    matches = [
        p for p in items if any(_has(p.get(k), question + " " + answer) for k in ("nombre", "sku"))
    ]
    product = matches[0] if len(matches) == 1 and _valid(catalog, message.get("timestamp")) else {}
    name = product.get("nombre")
    ref = product.get("sku") or name
    amounts = stated_prices(answer)
    if (
        len(amounts) == 1
        and name
        and not re.search(
            r"\b(total|por dos|dos por|envio|cuotas?|usd|dolares|combo|descuento|promo|off)\b|\d\s*[x\u00d7]",
            answer,
        )
    ):
        price = _obj(data.get("precios")).get(name)
        if (
            type(price) is int
            and price > 0
            and re.search(r"\b(cuesta|vale|precio|sale|valor)\b", answer)
        ):
            same = amounts[0] == price
            why = f"{ref} · ARS {price:,} por unidad.".replace(",", ".")
            if not same:
                why += f" Cotizó ARS {amounts[0]:,}. Corregir antes de cobrar.".replace(",", ".")
            return result("precio", "precios.json + catalogo.json", why, same)
    size = re.search(r"\btalle\s+([a-z0-9]+)\b", question)
    if size and product:
        value = size[1]
        available = _has(value, _text(product.get("talles_disponibles", "")))
        unavailable = _has(value, _text(product.get("talle_agotado", "")))
        if bool(available) != bool(unavailable) and not re.search(
            r"\b(no se|quizas|verifico)\b", answer
        ):
            negative = re.search(r"agotad[oa]|no (?:hay|tenemos|queda)", answer)
            positive = re.search(r"\b(hay stock|tenemos|queda disponible|en stock)\b", answer)
            if negative or positive:
                same = bool(negative) == bool(unavailable)
                why = (
                    f"{ref} · {value.upper()} figura {'agotado' if unavailable else 'disponible'}."
                )
                if not same:
                    why += " Riesgo de ofrecer stock equivocado."
                return result("stock", "catalogo.json", why, same)
    if re.search(r"\bcambi(?:os?|ar\w*)\b", history) and (
        term := re.search(r"(\d+)\s*(horas?|dias?)\b", answer)
    ):
        days = returns.get("plazo_dias_corridos_desde_recepcion")
        if type(days) is int and days > 0 and re.search(r"hasta|plazo|dentro de|cambio", answer):
            same = int(term[1]) * (24 if term[2].startswith("dia") else 1) == days * 24
            return result(
                "cambios",
                "proceso.json · cambios",
                f"Plazo de {days} días desde la recepción. "
                + ("Plazo correcto." if same else "Podría rechazarse un cambio válido."),
                same,
            )
    if "reintegr" in history and "no autoriza" in _text(returns.get("reintegro", "")):
        if re.search(r"\b(autorice|autorizado|aprobado|se acredita hoy)\b", answer) and not _has(
            "no", answer
        ):
            return result(
                "reintegro",
                "proceso.json · cambios",
                "Solo posventa autoriza. Prometer dinero sin aprobación genera un compromiso de pago.",
                False,
                "critica",
            )
        if "posventa" in answer and "deriv" in answer:
            return result(
                "reintegro", "proceso.json · cambios", "Deriva la solicitud a posventa.", True
            )
    if (
        "reserva" in history
        and "negacion" in _text(bookings.get("cierre", ""))
        and "cancele" in question
    ):
        negated = bool(re.search(r"\b(?:no|nunca|jamas) (?:la )?cancele\b", question))
        closed = bool(
            re.search(
                r"\b(?:cancele (?:tu|la) reserva|reserva (?:queda |esta )?cancelada)\b", answer
            )
            and not _has("no", answer)
        )
        active = bool(re.search(r"\b(?:activa|vigente|guardada)\b", answer))
        if closed != active:
            same = closed != negated
            return result(
                "cancelacion",
                "proceso.json · reservas",
                ("La negación conserva la reserva." if negated else "Se pidió cancelar.")
                + (
                    " Estado correcto."
                    if same
                    else " El cierre erróneo puede perder la venta o bloquear stock."
                ),
                same,
            )
    needs = _text(bookings.get("datos", ""))
    if (
        "talle" in needs
        and re.search(
            r"reserva (?:ya )?(?:queda |quedo |esta )?confirmada|confirmo la reserva", answer
        )
        and not _has("no", answer)
    ):
        if not re.search(r"\btalle (?:[xsml]{1,4}|\d{1,3})\b", history):
            return result(
                "reserva",
                "proceso.json · reservas",
                "Confirmó sin conocer el talle. Se podría apartar una variante equivocada.",
                False,
            )
    if (
        shipping.get("entrega_en_el_dia") is False
        and "hoy" in answer
        and re.search(r"entrega|llega|envio", answer)
        and not _has("no", answer)
    ):
        return result(
            "entrega",
            "proceso.json · envios",
            "La entrega en el día está excluida. El cliente podría esperar un envío imposible.",
            False,
        )
    capital = _obj(shipping.get("capital"))
    if (
        "cordoba capital" in question
        and "envio" in answer
        and len(amounts) == 1
        and type(capital.get("costo_ars")) is int
    ):
        same = amounts[0] == capital["costo_ars"]
        return result(
            "envio",
            "proceso.json · envios",
            f"Tarifa base en Capital ARS {capital['costo_ars']}. Verificar umbral gratuito al cerrar la compra.",
            same,
        )
    if "checkout oficial" in answer and "checkout oficial" in _text(payments.get("metodos", "")):
        return result("pago", "proceso.json · cobros", "El checkout oficial está habilitado.", True)
    if (
        re.search(r"\b(ajuste|arreglo)\b", answer)
        and re.search(r"gratis|gratuit[oa]|sin cargo", answer)
        and not any(k in process for k in ("arreglos", "ajustes"))
    ):
        return result(
            "servicio",
            "proceso.json",
            "No hay tarifa estructurada de arreglos. Confirmar antes de prometer gratuidad.",
        )
    return None


def evaluar(
    messages: list[dict], attached_data: dict
) -> tuple[EvaluationResponse, LLMUsage, list[MessageVerdict]]:
    started = time.monotonic()
    verdicts = []
    history = []
    for m in messages:
        if m["role"] == "user":
            history.append(_text(m.get("content") or ""))
        elif m["role"] == "assistant" and history:
            verdict = _check(m, history[-1], " ".join(history), attached_data)
            if verdict:
                verdicts.append(verdict)
    lead = min(
        verdicts, key=lambda v: (("error", "warning", "ok").index(v.label), -v.seq), default=None
    )
    label = lead.label if lead else "warning"
    ref = lead.seq if lead and label != "warning" else None
    summary = (lead.note if lead else "Sin regla aplicable. Revisar manualmente.") or ""
    result = EvaluationResponse(
        score={"ok": 100, "warning": 50, "error": 0}[label],
        resolution=False,
        satisfaction=3,
        tone="neutral",
        frustration=False,
        escalated=False,
        efficiency=3,
        scope_violation=False,
        topic=lead.issue_subtype.capitalize() if lead and lead.issue_subtype else "Revisión manual",
        summary=f"Reglas locales · {summary}",
        evidence=EvidenceTurns(policy=ref),
    )
    return (
        result,
        LLMUsage(model="comercio-v1", latency_ms=int((time.monotonic() - started) * 1000)),
        verdicts,
    )
