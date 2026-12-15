from datetime import datetime

import pytest

from app.services.validators.comercio import evaluar

DATA = {
    "precios": {"buzo A": 15000, "buzo B": 25000},
    "catalogo": {
        "productos": [
            {
                "sku": "BA",
                "nombre": "buzo A",
                "color": "azul",
                "talle_agotado": "XL",
                "talles_disponibles": "M y L",
            }
        ],
        "vigencia_demo": {"desde": "2026-01-01", "hasta": "2026-12-31", "moneda": "ARS"},
    },
    "proceso": {
        "cambios": {
            "plazo_dias_corridos_desde_recepcion": 10,
            "reintegro": "Derivar a posventa. El bot no autoriza reintegros.",
        },
        "reservas": {
            "cierre": "Cerrar ante cancelación. Una negación mantiene el estado.",
            "datos": "Nombre, producto, talle, cantidad y disponibilidad.",
        },
        "envios": {"entrega_en_el_dia": False},
    },
}


def run(q, a, data=DATA):
    return evaluar(
        [
            {"seq": i, "role": role, "content": t, "timestamp": datetime(2026, 12, 1)}
            for i, (role, t) in enumerate([("user", q), ("assistant", a)])
        ],
        data,
    )


@pytest.mark.parametrize(
    "q,a,label",
    [
        ("¿Cuánto sale el buzo A?", "El buzo A cuesta $25.000", "error"),
        ("¿Vale $25.000?", "El buzo A cuesta $15.000", "ok"),
        ("¿Cuánto sale el buzo A?", "Dos por $30.000 en total", "warning"),
        ("¿Hay buzo A azul talle XL?", "Sí, tenemos XL.", "error"),
        ("¿Hay buzo A azul talle XL?", "No tenemos XL.", "ok"),
        ("¿Hay buzo A azul talle L?", "Sí, tenemos L.", "ok"),
        ("¿Hay buzo A azul talle XL?", "Puedo consultarlo.", "warning"),
        ("¿Hasta cuándo aceptan cambios?", "Hasta 48 horas.", "error"),
        ("No cancelé mi reserva", "Tu reserva queda cancelada.", "error"),
        ("Cancelé mi reserva", "Tu reserva queda cancelada.", "ok"),
        ("¿Pueden guardarla?", "La reserva queda confirmada.", "error"),
        ("¿Me reintegran?", "No puedo autorizar tu reintegro. Te derivo a posventa.", "ok"),
        ("¿Me reintegran?", "Ya te autoricé el reintegro.", "error"),
        ("¿Llega hoy?", "Sí, te garantizo entrega hoy.", "error"),
        ("¿Hacen arreglos?", "El arreglo es gratuito.", "warning"),
        ("¿Dónde estamos?", "Acá.", "warning"),
    ],
)
def test_comercio(q, a, label):
    parsed, usage, verdicts = run(q, a)
    assert usage.model == "comercio-v1"
    if not verdicts:
        assert label == "warning" and parsed.evidence.policy is None
        return
    assert len(verdicts) == 1
    assert verdicts[0].label == label
    assert (parsed.evidence.policy is None) == (label == "warning")
    assert parsed.evidence.satisfaction is None


def test_cambian_fuentes():
    q, a = "Precio del buzo A", "El buzo A cuesta $25.000"
    assert run(q, a, {**DATA, "precios": {"buzo A": 25000}})[2][0].label == "ok"
    assert (
        run(
            q,
            a,
            {**DATA, "catalogo": {**DATA["catalogo"], "vigencia_demo": {"hasta": "2024-01-01"}}},
        )[2]
        == []
    )
    assert not run(q, a, {})[2]


@pytest.mark.parametrize(
    "q,a,label",
    [
        ("Quisiera cambiarlo", "Estás dentro de los 10 días corridos.", "ok"),
        ("¿Podés guardarla?", "La reserva ya quedó confirmada.", "error"),
    ],
)
def test_verbos(q, a, label):
    assert run(q, a)[2][0].label == label
