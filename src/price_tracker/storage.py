"""Capa de almacenamiento en SQLite.

Principios:

* **Transacciones explícitas**: la conexión se abre en modo *autocommit*
  (`isolation_level=None`) y cada escritura agrupada va dentro de `transaccion()`, que hace
  `BEGIN` / `COMMIT` o `ROLLBACK` si algo falla. Así un lote de precios se guarda entero o
  no se guarda nada.
* **Idempotencia mediante UPSERT**: `INSERT ... ON CONFLICT (...) DO UPDATE` sobre las claves
  naturales (`supermercado + sku_externo` y `referencia + fecha`). Repetir una carga no
  duplica filas.
* **Integridad en la base de datos**: claves foráneas activas en cada conexión, y los CHECK y
  triggers de `sql/schema.sql` como última línea de defensa.
"""

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from price_tracker.models import EstadoEjecucion, ProductoTienda, RegistroPrecio

DIRECTORIO_SQL = Path(__file__).resolve().parents[2] / "sql"
"""Carpeta `sql/` en la raíz del repositorio (instalación en modo editable)."""


class ErrorAlmacenamiento(Exception):
    """Error de datos al guardar en la base de datos (p. ej. un código desconocido)."""


def conectar(ruta: str | Path = ":memory:") -> sqlite3.Connection:
    """Abre una conexión configurada con las opciones del proyecto.

    Args:
        ruta: fichero de la base de datos, o `":memory:"` para una base temporal en memoria.

    Returns:
        Conexión en modo autocommit, con claves foráneas activas y filas accesibles por nombre.
    """
    if ruta != ":memory:":
        Path(ruta).parent.mkdir(parents=True, exist_ok=True)
    conexion = sqlite3.connect(ruta, isolation_level=None)
    conexion.row_factory = sqlite3.Row
    conexion.execute("PRAGMA foreign_keys = ON")
    if ruta != ":memory:":
        # WAL permite leer mientras se escribe y es más robusto ante cortes.
        conexion.execute("PRAGMA journal_mode = WAL")
    return conexion


@contextmanager
def transaccion(conexion: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Ejecuta el bloque dentro de una transacción: o se confirma todo o nada.

    Ejemplo::

        with transaccion(conexion):
            conexion.execute(...)
            conexion.execute(...)
    """
    conexion.execute("BEGIN")
    try:
        yield conexion
    except BaseException:
        conexion.execute("ROLLBACK")
        raise
    else:
        conexion.execute("COMMIT")


def inicializar_bd(conexion: sqlite3.Connection, directorio_sql: Path = DIRECTORIO_SQL) -> None:
    """Crea el esquema y carga los datos maestros. Se puede ejecutar varias veces.

    `executescript` confirma por su cuenta cualquier transacción abierta, así que se
    llama fuera de `transaccion()`. Los scripts usan `IF NOT EXISTS` y UPSERT, por lo que
    son idempotentes.
    """
    for nombre in ("schema.sql", "seed.sql"):
        conexion.executescript((directorio_sql / nombre).read_text(encoding="utf-8"))


# --- Ejecuciones -------------------------------------------------------------


def _ahora_utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def iniciar_ejecucion(conexion: sqlite3.Connection) -> int:
    """Registra el comienzo de una ejecución del pipeline y devuelve su id."""
    fila = conexion.execute(
        "INSERT INTO ejecuciones (iniciada_en) VALUES (?) RETURNING id",
        (_ahora_utc(),),
    ).fetchone()
    return fila["id"]


def finalizar_ejecucion(
    conexion: sqlite3.Connection,
    ejecucion_id: int,
    estado: EstadoEjecucion,
    detalle: str | None = None,
) -> None:
    """Marca una ejecución como terminada con su estado final."""
    cursor = conexion.execute(
        "UPDATE ejecuciones SET finalizada_en = ?, estado = ?, detalle = ? WHERE id = ?",
        (_ahora_utc(), estado, detalle, ejecucion_id),
    )
    if cursor.rowcount == 0:
        raise ErrorAlmacenamiento(f"No existe la ejecución {ejecucion_id}")


# --- Productos y precios -----------------------------------------------------


def _buscar_id(conexion: sqlite3.Connection, tabla: str, columna: str, valor: str) -> int:
    """Devuelve el id de un dato maestro por su clave natural, o lanza un error claro."""
    # `tabla` y `columna` solo llegan desde este módulo, nunca desde datos externos.
    fila = conexion.execute(f"SELECT id FROM {tabla} WHERE {columna} = ?", (valor,)).fetchone()
    if fila is None:
        raise ErrorAlmacenamiento(f"No existe '{valor}' en {tabla}.{columna}")
    return fila["id"]


def guardar_producto_tienda(conexion: sqlite3.Connection, producto: ProductoTienda) -> int:
    """Inserta o actualiza una referencia de tienda y devuelve su id.

    La clave natural es `(supermercado, sku_externo)`: si ya existe, se actualizan sus datos
    descriptivos (nombre, formato, URL...) y se conserva el mismo id, de modo que el
    histórico de precios sigue ligado a ella.
    """
    supermercado_id = _buscar_id(conexion, "supermercados", "codigo", producto.supermercado)
    producto_id = _buscar_id(conexion, "productos", "slug", producto.producto)
    fila = conexion.execute(
        """
        INSERT INTO productos_tienda (
            producto_id, supermercado_id, sku_externo, nombre_original,
            marca, cantidad, unidad, url
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (supermercado_id, sku_externo) DO UPDATE SET
            producto_id     = excluded.producto_id,
            nombre_original = excluded.nombre_original,
            marca           = excluded.marca,
            cantidad        = excluded.cantidad,
            unidad          = excluded.unidad,
            url             = excluded.url,
            activo          = 1
        RETURNING id
        """,
        (
            producto_id,
            supermercado_id,
            producto.sku_externo,
            producto.nombre_original,
            producto.marca,
            producto.cantidad,
            producto.unidad,
            producto.url,
        ),
    ).fetchone()
    return fila["id"]


def guardar_precios(
    conexion: sqlite3.Connection,
    registros: Iterable[RegistroPrecio],
    ejecucion_id: int | None = None,
) -> int:
    """Guarda un lote de precios en una única transacción y devuelve cuántos se procesaron.

    Para cada registro hace UPSERT de su referencia de tienda y de su precio del día. Si el
    mismo día ya había un precio para esa referencia, se sustituye por el nuevo (la última
    captura del día manda). Si cualquier registro falla, no se guarda ninguno.

    En cada fila se copia el formato del envase (`cantidad`) de ese día, para que el
    histórico conserve los cambios de formato aunque `productos_tienda` guarde solo el actual.
    """
    procesados = 0
    with transaccion(conexion):
        for registro in registros:
            producto_tienda_id = guardar_producto_tienda(conexion, registro.producto_tienda)
            conexion.execute(
                """
                INSERT INTO historico_precios (
                    producto_tienda_id, ejecucion_id, fecha, cantidad, precio_centimos,
                    precio_ref_milesimas, en_oferta, fuente
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (producto_tienda_id, fecha) DO UPDATE SET
                    ejecucion_id         = excluded.ejecucion_id,
                    cantidad             = excluded.cantidad,
                    precio_centimos      = excluded.precio_centimos,
                    precio_ref_milesimas = excluded.precio_ref_milesimas,
                    en_oferta            = excluded.en_oferta,
                    fuente               = excluded.fuente
                """,
                (
                    producto_tienda_id,
                    ejecucion_id,
                    registro.fecha.isoformat(),
                    registro.producto_tienda.cantidad,
                    registro.precio_centimos,
                    registro.precio_ref_milesimas,
                    int(registro.en_oferta),
                    registro.fuente,
                ),
            )
            procesados += 1
    return procesados
