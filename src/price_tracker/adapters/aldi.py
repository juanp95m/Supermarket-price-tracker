"""Adaptador de Aldi: lee el JSON que la web incrusta en cada ficha de producto.

La web de Aldi está hecha con Next.js, que mete los datos de la página en
`<script id="__NEXT_DATA__">`. Dentro, `props.pageProps.apiData` es *otro* JSON guardado
como texto: una lista de pares `[nombre_de_la_consulta, {req, res}]`. El producto está en la
consulta `PRODUCT_DETAIL_GET`::

    {"objectID": "80500", "name": "Leche semidesnatada", "brandName": "MILSANI®",
     "salesUnit": "1 l unidad", "isAvailable": true,
     "currentPrice": {"priceValue": 0.83, "validFrom": 1791324000, "validUntil": 1924988399}}

Aldi no publica en ese JSON el precio por kg/l ni si el producto está en oferta, así que el
precio de referencia lo calcula la normalización y `en_oferta` queda en False.
"""

import json
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from price_tracker.adapters.base import (
    ErrorExtraccion,
    FalloExtraccion,
    Referencia,
    ResultadoExtraccion,
)
from price_tracker.http import ClienteHttp, ErrorHttp
from price_tracker.models import CapturaPrecio
from price_tracker.normalize import ErrorNormalizacion, parsear_precio_centimos

logger = logging.getLogger(__name__)

DOMINIO = "www.aldi.es"
CONSULTA_PRODUCTO = "PRODUCT_DETAIL_GET"

_PATRON_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_SIMBOLOS_MARCA = re.compile(r"[®™©]")


# --- Modelos del JSON de Aldi (solo los campos que usamos) -------------------


class _ModeloAldi(BaseModel):
    # Se ignoran los campos que no usamos: Aldi puede añadir campos sin romper nada.
    # Los alias son los nombres del JSON (camelCase); en Python se usan en snake_case.
    model_config = ConfigDict(extra="ignore", frozen=True, alias_generator=to_camel)


class _PrecioAldi(_ModeloAldi):
    price_value: Decimal
    valid_from: int | None = None
    valid_until: int | None = None


class _ProductoAldi(_ModeloAldi):
    object_id: str = Field(alias="objectID")  # to_camel daría "objectId"
    name: str
    brand_name: str | None = None
    sales_unit: str
    is_available: bool = True
    current_price: _PrecioAldi


# --- Parseo (función pura: se testea con la fixture, sin red) ----------------


def _productos_de_la_pagina(html: str) -> list[dict]:
    coincidencia = _PATRON_NEXT_DATA.search(html)
    if coincidencia is None:
        raise ErrorExtraccion("La página no contiene __NEXT_DATA__ (¿ha cambiado la web?)")
    try:
        datos = json.loads(coincidencia.group(1))
        api_data = datos["props"]["pageProps"]["apiData"]
        consultas = json.loads(api_data) if isinstance(api_data, str) else api_data
        for nombre, consulta in consultas:
            if nombre == CONSULTA_PRODUCTO:
                return consulta["res"]["products"]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ErrorExtraccion(f"Estructura de __NEXT_DATA__ inesperada: {error!r}") from error
    raise ErrorExtraccion(f"La página no contiene la consulta {CONSULTA_PRODUCTO}")


def _fecha_utc(marca_tiempo: int) -> date:
    return datetime.fromtimestamp(marca_tiempo, UTC).date()


def parsear_ficha(html: str, referencia: Referencia, fecha: date) -> CapturaPrecio:
    """Extrae el precio de una ficha de producto de Aldi.

    Args:
        html: página completa de la ficha.
        referencia: producto que se esperaba encontrar.
        fecha: día de la captura; el precio tiene que estar vigente ese día.

    Raises:
        ErrorExtraccion: la página no tiene el producto, no está disponible o el precio no
            está vigente en `fecha`.
    """
    candidatos = [
        p for p in _productos_de_la_pagina(html) if str(p.get("objectID")) == referencia.sku_externo
    ]
    if not candidatos:
        raise ErrorExtraccion(f"La página no contiene el producto {referencia.sku_externo}")
    try:
        producto = _ProductoAldi.model_validate(candidatos[0])
    except ValidationError as error:
        campos = ", ".join(".".join(map(str, e["loc"])) for e in error.errors())
        raise ErrorExtraccion(f"Faltan datos o no son válidos: {campos}") from error

    if not producto.is_available:
        raise ErrorExtraccion("El producto no está disponible")
    precio = producto.current_price
    # Las marcas de tiempo se comparan por día en UTC: puede haber unas horas de desfase con
    # la hora de España, pero basta para detectar un precio caducado o aún no vigente.
    if precio.valid_from is not None and fecha < _fecha_utc(precio.valid_from):
        raise ErrorExtraccion(f"El precio no está vigente hasta {_fecha_utc(precio.valid_from)}")
    if precio.valid_until is not None and fecha > _fecha_utc(precio.valid_until):
        raise ErrorExtraccion(f"El precio caducó el {_fecha_utc(precio.valid_until)}")

    try:
        precio_centimos = parsear_precio_centimos(precio.price_value)
    except ErrorNormalizacion as error:
        raise ErrorExtraccion(str(error)) from error

    marca = _SIMBOLOS_MARCA.sub("", producto.brand_name or "").strip() or None
    return CapturaPrecio(
        supermercado="aldi",
        producto=referencia.producto,
        sku_externo=producto.object_id,
        nombre_original=producto.name,
        marca=marca,
        formato=producto.sales_unit,
        precio_centimos=precio_centimos,
        fuente="html",
        fecha=fecha,
        url=referencia.url,
    )


# --- Adaptador ---------------------------------------------------------------


class AdaptadorAldi:
    """Descarga las fichas de Aldi indicadas y extrae su precio.

    Args:
        cliente: cliente HTTP (con pausas y reintentos).
        referencias: productos a consultar; cada uno con la URL de su ficha.
        fecha: día de la captura (hoy, por defecto).
        directorio_crudo: si se indica, guarda cada página descargada en
            `<directorio>/<AAAA-MM-DD>/aldi/<sku>.html` para poder volver a parsearla sin
            repetir la petición.
    """

    nombre = "aldi"

    def __init__(
        self,
        cliente: ClienteHttp,
        referencias: list[Referencia],
        fecha: date | None = None,
        directorio_crudo: Path | None = None,
    ) -> None:
        self.cliente = cliente
        self.referencias = referencias
        self.fecha = fecha or date.today()
        self.directorio_crudo = directorio_crudo

    def extraer(self) -> ResultadoExtraccion:
        resultado = ResultadoExtraccion()
        for referencia in self.referencias:
            origen = f"aldi:{referencia.sku_externo}"
            try:
                html = self.cliente.obtener_texto(self._validar_url(referencia))
                self._guardar_crudo(referencia, html)
                resultado.capturas.append(parsear_ficha(html, referencia, self.fecha))
            except (ErrorHttp, ErrorExtraccion) as error:
                logger.warning("No se pudo extraer %s: %s", origen, error)
                resultado.fallos.append(FalloExtraccion(origen, str(error)))
        return resultado

    @staticmethod
    def _validar_url(referencia: Referencia) -> str:
        # Evita pedir por error una URL de otro sitio desde el adaptador de Aldi.
        if not referencia.url:
            raise ErrorExtraccion("La referencia no tiene URL de ficha")
        partes = urlparse(referencia.url)
        if partes.scheme != "https" or partes.hostname != DOMINIO:
            raise ErrorExtraccion(f"URL fuera de {DOMINIO}: {referencia.url}")
        return referencia.url

    def _guardar_crudo(self, referencia: Referencia, html: str) -> None:
        if self.directorio_crudo is None:
            return
        carpeta = self.directorio_crudo / self.fecha.isoformat() / self.nombre
        carpeta.mkdir(parents=True, exist_ok=True)
        # El SKU viene de la configuración, pero se limpia por si acaso: es un nombre de fichero.
        nombre = re.sub(r"[^\w-]", "_", referencia.sku_externo)
        (carpeta / f"{nombre}.html").write_text(html, encoding="utf-8")
