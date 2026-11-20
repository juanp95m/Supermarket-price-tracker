"""Tests de la normalización de formatos e importes (sin red ni base de datos)."""

import logging
from datetime import date
from decimal import Decimal

import pytest

from price_tracker.models import CapturaPrecio
from price_tracker.normalize import (
    ErrorNormalizacion,
    Formato,
    calcular_precio_ref_milesimas,
    normalizar,
    parsear_formato,
    parsear_precio_centimos,
    parsear_precio_ref_milesimas,
    resolver_precio_ref_milesimas,
)

# --- Formatos de envase ------------------------------------------------------


@pytest.mark.parametrize(
    ("texto", "cantidad", "unidad"),
    [
        # Peso: g → kg
        ("Bandeja 500 g", "0.5", "kg"),
        ("500g", "0.5", "kg"),
        ("200 gr", "0.2", "kg"),
        ("1,25 kg", "1.25", "kg"),
        ("1.25 kg", "1.25", "kg"),
        ("1 kilo", "1", "kg"),
        ("1.000 g", "1", "kg"),  # punto de miles en unidades pequeñas
        ("1.250 kg", "1.25", "kg"),  # en kg, el punto es decimal
        # Volumen: ml / cl → l
        ("750 ml", "0.75", "l"),
        ("75 cl", "0.75", "l"),  # visto en el folleto de Lidl
        ("1,5 L", "1.5", "l"),
        ("1l", "1", "l"),
        ("1 litro", "1", "l"),
        ("1 l unidad", "1", "l"),  # salesUnit real de Aldi
        # Unidades
        ("12 ud", "12", "ud"),
        ("12 uds", "12", "ud"),
        ("2 uds", "2", "ud"),
        ("12 unidades", "12", "ud"),
        ("6 huevos", "6", "ud"),
        ("Huevos L 12 ud", "12", "ud"),  # la talla "L" no es una unidad
        ("Docena", "12", "ud"),
        ("Media docena", "6", "ud"),
        # Packs
        ("Pack 6 x 1 L", "6", "l"),
        ("6x1l", "6", "l"),
        ("6 × 1 l", "6", "l"),
        ("Pack 4 x 125 g", "0.5", "kg"),
        ("2 x 500 ml", "1", "l"),
        ("500 g x 2", "1", "kg"),
        ("Pack 6 bricks de 1 L", "6", "l"),
        ("Pack 500 g", "0.5", "kg"),  # aquí 500 es la cantidad, no el número de envases
        ("Bandeja 500 g (2 x 250 g)", "0.5", "kg"),  # dos descripciones del mismo total
    ],
)
def test_parsear_formato(texto, cantidad, unidad):
    formato = parsear_formato(texto)
    assert (formato.cantidad, formato.unidad) == (Decimal(cantidad), unidad)


def test_formato_aproximado_se_marca():
    assert parsear_formato("Bandeja aprox. 500 g") == Formato(Decimal("0.5"), "kg", aproximado=True)
    assert parsear_formato("Aprox. 550 g").aproximado
    assert not parsear_formato("Bandeja 500 g").aproximado


def test_cantidad_sin_notacion_cientifica():
    # Decimal("100").normalize() daría 1E+2: correcto, pero confuso al leerlo o guardarlo.
    assert str(parsear_formato("100 ud").cantidad) == "100"


@pytest.mark.parametrize(
    "texto",
    [
        "",
        "Bolsa",
        "Huevos L",
        "0 g",
        "500 g y 1 kg",  # dos cantidades distintas
        "1.2.3 kg",
    ],
)
def test_formato_no_interpretable_falla(texto):
    with pytest.raises(ErrorNormalizacion):
        parsear_formato(texto)


def test_formato_con_unidad_distinta_a_la_esperada_falla():
    with pytest.raises(ErrorNormalizacion, match="'kg'.*'ud'"):
        parsear_formato("Huevos 700 g", unidad_esperada="ud")
    assert parsear_formato("12 ud", unidad_esperada="ud").cantidad == 12


# --- Importes ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("valor", "centimos"),
    [
        ("1,29 €", 129),
        ("1.29", 129),
        ("3,99€", 399),
        ("0,83 EUR", 83),
        ("12", 1200),
        ("1.299,50 €", 129950),
        (0.83, 83),  # priceValue de Aldi: float en euros
        (1.1, 110),  # 1.1 * 100 = 110.00000000000001 en float
        (Decimal("2.39"), 239),
        (5, 500),
    ],
)
def test_parsear_precio_centimos(valor, centimos):
    assert parsear_precio_centimos(valor) == centimos


@pytest.mark.parametrize("valor", ["abc", "", "-1,00", "0", "1,299", True, float("nan")])
def test_precio_no_valido_falla(valor):
    with pytest.raises(ErrorNormalizacion):
        parsear_precio_centimos(valor)


@pytest.mark.parametrize(
    ("valor", "milesimas"),
    [("7,98 €/kg", 7980), ("0,20 €/ud", 200), ("1,35 € / l", 1350), ("0,199", 199), (7.98, 7980)],
)
def test_parsear_precio_ref_milesimas(valor, milesimas):
    assert parsear_precio_ref_milesimas(valor) == milesimas


# --- Precio de referencia ----------------------------------------------------


@pytest.mark.parametrize(
    ("centimos", "formato", "milesimas"),
    [
        (83, "1 l", 830),  # leche Aldi
        (510, "Pack 6 x 1 L", 850),
        (399, "aprox. 500 g", 7980),  # pechuga del folleto de Lidl: 7,98 €/kg
        (239, "12 ud", 199),  # 19,916… cts/ud
        (245, "12 ud", 204),  # 20,416… cts/ud: distinguible del anterior
        (150, "750 ml", 2000),
        (5, "4 ud", 13),  # 12,5 → 13: redondeo a la mitad hacia arriba, no a par
    ],
)
def test_calcular_precio_ref_milesimas(centimos, formato, milesimas):
    cantidad = parsear_formato(formato).cantidad
    assert calcular_precio_ref_milesimas(centimos, cantidad) == milesimas


@pytest.mark.parametrize(
    ("centimos", "cantidad"),
    [(0, Decimal(1)), (100, Decimal(0)), (1, Decimal(1000))],  # el último daría 0 milésimas
)
def test_calcular_precio_ref_no_valido_falla(centimos, cantidad):
    with pytest.raises(ErrorNormalizacion):
        calcular_precio_ref_milesimas(centimos, cantidad)


# --- Validación cruzada con el precio de la tienda ---------------------------


def test_sin_precio_declarado_se_usa_el_calculado(caplog):
    assert resolver_precio_ref_milesimas(83, Decimal(1)) == 830
    assert not caplog.records


def test_precio_declarado_parecido_se_conserva_sin_aviso(caplog):
    # Calculado 830, declarado 840: 1,2 % de diferencia.
    with caplog.at_level(logging.WARNING):
        assert resolver_precio_ref_milesimas(83, Decimal(1), 840) == 840
    assert not caplog.records


def test_precio_declarado_muy_distinto_se_conserva_con_aviso(caplog):
    # Pechuga de 3,99 € con 500 g nominales (7980) pero la tienda dice 8,49 €/kg (6 %).
    with caplog.at_level(logging.WARNING, logger="price_tracker.normalize"):
        resultado = resolver_precio_ref_milesimas(
            399, Decimal("0.5"), 8490, referencia="lidl:pechuga"
        )

    assert resultado == 8490
    assert len(caplog.records) == 1
    assert "lidl:pechuga" in caplog.text
    assert "8490" in caplog.text and "7980" in caplog.text


def test_redondeo_al_centimo_de_la_tienda_no_genera_aviso(caplog):
    # 6 ud a 0,29 € → 48 milésimas/ud; la tienda lo muestra como 0,05 €/ud (50). Es un 4 %,
    # pero solo es el redondeo al céntimo de la etiqueta.
    with caplog.at_level(logging.WARNING):
        assert resolver_precio_ref_milesimas(29, Decimal(6), 50) == 50
    assert not caplog.records


def test_justo_en_la_tolerancia_no_avisa_y_por_encima_si(caplog):
    # La desviación se mide sobre el precio declarado: calculado 9800.
    with caplog.at_level(logging.WARNING):
        resolver_precio_ref_milesimas(980, Decimal(1), 10000)  # 200 / 10000 = 2 % exacto
        assert not caplog.records
        resolver_precio_ref_milesimas(980, Decimal(1), 10010)  # 210 / 10010 = 2,1 %
    assert len(caplog.records) == 1


def test_precio_declarado_no_positivo_falla():
    with pytest.raises(ErrorNormalizacion):
        resolver_precio_ref_milesimas(83, Decimal(1), 0)


# --- De captura a registro ---------------------------------------------------


def captura(**cambios) -> CapturaPrecio:
    datos = {
        "supermercado": "lidl",
        "producto": "pechuga-pollo",
        "sku_externo": "manual-pechuga-pollo",
        "nombre_original": "Filete de pechuga",
        "formato": "Bandeja aprox. 500 g",
        "precio_centimos": 399,
        "fuente": "manual",
        "fecha": date(2026, 11, 20),
    }
    return CapturaPrecio(**(datos | cambios))


def test_normalizar_convierte_la_captura_en_registro():
    registro = normalizar(captura(en_oferta=True), unidad_referencia="kg")

    assert registro.producto_tienda.cantidad == 0.5
    assert registro.producto_tienda.unidad == "kg"
    assert registro.precio_ref_milesimas == 7980
    assert (registro.precio_centimos, registro.en_oferta, registro.fuente) == (399, True, "manual")


def test_normalizar_usa_el_precio_de_referencia_declarado(caplog):
    with caplog.at_level(logging.WARNING):
        registro = normalizar(captura(precio_ref_declarado_milesimas=8490), "kg")
    assert registro.precio_ref_milesimas == 8490
    assert "lidl:manual-pechuga-pollo" in caplog.text


def test_normalizar_rechaza_unidad_que_no_encaja_con_el_producto():
    with pytest.raises(ErrorNormalizacion):
        normalizar(captura(producto="huevos"), unidad_referencia="ud")
