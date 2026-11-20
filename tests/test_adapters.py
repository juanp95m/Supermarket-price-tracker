"""Tests de los adaptadores de Aldi y del CSV manual, sin red."""

from datetime import date
from pathlib import Path

import httpx
import pytest

from price_tracker.adapters.aldi import AdaptadorAldi, parsear_ficha
from price_tracker.adapters.base import (
    AdaptadorSupermercado,
    ErrorExtraccion,
    FalloExtraccion,
    Referencia,
    ResultadoExtraccion,
    resumen_fallos,
)
from price_tracker.adapters.manual_csv import AdaptadorCsvManual
from price_tracker.http import ClienteHttp
from price_tracker.normalize import normalizar
from price_tracker.storage import conectar, guardar_precios, inicializar_bd

FIXTURES = Path(__file__).parent / "fixtures"
RAIZ = Path(__file__).resolve().parents[1]
HTML_LECHE = (FIXTURES / "aldi_80500_leche_semidesnatada.html").read_text(encoding="utf-8")
URL_LECHE = "https://www.aldi.es/producto/leche-semidesnatada-80500.html"
LECHE = Referencia(producto="leche-semidesnatada", sku_externo="80500", url=URL_LECHE)
HOY = date(2026, 11, 20)


# --- Contrato común ----------------------------------------------------------


def test_adaptadores_cumplen_el_contrato(tmp_path):
    adaptadores: list[AdaptadorSupermercado] = [
        AdaptadorAldi(ClienteHttp(), [LECHE]),
        AdaptadorCsvManual(tmp_path / "precios.csv"),
    ]
    assert [a.nombre for a in adaptadores] == ["aldi", "manual_csv"]


@pytest.mark.parametrize(
    ("capturas", "fallos", "estado"),
    [(1, 0, "ok"), (1, 1, "parcial"), (0, 1, "error"), (0, 0, "ok")],
)
def test_estado_del_resultado(capturas, fallos, estado):
    captura = parsear_ficha(HTML_LECHE, LECHE, HOY)
    resultado = ResultadoExtraccion(
        capturas=[captura] * capturas, fallos=[FalloExtraccion("x", "y")] * fallos
    )
    assert resultado.estado == estado


def test_resumen_de_fallos_para_la_tabla_ejecuciones():
    assert resumen_fallos([]) is None
    fallos = [FalloExtraccion("aldi:1", "HTTP 404"), FalloExtraccion("aldi:2", "sin precio")]
    assert resumen_fallos(fallos) == "aldi:1: HTTP 404\naldi:2: sin precio"


# --- Aldi: parseo de la ficha ------------------------------------------------


def test_aldi_extrae_la_ficha_real():
    captura = parsear_ficha(HTML_LECHE, LECHE, HOY)

    assert captura.supermercado == "aldi"
    assert captura.producto == "leche-semidesnatada"
    assert captura.sku_externo == "80500"
    assert captura.nombre_original == "Leche semidesnatada"
    assert captura.marca == "MILSANI"  # sin el símbolo ®
    assert captura.formato == "1 l unidad"
    assert captura.precio_centimos == 83  # priceValue 0.83 sin errores de float
    assert captura.precio_ref_declarado_milesimas is None
    assert (captura.fuente, captura.fecha, captura.url) == ("html", HOY, URL_LECHE)


def test_aldi_de_la_ficha_a_la_base_de_datos():
    """Extremo a extremo: fixture → captura → normalización → SQLite."""
    registro = normalizar(parsear_ficha(HTML_LECHE, LECHE, HOY), unidad_referencia="l")
    con = conectar(":memory:")
    inicializar_bd(con)

    guardar_precios(con, [registro])

    fila = con.execute(
        "SELECT pt.sku_externo, pt.marca, h.cantidad, h.precio_centimos, h.precio_ref_milesimas"
        " FROM historico_precios h JOIN productos_tienda pt ON pt.id = h.producto_tienda_id"
    ).fetchone()
    assert tuple(fila) == ("80500", "MILSANI", 1.0, 83, 830)  # 0,83 €/l
    con.close()


@pytest.mark.parametrize(
    ("cambio", "mensaje"),
    [
        (('<script id="__NEXT_DATA__"', "<script"), "__NEXT_DATA__"),
        (("PRODUCT_DETAIL_GET", "OTRA_CONSULTA"), "PRODUCT_DETAIL_GET"),
        (('\\"isAvailable\\":true', '\\"isAvailable\\":false'), "no está disponible"),
        (('\\"priceValue\\":0.83,', ""), "currentPrice.priceValue"),
        (('\\"priceValue\\":0.83', '\\"priceValue\\":0'), "positivo"),
        (('\\"salesUnit\\":\\"1 l unidad\\",', ""), "salesUnit"),
    ],
)
def test_aldi_ficha_alterada_da_error_claro(cambio, mensaje):
    antes, despues = cambio
    assert antes in HTML_LECHE  # la alteración tiene que aplicarse de verdad
    html = HTML_LECHE.replace(antes, despues)

    with pytest.raises(ErrorExtraccion, match=mensaje):
        parsear_ficha(html, LECHE, HOY)


def test_aldi_producto_distinto_al_pedido():
    otra = Referencia(producto="leche-semidesnatada", sku_externo="99999", url=URL_LECHE)
    with pytest.raises(ErrorExtraccion, match="99999"):
        parsear_ficha(HTML_LECHE, otra, HOY)


@pytest.mark.parametrize(
    ("fecha", "mensaje"),
    [(date(2026, 1, 1), "no está vigente"), (date(2031, 6, 1), "caducó")],
)
def test_aldi_precio_fuera_de_vigencia(fecha, mensaje):
    # En la fixture el precio vale del 06/10/2026 al 31/12/2030.
    with pytest.raises(ErrorExtraccion, match=mensaje):
        parsear_ficha(HTML_LECHE, LECHE, fecha)


# --- Aldi: descarga ----------------------------------------------------------


def cliente_falso(paginas: dict[str, tuple[int, str]]) -> tuple[ClienteHttp, list[str]]:
    pedidas: list[str] = []

    def servidor(peticion: httpx.Request) -> httpx.Response:
        pedidas.append(str(peticion.url))
        codigo, cuerpo = paginas[str(peticion.url)]
        return httpx.Response(codigo, text=cuerpo)

    cliente = ClienteHttp(transport=httpx.MockTransport(servidor), pausa=0, dormir=lambda _: None)
    return cliente, pedidas


def test_aldi_extraer_guarda_crudo_y_sigue_tras_un_fallo(tmp_path):
    url_rota = "https://www.aldi.es/producto/no-existe-1.html"
    cliente, pedidas = cliente_falso({URL_LECHE: (200, HTML_LECHE), url_rota: (404, "")})
    rota = Referencia(producto="huevos", sku_externo="1", url=url_rota)

    resultado = AdaptadorAldi(
        cliente, [rota, LECHE], fecha=HOY, directorio_crudo=tmp_path
    ).extraer()

    assert [c.sku_externo for c in resultado.capturas] == ["80500"]
    assert resultado.fallos == [FalloExtraccion("aldi:1", f"HTTP 404 en {url_rota}")]
    assert resultado.estado == "parcial"
    assert pedidas == [url_rota, URL_LECHE]
    crudo = tmp_path / "2026-11-20" / "aldi" / "80500.html"
    assert crudo.read_text(encoding="utf-8") == HTML_LECHE


@pytest.mark.parametrize(
    "url",
    [None, "https://www.lidl.es/p/leche", "http://www.aldi.es/producto/x.html"],
)
def test_aldi_no_pide_urls_ajenas_ni_sin_https(url):
    cliente, pedidas = cliente_falso({})
    referencia = Referencia(producto="leche-semidesnatada", sku_externo="80500", url=url)

    resultado = AdaptadorAldi(cliente, [referencia], fecha=HOY).extraer()

    assert pedidas == []
    assert resultado.estado == "error"


# --- CSV manual --------------------------------------------------------------

CABECERA = (
    "fecha;supermercado;producto;sku_externo;nombre_original;marca;formato;"
    "precio;precio_ref;en_oferta;url"
)


def escribir_csv(tmp_path: Path, *lineas: str, cabecera: str = CABECERA, bom: bool = False):
    ruta = tmp_path / "precios.csv"
    contenido = "\n".join([cabecera, *lineas]) + "\n"
    ruta.write_text(contenido, encoding="utf-8-sig" if bom else "utf-8")
    return ruta


def test_csv_lee_filas_validas(tmp_path):
    ruta = escribir_csv(
        tmp_path,
        "2026-11-20;lidl;leche-semidesnatada;;Leche semidesnatada;Milbona;1 l;0,89;0,89;no;",
        "20/11/2026;LIDL;pechuga-pollo;12345;Filete de pechuga;;aprox. 500 g;3,99;7,98;sí;",
    )

    resultado = AdaptadorCsvManual(ruta).extraer()

    assert resultado.fallos == []
    leche, pechuga = resultado.capturas
    assert leche.sku_externo == "manual-leche-semidesnatada"  # sin SKU: uno por producto
    assert (leche.precio_centimos, leche.precio_ref_declarado_milesimas) == (89, 890)
    assert (leche.marca, leche.en_oferta, leche.fuente) == ("Milbona", False, "manual")
    assert pechuga.fecha == date(2026, 11, 20)  # también DD/MM/AAAA
    assert pechuga.supermercado == "lidl"
    assert (pechuga.sku_externo, pechuga.en_oferta, pechuga.marca) == ("12345", True, None)


def test_csv_ignora_comentarios_y_lineas_vacias(tmp_path):
    ruta = escribir_csv(
        tmp_path,
        "# esto es un comentario;con;separadores",
        "",
        ";;;;;;;;;;",
        "2026-11-20;lidl;huevos;;Huevos L;;12 ud;2,39;;;",
    )
    resultado = AdaptadorCsvManual(ruta).extraer()
    assert len(resultado.capturas) == 1
    assert resultado.fallos == []


def test_csv_con_bom_de_excel_y_columnas_opcionales_omitidas(tmp_path):
    ruta = escribir_csv(
        tmp_path,
        "2026-11-20;lidl;huevos;Huevos L;12 ud;2,39",
        cabecera="fecha;supermercado;producto;nombre_original;formato;precio",
        bom=True,
    )
    resultado = AdaptadorCsvManual(ruta).extraer()
    assert resultado.capturas[0].precio_centimos == 239
    assert resultado.fallos == []


def test_csv_fila_con_error_no_detiene_las_demas(tmp_path):
    ruta = escribir_csv(
        tmp_path,
        "2026-11-20;lidl;huevos;;Huevos L;;12 ud;2,39;;;",  # línea 2: válida
        "2026-11-20;lidl;huevos;;Huevos L;;12 ud;gratis;;;",  # línea 3: precio
        "31/02/2026;lidl;huevos;;Huevos L;;12 ud;2,39;;;",  # línea 4: fecha
        "2026-11-20;lidl;huevos;;Huevos L;;12 ud;2,39;;quizá;",  # línea 5: en_oferta
        "2026-11-20;lidl;;;Huevos L;;;2,39;;;",  # línea 6: faltan datos
        "2026-11-20;lidl;huevos;;Huevos L;;12 ud;2,39;;;;de más",  # línea 7: columnas
    )

    resultado = AdaptadorCsvManual(ruta).extraer()

    assert len(resultado.capturas) == 1
    assert resultado.estado == "parcial"
    motivos = {f.origen: f.motivo for f in resultado.fallos}
    assert list(motivos) == [f"precios.csv:{n}" for n in range(3, 8)]
    assert "Importe no válido" in motivos["precios.csv:3"]
    assert "Fecha no válida" in motivos["precios.csv:4"]
    assert "en_oferta" in motivos["precios.csv:5"]
    assert "formato, producto" in motivos["precios.csv:6"]
    assert "columnas" in motivos["precios.csv:7"]


@pytest.mark.parametrize(
    ("cabecera", "mensaje"),
    [
        ("fecha,supermercado,producto,nombre_original,formato,precio", "separador"),
        ("fecha;supermercado;producto;nombre_original;formato", "precio"),
        ("fecha;supermercado;producto;nombre_original;formato;precio;tienda", "tienda"),
    ],
)
def test_csv_cabecera_no_valida(tmp_path, cabecera, mensaje):
    ruta = escribir_csv(tmp_path, cabecera=cabecera)
    resultado = AdaptadorCsvManual(ruta).extraer()
    assert resultado.capturas == []
    assert mensaje in resultado.fallos[0].motivo


def test_csv_inexistente_o_vacio(tmp_path):
    assert "no existe" in AdaptadorCsvManual(tmp_path / "nada.csv").extraer().fallos[0].motivo
    vacio = tmp_path / "vacio.csv"
    vacio.write_text("", encoding="utf-8")
    assert "vacío" in AdaptadorCsvManual(vacio).extraer().fallos[0].motivo


def test_plantilla_del_repositorio_es_valida_y_no_aporta_datos():
    """La plantilla solo tiene cabecera y comentarios: no debe colar precios inventados."""
    resultado = AdaptadorCsvManual(RAIZ / "data" / "manual" / "plantilla_precios.csv").extraer()
    assert resultado.capturas == []
    assert resultado.fallos == []


def test_ejemplos_de_la_plantilla_se_pueden_importar(tmp_path):
    """Las filas de ejemplo comentadas son válidas si se descomentan."""
    plantilla = (RAIZ / "data" / "manual" / "plantilla_precios.csv").read_text(encoding="utf-8")
    lineas = plantilla.splitlines()
    ejemplos = [linea.removeprefix("# ") for linea in lineas if linea.startswith("# 2026")]
    ruta = escribir_csv(tmp_path, *ejemplos, cabecera=lineas[0])

    resultado = AdaptadorCsvManual(ruta).extraer()

    assert resultado.fallos == []
    unidades = {"leche-semidesnatada": "l", "huevos": "ud", "pechuga-pollo": "kg"}
    registros = [normalizar(c, unidades[c.producto]) for c in resultado.capturas]
    assert [r.precio_ref_milesimas for r in registros] == [890, 199, 7980]
