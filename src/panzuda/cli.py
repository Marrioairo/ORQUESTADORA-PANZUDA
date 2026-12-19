"""Punto de entrada del comando ``panzuda``."""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from pathlib import Path

from rich.console import Console
from rich.markup import escape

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
    parser.add_argument("-p", dest="tarea", metavar="TAREA", help='modo no interactivo: una tarea ("-" = stdin)')
    parser.add_argument(
        "--resume", nargs="?", const="", metavar="ID", help="reanuda la sesión ID o la más reciente de este directorio"
    )
    parser.add_argument("--sin-sesion", action="store_true", help="no guarda la sesión en disco")
    parser.add_argument("--timeout", type=float, metavar="S", help="con -p: tiempo máximo del turno en segundos")
    parser.add_argument("--version", action="version", version=f"panzuda {__version__}")
    args = parser.parse_args(argv)

    error = Console(stderr=True, emoji=False)
    if args.timeout is not None and (args.tarea is None or not math.isfinite(args.timeout) or args.timeout <= 0):
        error.print("[bold red]--timeout:[/] solo con -p y mayor que 0.", highlight=False)
        return EXIT_CONFIG
    if args.sin_sesion and args.resume is not None:
        error.print("[bold red]--resume[/] y [bold red]--sin-sesion[/] no se pueden combinar.", highlight=False)
        return EXIT_CONFIG
    tarea: str | None = None
    if args.tarea is not None:
        from panzuda.no_interactivo import leer_tarea

        try:
            tarea = leer_tarea(args.tarea, sys.stdin)
        except KeyboardInterrupt:
            return 130
        except (ValueError, OSError, UnicodeDecodeError) as e:
            error.print(f"[bold red]-p:[/] {escape(str(e))}", highlight=False)
            return EXIT_CONFIG

    try:
        config = cargar(args.config)
    except ErrorConfig as e:
        error.print(f"[bold red]Error de configuración:[/] {e}", markup=True, highlight=False)
        return EXIT_CONFIG

    if args.permisos:
        config.permisos = args.permisos  # el aviso de automatico lo añade Estado

    from panzuda import sesiones
    from panzuda.repl import Estado, bucle

    # En -p todo lo que no es el texto final va a stderr; ":x:" del modelo no debe pintarse como un emoji.
    consola = error if tarea is not None else Console(emoji=False)
    confirmar = None
    if tarea is not None:
        from panzuda.no_interactivo import denegar_siempre

        confirmar = denegar_siempre
    estado = Estado(config, consola, confirmar=confirmar, guardar_sesion=not args.sin_sesion)
    if args.resume is not None:
        try:
            if args.resume:
                ruta = sesiones.ruta_de(args.resume)
            else:
                ruta = sesiones.mas_reciente(estado.confinamiento.raiz)
                if ruta is None:
                    raise sesiones.ErrorSesion("no hay ninguna sesión guardada para este directorio")
            avisos = estado.reanudar(sesiones.leer(ruta))
        except sesiones.ErrorSesion as e:
            error.print(f"[bold red]--resume:[/] {escape(str(e))}", highlight=False)
            return EXIT_CONFIG
        config.avisos.extend(avisos)
    inicial = args.model or (None if args.resume is not None and estado.perfil else config.modelo_por_defecto)
    if inicial:
        try:
            estado.elegir_modelo(inicial)
        except ErrorConfig as e:
            if args.model:
                error.print(f"[bold red]--model:[/] {escape(str(e))}", highlight=False)
                estado.cerrar_sesion()
                return EXIT_CONFIG
            config.avisos.append(str(e))
    if estado.perfil:  # ya hay modelo (--model o --resume): el aviso de modelo_por_defecto sobra
        config.avisos[:] = [a for a in config.avisos if not a.startswith("No hay modelo_por_defecto")]

    if tarea is not None:
        from panzuda.no_interactivo import ejecutar_sincrono
        from panzuda.repl import visible

        for aviso in config.avisos:  # pueden traer texto del archivo de sesión (raiz): se hace visible
            error.print(f"[yellow]Aviso:[/] {escape(visible(aviso))}", highlight=False)
        return ejecutar_sincrono(estado, tarea, args.timeout)
    try:
        return asyncio.run(bucle(estado))
    except KeyboardInterrupt:
        return 130
    finally:
        estado.cerrar_sesion()


if __name__ == "__main__":
    sys.exit(main())
