"""Orquestación de una ejecución: catálogo → adaptadores → normalización → SQLite.

    catálogo ──► adaptadores ──► CapturaPrecio ──► filtro + normalizar() ──► guardar_precios
                    │                                   │
                    └──────────── fallos ◄──────────────┘          (tabla `ejecuciones`)

Reglas:

* **Un fallo no tumba el lote.** Lo que falla en un producto (descarga, parseo, formato,
  supermercado o producto desconocido) se apunta como fallo y el resto se guarda.
* **El lote se guarda en una transacción.** Las capturas se filtran *antes* de guardar
  contra los datos maestros de la base de datos, para que una fila mala no haga ROLLBACK de
  todas las buenas.
* **Cada ejecución queda registrada** en `ejecuciones` con su estado ('ok', 'parcial' o
  'error') y, en `detalle`, los fallos y avisos.
* **Idempotente**: repetir el mismo día sustituye los precios del día (UPSERT en storage).
"""

import logging
import sqlite3
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from price_tracker.adapters.aldi import AdaptadorAldi
from price_tracker.adapters.base import (
    MARCA_FALLO,
    AdaptadorSupermercado,
    FalloExtraccion,
    ResultadoExtraccion,
)
from price_tracker.adapters.manual_csv import AdaptadorCsvManual
from price_tracker.adapters.mercadona import AdaptadorMercadona
from price_tracker.config import Catalogo
from price_tracker.http import ClienteHttp
from price_tracker.models import CapturaPrecio, EstadoEjecucion, RegistroPrecio, Unidad
from price_tracker.normalize import ErrorNormalizacion, normalizar
from price_tracker.storage import finalizar_ejecucion, guardar_precios, iniciar_ejecucion

logger = logging.getLogger(__name__)

FUENTES = ("mercadona", "aldi", "manual")
"""Fuentes que se pueden activar en una ejecución (`price-tracker run --fuentes`)."""


@dataclass
class ResumenEjecucion:
    """Resultado de `ejecutar`, para mostrarlo en la CLI."""

    ejecucion_id: int
    estado: EstadoEjecucion
    guardados: Counter[str] = field(default_factory=Counter)
    """Precios guardados por supermercado."""
    fallos: list[FalloExtraccion] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    @property
    def total_guardados(self) -> int:
        return sum(self.guardados.values())


# --- Avisos ------------------------------------------------------------------


class _RecolectorAvisos(logging.Handler):
    """Guarda las advertencias del paquete durante una ejecución (p. ej. un precio de
    referencia de la tienda que no cuadra con el calculado)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.avisos: list[str] = []

    def emit(self, registro: logging.LogRecord) -> None:
        if not getattr(registro, MARCA_FALLO, False):  # esos ya cuentan como fallo
            self.avisos.append(registro.getMessage())


@contextmanager
def _recoger_avisos() -> Iterator[list[str]]:
    recolector = _RecolectorAvisos()
    raiz = logging.getLogger("price_tracker")
    nivel_anterior = raiz.level
    # Si el logging global está en ERROR, las advertencias se descartarían antes de llegar
    # al recolector. Mostrarlas o no en consola lo deciden los handlers de quien llama.
    if raiz.getEffectiveLevel() > logging.WARNING:
        raiz.setLevel(logging.WARNING)
    raiz.addHandler(recolector)
    try:
        yield recolector.avisos
    finally:
        raiz.removeHandler(recolector)
        raiz.setLevel(nivel_anterior)


# --- Adaptadores -------------------------------------------------------------


def crear_adaptadores(
    catalogo: Catalogo,
    cliente: ClienteHttp,
    *,
    fuentes: Sequence[str] = FUENTES,
    ruta_csv: Path | None = None,
    directorio_crudo: Path | None = None,
    fecha: date | None = None,
) -> tuple[list[AdaptadorSupermercado], list[str]]:
    """Crea los adaptadores de las fuentes pedidas con las referencias del catálogo.

    Returns:
        Los adaptadores y los avisos de configuración (p. ej. que no hay CSV manual: no es un
        fallo, solo que ese día no se ha apuntado nada a mano).
    """
    desconocidas = sorted(set(fuentes) - set(FUENTES))
    if desconocidas:
        raise ValueError(f"Fuentes desconocidas: {', '.join(desconocidas)}")
    adaptadores: list[AdaptadorSupermercado] = []
    avisos: list[str] = []
    if "mercadona" in fuentes and (referencias := catalogo.referencias("mercadona")):
        adaptadores.append(
            AdaptadorMercadona(
                cliente,
                referencias,
                almacen=catalogo.almacen_mercadona,
                fecha=fecha,
                directorio_crudo=directorio_crudo,
            )
        )
    if "aldi" in fuentes and (referencias := catalogo.referencias("aldi")):
        adaptadores.append(
            AdaptadorAldi(cliente, referencias, fecha=fecha, directorio_crudo=directorio_crudo)
        )
    if "manual" in fuentes:
        if ruta_csv is not None and ruta_csv.is_file():
            adaptadores.append(AdaptadorCsvManual(ruta_csv))
        else:
            avisos.append(f"No hay CSV manual en {ruta_csv}: no se importan precios a mano")
    return adaptadores, avisos


# --- Filtro y normalización --------------------------------------------------


def _datos_maestros(conexion: sqlite3.Connection) -> tuple[set[str], dict[str, Unidad]]:
    supermercados = {fila[0] for fila in conexion.execute("SELECT codigo FROM supermercados")}
    productos = dict(conexion.execute("SELECT slug, unidad_referencia FROM productos").fetchall())
    return supermercados, productos


def _origen(captura: CapturaPrecio) -> str:
    return f"{captura.supermercado}:{captura.sku_externo}"


def preparar_registros(
    capturas: Sequence[CapturaPrecio],
    supermercados: set[str],
    unidades: dict[str, Unidad],
) -> tuple[list[RegistroPrecio], list[FalloExtraccion]]:
    """Normaliza las capturas y aparta las que no se podrían guardar.

    Se descartan (como fallo, con su motivo) las de un supermercado o producto que no está
    en la base de datos y las cuyo formato no se entiende o no encaja con la unidad del
    producto.
    """
    registros: list[RegistroPrecio] = []
    fallos: list[FalloExtraccion] = []
    for captura in capturas:
        if captura.supermercado not in supermercados:
            motivo = f"Supermercado desconocido '{captura.supermercado}'"
        elif captura.producto not in unidades:
            motivo = f"Producto desconocido '{captura.producto}'"
        else:
            try:
                registros.append(normalizar(captura, unidades[captura.producto]))
                continue
            except ErrorNormalizacion as error:
                motivo = str(error)
        fallos.append(FalloExtraccion(_origen(captura), motivo))
    return registros, fallos


# --- Ejecución ---------------------------------------------------------------


def _estado(guardados: int, fallos: int) -> EstadoEjecucion:
    if not fallos:
        return "ok"
    return "parcial" if guardados else "error"


def _detalle(fallos: Sequence[FalloExtraccion], avisos: Sequence[str]) -> str | None:
    lineas = [f"FALLO {f.origen}: {f.motivo}" for f in fallos]
    lineas += [f"AVISO {aviso}" for aviso in avisos]
    return "\n".join(lineas) or None


def _extraer(adaptador: AdaptadorSupermercado) -> ResultadoExtraccion:
    try:
        return adaptador.extraer()
    except Exception as error:  # un adaptador roto no debe impedir que corran los demás
        logger.exception("El adaptador %s ha fallado", adaptador.nombre)
        return ResultadoExtraccion(
            fallos=[FalloExtraccion(adaptador.nombre, f"Error inesperado: {error!r}")]
        )


def ejecutar(
    conexion: sqlite3.Connection,
    adaptadores: Sequence[AdaptadorSupermercado],
    avisos_previos: Sequence[str] = (),
) -> ResumenEjecucion:
    """Ejecuta los adaptadores, normaliza y guarda, registrando la ejecución.

    La base de datos tiene que estar inicializada (`storage.inicializar_bd`).

    Raises:
        Exception: cualquier error que no sea de un producto concreto (p. ej. al guardar el
            lote). La ejecución queda registrada como 'error' antes de propagarlo.
    """
    ejecucion_id = iniciar_ejecucion(conexion)
    resumen = ResumenEjecucion(ejecucion_id=ejecucion_id, estado="en_curso")
    resumen.avisos.extend(avisos_previos)
    try:
        with _recoger_avisos() as avisos:
            capturas: list[CapturaPrecio] = []
            for adaptador in adaptadores:
                resultado = _extraer(adaptador)
                capturas.extend(resultado.capturas)
                resumen.fallos.extend(resultado.fallos)

            registros, descartes = preparar_registros(capturas, *_datos_maestros(conexion))
            resumen.fallos.extend(descartes)
            guardar_precios(conexion, registros, ejecucion_id=ejecucion_id)
        resumen.avisos.extend(avisos)
        resumen.guardados.update(r.producto_tienda.supermercado for r in registros)
    except BaseException as error:
        resumen.estado = "error"
        detalle = _detalle(resumen.fallos, resumen.avisos)
        motivo = f"FALLO la ejecución se interrumpió: {error!r}"
        finalizar_ejecucion(conexion, ejecucion_id, "error", f"{motivo}\n{detalle or ''}".strip())
        raise

    resumen.estado = _estado(resumen.total_guardados, len(resumen.fallos))
    finalizar_ejecucion(
        conexion, ejecucion_id, resumen.estado, _detalle(resumen.fallos, resumen.avisos)
    )
    return resumen
