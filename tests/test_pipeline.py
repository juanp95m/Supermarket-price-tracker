"""Tests de integración del pipeline y de la CLI, sin red: las webs se simulan con las
respuestas reales guardadas en tests/fixtures."""

import logging
import sqlite3
from datetime import date
from pathlib import Path

import httpx
import pytest

from price_tracker import cli, pipeline
from price_tracker.adapters.base import FalloExtraccion, ResultadoExtraccion
from price_tracker.config import RUTA_POR_DEFECTO, cargar_catalogo
from price_tracker.http import ClienteHttp
from price_tracker.pipeline import crear_adaptadores, ejecutar
from price_tracker.storage import conectar, inicializar_bd

FIXTURES = Path(__file__).parent / "fixtures"
HOY = date(2026, 11, 20)  # dentro de la vigencia del precio de la fixture de Aldi

URL_MERCADONA = "https://tienda.mercadona.es/api/products/10381/?lang=es&wh=svq1"
URL_ALDI = "https://www.aldi.es/producto/leche-semidesnatada-80500.html"
RESPUESTAS = {
    URL_MERCADONA: (FIXTURES / "mercadona_10381_leche_semidesnatada.json").read_text("utf-8"),
    URL_ALDI: (FIXTURES / "aldi_80500_leche_semidesnatada.html").read_text("utf-8"),
}

CATALOGO_LECHE = f"""
mercadona:
  almacen: svq1
productos:
  - slug: leche-semidesnatada
    nombre: Leche semidesnatada
    unidad: l
    tiendas:
      mercadona: {{sku: "10381"}}
      aldi: {{sku: "80500", url: {URL_ALDI}}}
      lidl: manual
"""

CABECERA_CSV = (
    "fecha;supermercado;producto;sku_externo;nombre_original;marca;formato;"
    "precio;precio_ref;en_oferta;url"
)
FILA_LIDL = "2026-11-20;lidl;leche-semidesnatada;;Leche semidesnatada;Milbona;1 l;0,89;0,89;no;"


# --- Utilidades --------------------------------------------------------------


@pytest.fixture
def conexion():
    con = conectar(":memory:")
    inicializar_bd(con)
    yield con
    con.close()


def cliente_falso(respuestas: dict[str, str] = RESPUESTAS) -> tuple[ClienteHttp, list[str]]:
    """Cliente HTTP que sirve las fixtures; cualquier otra URL da 404."""
    pedidas: list[str] = []

    def servidor(peticion: httpx.Request) -> httpx.Response:
        url = str(peticion.url)
        pedidas.append(url)
        if url in respuestas:
            return httpx.Response(200, text=respuestas[url])
        return httpx.Response(404)

    cliente = ClienteHttp(transport=httpx.MockTransport(servidor), pausa=0, dormir=lambda _: None)
    return cliente, pedidas


def escribir(ruta: Path, contenido: str) -> Path:
    ruta.write_text(contenido, encoding="utf-8")
    return ruta


def escribir_csv(tmp_path: Path, *filas: str) -> Path:
    return escribir(tmp_path / "precios.csv", "\n".join([CABECERA_CSV, *filas]) + "\n")


def lanzar(con, tmp_path, *filas_csv, catalogo_yaml=CATALOGO_LECHE, respuestas=RESPUESTAS):
    """Ejecuta el pipeline completo con un catálogo y un CSV de prueba."""
    catalogo = cargar_catalogo(escribir(tmp_path / "products.yaml", catalogo_yaml), {})
    ruta_csv = escribir_csv(tmp_path, *filas_csv) if filas_csv else tmp_path / "no-hay.csv"
    cliente, _ = cliente_falso(respuestas)
    with cliente:
        adaptadores, avisos = crear_adaptadores(
            catalogo, cliente, ruta_csv=ruta_csv, directorio_crudo=tmp_path / "raw", fecha=HOY
        )
        return ejecutar(con, adaptadores, avisos)


def contar(con: sqlite3.Connection, tabla: str) -> int:
    return con.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]


def ejecucion(con: sqlite3.Connection, ejecucion_id: int) -> sqlite3.Row:
    return con.execute(
        "SELECT estado, finalizada_en, detalle FROM ejecuciones WHERE id = ?", (ejecucion_id,)
    ).fetchone()


# --- Pipeline ----------------------------------------------------------------


def test_ejecucion_completa_con_las_tres_fuentes(conexion, tmp_path):
    resumen = lanzar(conexion, tmp_path, FILA_LIDL)

    assert resumen.estado == "ok"
    assert dict(resumen.guardados) == {"mercadona": 1, "aldi": 1, "lidl": 1}
    assert resumen.fallos == [] and resumen.avisos == []
    filas = conexion.execute(
        "SELECT s.codigo, h.fecha, h.cantidad, h.precio_centimos, h.precio_ref_milesimas,"
        "       h.fuente, h.ejecucion_id"
        " FROM historico_precios h"
        " JOIN productos_tienda pt ON pt.id = h.producto_tienda_id"
        " JOIN supermercados s ON s.id = pt.supermercado_id ORDER BY s.codigo"
    ).fetchall()
    assert [tuple(f) for f in filas] == [
        ("aldi", "2026-11-20", 1.0, 83, 830, "html", resumen.ejecucion_id),
        ("lidl", "2026-11-20", 1.0, 89, 890, "manual", resumen.ejecucion_id),
        ("mercadona", "2026-11-20", 6.0, 498, 830, "api", resumen.ejecucion_id),
    ]
    registro = ejecucion(conexion, resumen.ejecucion_id)
    assert (registro["estado"], registro["detalle"]) == ("ok", None)
    assert registro["finalizada_en"] is not None
    # La capa cruda guarda las respuestas originales.
    assert (tmp_path / "raw" / "2026-11-20" / "mercadona" / "10381.json").is_file()
    assert (tmp_path / "raw" / "2026-11-20" / "aldi" / "80500.html").is_file()


def test_repetir_el_mismo_dia_no_duplica_filas(conexion, tmp_path):
    primera = lanzar(conexion, tmp_path, FILA_LIDL)
    segunda = lanzar(conexion, tmp_path, FILA_LIDL)

    assert segunda.total_guardados == primera.total_guardados == 3
    assert contar(conexion, "historico_precios") == 3
    assert contar(conexion, "productos_tienda") == 3
    assert contar(conexion, "ejecuciones") == 2  # cada ejecución sí queda registrada
    ids = {f[0] for f in conexion.execute("SELECT ejecucion_id FROM historico_precios")}
    assert ids == {segunda.ejecucion_id}  # la última captura del día manda


def test_filas_desconocidas_no_tumban_el_lote(conexion, tmp_path):
    resumen = lanzar(
        conexion,
        tmp_path,
        FILA_LIDL,
        "2026-11-20;dia;leche-semidesnatada;D1;Leche;;1 l;0,79;;no;",
        "2026-11-20;lidl;pan;;Barra de pan;;250 g;0,45;;no;",
        "2026-11-20;lidl;huevos;H1;Huevos;;500 g;2,10;;no;",  # huevos en gramos
    )

    assert resumen.estado == "parcial"
    assert resumen.total_guardados == 3
    motivos = {f.origen: f.motivo for f in resumen.fallos}
    assert motivos["dia:D1"] == "Supermercado desconocido 'dia'"
    assert motivos["lidl:manual-pan"] == "Producto desconocido 'pan'"
    assert "se compara en 'ud'" in motivos["lidl:H1"]
    assert contar(conexion, "historico_precios") == 3
    detalle = ejecucion(conexion, resumen.ejecucion_id)["detalle"]
    assert "FALLO dia:D1: Supermercado desconocido 'dia'" in detalle


def test_si_todo_falla_la_ejecucion_es_error(conexion, tmp_path):
    resumen = lanzar(conexion, tmp_path, respuestas={})

    assert resumen.estado == "error"
    assert resumen.total_guardados == 0
    assert [f.origen for f in resumen.fallos] == ["mercadona:10381", "aldi:80500"]
    assert ejecucion(conexion, resumen.ejecucion_id)["estado"] == "error"


def test_avisos_se_recogen_sin_repetir_los_fallos(conexion, tmp_path):
    # Precio por litro de la etiqueta muy distinto del calculado: se guarda con aviso.
    fila = FILA_LIDL.replace("0,89;0,89", "0,89;1,50")
    resumen = lanzar(conexion, tmp_path, fila, respuestas={URL_ALDI: RESPUESTAS[URL_ALDI]})

    assert resumen.estado == "parcial"  # Mercadona da 404
    assert len(resumen.fallos) == 1
    assert len(resumen.avisos) == 1  # el 404 se logea, pero ya cuenta como fallo
    assert "lidl:manual-leche-semidesnatada" in resumen.avisos[0]
    assert "AVISO Precio de referencia" in ejecucion(conexion, resumen.ejecucion_id)["detalle"]


def test_avisos_se_recogen_aunque_el_logging_este_en_error(conexion, tmp_path):
    raiz = logging.getLogger()
    nivel = raiz.level
    raiz.setLevel(logging.ERROR)
    try:
        fila = FILA_LIDL.replace("0,89;0,89", "0,89;1,50")
        resumen = lanzar(conexion, tmp_path, fila)
    finally:
        raiz.setLevel(nivel)
    assert len(resumen.avisos) == 1


def test_sin_csv_manual_es_un_aviso_no_un_fallo(conexion, tmp_path):
    resumen = lanzar(conexion, tmp_path)

    assert resumen.estado == "ok"
    assert resumen.total_guardados == 2
    ruta = tmp_path / "no-hay.csv"
    assert resumen.avisos == [f"No hay CSV manual en {ruta}: no se importan precios a mano"]


class _AdaptadorRoto:
    nombre = "roto"

    def extraer(self) -> ResultadoExtraccion:
        raise RuntimeError("bug")


class _AdaptadorFijo:
    nombre = "fijo"

    def __init__(self, resultado: ResultadoExtraccion) -> None:
        self.resultado = resultado

    def extraer(self) -> ResultadoExtraccion:
        return self.resultado


def test_un_adaptador_roto_no_impide_los_demas(conexion, tmp_path):
    csv = pipeline.AdaptadorCsvManual(escribir_csv(tmp_path, FILA_LIDL))

    resumen = ejecutar(conexion, [_AdaptadorRoto(), csv])

    assert resumen.estado == "parcial"
    assert resumen.guardados == {"lidl": 1}
    assert resumen.fallos == [FalloExtraccion("roto", "Error inesperado: RuntimeError('bug')")]


def test_error_al_guardar_queda_registrado(conexion, tmp_path, monkeypatch):
    def guardar_roto(*args, **kwargs):
        raise sqlite3.OperationalError("disco lleno")

    monkeypatch.setattr(pipeline, "guardar_precios", guardar_roto)
    csv = pipeline.AdaptadorCsvManual(escribir_csv(tmp_path, FILA_LIDL))

    with pytest.raises(sqlite3.OperationalError):
        ejecutar(conexion, [csv])

    registro = conexion.execute("SELECT estado, detalle FROM ejecuciones").fetchone()
    assert registro["estado"] == "error"
    assert "disco lleno" in registro["detalle"]


def test_ejecucion_sin_nada_que_hacer(conexion):
    resumen = ejecutar(conexion, [_AdaptadorFijo(ResultadoExtraccion())])
    assert (resumen.estado, resumen.total_guardados) == ("ok", 0)


# --- Creación de adaptadores -------------------------------------------------


def test_catalogo_del_repositorio_crea_los_adaptadores_esperados(tmp_path):
    catalogo = cargar_catalogo(RUTA_POR_DEFECTO, {})
    csv = escribir_csv(tmp_path)
    cliente, pedidas = cliente_falso()

    adaptadores, avisos = crear_adaptadores(catalogo, cliente, ruta_csv=csv)

    assert [a.nombre for a in adaptadores] == ["mercadona", "aldi", "manual_csv"]
    assert len(adaptadores[0].referencias) == 5
    assert len(adaptadores[1].referencias) == 2
    assert avisos == []
    assert pedidas == []  # crear los adaptadores no hace peticiones


def test_se_pueden_elegir_las_fuentes(tmp_path):
    catalogo = cargar_catalogo(RUTA_POR_DEFECTO, {})
    cliente, _ = cliente_falso()

    adaptadores, _ = crear_adaptadores(catalogo, cliente, fuentes=["aldi"])
    assert [a.nombre for a in adaptadores] == ["aldi"]
    with pytest.raises(ValueError, match="Fuentes desconocidas: lidl"):
        crear_adaptadores(catalogo, cliente, fuentes=["lidl"])


def test_catalogo_real_con_ids_sin_fixture_da_parcial(conexion, tmp_path):
    """Con el catálogo del repositorio, los ids sin respuesta simulada fallan uno a uno."""
    catalogo_yaml = RUTA_POR_DEFECTO.read_text(encoding="utf-8")

    resumen = lanzar(conexion, tmp_path, FILA_LIDL, catalogo_yaml=catalogo_yaml)

    assert resumen.estado == "parcial"
    assert dict(resumen.guardados) == {"mercadona": 1, "aldi": 1, "lidl": 1}
    assert len(resumen.fallos) == 5  # 4 de Mercadona y 1 de Aldi sin fixture


# --- CLI ---------------------------------------------------------------------


@pytest.fixture
def en_tmp(tmp_path, monkeypatch):
    """Ejecuta la CLI en una carpeta temporal y sin variables del .env del usuario."""
    monkeypatch.chdir(tmp_path)
    for variable in ("PRICE_TRACKER_DB", "MERCADONA_WAREHOUSE"):
        monkeypatch.delenv(variable, raising=False)
    return tmp_path


def test_cli_init_db(en_tmp, capsys):
    ruta = en_tmp / "datos" / "precios.db"

    assert cli.main(["init-db", "--db", str(ruta)]) == 0
    assert cli.main(["init-db", "--db", str(ruta)]) == 0  # idempotente

    assert f"Base de datos lista en {ruta}" in capsys.readouterr().out
    con = conectar(ruta)
    assert contar(con, "productos") == 5
    con.close()


def test_cli_init_db_usa_la_variable_de_entorno(en_tmp, monkeypatch):
    monkeypatch.setenv("PRICE_TRACKER_DB", str(en_tmp / "env.db"))
    assert cli.main(["init-db"]) == 0
    assert (en_tmp / "env.db").is_file()


def _run_manual(en_tmp, *filas):
    csv = escribir_csv(en_tmp, *filas)
    return cli.main(["run", "--fuentes", "manual", "--db", str(en_tmp / "p.db"), "--csv", str(csv)])


def test_cli_run_muestra_el_resumen_y_es_idempotente(en_tmp, capsys):
    fila_mala = "2026-11-20;dia;huevos;;Huevos;;12 ud;2,10;;no;"

    assert _run_manual(en_tmp, FILA_LIDL, fila_mala) == 0
    assert _run_manual(en_tmp, FILA_LIDL, fila_mala) == 0

    salida = capsys.readouterr().out
    assert "Ejecución #1" in salida and "Ejecución #2" in salida
    assert ": PARCIAL" in salida
    assert "Guardados: 1 (lidl 1)" in salida
    assert "Fallos: 1\n    - dia:manual-huevos: Supermercado desconocido 'dia'" in salida
    assert "Avisos: 0" in salida
    con = conectar(en_tmp / "p.db")
    assert contar(con, "historico_precios") == 1
    con.close()


def test_cli_run_con_todo_fallido_devuelve_1(en_tmp, capsys):
    assert _run_manual(en_tmp, "2026-11-20;dia;huevos;;Huevos;;12 ud;2,10;;no;") == 1
    assert ": ERROR" in capsys.readouterr().out


def test_cli_run_con_configuracion_no_valida(en_tmp, capsys):
    config = escribir(en_tmp / "mal.yaml", "productos: []\n")
    assert cli.main(["run", "--config", str(config), "--db", str(en_tmp / "p.db")]) == 1
    assert "Error de configuración" in capsys.readouterr().err


def test_cli_fuentes_no_validas(en_tmp):
    with pytest.raises(SystemExit) as salida:
        cli.main(["run", "--fuentes", "lidl"])
    assert salida.value.code == 2


def test_cli_sin_comando_muestra_la_ayuda(capsys):
    assert cli.main([]) == 0
    salida = capsys.readouterr().out
    assert "init-db" in salida and "run" in salida


# --- Consultas de análisis ---------------------------------------------------


def test_consulta_ultimos_precios(conexion, tmp_path):
    lanzar(conexion, tmp_path, FILA_LIDL)
    consulta = (RUTA_POR_DEFECTO.parents[1] / "sql" / "queries" / "ultimos_precios.sql").read_text(
        encoding="utf-8"
    )

    filas = conexion.execute(consulta).fetchall()

    # Ordenadas de más barata a más cara por €/l; Aldi y Mercadona empatan a 0,830.
    assert [(f["supermercado"], f["eur_por_unidad"]) for f in filas] == [
        ("Aldi", "0.830"),
        ("Mercadona", "0.830"),
        ("Lidl", "0.890"),
    ]
    assert filas[1]["precio_eur"] == "4.98" and filas[1]["envase"] == "6.0 l"
