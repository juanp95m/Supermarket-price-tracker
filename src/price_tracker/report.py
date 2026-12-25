"""Informes: ejecuta las consultas de `sql/queries/` y las muestra como tablas o CSV.

Las consultas viven en ficheros `.sql` para poder lanzarlas también a mano con `sqlite3`;
este módulo solo las ejecuta (con la base de datos abierta en **solo lectura**) y da formato
al resultado, sin dependencias nuevas.

El formato de cada columna sale de su nombre:

* `*_pct`                   → porcentaje con signo y un decimal ("+2,4 %").
* `eur_unidad*`, `*_eur_unidad` → €/kg, €/l o €/ud con tres decimales ("0,254").
* `*_eur`                   → euros con dos decimales ("4,98").

Los decimales van con coma, como en el resto del proyecto. En CSV el separador es `;` (el
que espera el Excel en español) y los porcentajes van sin signo ni "%".
"""

import csv
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

from price_tracker.storage import DIRECTORIO_SQL

DIRECTORIO_CONSULTAS = DIRECTORIO_SQL / "queries"

Formato = Literal["texto", "csv"]


class ErrorInforme(Exception):
    """No se puede generar el informe (p. ej. no existe la base de datos)."""


@dataclass(frozen=True)
class Consulta:
    nombre: str
    """Nombre para `price-tracker report --consulta`."""
    titulo: str
    fichero: str


CONSULTAS: tuple[Consulta, ...] = (
    Consulta("ultimos", "Últimos precios", "ultimos_precios.sql"),
    Consulta("mas-barato", "Cadena más barata por producto", "mas_barato_por_producto.sql"),
    Consulta("cesta", "Cesta básica por cadena", "cesta_por_cadena.sql"),
    Consulta("evolucion", "Evolución de precios", "evolucion_precios.sql"),
)
NOMBRES = tuple(c.nombre for c in CONSULTAS)


@dataclass(frozen=True)
class Resultado:
    consulta: Consulta
    columnas: tuple[str, ...]
    filas: tuple[tuple, ...]


# --- Acceso a datos ----------------------------------------------------------


def abrir_solo_lectura(ruta: Path) -> sqlite3.Connection:
    """Abre la base de datos sin permiso de escritura: un informe nunca la modifica.

    Raises:
        ErrorInforme: el fichero no existe (`mode=ro` no lo crearía, pero el error de SQLite
            no explica qué hacer).
    """
    if not ruta.is_file():
        raise ErrorInforme(
            f"No existe la base de datos {ruta}: créala con `price-tracker init-db` "
            "y captura precios con `price-tracker run`"
        )
    return sqlite3.connect(f"{ruta.resolve().as_uri()}?mode=ro", uri=True)


def ejecutar_consulta(
    conexion: sqlite3.Connection,
    consulta: Consulta,
    directorio: Path = DIRECTORIO_CONSULTAS,
) -> Resultado:
    cursor = conexion.execute((directorio / consulta.fichero).read_text(encoding="utf-8"))
    columnas = tuple(d[0] for d in cursor.description)
    return Resultado(consulta, columnas, tuple(tuple(fila) for fila in cursor.fetchall()))


def seleccionar(nombres: Sequence[str] | None = None) -> list[Consulta]:
    """Consultas pedidas, en el orden del informe; todas si no se pide ninguna."""
    if not nombres:
        return list(CONSULTAS)
    desconocidas = sorted(set(nombres) - set(NOMBRES))
    if desconocidas:
        raise ErrorInforme(f"Consultas desconocidas: {', '.join(desconocidas)}")
    return [c for c in CONSULTAS if c.nombre in nombres]


# --- Formato -----------------------------------------------------------------


def _decimales(columna: str) -> int | None:
    if columna.endswith("_pct"):
        return 1
    if columna.startswith("eur_unidad") or columna.endswith("_eur_unidad"):
        return 3
    if columna.endswith("_eur"):
        return 2
    return None


def formatear_valor(columna: str, valor: object, formato: Formato = "texto") -> str:
    """Texto de una celda según el nombre de su columna (ver docstring del módulo)."""
    if valor is None:
        return ""
    if isinstance(valor, bool) or not isinstance(valor, int | float):
        return str(valor)
    decimales = _decimales(columna)
    if decimales is None:
        texto = str(valor)
    elif columna.endswith("_pct") and formato == "texto":
        texto = f"{valor:+.{decimales}f} %"
    else:
        texto = f"{valor:.{decimales}f}"
    return texto.replace(".", ",")


def _es_numerica(resultado: Resultado, indice: int) -> bool:
    valores = [fila[indice] for fila in resultado.filas if fila[indice] is not None]
    return bool(valores) and all(isinstance(v, int | float) for v in valores)


def tabla_texto(resultado: Resultado) -> str:
    """Tabla alineada para la terminal: números a la derecha, texto a la izquierda."""
    titulo = resultado.consulta.titulo
    lineas = [titulo, "=" * len(titulo)]
    if not resultado.filas:
        return "\n".join([*lineas, "(sin datos)"])

    cabecera = [c.replace("_", " ") for c in resultado.columnas]
    celdas = [
        [formatear_valor(c, v) for c, v in zip(resultado.columnas, fila, strict=True)]
        for fila in resultado.filas
    ]
    anchos = [max(len(x) for x in columna) for columna in zip(cabecera, *celdas, strict=True)]
    derecha = [_es_numerica(resultado, i) for i in range(len(cabecera))]

    def linea(valores: Sequence[str]) -> str:
        partes = (
            v.rjust(ancho) if a_la_derecha else v.ljust(ancho)
            for v, ancho, a_la_derecha in zip(valores, anchos, derecha, strict=True)
        )
        return "  ".join(partes).rstrip()

    lineas += [linea(cabecera), "  ".join("-" * a for a in anchos)]
    lineas += [linea(fila) for fila in celdas]
    return "\n".join(lineas)


def escribir_csv(resultado: Resultado, salida: TextIO) -> None:
    escritor = csv.writer(salida, delimiter=";", lineterminator="\n")
    escritor.writerow(resultado.columnas)
    for fila in resultado.filas:
        escritor.writerow(
            formatear_valor(c, v, "csv") for c, v in zip(resultado.columnas, fila, strict=True)
        )


# --- Informe completo --------------------------------------------------------


def generar_informe(
    ruta_bd: Path,
    salida: TextIO,
    nombres: Sequence[str] | None = None,
    formato: Formato = "texto",
) -> None:
    """Ejecuta las consultas pedidas y escribe el informe en `salida`.

    En CSV, cada consulta va precedida de una línea `# <título>` para separarlas; con una
    sola consulta (`--consulta`) el resultado es un CSV limpio, sin esa línea.

    Raises:
        ErrorInforme: no existe la base de datos o se pide una consulta desconocida.
    """
    consultas = seleccionar(nombres)
    conexion = abrir_solo_lectura(ruta_bd)
    try:
        resultados = [ejecutar_consulta(conexion, c) for c in consultas]
    finally:
        conexion.close()

    for i, resultado in enumerate(resultados):
        if formato == "csv":
            if len(resultados) > 1:
                salida.write(("\n" if i else "") + f"# {resultado.consulta.titulo}\n")
            escribir_csv(resultado, salida)
        else:
            salida.write(("\n\n" if i else "") + tabla_texto(resultado) + "\n")
