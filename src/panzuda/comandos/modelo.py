"""Comandos /model y /proveedor (F11.0: trasladados de repl.py sin cambios de comportamiento)."""

from __future__ import annotations

from rich.markup import escape

from panzuda import repl
from panzuda.config import ErrorConfig, Perfil
from panzuda.privacidad import clase_perfil
from panzuda.proveedores import ErrorListado


async def cmd_model(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if not args:
        if not estado.config.perfiles:
            c.print(f"No hay perfiles. Configúralos en {escape(str(estado.config.ruta))}.")
            return
        c.print(f"Modelo activo: [bold]{escape(estado.etiqueta)}[/]")
        for nombre, perfil in sorted(estado.config.perfiles.items()):
            modelos = ", ".join(perfil.modelos) or "(sin lista; usa /model " + nombre + ")"
            clase = _clase_de(estado, perfil)
            bloqueo = "" if clase is None or estado.config.privacidad.permite(clase) else " (bloqueado por privacidad)"
            c.print(f"  [cyan]{escape(nombre)}[/] ({perfil.tipo}): {escape(modelos)}{escape(bloqueo)}")
        return
    objetivo = args[0]
    if ":" not in objetivo:
        if objetivo not in estado.config.perfiles:
            raise ErrorConfig(f"no existe el perfil '{objetivo}'.")
        try:
            modelos = await estado.proveedor(objetivo).listar_modelos()
        except ErrorListado as e:
            repl.mostrar_error(c, estado.redactor, e.error)
            return
        c.print(f"Modelos en '{escape(objetivo)}': {escape(', '.join(modelos)) or '(ninguno)'}")
        return
    estado.elegir_modelo(objetivo)
    perfil = estado.config.perfiles[estado.perfil or ""]
    aviso = ""
    if perfil.modelos and estado.modelo not in perfil.modelos:
        aviso = " (no está en la lista del perfil; se intentará igualmente)"
    c.print(f"Modelo activo: [bold]{escape(estado.etiqueta)}[/]{escape(aviso)}. Historial conservado.")


def _clase_de(estado: repl.Estado, perfil: Perfil) -> str | None:
    """Clase del perfil con su URL actual, o None si aún no tiene URL."""
    try:
        return clase_perfil(perfil, perfil.resolver_url(estado.urls.get(perfil.nombre)))
    except ErrorConfig:
        return None


def cmd_proveedor(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if len(args) == 3 and args[0] == "url":
        estado.fijar_url(args[1], args[2])
        c.print(f"URL de '{escape(args[1])}' actualizada para esta sesión.")
    elif len(args) == 2 and args[0] == "arrancar":
        repl._arrancar(estado, args[1])
    else:
        c.print("Uso: /proveedor url <perfil> <url> | /proveedor arrancar <perfil>")
