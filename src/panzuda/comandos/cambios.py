"""Comandos /diff, /deshacer y /pruebas (F10) (F11.0: trasladados de repl.py sin cambios de comportamiento)."""

from __future__ import annotations

from rich.markup import escape

from panzuda import comandos_git, repl
from panzuda.cambios import CambioArchivo
from panzuda.herramientas.escritura import diff_unificado
from panzuda.pruebas_proyecto import validar_comando


def _texto_de(datos: bytes) -> str | None:
    if b"\x00" in datos[:8192]:
        return None
    try:
        return datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _diff_de(estado: repl.Estado, cambio: CambioArchivo) -> str:
    """Diff entre el original y el contenido actual de un archivo (§2.3)."""
    rel = cambio.rel
    try:
        actual: bytes | None = estado.confinamiento.resolver(rel).read_bytes()
    except FileNotFoundError:
        actual = None
    except Exception as e:  # noqa: BLE001 - fuera del confinamiento, permisos…: se muestra y se sigue
        return f"--- {rel}\n(no se puede leer: {e})"
    if actual is None:
        return f"--- a/{rel}\n+++ /dev/null\n(borrado)"
    original = cambio.original or b""
    if actual == original and cambio.original is not None:
        return f"--- {rel}\n(sin cambios respecto al original)"
    antes, despues = _texto_de(original), _texto_de(actual)
    if antes is None or despues is None:
        return f"--- {rel}\n(binario o no UTF-8)"
    diff = diff_unificado(antes, despues, rel, nuevo=cambio.original is None)
    return diff or f"--- {rel}\n(solo cambian los saltos de línea o el BOM)"


async def cmd_deshacer(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if args:
        c.print("Uso: /deshacer")
        return
    informe_ = estado.cambios.deshacer(estado.confinamiento)
    if informe_.aviso:
        c.print(f"[yellow]{escape(informe_.aviso[0].upper() + informe_.aviso[1:])}[/]")
        return
    for rel in informe_.restaurados:
        c.print(f"[green]  ↶ restaurado[/] {repl._seguro(estado.redactor, rel)}")
    for rel, motivo in informe_.saltados:
        c.print(f"[yellow]  ✗ saltado[/] {repl._seguro(estado.redactor, rel)}: {repl._seguro(estado.redactor, motivo)}")
    if informe_.restaurados:
        estado.anotar_deshecho(informe_.restaurados)
        await comandos_git.auto_commit_deshacer(estado, informe_.restaurados)


def cmd_diff(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if args not in ([], ["todo"]):
        c.print("Uso: /diff [todo]")
        return
    cambios = estado.cambios.sesion() if args else (estado.cambios.ultimo() or [])
    if not cambios:
        c.print("No hay cambios de panzuda en esta sesión." if args else "No hay cambios de panzuda que mostrar.")
        return
    for cambio in cambios:
        repl._pintar_vista(c, estado.redactor(_diff_de(estado, cambio)))


async def cmd_pruebas(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    sub = args[0].lower() if args else ""
    if not sub:
        activo = estado.comando_pruebas()
        if activo:
            comando_, timeout, origen = activo
            c.print(
                f"Comando de pruebas: [bold]{repl._seguro(estado.redactor, comando_)}[/] "
                f"({repl._seguro(estado.redactor, origen)}) · tiempo máximo {timeout} s"
            )
        else:
            c.print("No hay comando de pruebas activo. Define .panzuda/pruebas.toml o usa /pruebas comando <cmd>.")
        archivo = estado.pruebas_archivo
        if archivo is not None and not estado.pruebas_aceptado:
            c.print(
                f"Propuesto por el proyecto (sin aceptar): {repl._seguro(estado.redactor, archivo.comando)} "
                f"({repl._seguro(estado.redactor, str(archivo.ruta))}). Acéptalo con /pruebas aceptar."
            )
        estado_auto = f"activado ({estado.pruebas_auto} rondas)" if estado.pruebas_auto else "desactivado"
        c.print(f"Bucle automático: {estado_auto}")
        return
    if sub == "correr" and len(args) == 1:
        r = await repl.correr_pruebas(estado)
        if r is not None and r.ejecutada:
            repl._pintar_vista(c, r.contenido)
        return
    if sub == "aceptar" and len(args) == 1:
        archivo = estado.pruebas_archivo
        if archivo is None:
            c.print("El proyecto no propone ningún comando de pruebas (.panzuda/pruebas.toml).")
            return
        estado.pruebas_aceptado = True  # el leído al arrancar, sin releer (§2.4, m-a)
        try:
            estado.aceptaciones.aceptar(archivo)
        except OSError as e:
            c.print(f"[yellow]Aceptado solo para esta sesión:[/] no se pudo guardar ({escape(str(e.strerror or e))}).")
        c.print(f"Comando de pruebas aceptado: [bold]{repl._seguro(estado.redactor, archivo.comando)}[/]")
        return
    if sub == "comando" and len(args) == 2:
        estado.pruebas_sesion = validar_comando(args[1], "/pruebas comando")
        c.print(f"Comando de pruebas para esta sesión: [bold]{repl._seguro(estado.redactor, estado.pruebas_sesion)}[/]")
        return
    if sub == "auto":
        valor = args[1].strip().lower() if len(args) == 2 else "3"
        if valor == "off":
            estado.pruebas_auto = 0
            c.print("Bucle automático de pruebas desactivado.")
            return
        if estado.comando_pruebas() is None:
            c.print("[yellow]No hay comando de pruebas activo:[/] define o acepta uno antes de activar el bucle.")
            return
        if not valor.isdigit() or not 1 <= int(valor) <= 10:
            c.print("Uso: /pruebas auto [N|off], con N entre 1 y 10.")
            return
        estado.pruebas_auto = int(valor)
        c.print(f"Bucle automático de pruebas activado: hasta {estado.pruebas_auto} rondas de corrección.")
        return
    c.print("Uso: /pruebas [correr | aceptar | comando <cmd> | auto [N|off]]")
