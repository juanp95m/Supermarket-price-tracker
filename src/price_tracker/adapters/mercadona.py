"""Adaptador de Mercadona: lee la API JSON interna de su tienda online.

Cada producto se pide con `GET /api/products/<id>/?lang=es&wh=<almacén>`. El precio depende
del almacén (`wh`) que sirve cada zona; ver "Aviso sobre el uso de datos" en el README. Los
datos de precio están en `price_instructions`::

    {"id": "10381", "display_name": "Leche semidesnatada Hacendado", "brand": "Hacendado",
     "published": true, "unavailable_from": null,
     "price_instructions": {"unit_price": "4.98", "reference_price": "0.830",
         "reference_format": "L", "is_pack": true, "total_units": 6, "pack_size": 1.0,
         "unit_size": 6.0, "size_format": "l", "approx_size": false, "selling_method": 0,
         "previous_unit_price": null}}

Mercadona no publica el formato como texto: se compone a partir de esos campos
("Pack 6 x 1 l", "aprox. 0,5 kg") para que lo interprete la normalización, igual que en las
demás cadenas. `unit_size` es el contenido total del envase (en un pack, la suma).
"""

import logging
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from price_tracker.adapters.base import (
    MARCA_FALLO,
    ErrorExtraccion,
    FalloExtraccion,
    Referencia,
    ResultadoExtraccion,
    guardar_crudo,
)
from price_tracker.http import ClienteHttp, ErrorHttp
from price_tracker.models import CapturaPrecio
from price_tracker.normalize import (
    ErrorNormalizacion,
    parsear_precio_centimos,
    parsear_precio_ref_milesimas,
)

logger = logging.getLogger(__name__)

URL_PRODUCTO = "https://tienda.mercadona.es/api/products/{sku}/?lang=es&wh={almacen}"
ALMACEN_POR_DEFECTO = "svq1"
"""Almacén de Sevilla: el más cercano a Málaga (29130), que no tiene venta online."""

_PATRON_SKU = re.compile(r"\d{1,10}")
_PATRON_ALMACEN = re.compile(r"[a-z]{3}\d{1,2}")  # "svq1", "mad1", "bcn1"...
_VENTA_POR_UNIDAD = 0
"""`selling_method` 0: se vende por envase. Otros valores (venta al peso) no se usan aún."""

# `reference_format` de Mercadona → cuántas unidades de referencia (kg, l o ud) cubre su
# `reference_price`. Los huevos se publican en € por docena ("dc"): 3,050 €/dc son
# 0,254 €/ud. Guardarlo tal cual sería un precio por unidad 12 veces mayor.
_FORMATOS_REFERENCIA: dict[str, int] = {"l": 1, "kg": 1, "ud": 1, "ud.": 1, "u": 1, "dc": 12}


# --- Modelos del JSON de Mercadona (solo los campos que usamos) --------------


class _ModeloMercadona(BaseModel):
    # Se ignoran los campos que no usamos: Mercadona puede añadir campos sin romper nada.
    model_config = ConfigDict(extra="ignore", frozen=True)


class _PrecioMercadona(_ModeloMercadona):
    unit_price: Decimal
    reference_price: Decimal | None = None
    reference_format: str | None = None
    previous_unit_price: Decimal | None = None
    is_pack: bool = False
    total_units: int | None = None
    pack_size: Decimal | None = None
    unit_size: Decimal
    size_format: str
    approx_size: bool = False
    selling_method: int = _VENTA_POR_UNIDAD


class _ProductoMercadona(_ModeloMercadona):
    id: str
    display_name: str
    brand: str | None = None
    published: bool = True
    unavailable_from: str | None = None
    share_url: str | None = None
    price_instructions: _PrecioMercadona


# --- Parseo (función pura: se testea con la fixture, sin red) ----------------


def _numero(valor: Decimal) -> str:
    """6.0 → '6', 0.500 → '0,5': sin ceros sobrantes y con coma decimal.

    La coma evita la ambigüedad del punto ("1.000 g"), que la normalización resuelve como
    separador de miles en unidades pequeñas.
    """
    return format(valor.normalize(), "f").replace(".", ",")


def componer_formato(precio: _PrecioMercadona) -> str:
    """Describe el envase como texto a partir de `price_instructions`.

    Raises:
        ErrorExtraccion: el pack no cuadra (`total_units` x `pack_size` != `unit_size`).
    """
    unidad = precio.size_format.strip()
    if precio.is_pack and precio.total_units and precio.pack_size:
        if precio.total_units * precio.pack_size != precio.unit_size:
            raise ErrorExtraccion(
                f"Pack incoherente: {precio.total_units} x {precio.pack_size} {unidad} "
                f"no suma {precio.unit_size} {unidad}"
            )
        formato = f"Pack {precio.total_units} x {_numero(precio.pack_size)} {unidad}"
    else:
        formato = f"{_numero(precio.unit_size)} {unidad}"
    return f"aprox. {formato}" if precio.approx_size else formato


def _precio_ref_declarado(precio: _PrecioMercadona) -> int | None:
    if precio.reference_price is None or precio.reference_format is None:
        return None
    unidades = _FORMATOS_REFERENCIA.get(precio.reference_format.strip().casefold())
    if unidades is None:
        logger.warning("Formato de referencia desconocido: %r", precio.reference_format)
        return None
    milesimas = parsear_precio_ref_milesimas(precio.reference_price)
    if unidades == 1:
        return milesimas
    # Mismo redondeo que normalize.calcular_precio_ref_milesimas: a la mitad hacia arriba.
    return int((Decimal(milesimas) / unidades).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def parsear_producto(texto: str, referencia: Referencia, fecha: date) -> CapturaPrecio:
    """Extrae el precio de la respuesta de `/api/products/<id>/`.

    Args:
        texto: cuerpo JSON de la respuesta.
        referencia: producto que se esperaba encontrar.
        fecha: día de la captura.

    Raises:
        ErrorExtraccion: el JSON no tiene la forma esperada, es otro producto, no está a la
            venta o se vende al peso.
    """
    try:
        producto = _ProductoMercadona.model_validate_json(texto)
    except ValidationError as error:
        campos = ", ".join(".".join(map(str, e["loc"])) or "json" for e in error.errors())
        raise ErrorExtraccion(f"Faltan datos o no son válidos: {campos}") from error

    if producto.id != referencia.sku_externo:
        raise ErrorExtraccion(
            f"Se pidió el producto {referencia.sku_externo} y la API devolvió {producto.id}"
        )
    if not producto.published:
        raise ErrorExtraccion("El producto no está publicado")
    if producto.unavailable_from is not None:
        raise ErrorExtraccion(f"El producto no está disponible desde {producto.unavailable_from}")

    precio = producto.price_instructions
    if precio.selling_method != _VENTA_POR_UNIDAD:
        raise ErrorExtraccion(
            f"Venta al peso (selling_method={precio.selling_method}) no soportada"
        )

    try:
        precio_centimos = parsear_precio_centimos(precio.unit_price)
        precio_ref = _precio_ref_declarado(precio)
    except ErrorNormalizacion as error:
        raise ErrorExtraccion(str(error)) from error

    return CapturaPrecio(
        supermercado="mercadona",
        producto=referencia.producto,
        sku_externo=producto.id,
        nombre_original=producto.display_name,
        marca=producto.brand or None,
        formato=componer_formato(precio),
        precio_centimos=precio_centimos,
        precio_ref_declarado_milesimas=precio_ref,
        # Mercadona muestra tachado el precio anterior durante una rebaja.
        en_oferta=precio.previous_unit_price is not None,
        fuente="api",
        fecha=fecha,
        url=producto.share_url or referencia.url,
    )


# --- Adaptador ---------------------------------------------------------------


class AdaptadorMercadona:
    """Consulta la API de Mercadona para cada referencia y extrae su precio.

    Args:
        cliente: cliente HTTP (con pausas y reintentos).
        referencias: productos a consultar; `sku_externo` es el id numérico de Mercadona.
        almacen: código del almacén (`wh`), p. ej. 'svq1'.
        fecha: día de la captura (hoy, por defecto).
        directorio_crudo: si se indica, guarda cada respuesta en
            `<directorio>/<AAAA-MM-DD>/mercadona/<sku>.json`.

    Raises:
        ValueError: el código de almacén no tiene el formato esperado.
    """

    nombre = "mercadona"

    def __init__(
        self,
        cliente: ClienteHttp,
        referencias: list[Referencia],
        almacen: str = ALMACEN_POR_DEFECTO,
        fecha: date | None = None,
        directorio_crudo: Path | None = None,
    ) -> None:
        if not _PATRON_ALMACEN.fullmatch(almacen):
            raise ValueError(f"Código de almacén de Mercadona no válido: {almacen!r}")
        self.cliente = cliente
        self.referencias = referencias
        self.almacen = almacen
        self.fecha = fecha or date.today()
        self.directorio_crudo = directorio_crudo

    def url_producto(self, referencia: Referencia) -> str:
        # El id va en la ruta de la URL: solo se aceptan dígitos para no construir otra cosa.
        if not _PATRON_SKU.fullmatch(referencia.sku_externo):
            raise ErrorExtraccion(f"Id de Mercadona no válido: {referencia.sku_externo!r}")
        return URL_PRODUCTO.format(sku=referencia.sku_externo, almacen=self.almacen)

    def extraer(self) -> ResultadoExtraccion:
        resultado = ResultadoExtraccion()
        for referencia in self.referencias:
            origen = f"mercadona:{referencia.sku_externo}"
            try:
                texto = self.cliente.obtener_texto(self.url_producto(referencia))
                guardar_crudo(
                    self.directorio_crudo,
                    self.fecha,
                    self.nombre,
                    referencia.sku_externo,
                    texto,
                    "json",
                )
                resultado.capturas.append(parsear_producto(texto, referencia, self.fecha))
            except (ErrorHttp, ErrorExtraccion) as error:
                logger.warning(
                    "No se pudo extraer %s: %s", origen, error, extra={MARCA_FALLO: True}
                )
                resultado.fallos.append(FalloExtraccion(origen, str(error)))
        return resultado
