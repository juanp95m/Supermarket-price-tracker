"""Modelos de dominio validados con pydantic.

Son el "contrato" entre etapas:

    adaptador ──► CapturaPrecio ──► normalize.normalizar() ──► RegistroPrecio ──► storage

Si un dato no cumple las reglas, falla aquí, antes de llegar a la base de datos. Los modelos
del JSON propio de cada cadena viven en su adaptador, porque solo él los conoce.
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Unidad = Literal["kg", "l", "ud"]
"""Unidad de referencia para comparar precios: €/kg, €/l o €/ud."""

Fuente = Literal["api", "html", "manual"]
"""Origen del dato de precio."""

EstadoEjecucion = Literal["en_curso", "ok", "parcial", "error"]
"""Estados posibles de una ejecución del pipeline."""


class _ModeloInmutable(BaseModel):
    """Base común: modelos inmutables que rechazan campos desconocidos."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class ProductoTienda(_ModeloInmutable):
    """Referencia concreta de un producto canónico en una cadena.

    `cantidad` y `unidad` describen el envase completo: un pack de 6 bricks de 1 L
    es `cantidad=6, unidad="l"`; una docena de huevos es `cantidad=12, unidad="ud"`.
    """

    supermercado: str = Field(min_length=1, description="Código del supermercado, p. ej. 'aldi'.")
    producto: str = Field(min_length=1, description="Slug del producto canónico.")
    sku_externo: str = Field(min_length=1, description="Identificador en la web de la cadena.")
    nombre_original: str = Field(min_length=1)
    marca: str | None = None
    cantidad: float = Field(gt=0)
    unidad: Unidad
    url: str | None = None

    @field_validator("supermercado", "producto")
    @classmethod
    def _en_minusculas(cls, valor: str) -> str:
        return valor.lower()


class CapturaPrecio(_ModeloInmutable):
    """Lo que un adaptador observa en su fuente, todavía sin normalizar.

    El formato se guarda tal como lo escribe la tienda ("Pack 6 x 1 L"): interpretarlo es
    trabajo de la normalización, que además comprueba que encaja con la unidad del producto.
    Los importes ya van en enteros porque cada fuente los da a su manera y el adaptador
    sabe cómo leerlos (con `normalize.parsear_precio_centimos`).
    """

    supermercado: str = Field(min_length=1)
    producto: str = Field(min_length=1, description="Slug del producto canónico.")
    sku_externo: str = Field(min_length=1)
    nombre_original: str = Field(min_length=1)
    marca: str | None = None
    formato: str = Field(min_length=1, description="Formato tal como lo publica la tienda.")
    precio_centimos: int = Field(gt=0)
    precio_ref_declarado_milesimas: int | None = Field(
        default=None, gt=0, description="Precio por kg/l/ud que publica la tienda, si lo hay."
    )
    en_oferta: bool = False
    fuente: Fuente
    fecha: date
    url: str | None = None

    @field_validator("supermercado", "producto")
    @classmethod
    def _en_minusculas(cls, valor: str) -> str:
        return valor.lower()


class RegistroPrecio(_ModeloInmutable):
    """Precio observado de una referencia en una fecha, ya normalizado.

    El precio de referencia va en milésimas de euro y no en céntimos: en productos por
    unidad (huevos) el redondeo a céntimos borra diferencias reales entre cadenas. El formato
    del envase de ese día se toma de `producto_tienda.cantidad`.
    """

    producto_tienda: ProductoTienda
    fecha: date
    precio_centimos: int = Field(gt=0, description="Precio del envase en céntimos.")
    precio_ref_milesimas: int = Field(
        gt=0, description="Precio por kg, l o ud en milésimas de euro (7,98 €/kg → 7980)."
    )
    en_oferta: bool = False
    fuente: Fuente
