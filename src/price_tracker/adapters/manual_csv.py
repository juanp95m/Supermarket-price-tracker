"""Adaptador de capturas manuales en CSV (Lidl y los productos que no están online).

Formato del fichero (ver `data/manual/plantilla_precios.csv`):

* Separador `;` y coma decimal ("1,29"), como guarda los CSV el Excel en español.
* Codificación UTF-8, con o sin BOM (Excel lo añade al guardar como "CSV UTF-8").
* Una fila por producto, supermercado y día. Las filas que empiezan por `#` son comentarios
  y las vacías se ignoran.

| Columna           | Obligatoria | Ejemplo                    |
|-------------------|-------------|----------------------------|
| `fecha`           | sí          | 2026-11-20 o 20/11/2026    |
| `supermercado`    | sí          | lidl                       |
| `producto`        | sí          | leche-semidesnatada        |
| `sku_externo`     | no          | código del ticket; si falta, `manual-<producto>` |
| `nombre_original` | sí          | Leche semidesnatada        |
| `marca`           | no          | Milbona                    |
| `formato`         | sí          | 1 l, Pack 6 x 1 L, 12 ud   |
| `precio`          | sí          | 0,89                       |
| `precio_ref`      | no          | 0,89 (el €/kg, €/l o €/ud de la etiqueta) |
| `en_oferta`       | no          | sí / no (vacío = no)       |
| `url`             | no          |                            |

Una fila con errores no detiene la lectura: se apunta como fallo con su número de línea y
se sigue con las demás.
"""

import csv
from datetime import date, datetime
from pathlib import Path

from pydantic import ValidationError

from price_tracker.adapters.base import (
    ErrorExtraccion,
    FalloExtraccion,
    ResultadoExtraccion,
)
from price_tracker.models import CapturaPrecio
from price_tracker.normalize import (
    ErrorNormalizacion,
    parsear_precio_centimos,
    parsear_precio_ref_milesimas,
)

SEPARADOR = ";"
COLUMNAS = (
    "fecha",
    "supermercado",
    "producto",
    "sku_externo",
    "nombre_original",
    "marca",
    "formato",
    "precio",
    "precio_ref",
    "en_oferta",
    "url",
)
OBLIGATORIAS = frozenset(
    {"fecha", "supermercado", "producto", "nombre_original", "formato", "precio"}
)

_SI = frozenset({"si", "sí", "s", "1", "true", "x"})
_NO = frozenset({"", "no", "n", "0", "false"})


def _parsear_fecha(texto: str) -> date:
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ErrorExtraccion(f"Fecha no válida {texto!r}: usa AAAA-MM-DD o DD/MM/AAAA")


def _parsear_si_no(texto: str) -> bool:
    valor = texto.casefold()
    if valor in _SI:
        return True
    if valor in _NO:
        return False
    raise ErrorExtraccion(f"en_oferta debe ser 'sí' o 'no', no {texto!r}")


def parsear_fila(fila: dict[str, str]) -> CapturaPrecio:
    """Convierte una fila del CSV (ya con los espacios recortados) en una captura.

    Raises:
        ErrorExtraccion: falta un dato obligatorio o alguno no es válido.
    """
    vacias = sorted(c for c in OBLIGATORIAS if not fila.get(c))
    if vacias:
        raise ErrorExtraccion(f"Faltan datos obligatorios: {', '.join(vacias)}")
    try:
        precio_ref = fila.get("precio_ref")
        return CapturaPrecio(
            supermercado=fila["supermercado"],
            producto=fila["producto"],
            sku_externo=fila.get("sku_externo") or f"manual-{fila['producto'].lower()}",
            nombre_original=fila["nombre_original"],
            marca=fila.get("marca") or None,
            formato=fila["formato"],
            precio_centimos=parsear_precio_centimos(fila["precio"]),
            precio_ref_declarado_milesimas=(
                parsear_precio_ref_milesimas(precio_ref) if precio_ref else None
            ),
            en_oferta=_parsear_si_no(fila.get("en_oferta", "")),
            fuente="manual",
            fecha=_parsear_fecha(fila["fecha"]),
            url=fila.get("url") or None,
        )
    except ErrorNormalizacion as error:
        raise ErrorExtraccion(str(error)) from error
    except ValidationError as error:
        detalle = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        raise ErrorExtraccion(detalle) from error


class AdaptadorCsvManual:
    """Lee un CSV de precios apuntados a mano.

    Args:
        ruta: fichero CSV (normalmente `data/manual/precios.csv`).
    """

    nombre = "manual_csv"

    def __init__(self, ruta: Path) -> None:
        self.ruta = ruta

    def extraer(self) -> ResultadoExtraccion:
        resultado = ResultadoExtraccion()
        try:
            with self.ruta.open(encoding="utf-8-sig", newline="") as fichero:
                lector = csv.reader(fichero, delimiter=SEPARADOR)
                cabecera = self._leer_cabecera(next(lector, None))
                for valores in lector:
                    self._procesar(lector.line_num, cabecera, valores, resultado)
        except FileNotFoundError:
            resultado.fallos.append(FalloExtraccion(str(self.ruta), "El fichero no existe"))
        except ErrorExtraccion as error:  # cabecera no válida: no se puede leer nada
            resultado.fallos.append(FalloExtraccion(f"{self.ruta.name}:1", str(error)))
        return resultado

    @staticmethod
    def _leer_cabecera(valores: list[str] | None) -> list[str]:
        if not valores:
            raise ErrorExtraccion("El fichero está vacío")
        cabecera = [v.strip().casefold() for v in valores]
        if len(cabecera) == 1 and "," in cabecera[0]:
            raise ErrorExtraccion(f"El separador debe ser '{SEPARADOR}', no ','")
        desconocidas = sorted(set(cabecera) - set(COLUMNAS))
        if desconocidas:
            raise ErrorExtraccion(f"Columnas desconocidas: {', '.join(desconocidas)}")
        faltan = sorted(OBLIGATORIAS - set(cabecera))
        if faltan:
            raise ErrorExtraccion(f"Faltan columnas obligatorias: {', '.join(faltan)}")
        return cabecera

    def _procesar(
        self, linea: int, cabecera: list[str], valores: list[str], resultado: ResultadoExtraccion
    ) -> None:
        if not any(v.strip() for v in valores) or valores[0].lstrip().startswith("#"):
            return
        origen = f"{self.ruta.name}:{linea}"
        if len(valores) > len(cabecera):
            resultado.fallos.append(
                FalloExtraccion(
                    origen, f"Tiene {len(valores)} columnas y la cabecera {len(cabecera)}"
                )
            )
            return
        fila = {columna: valor.strip() for columna, valor in zip(cabecera, valores, strict=False)}
        try:
            resultado.capturas.append(parsear_fila(fila))
        except ErrorExtraccion as error:
            resultado.fallos.append(FalloExtraccion(origen, str(error)))
