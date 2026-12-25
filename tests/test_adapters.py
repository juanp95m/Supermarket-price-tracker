"""Tests de los adaptadores de Aldi, Mercadona y del CSV manual, sin red."""

import json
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
from price_tracker.adapters.mercadona import AdaptadorMercadona, parsear_producto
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
        AdaptadorMercadona(ClienteHttp(), []),
    ]
    assert [a.nombre for a in adaptadores] == ["aldi", "manual_csv", "mercadona"]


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


# --- Mercadona: parseo de la respuesta de la API ------------------------------

JSON_LECHE_MERCADONA = (FIXTURES / "mercadona_10381_leche_semidesnatada.json").read_text(
    encoding="utf-8"
)
LECHE_MERCADONA = Referencia(producto="leche-semidesnatada", sku_externo="10381")
URL_API_LECHE = "https://tienda.mercadona.es/api/products/10381/?lang=es&wh=svq1"


def json_mercadona(**cambios_precio) -> str:
    """La fixture real con cambios en `price_instructions` (o en la raíz con `_raiz`)."""
    datos = json.loads(JSON_LECHE_MERCADONA)
    datos.update(cambios_precio.pop("_raiz", {}))
    datos["price_instructions"].update(cambios_precio)
    return json.dumps(datos)


def test_mercadona_extrae_la_respuesta_real():
    captura = parsear_producto(JSON_LECHE_MERCADONA, LECHE_MERCADONA, HOY)

    assert captura.supermercado == "mercadona"
    assert captura.producto == "leche-semidesnatada"
    assert captura.sku_externo == "10381"
    assert captura.nombre_original == "Leche semidesnatada Hacendado"
    assert captura.marca == "Hacendado"
    assert captura.formato == "Pack 6 x 1 l"
    assert captura.precio_centimos == 498  # unit_price "4.98": el pack entero
    assert captura.precio_ref_declarado_milesimas == 830  # reference_price "0.830" €/L
    assert captura.en_oferta is False
    assert captura.fuente == "api"
    assert captura.url == (
        "https://tienda.mercadona.es/product/10381/leche-semidesnatada-hacendado-pack-6"
    )


def test_mercadona_de_la_api_a_la_base_de_datos():
    """Extremo a extremo: fixture → captura → normalización → SQLite."""
    captura = parsear_producto(JSON_LECHE_MERCADONA, LECHE_MERCADONA, HOY)
    registro = normalizar(captura, unidad_referencia="l")
    con = conectar(":memory:")
    inicializar_bd(con)

    guardar_precios(con, [registro])

    fila = con.execute(
        "SELECT s.codigo, h.cantidad, h.precio_centimos, h.precio_ref_milesimas, h.fuente"
        " FROM historico_precios h"
        " JOIN productos_tienda pt ON pt.id = h.producto_tienda_id"
        " JOIN supermercados s ON s.id = pt.supermercado_id"
    ).fetchone()
    assert tuple(fila) == ("mercadona", 6.0, 498, 830, "api")
    con.close()


@pytest.mark.parametrize(
    ("cambios", "formato", "unidad", "cantidad"),
    [
        # Bandeja de peso variable sin pack: "aprox." para que la normalización lo marque.
        (
            {
                "is_pack": False,
                "total_units": None,
                "pack_size": None,
                "unit_size": 0.5,
                "size_format": "kg",
                "approx_size": True,
            },
            "aprox. 0,5 kg",
            "kg",
            0.5,
        ),
        # Docena de huevos.
        (
            {
                "is_pack": False,
                "total_units": None,
                "pack_size": None,
                "unit_size": 12.0,
                "size_format": "ud",
            },
            "12 ud",
            "ud",
            12.0,
        ),
    ],
)
def test_mercadona_compone_formatos_que_entiende_la_normalizacion(
    cambios, formato, unidad, cantidad
):
    captura = parsear_producto(json_mercadona(**cambios), LECHE_MERCADONA, HOY)
    assert captura.formato == formato
    registro = normalizar(captura, unidad_referencia=unidad)
    assert registro.producto_tienda.cantidad == cantidad


def test_mercadona_precio_anterior_tachado_es_oferta():
    texto = json_mercadona(previous_unit_price="5.40")
    assert parsear_producto(texto, LECHE_MERCADONA, HOY).en_oferta is True


@pytest.mark.parametrize(
    ("texto", "mensaje"),
    [
        ("<html>no es json</html>", "no son válidos"),
        (json_mercadona(unit_price=None), "price_instructions.unit_price"),
        (json_mercadona(unit_price="0"), "positivo"),
        (json_mercadona(_raiz={"published": False}), "no está publicado"),
        (json_mercadona(_raiz={"unavailable_from": "2026-11-19"}), "no está disponible"),
        (json_mercadona(selling_method=1), "Venta al peso"),
        (json_mercadona(total_units=4), "Pack incoherente"),
        (json_mercadona(_raiz={"id": "99999"}), "devolvió 99999"),
    ],
)
def test_mercadona_respuesta_alterada_da_error_claro(texto, mensaje):
    with pytest.raises(ErrorExtraccion, match=mensaje):
        parsear_producto(texto, LECHE_MERCADONA, HOY)


def test_mercadona_formato_de_referencia_desconocido_se_ignora(caplog):
    texto = json_mercadona(reference_format="docena")
    captura = parsear_producto(texto, LECHE_MERCADONA, HOY)
    assert captura.precio_ref_declarado_milesimas is None
    assert "Formato de referencia desconocido" in caplog.text


# --- Mercadona: descarga -----------------------------------------------------


def test_mercadona_extraer_guarda_crudo_y_sigue_tras_un_fallo(tmp_path):
    url_rota = "https://tienda.mercadona.es/api/products/1/?lang=es&wh=svq1"
    cliente, pedidas = cliente_falso(
        {url_rota: (404, ""), URL_API_LECHE: (200, JSON_LECHE_MERCADONA)}
    )
    rota = Referencia(producto="huevos", sku_externo="1")

    resultado = AdaptadorMercadona(
        cliente, [rota, LECHE_MERCADONA], almacen="svq1", fecha=HOY, directorio_crudo=tmp_path
    ).extraer()

    assert [c.sku_externo for c in resultado.capturas] == ["10381"]
    assert resultado.fallos == [FalloExtraccion("mercadona:1", f"HTTP 404 en {url_rota}")]
    assert pedidas == [url_rota, URL_API_LECHE]
    crudo = tmp_path / "2026-11-20" / "mercadona" / "10381.json"
    assert crudo.read_text(encoding="utf-8") == JSON_LECHE_MERCADONA


@pytest.mark.parametrize("sku", ["", "10381/../otra", "abc", "10381?wh=mad1"])
def test_mercadona_no_pide_ids_no_numericos(sku):
    cliente, pedidas = cliente_falso({})
    referencia = Referencia(producto="leche-semidesnatada", sku_externo=sku)

    resultado = AdaptadorMercadona(cliente, [referencia], fecha=HOY).extraer()

    assert pedidas == []
    assert resultado.estado == "error"
    assert "Id de Mercadona no válido" in resultado.fallos[0].motivo


@pytest.mark.parametrize("almacen", ["", "SVQ1", "svq", "svq1&x=1"])
def test_mercadona_rechaza_almacenes_no_validos(almacen):
    with pytest.raises(ValueError, match="almacén"):
        AdaptadorMercadona(ClienteHttp(), [], almacen=almacen)


JSON_HUEVOS_MERCADONA = (FIXTURES / "mercadona_31504_huevos.json").read_text(encoding="utf-8")
HUEVOS_MERCADONA = Referencia(producto="huevos", sku_externo="31504")


def test_mercadona_huevos_precio_por_docena_se_pasa_a_unidad(caplog):
    """Respuesta real: 3,05 € la docena, con reference_price en €/docena ("dc")."""
    captura = parsear_producto(JSON_HUEVOS_MERCADONA, HUEVOS_MERCADONA, HOY)

    assert captura.formato == "12 ud"
    assert captura.precio_centimos == 305
    # 3,050 €/dc / 12 = 0,25416 €/ud → 254 milésimas (no 3050, que sería 12 veces más).
    assert captura.precio_ref_declarado_milesimas == 254
    registro = normalizar(captura, unidad_referencia="ud")
    assert (registro.producto_tienda.cantidad, registro.precio_ref_milesimas) == (12.0, 254)
    assert caplog.text == ""  # ni "formato desconocido" ni discrepancia con el calculado


def test_mercadona_precio_por_docena_redondea_a_la_mitad_hacia_arriba():
    # 2,982 €/dc / 12 = 0,2485 €/ud: 249 a la mitad hacia arriba (round() de Python daría 248).
    datos = json.loads(JSON_HUEVOS_MERCADONA)
    datos["price_instructions"]["reference_price"] = "2.982"
    captura = parsear_producto(json.dumps(datos), HUEVOS_MERCADONA, HOY)
    assert captura.precio_ref_declarado_milesimas == 249
