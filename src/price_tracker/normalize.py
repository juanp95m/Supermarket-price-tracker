"""Normalización: de los formatos de cada supermercado a precios comparables.

Cada cadena describe sus envases a su manera ("Pack 6 x 1 L", "Bandeja aprox. 500 g",
"1 l unidad", "12 uds", "75 cl") y da los importes como texto ("1,29 €") o como número
(0.83). Este módulo lo convierte todo a:

* una **cantidad** expresada en la unidad de referencia (kg, l o ud),
* un **precio del envase** en céntimos,
* un **precio de referencia** (€/kg, €/l o €/ud) en milésimas de euro.

Todos los cálculos usan `Decimal` para que sean exactos y para redondear "a la mitad hacia
arriba", como en una etiqueta de precio. `round()` de Python redondea a par (12,5 → 12).
"""

import logging
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from price_tracker.models import CapturaPrecio, ProductoTienda, RegistroPrecio, Unidad

logger = logging.getLogger(__name__)

TOLERANCIA_PRECIO_REF = Decimal("0.02")
"""Desviación relativa máxima (2 %) entre nuestro precio de referencia y el de la tienda."""

MARGEN_REDONDEO_MILESIMAS = 5
"""Diferencia absoluta que se acepta siempre: las tiendas redondean su precio de referencia
al céntimo (±5 milésimas). Sin este margen, en productos baratos por unidad el redondeo
pasaría del 2 % y daría falsas alarmas (p. ej. 4,8 cts/ud mostrado como 0,05 €/ud)."""


class ErrorNormalizacion(ValueError):
    """Un formato o un importe no se puede interpretar sin ambigüedad."""


@dataclass(frozen=True)
class Formato:
    """Contenido de un envase expresado en su unidad de referencia.

    Attributes:
        cantidad: contenido total (un pack de 6 x 1 L → 6).
        unidad: unidad de referencia: 'kg', 'l' o 'ud'.
        aproximado: el envase es de peso variable ("aprox. 500 g"). En ese caso el precio
            de referencia fiable es el que publica la tienda, no el que se calcula.
    """

    cantidad: Decimal
    unidad: Unidad
    aproximado: bool = False


# --- Formatos de envase ------------------------------------------------------

# Cada forma de escribir una unidad → (unidad de referencia, factor de conversión).
_UNIDADES: dict[str, tuple[Unidad, Decimal]] = {
    **dict.fromkeys(["kg", "kgs", "kilo", "kilos", "kilogramo", "kilogramos"], ("kg", Decimal(1))),
    **dict.fromkeys(["g", "gr", "grs", "gramo", "gramos"], ("kg", Decimal("0.001"))),
    **dict.fromkeys(["l", "lt", "lts", "litro", "litros"], ("l", Decimal(1))),
    **dict.fromkeys(["cl", "centilitros"], ("l", Decimal("0.01"))),
    **dict.fromkeys(["ml", "mililitros"], ("l", Decimal("0.001"))),
    **dict.fromkeys(["ud", "uds", "u", "unidad", "unidades", "huevos"], ("ud", Decimal(1))),
}

# Las formas largas van primero para que "kg" no se lea como "k" + "g", ni "uds" como "u".
_ALTERNATIVAS = "|".join(sorted(map(re.escape, _UNIDADES), key=len, reverse=True))
_NUMERO = r"\d+(?:[.,]\d+)*"

# "500 g", "1,25 kg", "6 x 1 l", "6x1l", "500 g x 2". La cantidad no puede empezar en medio
# de una palabra o de otro número, ni la unidad continuar en una palabra ("1 litro" sí,
# "1 lote" no).
_PATRON_CANTIDAD = re.compile(
    rf"(?<![\w.,])(?:(?P<antes>\d+)\s*x\s*)?"
    rf"(?P<numero>{_NUMERO})\s*(?P<unidad>{_ALTERNATIVAS})(?!\w)"
    rf"(?:\s*x\s*(?P<despues>\d+)(?![\w.,]))?"
)
# "Pack 6 bricks de 1 L", "pack de 4": el número de envases cuando no hay "6 x ...".
# No vale si al número le sigue una unidad ("Pack 500 g" es la cantidad, no 500 envases).
_PATRON_PACK = re.compile(
    rf"\bpack\s*(?:de\s*)?(?P<n>\d+)(?![\d.,])(?!\s*(?:{_ALTERNATIVAS})(?!\w))"
)
_PATRON_APROX = re.compile(r"\baprox")
_MILES = re.compile(r"\d{1,3}(?:\.\d{3})+")


def _numero_a_decimal(texto: str, factor: Decimal) -> Decimal:
    """Convierte '1,25', '1.25' o '1.000' en Decimal.

    El punto es ambiguo: en "1.000 g" separa miles y en "1.5 l" es decimal. Se toma como
    separador de miles solo en unidades pequeñas (g, ml, cl), donde nadie escribe decimales
    con tres cifras. "1.250 kg" se lee como 1,25 kg.
    """
    if factor < 1 and _MILES.fullmatch(texto):
        return Decimal(texto.replace(".", ""))
    if texto.count(",") + texto.count(".") > 1:
        raise ErrorNormalizacion(f"Número ambiguo en el formato: {texto!r}")
    return Decimal(texto.replace(",", "."))


def _sin_ceros_sobrantes(cantidad: Decimal) -> Decimal:
    """0.500 → 0.5 y 1.000 → 1, sin pasar a notación científica (100 → 100, no 1E+2)."""
    normalizada = cantidad.normalize()
    if normalizada.as_tuple().exponent > 0:
        return normalizada.quantize(Decimal(1))
    return normalizada


def parsear_formato(texto: str, unidad_esperada: Unidad | None = None) -> Formato:
    """Interpreta la descripción de un envase y la pasa a su unidad de referencia.

    Ejemplos::

        parsear_formato("Pack 6 x 1 L")          # Formato(cantidad=6, unidad='l')
        parsear_formato("Bandeja aprox. 500 g")  # Formato(0.500, 'kg', aproximado=True)
        parsear_formato("Docena")                # Formato(12, 'ud')

    Args:
        texto: descripción del formato tal como la publica la tienda.
        unidad_esperada: si se indica, se exige que el formato esté en esa unidad (la
            unidad de referencia del producto canónico). Evita, por ejemplo, guardar unos
            huevos medidos en gramos.

    Raises:
        ErrorNormalizacion: no hay cantidad reconocible, hay varias distintas, la cantidad
            es cero o la unidad no es la esperada.
    """
    normalizado = texto.casefold().replace("×", "x").strip()
    aproximado = bool(_PATRON_APROX.search(normalizado))

    encontrados: set[tuple[Decimal, Unidad]] = set()
    for m in _PATRON_CANTIDAD.finditer(normalizado):
        unidad, factor = _UNIDADES[m["unidad"]]
        envases = int(m["antes"] or m["despues"] or 1)
        if envases == 1 and (pack := _PATRON_PACK.search(normalizado)):
            envases = int(pack["n"])
        cantidad = _numero_a_decimal(m["numero"], factor) * factor * envases
        encontrados.add((_sin_ceros_sobrantes(cantidad), unidad))

    if not encontrados:
        if re.search(r"\bmedia\s+docena\b", normalizado):
            encontrados.add((Decimal(6), "ud"))
        elif re.search(r"\bdocena\b", normalizado):
            encontrados.add((Decimal(12), "ud"))
        else:
            raise ErrorNormalizacion(f"No se reconoce ninguna cantidad en {texto!r}")
    if len(encontrados) > 1:
        raise ErrorNormalizacion(f"Formato ambiguo, hay varias cantidades en {texto!r}")

    ((cantidad, unidad),) = encontrados
    if cantidad <= 0:
        raise ErrorNormalizacion(f"La cantidad debe ser mayor que cero en {texto!r}")
    if unidad_esperada is not None and unidad != unidad_esperada:
        raise ErrorNormalizacion(
            f"El formato {texto!r} está en '{unidad}', pero el producto se compara en "
            f"'{unidad_esperada}'"
        )
    return Formato(cantidad=cantidad, unidad=unidad, aproximado=aproximado)


# --- Importes ----------------------------------------------------------------

Importe = str | int | float | Decimal
"""Importe en euros: texto ("1,29 €", "7,98 €/kg") o número (0.83, como en un JSON)."""

_SUFIJO_UNIDAD = re.compile(r"/\s*[a-z]+\.?$")


def _importe_a_euros(valor: Importe) -> Decimal:
    if isinstance(valor, bool):  # bool es subclase de int: True no es un precio
        raise ErrorNormalizacion(f"Importe no válido: {valor!r}")
    if isinstance(valor, int | float | Decimal):
        # str() evita arrastrar el error binario del float: Decimal(0.83) = 0.8299999...
        texto = str(valor)
    else:
        texto = valor.casefold().replace("€", "").replace("eur", "").strip()
        texto = _SUFIJO_UNIDAD.sub("", texto).strip().replace(" ", "")
        if "," in texto:
            # Formato español: el punto separa miles y la coma, decimales ("1.299,50").
            texto = texto.replace(".", "").replace(",", ".")
    try:
        euros = Decimal(texto)
    except InvalidOperation:
        raise ErrorNormalizacion(f"Importe no válido: {valor!r}") from None
    if not euros.is_finite() or euros <= 0:
        raise ErrorNormalizacion(f"El importe debe ser un número positivo: {valor!r}")
    return euros


def _a_entero_exacto(euros: Decimal, escala: int, valor: Importe, nombre: str) -> int:
    resultado = euros * escala
    if resultado != resultado.to_integral_value():
        raise ErrorNormalizacion(f"{nombre} con demasiados decimales: {valor!r}")
    return int(resultado)


def parsear_precio_centimos(valor: Importe) -> int:
    """Precio del envase en céntimos: "1,29 €" → 129, 0.83 → 83, "12" → 1200.

    Se rechazan los importes con más de dos decimales en vez de redondearlos en silencio:
    un precio de envase así indica que el dato no es lo que creemos.
    """
    return _a_entero_exacto(_importe_a_euros(valor), 100, valor, "Precio")


def parsear_precio_ref_milesimas(valor: Importe) -> int:
    """Precio de referencia publicado por la tienda en milésimas: "7,98 €/kg" → 7980."""
    return _a_entero_exacto(_importe_a_euros(valor), 1000, valor, "Precio de referencia")


# --- Precio de referencia ----------------------------------------------------


def calcular_precio_ref_milesimas(precio_centimos: int, cantidad: Decimal) -> int:
    """Precio por kg, l o ud en milésimas de euro, redondeado a la mitad hacia arriba.

    Ejemplos: 0,83 € por 1 l → 830; 2,39 € por 12 huevos → 199 (19,92 cts/ud).
    """
    if precio_centimos <= 0 or cantidad <= 0:
        raise ErrorNormalizacion("El precio y la cantidad deben ser mayores que cero")
    milesimas = (Decimal(precio_centimos) * 10 / cantidad).quantize(
        Decimal(1), rounding=ROUND_HALF_UP
    )
    if milesimas <= 0:
        raise ErrorNormalizacion(
            f"Precio de referencia inferior a una milésima: {precio_centimos} cts / {cantidad}"
        )
    return int(milesimas)


def resolver_precio_ref_milesimas(
    precio_centimos: int,
    cantidad: Decimal,
    declarado_milesimas: int | None = None,
    *,
    referencia: str = "",
    tolerancia: Decimal = TOLERANCIA_PRECIO_REF,
) -> int:
    """Decide qué precio de referencia se guarda y lo contrasta con el de la tienda.

    * Si la tienda no publica precio de referencia, se usa el calculado.
    * Si lo publica, **se guarda siempre el de la tienda** (es el oficial, y en productos de
      peso variable es el único correcto). Si se aleja del calculado más de `tolerancia` y
      más del margen de redondeo, se emite una advertencia: puede que el formato esté mal
      interpretado o que la tienda haya cambiado el envase.

    Args:
        precio_centimos: precio del envase.
        cantidad: contenido del envase en su unidad de referencia.
        declarado_milesimas: precio de referencia publicado por la tienda, si lo hay.
        referencia: identificador para el log, p. ej. "aldi:80500".
        tolerancia: desviación relativa aceptada (2 % por defecto).
    """
    calculado = calcular_precio_ref_milesimas(precio_centimos, cantidad)
    if declarado_milesimas is None:
        return calculado
    if declarado_milesimas <= 0:
        raise ErrorNormalizacion(f"Precio de referencia declarado no válido: {declarado_milesimas}")

    diferencia = abs(calculado - declarado_milesimas)
    desviacion = Decimal(diferencia) / declarado_milesimas
    if diferencia > MARGEN_REDONDEO_MILESIMAS and desviacion > tolerancia:
        logger.warning(
            "Precio de referencia de %s: la tienda declara %d milésimas y el cálculo da %d "
            "(%.1f %% de diferencia). Se conserva el de la tienda.",
            referencia or "referencia desconocida",
            declarado_milesimas,
            calculado,
            desviacion * 100,
        )
    return declarado_milesimas


# --- De captura a registro ---------------------------------------------------


def normalizar(captura: CapturaPrecio, unidad_referencia: Unidad) -> RegistroPrecio:
    """Convierte lo que observó un adaptador en un registro listo para guardar.

    Args:
        captura: datos tal como los dio la fuente.
        unidad_referencia: unidad en la que se compara el producto canónico (de la tabla
            `productos`). El formato del envase tiene que estar en esa unidad.

    Raises:
        ErrorNormalizacion: el formato no se entiende o no encaja con la unidad del producto.
    """
    formato = parsear_formato(captura.formato, unidad_esperada=unidad_referencia)
    precio_ref = resolver_precio_ref_milesimas(
        captura.precio_centimos,
        formato.cantidad,
        captura.precio_ref_declarado_milesimas,
        referencia=f"{captura.supermercado}:{captura.sku_externo}",
    )
    producto_tienda = ProductoTienda(
        supermercado=captura.supermercado,
        producto=captura.producto,
        sku_externo=captura.sku_externo,
        nombre_original=captura.nombre_original,
        marca=captura.marca,
        cantidad=float(formato.cantidad),
        unidad=formato.unidad,
        url=captura.url,
    )
    return RegistroPrecio(
        producto_tienda=producto_tienda,
        fecha=captura.fecha,
        precio_centimos=captura.precio_centimos,
        precio_ref_milesimas=precio_ref,
        en_oferta=captura.en_oferta,
        fuente=captura.fuente,
    )
