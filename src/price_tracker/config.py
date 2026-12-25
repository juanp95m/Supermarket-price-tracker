"""Carga y valida `config/products.yaml`: qué productos se siguen y dónde mirar su precio.

El YAML lo edita una persona, así que se valida entero al cargarlo (con pydantic) y los
errores dicen qué producto y qué campo fallan. El resto del programa solo ve objetos ya
validados: `Catalogo`, con `Referencia` listas para pasar a cada adaptador.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from price_tracker.adapters.base import Referencia
from price_tracker.models import Unidad

RUTA_POR_DEFECTO = Path(__file__).resolve().parents[2] / "config" / "products.yaml"
SUPERMERCADOS = ("mercadona", "aldi", "lidl")
"""Cadenas conocidas (las mismas que en sql/seed.sql)."""

MANUAL = "manual"
_PATRON_SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_PATRON_ALMACEN = r"^[a-z]{3}\d{1,2}$"


class ErrorConfiguracion(Exception):
    """El fichero de configuración no existe o no es válido."""


# --- Esquema del YAML --------------------------------------------------------


class _ModeloYaml(BaseModel):
    # extra="forbid": una errata en un nombre de campo ("skus:") falla en vez de ignorarse.
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class _ReferenciaYaml(_ModeloYaml):
    sku: str = Field(min_length=1)
    url: str | None = None


class _ProductoYaml(_ModeloYaml):
    slug: str = Field(pattern=_PATRON_SLUG)
    nombre: str = Field(min_length=1)
    unidad: Unidad
    tiendas: dict[str, _ReferenciaYaml | Literal["manual"]]

    @field_validator("tiendas")
    @classmethod
    def _tiendas_validas(cls, tiendas: dict) -> dict:
        desconocidas = sorted(set(tiendas) - set(SUPERMERCADOS))
        if desconocidas:
            raise ValueError(
                f"supermercados desconocidos: {', '.join(desconocidas)} "
                f"(válidos: {', '.join(SUPERMERCADOS)})"
            )
        mercadona = tiendas.get("mercadona")
        if isinstance(mercadona, _ReferenciaYaml) and not mercadona.sku.isdigit():
            raise ValueError(f"el sku de mercadona debe ser numérico, no {mercadona.sku!r}")
        aldi = tiendas.get("aldi")
        if isinstance(aldi, _ReferenciaYaml) and not aldi.url:
            raise ValueError("aldi necesita la url de la ficha")
        return tiendas


class _MercadonaYaml(_ModeloYaml):
    almacen: str = Field(pattern=_PATRON_ALMACEN)


class _CatalogoYaml(_ModeloYaml):
    mercadona: _MercadonaYaml
    productos: list[_ProductoYaml] = Field(min_length=1)

    @model_validator(mode="after")
    def _slugs_unicos(self) -> "_CatalogoYaml":
        slugs = [p.slug for p in self.productos]
        repetidos = sorted({s for s in slugs if slugs.count(s) > 1})
        if repetidos:
            raise ValueError(f"productos repetidos: {', '.join(repetidos)}")
        return self


# --- Objetos que usa el resto del programa -----------------------------------


@dataclass(frozen=True)
class ProductoCanonico:
    """Producto que se compara entre cadenas y dónde se obtiene su precio en cada una."""

    slug: str
    nombre: str
    unidad: Unidad
    referencias: Mapping[str, Referencia]
    """Cadenas que se consultan online → referencia para su adaptador."""
    manuales: frozenset[str]
    """Cadenas cuyo precio se apunta a mano en el CSV."""


@dataclass(frozen=True)
class Catalogo:
    almacen_mercadona: str
    productos: tuple[ProductoCanonico, ...]

    def referencias(self, supermercado: str) -> list[Referencia]:
        """Referencias de una cadena para su adaptador, en el orden del YAML."""
        return [
            p.referencias[supermercado] for p in self.productos if supermercado in p.referencias
        ]

    def manuales(self) -> list[tuple[str, str]]:
        """Pares (supermercado, producto) que se esperan en el CSV manual."""
        return [(s, p.slug) for p in self.productos for s in SUPERMERCADOS if s in p.manuales]

    def unidad(self, slug: str) -> Unidad:
        """Unidad de referencia de un producto, para `normalize.normalizar`."""
        for producto in self.productos:
            if producto.slug == slug:
                return producto.unidad
        raise KeyError(slug)


def _describir_error(error: ValidationError, datos: object) -> str:
    lineas = []
    for e in error.errors():
        ruta = list(e["loc"])
        # "productos.2.tiendas" → "productos[huevos].tiendas": más fácil de encontrar.
        if len(ruta) > 1 and ruta[0] == "productos" and isinstance(ruta[1], int):
            try:
                ruta[1] = f"[{datos['productos'][ruta[1]]['slug']}]"  # type: ignore[index]
            except (KeyError, IndexError, TypeError):
                ruta[1] = f"[{ruta[1]}]"
        texto = ".".join(map(str, ruta)).replace(".[", "[")
        lineas.append(f"{texto}: {e['msg']}")
    return "; ".join(lineas)


def cargar_catalogo(
    ruta: Path = RUTA_POR_DEFECTO, entorno: Mapping[str, str] | None = None
) -> Catalogo:
    """Lee y valida el catálogo.

    Args:
        ruta: fichero YAML.
        entorno: variables de entorno (por defecto, `os.environ`). `MERCADONA_WAREHOUSE`,
            si tiene valor, sustituye al almacén del YAML.

    Raises:
        ErrorConfiguracion: el fichero no existe, no es YAML o no cumple el esquema.
    """
    entorno = os.environ if entorno is None else entorno
    try:
        datos = yaml.safe_load(ruta.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ErrorConfiguracion(f"No existe el fichero de configuración {ruta}") from error
    except yaml.YAMLError as error:
        raise ErrorConfiguracion(f"{ruta.name} no es un YAML válido: {error}") from error
    try:
        catalogo = _CatalogoYaml.model_validate(datos)
    except ValidationError as error:
        raise ErrorConfiguracion(f"{ruta.name}: {_describir_error(error, datos)}") from error

    almacen = (entorno.get("MERCADONA_WAREHOUSE") or "").strip() or catalogo.mercadona.almacen
    if not re.fullmatch(_PATRON_ALMACEN, almacen):
        raise ErrorConfiguracion(f"MERCADONA_WAREHOUSE no válido: {almacen!r}")

    productos = tuple(
        ProductoCanonico(
            slug=p.slug,
            nombre=p.nombre,
            unidad=p.unidad,
            referencias={
                s: Referencia(producto=p.slug, sku_externo=r.sku, url=r.url)
                for s, r in p.tiendas.items()
                if isinstance(r, _ReferenciaYaml)
            },
            manuales=frozenset(s for s, r in p.tiendas.items() if r == MANUAL),
        )
        for p in catalogo.productos
    )
    return Catalogo(almacen_mercadona=almacen, productos=productos)
