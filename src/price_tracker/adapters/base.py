"""Contrato común de los adaptadores de extracción.

Un adaptador sabe leer **una** fuente (la web de Aldi, un CSV manual...) y devuelve lo que
encuentra como `CapturaPrecio`, sin normalizar ni guardar nada. Así el resto del pipeline no
cambia aunque una cadena cambie su web o pasemos de scraping a CSV.

Los fallos de un producto concreto no detienen la extracción: se apuntan en el resultado y
la ejecución termina como "parcial". Un producto que no se puede leer un día no debería
impedir guardar el resto.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from price_tracker.models import CapturaPrecio, EstadoEjecucion


class ErrorExtraccion(Exception):
    """La respuesta de la fuente no tiene la forma esperada (la web ha cambiado, falta el
    precio...)."""


@dataclass(frozen=True)
class Referencia:
    """Qué producto de una cadena hay que consultar y a qué producto canónico corresponde.

    Attributes:
        producto: slug del producto canónico (p. ej. 'leche-semidesnatada').
        sku_externo: identificador del producto en la web de la cadena.
        url: ficha del producto, si la fuente la necesita.
    """

    producto: str
    sku_externo: str
    url: str | None = None


@dataclass(frozen=True)
class FalloExtraccion:
    """Un producto o una fila que no se pudo extraer, y por qué."""

    origen: str  # "aldi:80500", "precios.csv:7"...
    motivo: str


@dataclass
class ResultadoExtraccion:
    """Lo que devuelve un adaptador: las capturas válidas y los fallos, por separado."""

    capturas: list[CapturaPrecio] = field(default_factory=list)
    fallos: list[FalloExtraccion] = field(default_factory=list)

    @property
    def estado(self) -> EstadoEjecucion:
        """Estado de la ejecución según el resultado: 'ok', 'parcial' o 'error'."""
        if not self.fallos:
            return "ok"
        return "parcial" if self.capturas else "error"


class AdaptadorSupermercado(Protocol):
    """Interfaz que cumplen todos los adaptadores.

    Es un `Protocol` y no una clase base abstracta: un adaptador no tiene que heredar de
    nada, basta con que tenga estos miembros. Cada adaptador recibe su configuración en el
    constructor (referencias y cliente HTTP, ruta del CSV...), porque cada fuente necesita
    cosas distintas; lo común es solo cómo se le piden los datos.
    """

    nombre: str
    """Nombre de la fuente para logs y ficheros crudos: 'aldi', 'manual_csv'..."""

    def extraer(self) -> ResultadoExtraccion:
        """Consulta la fuente y devuelve las capturas y los fallos."""
        ...


def resumen_fallos(fallos: Sequence[FalloExtraccion]) -> str | None:
    """Texto para el campo `detalle` de la tabla `ejecuciones`, o None si no hubo fallos."""
    if not fallos:
        return None
    return "\n".join(f"{fallo.origen}: {fallo.motivo}" for fallo in fallos)
