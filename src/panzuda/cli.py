"""Punto de entrada del comando ``panzuda``."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from rich.console import Console

from panzuda import __version__
from panzuda.config import MODOS_PERMISOS, ErrorConfig, cargar

EXIT_OK = 0
EXIT_CONFIG = 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="panzuda", description="Harness de agentes para la consola.")
    parser.add_argument("--model", help="modelo inicial con la forma perfil:modelo")
    parser.add_argument("--config", type=Path, help="ruta de config.toml (por defecto, la del usuario)")
    parser.add_argument(
        "--permisos", choices=MODOS_PERMISOS, help="modo de permisos inicial (por defecto, el de config.toml)"
    )
    parser.add_argument("--version", action="version", version=f"panzuda {__version__}")
    args = parser.parse_args(argv)

    error = Console(stderr=True)
    try:
        config = cargar(args.config)
    except ErrorConfig as e:
        error.print(f"[bold red]Error de configuración:[/] {e}", markup=True, highlight=False)
        return EXIT_CONFIG

    if args.permisos:
        config.permisos = args.permisos
        if args.permisos == "automatico":
            from panzuda.repl import AVISO_AUTOMATICO

            config.avisos.append(AVISO_AUTOMATICO)

    from panzuda.repl import Estado, bucle

    estado = Estado(config, Console())
    inicial = args.model or config.modelo_por_defecto
    if inicial:
        try:
            estado.elegir_modelo(inicial)
        except ErrorConfig as e:
            if args.model:
                error.print(f"[bold red]--model:[/] {e}", highlight=False)
                return EXIT_CONFIG
            config.avisos.append(str(e))
    try:
        return asyncio.run(bucle(estado))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
