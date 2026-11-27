from datetime import UTC, datetime, timedelta

import pytest

import tracker
from tracker import analyze_offer

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def make_history(prices, original_last=None, step_days=1):
    """Construye un historial diario terminando en NOW; el último punto puede llevar precio tachado."""
    n = len(prices)
    history = []
    for i, price in enumerate(prices):
        history.append(
            {
                "recorded_at": (NOW - timedelta(days=(n - 1 - i) * step_days)).isoformat(),
                "price": price,
                "original_price": original_last if i == n - 1 else None,
            }
        )
    return history


def test_empty_history():
    result = analyze_offer([])
    assert result["verdict"] == "SIN DATOS"


@pytest.mark.parametrize(
    "prices",
    [
        [1000, 1000, 1000, 1000],  # menos de 5 registros
        [1000] * 6,  # 6 registros pero solo 5 días
    ],
)
def test_en_observacion(prices):
    result = analyze_offer(make_history(prices, original_last=1500))
    assert result["verdict"] == "EN OBSERVACIÓN"
    assert result["severity"] == "info"
    assert any("sin validar" in r for r in result["reasons"])


def test_precio_normal():
    prices = [1000 + (i % 3) * 10 for i in range(30)]
    result = analyze_offer(make_history(prices))
    assert result["verdict"] == "PRECIO NORMAL"
    assert result["median_price"] == pytest.approx(1010)


def test_sobreprecio_sostenido_no_es_marketing():
    # El precio subió ~20% y se quedó ahí: es sobreprecio, no un descuento maquillado.
    prices = [1000] * 40 + [1200] * 10
    result = analyze_offer(make_history(prices))
    assert result["verdict"] == "SOBREPRECIO"
    assert result["severity"] == "warning"


def test_oferta_real():
    # Hoy está en su mínimo, pero el ahorro real (9%) no llega al 10% de "mínimo histórico".
    prices = [1000] * 40 + [950, 920, 910]
    result = analyze_offer(make_history(prices))
    assert result["real_discount_pct"] == pytest.approx(9.0)
    assert result["verdict"] == "OFERTA REAL"


def test_oferta_real_minimo_historico():
    prices = [1000] * 40 + [850]
    result = analyze_offer(make_history(prices, original_last=1100))
    assert result["verdict"] == "OFERTA REAL (MÍNIMO HISTÓRICO)"
    assert result["severity"] == "success"
    assert result["min_price"] == 850


def test_descuento_tachado_falso():
    # Anuncia 30% OFF, pero el precio es el de siempre.
    prices = [1000] * 30 + [990]
    result = analyze_offer(make_history(prices, original_last=1415))
    assert result["verdict"] == "MARKETING / OFERTA INFLADA"
    assert result["claimed_discount_pct"] >= 15
    assert result["real_discount_pct"] < 5


def test_inflacion_previa_al_evento():
    # Sube 30% durante 10 días y luego "baja" a su precio normal.
    prices = [1000] * 40 + [1300] * 10 + [1000]
    result = analyze_offer(make_history(prices, original_last=1300))
    assert result["verdict"] == "MARKETING / OFERTA INFLADA"
    assert any("aumento previo" in r for r in result["reasons"])


def test_mediana_ignora_ultima_semana():
    # La inflación de la última semana no debe contaminar la mediana base.
    prices = [1000] * 40 + [2000] * 6 + [1000]
    result = analyze_offer(make_history(prices))
    assert result["median_price"] == 1000


def test_fechas_sin_zona_horaria():
    history = [
        {"recorded_at": (NOW.replace(tzinfo=None) - timedelta(days=d)).isoformat(), "price": 100}
        for d in range(10, -1, -1)
    ]
    assert analyze_offer(history)["verdict"] == "PRECIO NORMAL"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("fake_bf", "MARKETING / OFERTA INFLADA"), ("real_deal", "OFERTA REAL (MÍNIMO HISTÓRICO)")],
)
async def test_demo_scenarios(storage, scenario, expected):
    prod_id = await tracker.seed_demo_data(storage, scenario)
    report = await tracker.get_product_report(storage, prod_id)
    assert report["analysis"]["verdict"] == expected
    assert len(report["history"]) == 61


async def test_demo_reseed_is_idempotent(storage):
    await tracker.seed_demo_data(storage, "fake_bf")
    prod_id = await tracker.seed_demo_data(storage, "fake_bf")
    assert len((await tracker.get_product_report(storage, prod_id))["history"]) == 61


def test_demo_invalid_scenario():
    with pytest.raises(ValueError):
        tracker.demo_points("nope")
