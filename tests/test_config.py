"""Tests de la carga y validación de config/products.yaml."""

from pathlib import Path

import pytest

from price_tracker.config import (
    RUTA_POR_DEFECTO,
    SUPERMERCADOS,
    ErrorConfiguracion,
    cargar_catalogo,
)
from price_tracker.storage import conectar, inicializar_bd

SIN_ENTORNO: dict[str, str] = {}

YAML_MINIMO = """
mercadona:
  almacen: svq1
productos:
  - slug: leche-semidesnatada
    nombre: Leche semidesnatada
    unidad: l
    tiendas:
      mercadona: {sku: "10381"}
      aldi: {sku: "80500", url: https://www.aldi.es/producto/leche-semidesnatada-80500.html}
      lidl: manual
"""


def escribir(tmp_path: Path, contenido: str) -> Path:
    ruta = tmp_path / "products.yaml"
    ruta.write_text(contenido, encoding="utf-8")
    return ruta


# --- El catálogo del repositorio ---------------------------------------------


def test_catalogo_del_repositorio_es_valido():
    catalogo = cargar_catalogo(RUTA_POR_DEFECTO, SIN_ENTORNO)

    assert catalogo.almacen_mercadona == "svq1"
    assert [p.slug for p in catalogo.productos] == [
        "queso-cottage",
        "copos-avena",
        "leche-semidesnatada",
        "pechuga-pollo",
        "huevos",
    ]
    # Cada producto tiene las tres cadenas cubiertas: online o con el CSV manual.
    for producto in catalogo.productos:
        assert set(producto.referencias) | producto.manuales == set(SUPERMERCADOS)
        assert not set(producto.referencias) & producto.manuales


def test_catalogo_coincide_con_los_productos_de_la_base_de_datos():
    con = conectar(":memory:")
    inicializar_bd(con)
    en_bd = dict(con.execute("SELECT slug, unidad_referencia FROM productos").fetchall())
    con.close()

    catalogo = cargar_catalogo(RUTA_POR_DEFECTO, SIN_ENTORNO)

    assert {p.slug: p.unidad for p in catalogo.productos} == en_bd


def test_catalogo_del_repositorio_incluye_las_referencias_comprobadas():
    catalogo = cargar_catalogo(RUTA_POR_DEFECTO, SIN_ENTORNO)

    skus = {r.sku_externo: r for r in catalogo.referencias("mercadona")}
    assert skus["10381"].producto == "leche-semidesnatada"
    aldi = {r.sku_externo: r for r in catalogo.referencias("aldi")}
    assert aldi["80500"].url == "https://www.aldi.es/producto/leche-semidesnatada-80500.html"
    assert catalogo.referencias("lidl") == []
    assert ("lidl", "huevos") in catalogo.manuales()
    assert catalogo.unidad("huevos") == "ud"


# --- Carga y validación ------------------------------------------------------


def test_carga_un_catalogo_minimo(tmp_path):
    catalogo = cargar_catalogo(escribir(tmp_path, YAML_MINIMO), SIN_ENTORNO)

    (leche,) = catalogo.productos
    assert leche.referencias["mercadona"].sku_externo == "10381"
    assert leche.referencias["mercadona"].url is None
    assert leche.manuales == frozenset({"lidl"})
    assert catalogo.manuales() == [("lidl", "leche-semidesnatada")]
    with pytest.raises(KeyError):
        catalogo.unidad("no-existe")


def test_el_entorno_puede_cambiar_el_almacen(tmp_path):
    ruta = escribir(tmp_path, YAML_MINIMO)
    assert cargar_catalogo(ruta, {"MERCADONA_WAREHOUSE": "mad1"}).almacen_mercadona == "mad1"
    assert cargar_catalogo(ruta, {"MERCADONA_WAREHOUSE": ""}).almacen_mercadona == "svq1"
    with pytest.raises(ErrorConfiguracion, match="MERCADONA_WAREHOUSE"):
        cargar_catalogo(ruta, {"MERCADONA_WAREHOUSE": "Sevilla"})


@pytest.mark.parametrize(
    ("antes", "despues", "mensaje"),
    [
        ('sku: "10381"', 'sku: "abc"', "debe ser numérico"),
        (
            'aldi: {sku: "80500", url: https://www.aldi.es/producto/leche-semidesnatada-80500.html}',
            'aldi: {sku: "80500"}',
            "aldi necesita la url",
        ),
        ("lidl: manual", "dia: manual", "supermercados desconocidos: dia"),
        ("lidl: manual", "lidl: a mano", r"productos\[leche-semidesnatada\]\.tiendas"),
        ("unidad: l", "unidad: litros", "unidad"),
        ("slug: leche-semidesnatada", "slug: Leche Semidesnatada", "slug"),
        ("almacen: svq1", "almacen: Sevilla", "almacen"),
        ("nombre: Leche semidesnatada", "nombre: Leche\n    marca: Hacendado", "marca"),
    ],
)
def test_errores_de_configuracion_son_claros(tmp_path, antes, despues, mensaje):
    assert antes in YAML_MINIMO
    ruta = escribir(tmp_path, YAML_MINIMO.replace(antes, despues))
    with pytest.raises(ErrorConfiguracion, match=mensaje):
        cargar_catalogo(ruta, SIN_ENTORNO)


def test_productos_repetidos(tmp_path):
    productos = YAML_MINIMO.split("productos:\n")[1]
    ruta = escribir(tmp_path, YAML_MINIMO + productos)
    with pytest.raises(ErrorConfiguracion, match="repetidos: leche-semidesnatada"):
        cargar_catalogo(ruta, SIN_ENTORNO)


def test_fichero_inexistente_o_no_yaml(tmp_path):
    with pytest.raises(ErrorConfiguracion, match="No existe"):
        cargar_catalogo(tmp_path / "no.yaml", SIN_ENTORNO)
    with pytest.raises(ErrorConfiguracion, match="no es un YAML"):
        cargar_catalogo(escribir(tmp_path, "productos: [\n"), SIN_ENTORNO)
    with pytest.raises(ErrorConfiguracion, match="products.yaml"):
        cargar_catalogo(escribir(tmp_path, ""), SIN_ENTORNO)
