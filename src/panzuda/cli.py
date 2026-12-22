"""Punto de entrada del comando ``panzuda``."""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console
from rich.markup import escape

from panzuda import __version__
from panzuda.config import MODOS_PERMISOS, ErrorConfig, cargar

if TYPE_CHECKING:
    from panzuda.repl import Estado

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
    parser.add_argument("--alcance", type=Path, metavar="RUTA", help="archivo de alcance de las pruebas de seguridad")
    parser.add_argument(
        "--privacidad",
        choices=("abierta", "propia", "local"),
        help="nivel del modo privado; nunca baja del que fijen config.toml o .panzuda/privacidad.toml",
    )
    parser.add_argument("--sin-sesion", action="store_true", help="no guarda la sesión en disco")
    parser.add_argument("--timeout", type=float, metavar="S", help="con -p: tiempo máximo del turno en segundos")
    parser.add_argument(
        "--plan", action="store_true", help="con -p: modo plan (solo lee y devuelve un plan; no cambia nada)"
    )
    parser.add_argument("--version", action="version", version=f"panzuda {__version__}")
    args = parser.parse_args(argv)

    error = Console(stderr=True, emoji=False)
    if args.timeout is not None and (args.tarea is None or not math.isfinite(args.timeout) or args.timeout <= 0):
        error.print("[bold red]--timeout:[/] solo con -p y mayor que 0.", highlight=False)
        return EXIT_CONFIG
    if args.plan and args.tarea is None:
        error.print("[bold red]--plan:[/] --plan solo funciona con -p.", highlight=False)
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
    try:
        estado = Estado(config, consola, confirmar=confirmar, guardar_sesion=not args.sin_sesion)
    except ErrorConfig as e:  # p. ej. .panzuda/privacidad.toml inválido: falla cerrado (F9 §2.3)
        error.print(f"[bold red]Error de configuración:[/] {escape(str(e))}", highlight=False)
        return EXIT_CONFIG
    if args.privacidad:
        aviso = config.privacidad.iniciar(args.privacidad)
        if aviso:
            config.avisos.append(aviso)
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
    estado.avisar_hooks()  # --privacidad o --resume pueden haber subido el nivel (F12.1 §2.1)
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
    codigo = _cargar_alcance(estado, args.alcance or config.alcance, tarea is not None, error)
    if codigo is not None:
        estado.cerrar_sesion()
        return codigo
    if config.privacidad.nivel != "abierta":
        config.avisos.append(f"Modo privado: {config.privacidad.nivel} (por {config.privacidad.origen_nivel})")
    if estado.perfil:  # ya hay modelo (--model o --resume): el aviso de modelo_por_defecto sobra
        config.avisos[:] = [a for a in config.avisos if not a.startswith("No hay modelo_por_defecto")]

    if tarea is not None:
        from panzuda.no_interactivo import ejecutar_sincrono
        from panzuda.repl import visible

        for aviso in config.avisos:  # pueden traer texto del archivo de sesión (raiz): se hace visible
            error.print(f"[yellow]Aviso:[/] {escape(visible(aviso))}", highlight=False)
        estado.modo_plan = args.plan  # F11 §2.2: la restricción la aplica registro_activo()
        return ejecutar_sincrono(estado, tarea, args.timeout)
    try:
        return asyncio.run(bucle(estado))
    except KeyboardInterrupt:
        return 130
    finally:
        estado.cerrar_sesion()


def _cargar_alcance(estado: Estado, ruta: Path | None, no_interactivo: bool, error: Console) -> int | None:
    """--alcance o 'alcance' de la config (F8 §2.8). Devuelve un código de salida si hay que terminar."""
    if ruta is None:
        return None
    from panzuda.alcance import ErrorAlcance
    from panzuda.repl import mostrar_carga_alcance

    try:
        alcance, situacion = estado.preparar_alcance(ruta)
    except ErrorAlcance as e:
        error.print(f"[bold red]Alcance:[/] {escape(str(e))}", highlight=False)
        return EXIT_CONFIG
    if mostrar_carga_alcance(estado, alcance, situacion):
        estado.activar_alcance(alcance)
    elif no_interactivo:
        error.print(
            "[bold red]Alcance:[/] el archivo de alcance cambió desde la última carga aceptada; "
            "cárgalo una vez en modo interactivo para aceptarlo.",
            highlight=False,
        )
        return EXIT_CONFIG
    else:
        estado.alcance_pendiente = alcance  # bucle() pregunta antes de leer órdenes
    return None


if __name__ == "__main__":
    sys.exit(main())
