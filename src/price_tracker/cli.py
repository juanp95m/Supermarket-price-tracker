"""Punto de entrada de la línea de comandos `price-tracker`.

Subcomandos:

* `init-db`: crea la base de datos con `sql/schema.sql` y `sql/seed.sql` (idempotente).
* `run`: ejecuta el pipeline (catálogo → adaptadores → normalización → SQLite) y muestra
  un resumen. Con `--fuentes` se puede limitar a algunas fuentes, p. ej. solo el CSV manual.
* `report`: muestra las consultas de análisis de `sql/queries/` (solo lectura), como tablas
  o en CSV.

Códigos de salida: 0 si todo va bien o la ejecución termina 'parcial'; 1 si la ejecución
termina en 'error', la configuración no es válida o no hay base de datos para el informe.

Las rutas por defecto salen del `.env` (ver `.env.example`) y son relativas a la carpeta
desde la que se ejecuta el comando.
"""

import argparse
import logging
import os
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from price_tracker import __version__
from price_tracker.config import RUTA_POR_DEFECTO, ErrorConfiguracion, cargar_catalogo
from price_tracker.http import ClienteHttp
from price_tracker.pipeline import FUENTES, ResumenEjecucion, crear_adaptadores, ejecutar
from price_tracker.report import NOMBRES, ErrorInforme, generar_informe
from price_tracker.storage import conectar, inicializar_bd

BD_POR_DEFECTO = "data/prices.db"
CSV_POR_DEFECTO = Path("data/manual/precios.csv")
CRUDO_POR_DEFECTO = Path("data/raw")


def _ruta_bd(argumento: str | None) -> Path:
    return Path(argumento or os.environ.get("PRICE_TRACKER_DB") or BD_POR_DEFECTO)


def _lista_fuentes(texto: str) -> list[str]:
    fuentes = [f.strip() for f in texto.split(",") if f.strip()]
    desconocidas = sorted(set(fuentes) - set(FUENTES))
    if not fuentes or desconocidas:
        raise argparse.ArgumentTypeError(
            f"usa una lista separada por comas de: {', '.join(FUENTES)}"
        )
    return fuentes


def construir_parser() -> argparse.ArgumentParser:
    """Crea el parser de argumentos de la CLI."""
    parser = argparse.ArgumentParser(
        prog="price-tracker",
        description="Histórico de precios por kg/L/ud en Mercadona, Lidl y Aldi.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="muestra los logs")
    subcomandos = parser.add_subparsers(dest="comando", metavar="COMANDO")

    opciones_bd = argparse.ArgumentParser(add_help=False)
    opciones_bd.add_argument(
        "--db", help=f"base de datos SQLite (por defecto $PRICE_TRACKER_DB o {BD_POR_DEFECTO})"
    )

    subcomandos.add_parser(
        "init-db", parents=[opciones_bd], help="crea la base de datos y carga los datos maestros"
    )

    run = subcomandos.add_parser(
        "run", parents=[opciones_bd], help="captura los precios del día y los guarda"
    )
    run.add_argument(
        "--fuentes",
        type=_lista_fuentes,
        default=list(FUENTES),
        help=f"fuentes a consultar, separadas por comas (por defecto: {','.join(FUENTES)})",
    )
    run.add_argument(
        "--config", type=Path, default=RUTA_POR_DEFECTO, help="catálogo de productos (YAML)"
    )
    run.add_argument(
        "--csv", type=Path, default=CSV_POR_DEFECTO, help="CSV de precios apuntados a mano"
    )
    run.add_argument(
        "--raw",
        type=Path,
        default=CRUDO_POR_DEFECTO,
        help="carpeta donde guardar las respuestas originales",
    )

    report = subcomandos.add_parser(
        "report", parents=[opciones_bd], help="muestra las comparativas de precios guardados"
    )
    report.add_argument(
        "--consulta",
        action="append",
        choices=NOMBRES,
        help="consulta a mostrar (se puede repetir; por defecto, todas)",
    )
    report.add_argument(
        "--formato",
        choices=("texto", "csv"),
        default="texto",
        help="tablas para la terminal o CSV con ';' y coma decimal (por defecto: texto)",
    )
    return parser


# --- Subcomandos -------------------------------------------------------------


def _init_db(args: argparse.Namespace) -> int:
    ruta = _ruta_bd(args.db)
    conexion = conectar(ruta)
    try:
        inicializar_bd(conexion)
    finally:
        conexion.close()
    print(f"Base de datos lista en {ruta}")
    return 0


def _imprimir_resumen(resumen: ResumenEjecucion, fecha: date) -> None:
    print(f"Ejecución #{resumen.ejecucion_id} ({fecha.isoformat()}): {resumen.estado.upper()}")
    detalle = ", ".join(f"{s} {n}" for s, n in sorted(resumen.guardados.items()))
    print(f"  Guardados: {resumen.total_guardados}" + (f" ({detalle})" if detalle else ""))
    print(f"  Fallos: {len(resumen.fallos)}")
    for fallo in resumen.fallos:
        print(f"    - {fallo.origen}: {fallo.motivo}")
    print(f"  Avisos: {len(resumen.avisos)}")
    for aviso in resumen.avisos:
        print(f"    - {aviso}")


def _run(args: argparse.Namespace) -> int:
    try:
        catalogo = cargar_catalogo(args.config)
    except ErrorConfiguracion as error:
        print(f"Error de configuración: {error}", file=sys.stderr)
        return 1

    fecha = date.today()
    conexion = conectar(_ruta_bd(args.db))
    try:
        inicializar_bd(conexion)  # idempotente: así `run` funciona aunque no se hiciera init-db
        with ClienteHttp.desde_entorno() as cliente:
            adaptadores, avisos = crear_adaptadores(
                catalogo,
                cliente,
                fuentes=args.fuentes,
                ruta_csv=args.csv,
                directorio_crudo=args.raw,
                fecha=fecha,
            )
            resumen = ejecutar(conexion, adaptadores, avisos)
    finally:
        conexion.close()

    _imprimir_resumen(resumen, fecha)
    return 1 if resumen.estado == "error" else 0


def _report(args: argparse.Namespace) -> int:
    try:
        generar_informe(_ruta_bd(args.db), sys.stdout, args.consulta, args.formato)
    except ErrorInforme as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Ejecuta la CLI y devuelve el código de salida."""
    load_dotenv()
    parser = construir_parser()
    args = parser.parse_args(argv)
    # Sin --verbose solo se ven los errores: los avisos y fallos ya salen en el resumen.
    consola = logging.StreamHandler()
    consola.setLevel(logging.INFO if args.verbose else logging.ERROR)
    consola.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[consola], force=True)
    if args.comando == "init-db":
        return _init_db(args)
    if args.comando == "run":
        return _run(args)
    if args.comando == "report":
        return _report(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
