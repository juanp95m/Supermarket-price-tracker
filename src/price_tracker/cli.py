"""Punto de entrada de la línea de comandos `price-tracker`.

Por ahora solo muestra la ayuda y la versión. Los subcomandos (`init-db`, `run`, `report`)
se añadirán en las próximas fases.
"""

import argparse

from price_tracker import __version__


def construir_parser() -> argparse.ArgumentParser:
    """Crea el parser de argumentos de la CLI."""
    parser = argparse.ArgumentParser(
        prog="price-tracker",
        description="Histórico de precios por kg/L/ud en Mercadona, Lidl y Aldi.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Ejecuta la CLI y devuelve el código de salida."""
    parser = construir_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
