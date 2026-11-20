"""Tests de la capa de almacenamiento (SQLite en memoria, sin red)."""

import sqlite3
from datetime import date

import pytest
from pydantic import ValidationError

from price_tracker.models import ProductoTienda, RegistroPrecio
from price_tracker.storage import (
    ErrorAlmacenamiento,
    conectar,
    finalizar_ejecucion,
    guardar_precios,
    guardar_producto_tienda,
    inicializar_bd,
    iniciar_ejecucion,
    transaccion,
)

# --- Utilidades --------------------------------------------------------------


@pytest.fixture
def conexion() -> sqlite3.Connection:
    """Base de datos en memoria con el esquema y los datos maestros cargados."""
    con = conectar(":memory:")
    inicializar_bd(con)
    yield con
    con.close()


def leche_aldi(**cambios) -> ProductoTienda:
    datos = {
        "supermercado": "aldi",
        "producto": "leche-semidesnatada",
        "sku_externo": "80500",
        "nombre_original": "Leche semidesnatada",
        "marca": "Milsani",
        "cantidad": 1.0,
        "unidad": "l",
        "url": "https://www.aldi.es/producto/leche-semidesnatada-80500.html",
    }
    return ProductoTienda(**(datos | cambios))


def huevos_aldi(**cambios) -> ProductoTienda:
    datos = {
        "supermercado": "aldi",
        "producto": "huevos",
        "sku_externo": "12345",
        "nombre_original": "Huevos frescos L",
        "cantidad": 12.0,
        "unidad": "ud",
    }
    return ProductoTienda(**(datos | cambios))


def precio(
    producto: ProductoTienda | None = None, dia: date = date(2026, 11, 18), centimos: int = 83
) -> RegistroPrecio:
    producto = producto or leche_aldi()
    return RegistroPrecio(
        producto_tienda=producto,
        fecha=dia,
        precio_centimos=centimos,
        # céntimos → milésimas (x10) y por unidad de referencia
        precio_ref_milesimas=round(centimos * 10 / producto.cantidad),
        fuente="html",
    )


def contar(con: sqlite3.Connection, tabla: str) -> int:
    return con.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]


# --- Esquema y datos maestros ------------------------------------------------


def test_seed_carga_supermercados_y_productos(conexion):
    codigos = {f["codigo"] for f in conexion.execute("SELECT codigo FROM supermercados")}
    unidades = dict(conexion.execute("SELECT slug, unidad_referencia FROM productos").fetchall())

    assert codigos == {"mercadona", "lidl", "aldi"}
    assert unidades == {
        "queso-cottage": "kg",
        "copos-avena": "kg",
        "leche-semidesnatada": "l",
        "pechuga-pollo": "kg",
        "huevos": "ud",
    }


def test_inicializar_dos_veces_es_idempotente(conexion):
    ids_antes = conexion.execute("SELECT id, codigo FROM supermercados ORDER BY id").fetchall()

    inicializar_bd(conexion)

    ids_despues = conexion.execute("SELECT id, codigo FROM supermercados ORDER BY id").fetchall()
    assert [tuple(f) for f in ids_despues] == [tuple(f) for f in ids_antes]
    assert contar(conexion, "productos") == 5


def test_claves_foraneas_activas(conexion):
    assert conexion.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conexion.execute(
            "INSERT INTO historico_precios (producto_tienda_id, fecha, cantidad, precio_centimos, "
            "precio_ref_milesimas, fuente) VALUES (999, '2026-11-18', 1.0, 100, 1000, 'api')"
        )


def test_fichero_en_disco_usa_wal(tmp_path):
    con = conectar(tmp_path / "datos" / "precios.db")
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()


# --- Restricciones del esquema (última línea de defensa) ---------------------


@pytest.mark.parametrize(
    ("columna", "valor"),
    [
        ("precio_centimos", 0),
        ("precio_ref_milesimas", -5),
        ("cantidad", 0),
        ("fecha", "18/11/2026"),
        ("fecha", "2026-02-30"),  # date() la convierte en 2026-03-02 → no coincide
        ("fuente", "scraping"),
        ("precio_centimos", "1,50"),  # STRICT: no admite texto en una columna INTEGER
    ],
)
def test_check_rechaza_valores_invalidos(conexion, columna, valor):
    pt_id = guardar_producto_tienda(conexion, leche_aldi())
    fila = {
        "producto_tienda_id": pt_id,
        "fecha": "2026-11-18",
        "cantidad": 1.0,
        "precio_centimos": 83,
        "precio_ref_milesimas": 830,
        "fuente": "html",
    } | {columna: valor}

    with pytest.raises(sqlite3.IntegrityError):
        conexion.execute(
            f"INSERT INTO historico_precios ({', '.join(fila)}) "
            f"VALUES ({', '.join('?' * len(fila))})",
            tuple(fila.values()),
        )


def test_trigger_rechaza_unidad_distinta_a_la_del_producto(conexion):
    # Leche se compara por litro: registrarla en kg debe fallar en la base de datos.
    with pytest.raises(sqlite3.IntegrityError, match="unidad"):
        guardar_producto_tienda(conexion, leche_aldi(unidad="kg"))


# --- Modelos -----------------------------------------------------------------


def test_modelo_rechaza_precio_no_positivo():
    with pytest.raises(ValidationError):
        precio(centimos=0)


def test_modelo_normaliza_codigos_a_minusculas():
    assert leche_aldi(supermercado=" ALDI ").supermercado == "aldi"


# --- Productos de tienda -----------------------------------------------------


def test_upsert_producto_tienda_conserva_id_y_actualiza_datos(conexion):
    id_original = guardar_producto_tienda(conexion, leche_aldi())
    id_actualizado = guardar_producto_tienda(
        conexion, leche_aldi(nombre_original="Leche semidesnatada brick")
    )

    fila = conexion.execute(
        "SELECT nombre_original FROM productos_tienda WHERE id = ?", (id_original,)
    ).fetchone()
    assert id_actualizado == id_original
    assert fila["nombre_original"] == "Leche semidesnatada brick"
    assert contar(conexion, "productos_tienda") == 1


def test_supermercado_desconocido_lanza_error_claro(conexion):
    with pytest.raises(ErrorAlmacenamiento, match="carrefour"):
        guardar_producto_tienda(conexion, leche_aldi(supermercado="carrefour"))


# --- Histórico de precios ----------------------------------------------------


def test_guardar_precios_inserta_filas(conexion):
    assert guardar_precios(conexion, [precio()]) == 1
    fila = conexion.execute("SELECT * FROM historico_precios").fetchone()
    assert (fila["fecha"], fila["precio_centimos"], fila["en_oferta"]) == ("2026-11-18", 83, 0)


def test_repetir_carga_el_mismo_dia_no_duplica_y_actualiza(conexion):
    guardar_precios(conexion, [precio(centimos=83)])
    guardar_precios(conexion, [precio(centimos=85)])

    filas = conexion.execute("SELECT precio_centimos FROM historico_precios").fetchall()
    assert [f["precio_centimos"] for f in filas] == [85]


def test_precio_por_unidad_conserva_diferencias_menores_de_un_centimo(conexion):
    # 2,39 € / 12 = 19,92 cts/ud y 2,45 € / 12 = 20,42 cts/ud. En céntimos las dos
    # docenas saldrían a 20 cts/ud; en milésimas se distinguen.
    guardar_precios(
        conexion,
        [
            precio(producto=huevos_aldi(), dia=date(2026, 11, 17), centimos=239),
            precio(producto=huevos_aldi(), dia=date(2026, 11, 18), centimos=245),
        ],
    )

    filas = conexion.execute(
        "SELECT precio_ref_milesimas FROM historico_precios ORDER BY fecha"
    ).fetchall()
    assert [f["precio_ref_milesimas"] for f in filas] == [199, 204]


def test_historico_conserva_el_formato_de_cada_dia(conexion):
    # Reduflación: el mismo SKU pasa de 1 L a 0,9 L. productos_tienda guarda el formato
    # actual, y el histórico conserva el de cada captura.
    guardar_precios(
        conexion,
        [
            precio(producto=leche_aldi(cantidad=1.0), dia=date(2026, 11, 17)),
            precio(producto=leche_aldi(cantidad=0.9), dia=date(2026, 11, 18)),
        ],
    )

    historico = conexion.execute(
        "SELECT fecha, cantidad FROM historico_precios ORDER BY fecha"
    ).fetchall()
    actual = conexion.execute("SELECT cantidad FROM productos_tienda").fetchone()["cantidad"]
    assert [tuple(f) for f in historico] == [("2026-11-17", 1.0), ("2026-11-18", 0.9)]
    assert actual == 0.9
    assert contar(conexion, "productos_tienda") == 1


def test_dias_distintos_generan_historico(conexion):
    guardar_precios(
        conexion,
        [precio(dia=date(2026, 11, 17), centimos=82), precio(dia=date(2026, 11, 18), centimos=83)],
    )
    assert contar(conexion, "historico_precios") == 2
    assert contar(conexion, "productos_tienda") == 1


def test_lote_con_error_no_guarda_nada(conexion):
    malo = precio(producto=leche_aldi(supermercado="carrefour"))

    with pytest.raises(ErrorAlmacenamiento):
        guardar_precios(conexion, [precio(), malo])

    assert contar(conexion, "historico_precios") == 0
    assert contar(conexion, "productos_tienda") == 0
    assert not conexion.in_transaction


def test_transaccion_hace_rollback_ante_excepcion(conexion):
    with pytest.raises(RuntimeError), transaccion(conexion):
        conexion.execute("DELETE FROM supermercados WHERE codigo = 'lidl'")
        raise RuntimeError("fallo simulado")

    assert contar(conexion, "supermercados") == 3


# --- Ejecuciones -------------------------------------------------------------


def test_ciclo_de_vida_de_una_ejecucion(conexion):
    ejecucion_id = iniciar_ejecucion(conexion)
    guardar_precios(conexion, [precio()], ejecucion_id=ejecucion_id)
    finalizar_ejecucion(conexion, ejecucion_id, "ok")

    ejecucion = conexion.execute(
        "SELECT estado, finalizada_en FROM ejecuciones WHERE id = ?", (ejecucion_id,)
    ).fetchone()
    vinculado = conexion.execute("SELECT ejecucion_id FROM historico_precios").fetchone()[0]
    assert ejecucion["estado"] == "ok"
    assert ejecucion["finalizada_en"] is not None
    assert vinculado == ejecucion_id


def test_finalizar_ejecucion_inexistente_falla(conexion):
    with pytest.raises(ErrorAlmacenamiento):
        finalizar_ejecucion(conexion, 999, "ok")
