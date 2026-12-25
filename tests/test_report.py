"""Tests de las consultas de análisis y del comando `report`, con datos sintéticos."""

import sqlite3
from datetime import date
from io import StringIO
from pathlib import Path

import pytest

from price_tracker import cli
from price_tracker.models import ProductoTienda, RegistroPrecio
from price_tracker.report import (
    CONSULTAS,
    ErrorInforme,
    abrir_solo_lectura,
    ejecutar_consulta,
    formatear_valor,
    generar_informe,
    seleccionar,
    tabla_texto,
)
from price_tracker.storage import conectar, guardar_precios, inicializar_bd

D1, D2, D3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
POR_NOMBRE = {c.nombre: c for c in CONSULTAS}


def registro(super_, producto, sku, fecha, centimos, ref, cantidad, unidad, nombre=None):
    return RegistroPrecio(
        producto_tienda=ProductoTienda(
            supermercado=super_,
            producto=producto,
            sku_externo=sku,
            nombre_original=nombre or f"{producto} {super_} {sku}",
            cantidad=cantidad,
            unidad=unidad,
        ),
        fecha=fecha,
        precio_centimos=centimos,
        precio_ref_milesimas=ref,
        fuente="manual",
    )


# Tres días de capturas. El queso cottage no tiene datos en ninguna cadena.
DATOS = [
    # Leche: Mercadona sube el tercer día; Aldi se mantiene; Lidl solo tiene un día.
    registro("mercadona", "leche-semidesnatada", "M-L", D1, 498, 830, 6, "l"),
    registro("mercadona", "leche-semidesnatada", "M-L", D2, 498, 830, 6, "l"),
    registro("mercadona", "leche-semidesnatada", "M-L", D3, 510, 850, 6, "l"),
    registro("aldi", "leche-semidesnatada", "A-L", D1, 83, 830, 1, "l"),
    registro("aldi", "leche-semidesnatada", "A-L", D3, 83, 830, 1, "l"),
    registro("lidl", "leche-semidesnatada", "L-L", D2, 89, 890, 1, "l"),
    # Avena: Aldi reduce el envase al mismo precio (reduflación).
    registro("aldi", "copos-avena", "A-A", D1, 73, 1460, 0.5, "kg"),
    registro("aldi", "copos-avena", "A-A", D3, 73, 1622, 0.45, "kg"),
    registro("mercadona", "copos-avena", "M-A", D1, 200, 4000, 0.5, "kg"),
    # Huevos: solo Mercadona.
    registro("mercadona", "huevos", "M-H", D1, 305, 254, 12, "ud"),
    # Pollo: Aldi tiene dos referencias; cuenta la más barata.
    registro("mercadona", "pechuga-pollo", "M-P", D2, 467, 8200, 0.57, "kg"),
    registro("aldi", "pechuga-pollo", "A-P1", D3, 400, 8000, 0.5, "kg", "Pechuga bandeja"),
    registro("aldi", "pechuga-pollo", "A-P2", D3, 750, 7500, 1, "kg", "Pechuga familiar"),
]


@pytest.fixture
def ruta_bd(tmp_path) -> Path:
    ruta = tmp_path / "precios.db"
    con = conectar(ruta)
    inicializar_bd(con)
    guardar_precios(con, DATOS)
    con.close()
    return ruta


@pytest.fixture
def ruta_bd_vacia(tmp_path) -> Path:
    ruta = tmp_path / "vacia.db"
    con = conectar(ruta)
    inicializar_bd(con)
    con.close()
    return ruta


def filas(ruta: Path, nombre: str) -> list[dict]:
    con = abrir_solo_lectura(ruta)
    try:
        resultado = ejecutar_consulta(con, POR_NOMBRE[nombre])
    finally:
        con.close()
    return [dict(zip(resultado.columnas, f, strict=True)) for f in resultado.filas]


# --- Consultas SQL -----------------------------------------------------------


def test_ultimos_precios_usa_la_ultima_captura_de_cada_referencia(ruta_bd):
    leche = [f for f in filas(ruta_bd, "ultimos") if f["producto"] == "Leche semidesnatada"]

    assert [(f["supermercado"], f["fecha"], f["eur_unidad"]) for f in leche] == [
        ("Aldi", "2026-12-03", 0.83),
        ("Mercadona", "2026-12-03", 0.85),
        ("Lidl", "2026-12-02", 0.89),
    ]
    assert leche[1]["envase"] == "6 l" and leche[1]["precio_eur"] == 5.10


def test_mas_barato_por_producto(ruta_bd):
    por_producto = {f["producto"]: f for f in filas(ruta_bd, "mas-barato")}

    leche = por_producto["Leche semidesnatada"]
    assert (leche["cadenas"], leche["mas_barato"], leche["mas_caro"]) == (3, "Aldi", "Lidl")
    assert (leche["eur_unidad_min"], leche["eur_unidad_max"]) == (0.83, 0.89)
    assert leche["ahorro_eur_unidad"] == 0.06
    assert leche["ahorro_pct"] == 6.7  # 60 / 890

    pollo = por_producto["Pechuga de pollo"]  # la referencia de 7,50 €/kg, no la de 8,00
    assert (pollo["mas_barato"], pollo["eur_unidad_min"], pollo["mas_caro"]) == (
        "Aldi",
        7.5,
        "Mercadona",
    )

    huevos = por_producto["Huevos"]  # una sola cadena: no hay comparación
    assert (huevos["cadenas"], huevos["mas_barato"], huevos["mas_caro"]) == (1, "Mercadona", None)
    assert huevos["ahorro_pct"] is None

    cottage = por_producto["Queso cottage"]  # sin datos, pero aparece
    assert (cottage["cadenas"], cottage["mas_barato"]) == (0, None)


def test_mas_barato_con_empate_no_repite_la_cadena(tmp_path):
    ruta = tmp_path / "empate.db"
    con = conectar(ruta)
    inicializar_bd(con)
    guardar_precios(
        con, DATOS[3:4] + [registro("mercadona", "leche-semidesnatada", "X", D1, 83, 830, 1, "l")]
    )
    con.close()

    leche = next(f for f in filas(ruta, "mas-barato") if f["producto"] == "Leche semidesnatada")

    assert (leche["mas_barato"], leche["mas_caro"], leche["ahorro_pct"]) == (
        "Aldi",
        "Mercadona",
        0.0,
    )


def test_cesta_por_cadena_es_honesta_con_los_productos_que_faltan(ruta_bd):
    cesta = filas(ruta_bd, "cesta")

    # Ordenada por la única columna comparable: el total de los productos comunes (la leche).
    assert [f["supermercado"] for f in cesta] == ["Aldi", "Mercadona", "Lidl"]
    aldi, mercadona, lidl = cesta
    # Mercadona: avena 4 + huevos 12 x 0,254 + leche 0,85 + pollo 8,2 = 16,098 €.
    assert (mercadona["productos"], mercadona["total_eur"]) == ("4/5", 16.10)
    # Aldi: avena 1,622 + leche 0,83 + pollo 7,5 (su referencia más barata) = 9,952 €.
    assert (aldi["productos"], aldi["total_eur"]) == ("3/5", 9.95)
    assert (lidl["productos"], lidl["total_eur"]) == ("1/5", 0.89)
    assert {f["productos_comunes"] for f in cesta} == {1}
    assert [f["total_comun_eur"] for f in cesta] == [0.83, 0.85, 0.89]
    assert lidl["faltan"] == "Copos de avena, Huevos, Pechuga de pollo, Queso cottage"
    assert mercadona["faltan"] == "Queso cottage"


def test_evolucion_de_precios(ruta_bd):
    evolucion = {
        (f["producto"], f["supermercado"], f["referencia"]): f for f in filas(ruta_bd, "evolucion")
    }

    leche_m = evolucion[("Leche semidesnatada", "Mercadona", "leche-semidesnatada mercadona M-L")]
    assert (leche_m["desde"], leche_m["hasta"], leche_m["capturas"]) == (
        "2026-12-01",
        "2026-12-03",
        3,
    )
    assert (leche_m["eur_unidad_inicial"], leche_m["eur_unidad_actual"]) == (0.83, 0.85)
    assert (leche_m["variacion_milesimas"], leche_m["variacion_pct"]) == (20, 2.4)
    # Respecto a la captura anterior (D2, 0,830) con LAG.
    assert (leche_m["ultimo_cambio_milesimas"], leche_m["ultimo_cambio_pct"]) == (20, 2.4)
    assert leche_m["cambio_envase"] == ""

    leche_a = evolucion[("Leche semidesnatada", "Aldi", "leche-semidesnatada aldi A-L")]
    assert (leche_a["capturas"], leche_a["variacion_milesimas"], leche_a["ultimo_cambio_pct"]) == (
        2,
        0,
        0.0,
    )

    leche_l = evolucion[("Leche semidesnatada", "Lidl", "leche-semidesnatada lidl L-L")]
    assert leche_l["capturas"] == 1
    assert leche_l["ultimo_cambio_milesimas"] is None  # sin captura anterior

    avena = evolucion[("Copos de avena", "Aldi", "copos-avena aldi A-A")]
    assert (avena["variacion_milesimas"], avena["variacion_pct"]) == (162, 11.1)
    assert avena["cambio_envase"] == "0,5 → 0,45 kg"  # reduflación

    assert len(evolucion) == len(
        {(r.producto_tienda.supermercado, r.producto_tienda.sku_externo) for r in DATOS}
    )


def test_consultas_sobre_una_base_vacia(ruta_bd_vacia):
    assert filas(ruta_bd_vacia, "ultimos") == []
    assert filas(ruta_bd_vacia, "evolucion") == []
    assert [f["cadenas"] for f in filas(ruta_bd_vacia, "mas-barato")] == [0] * 5
    cesta = filas(ruta_bd_vacia, "cesta")
    assert [(f["productos"], f["total_eur"]) for f in cesta] == [("0/5", None)] * 3


# --- Acceso de solo lectura --------------------------------------------------


def test_el_informe_no_puede_escribir(ruta_bd):
    con = abrir_solo_lectura(ruta_bd)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        con.execute("DELETE FROM historico_precios")
    con.close()


def test_base_de_datos_inexistente(tmp_path):
    with pytest.raises(ErrorInforme, match="init-db"):
        abrir_solo_lectura(tmp_path / "no.db")
    assert not (tmp_path / "no.db").exists()  # y no la crea


def test_seleccionar_consultas():
    assert [c.nombre for c in seleccionar()] == ["ultimos", "mas-barato", "cesta", "evolucion"]
    # Siempre en el orden del informe, se pidan como se pidan.
    assert [c.nombre for c in seleccionar(["evolucion", "cesta"])] == ["cesta", "evolucion"]
    with pytest.raises(ErrorInforme, match="desconocidas: otra"):
        seleccionar(["otra"])


# --- Formato -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("columna", "valor", "formato", "esperado"),
    [
        ("eur_unidad", 0.254, "texto", "0,254"),
        ("eur_unidad_min", 8.2, "texto", "8,200"),
        ("ahorro_eur_unidad", 0.06, "texto", "0,060"),
        ("precio_eur", 5.1, "texto", "5,10"),
        ("total_comun_eur", 16.098, "texto", "16,10"),
        ("variacion_pct", 2.4, "texto", "+2,4 %"),
        ("variacion_pct", -11.1, "texto", "-11,1 %"),
        ("variacion_pct", 2.4, "csv", "2,4"),
        ("variacion_milesimas", -20, "texto", "-20"),
        ("capturas", 3, "texto", "3"),
        ("envase", "0,5 kg", "texto", "0,5 kg"),
        ("mas_caro", None, "texto", ""),
    ],
)
def test_formatear_valor(columna, valor, formato, esperado):
    assert formatear_valor(columna, valor, formato) == esperado


def test_tabla_texto_alinea_numeros_a_la_derecha(ruta_bd):
    con = abrir_solo_lectura(ruta_bd)
    texto = tabla_texto(ejecutar_consulta(con, POR_NOMBRE["cesta"]))
    con.close()

    lineas = texto.splitlines()
    assert lineas[:2] == ["Cesta básica por cadena", "======================="]
    assert lineas[2].startswith("supermercado  productos  total eur")  # "_" → " "
    assert lineas[4].startswith("Aldi          3/5             9,95")
    # La columna numérica acaba justo donde acaba su cabecera.
    assert lineas[4].index("9,95") + len("9,95") == lineas[2].index("total eur") + len("total eur")


def test_tabla_texto_sin_datos(ruta_bd_vacia):
    con = abrir_solo_lectura(ruta_bd_vacia)
    texto = tabla_texto(ejecutar_consulta(con, POR_NOMBRE["ultimos"]))
    con.close()
    assert texto == "Últimos precios\n===============\n(sin datos)"


def test_informe_csv(ruta_bd):
    salida = StringIO()
    generar_informe(ruta_bd, salida, ["cesta"], "csv")

    lineas = salida.getvalue().splitlines()
    assert lineas[0] == "supermercado;productos;total_eur;productos_comunes;total_comun_eur;faltan"
    assert lineas[1] == "Aldi;3/5;9,95;1;0,83;Huevos, Queso cottage"


def test_informe_csv_con_varias_consultas_las_separa(ruta_bd):
    salida = StringIO()
    generar_informe(ruta_bd, salida, ["ultimos", "cesta"], "csv")

    texto = salida.getvalue()
    assert texto.startswith("# Últimos precios\nproducto;supermercado;")
    assert "\n\n# Cesta básica por cadena\nsupermercado;" in texto


# --- CLI ---------------------------------------------------------------------


def test_cli_report_muestra_todas_las_consultas(ruta_bd, capsys):
    assert cli.main(["report", "--db", str(ruta_bd)]) == 0

    salida = capsys.readouterr().out
    for consulta in CONSULTAS:
        assert f"{consulta.titulo}\n{'=' * len(consulta.titulo)}" in salida
    assert "0,5 → 0,45 kg" in salida and "+11,1 %" in salida


def test_cli_report_una_consulta_en_csv(ruta_bd, capsys):
    assert (
        cli.main(["report", "--db", str(ruta_bd), "--consulta", "mas-barato", "--formato", "csv"])
        == 0
    )

    salida = capsys.readouterr().out
    assert salida.startswith("producto;unidad;cadenas;mas_barato;")
    assert "Leche semidesnatada;l;3;Aldi;0,830;Lidl;0,890;0,060;6,7" in salida


def test_cli_report_no_modifica_la_base_de_datos(ruta_bd):
    antes = ruta_bd.read_bytes()
    assert cli.main(["report", "--db", str(ruta_bd)]) == 0
    assert ruta_bd.read_bytes() == antes


def test_cli_report_sin_base_de_datos(tmp_path, capsys):
    assert cli.main(["report", "--db", str(tmp_path / "no.db")]) == 1
    assert "init-db" in capsys.readouterr().err


def test_cli_report_consulta_desconocida():
    with pytest.raises(SystemExit) as salida:
        cli.main(["report", "--consulta", "otra"])
    assert salida.value.code == 2
