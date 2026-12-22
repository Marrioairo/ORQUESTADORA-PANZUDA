"""Comandos /permisos, /privacidad, /alcance, /evidencias, /hallazgos e /informe (F11.0, desde repl.py)."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from pathlib import Path

from rich.markup import escape

from panzuda import informe, repl
from panzuda.alcance import ErrorAlcance
from panzuda.config import MODOS_PERMISOS, ErrorConfig
from panzuda.privacidad import DESCRIPCION, NIVELES, clase_perfil, rango
from panzuda.seguridad import host_de
from panzuda.subagentes import roles


async def cmd_permisos(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if not args:
        for linea in estado.politica.describir():
            c.print(f"  {escape(repl.visible(estado.redactor(linea)))}")  # claves de sesión con argumentos MCP
        return
    modo = args[0].lower()
    if len(args) != 1 or modo not in MODOS_PERMISOS:
        c.print(f"Uso: /permisos [{' | '.join(MODOS_PERMISOS)}]")
        return
    if modo == "automatico" and estado.politica.modo != "automatico":
        c.print(f"[bold yellow]Aviso:[/] {escape(repl.AVISO_AUTOMATICO)}")
        if estado.preguntar is None:
            c.print("No hay consola interactiva para confirmarlo; el modo no cambia.")
            return
        try:
            respuesta = await estado.preguntar("¿Pasar a automatico? [s/N] ")
        except (KeyboardInterrupt, EOFError):
            respuesta = ""
        if respuesta.strip().lower() not in ("s", "si", "sí", "y", "yes"):
            c.print(f"El modo sigue siendo {escape(estado.politica.modo)}.")
            return
    estado.politica.cambiar_modo(modo)
    c.print(f"Modo de permisos: [bold]{escape(modo)}[/].")


async def cmd_privacidad(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    privacidad = estado.config.privacidad
    if len(args) > 1 or (args and args[0].lower() not in NIVELES):
        c.print(escape(f"Uso: /privacidad [{' | '.join(NIVELES)}]"))
        return
    if args:
        anterior = privacidad.nivel
        aviso = privacidad.fijar(args[0].lower())  # ErrorPrivacidad (ErrorConfig) si baja del suelo
        c.print(f"Modo privado: [bold]{privacidad.nivel}[/].")
        if aviso:
            c.print(f"[yellow]Aviso:[/] {escape(aviso)}")
        if rango(privacidad.nivel) > rango(anterior):
            for texto in await estado.aplicar_nivel():
                c.print(f"[yellow]Aviso:[/] {escape(texto)}")
        return
    c.print(
        f"Modo privado: [bold]{privacidad.nivel}[/] · suelo {privacidad.suelo} "
        f"({repl._seguro(estado.redactor, privacidad.origen)})"
    )

    def fila(que: str, clase: str | None, detalle: str = "") -> None:
        if clase is None:
            c.print(f"  {escape(que)}: sin URL")
            return
        marca = "permitido" if privacidad.permite(clase) else "[red]bloqueado[/]"
        c.print(f"  {escape(que)}: {DESCRIPCION[clase]}{escape(detalle)} · {marca}")

    for nombre, perfil in sorted(estado.config.perfiles.items()):
        try:
            url = perfil.resolver_url(estado.urls.get(nombre))
        except ErrorConfig:
            fila(f"perfil {nombre}", None)
            continue
        host = host_de(url) or "?"
        fila(f"perfil {nombre}", clase_perfil(perfil, url), f" ({host})")
    for rol in roles(estado.config).values():
        if rol.externo:
            fila(f"agente externo {rol.nombre}", rol.ubicacion)
    for nombre, decl in estado.config.mcp.items():
        fila(f"MCP {nombre}", decl.ubicacion)
    for hook in estado.config.hooks:
        fila(f"hook {hook.nombre}", hook.ubicacion)


async def cmd_alcance(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if not args:
        alcance = estado.politica.alcance
        if alcance is None:
            c.print("No hay alcance cargado: las herramientas de red están denegadas. Usa /alcance cargar <ruta>.")
        else:
            repl._resumen_alcance(estado, alcance)
        return
    if args[0] == "quitar" and len(args) == 1:
        estado.quitar_alcance()
        c.print("Alcance quitado: las herramientas de red quedan denegadas.")
        return
    if args[0] != "cargar" or len(args) != 2:
        c.print("Uso: /alcance | /alcance cargar <ruta> | /alcance quitar")
        return
    try:
        alcance, situacion = estado.preparar_alcance(Path(args[1]))
    except ErrorAlcance as e:
        repl.mostrar_error(c, estado.redactor, f"alcance: {e}")
        return
    if not await repl.confirmar_alcance(estado, alcance, situacion):
        c.print("Alcance no cargado.")
        return
    estado.activar_alcance(alcance)


def cmd_evidencias(estado: repl.Estado) -> None:
    c = estado.consola
    ev = estado.politica.evidencias
    if ev is None:
        c.print("No hay alcance cargado, así que no hay registro de evidencias.")
        return
    if not ev.ruta.exists():
        c.print(f"Registro: {escape(str(ev.ruta))} (todavía sin líneas)")
        return
    try:
        lineas = [x for x in ev.ruta.read_bytes().split(b"\n") if x]
    except OSError as e:
        c.print(f"[red]No se puede leer {escape(str(ev.ruta))}:[/] {escape(e.strerror or str(e))}")
        return
    c.print(f"Registro: {escape(str(ev.ruta))} ({len(lineas)} líneas)")
    errores = ev.comprobar()
    if not errores:
        c.print("[green]Cadena verificada: sin errores.[/]")
    for error in errores:
        c.print(f"  [red]✗[/] {escape(error)}")


def _directorio_alcance(estado: repl.Estado) -> Path | None:
    ev = estado.politica.evidencias
    if ev is None or estado.politica.alcance is None:
        estado.consola.print("No hay alcance cargado.")
        return None
    return ev.ruta.parent


def cmd_hallazgos(estado: repl.Estado) -> None:
    """F8.1 §2.7: los hallazgos de todas las cadenas del alcance cargado."""
    directorio = _directorio_alcance(estado)
    if directorio is None:
        return
    c = estado.consola
    lista = informe.hallazgos(informe.leer_cadenas(directorio).cadenas)
    if not lista:
        c.print("Sin hallazgos registrados en este alcance.")
        return
    for h in lista:
        r = h.registro
        aviso = "⚠ " if h.cadena.errores else ""
        texto = f"{aviso}[{r.get('severidad')}] {r.get('titulo', '')} · {r.get('objetivo', '')} · {informe.origen(h)}"
        c.print(repl._seguro(estado.redactor, texto.replace("\n", " ")), emoji=False, highlight=False)


def cmd_informe(estado: repl.Estado, args: list[str]) -> None:
    """F8.1 §2.8: informe en Markdown; nunca sobrescribe."""
    directorio = _directorio_alcance(estado)
    alcance = estado.politica.alcance
    if directorio is None or alcance is None:
        return
    c = estado.consola
    lectura = informe.leer_cadenas(directorio)
    texto = informe.generar_informe(alcance, lectura, datetime.now(UTC), estado.redactor)
    if args:
        ruta = Path(args[0].strip())
    else:
        ruta = directorio / f"informe-{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.md"
    try:
        if not args:
            directorio.mkdir(parents=True, exist_ok=True, mode=0o700)
        informe.escribir_informe(ruta, texto)
    except FileExistsError:
        c.print(f"[red]No se escribió el informe:[/] {escape(repl.visible(str(ruta)))} ya existe.", emoji=False)
        return
    except OSError as e:
        c.print(f"[red]No se pudo escribir el informe:[/] {escape(e.strerror or str(e))}")
        return
    n = len(informe.hallazgos(lectura.cadenas))
    con_errores = sum(1 for cad in lectura.cadenas if cad.errores)
    c.print(
        f"Informe: {escape(repl.visible(str(ruta)))} ({n} hallazgos; {con_errores} cadenas con errores)",
        highlight=False,
        emoji=False,
    )
