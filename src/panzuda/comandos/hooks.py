"""Comando /hooks (spec F12.1 §2.8)."""

from __future__ import annotations

import shlex

from rich.markup import escape
from rich.table import Table

from panzuda import repl

AYUDA_HOOKS = """No hay hooks. Se declaran en config.toml (nunca en el proyecto), por ejemplo:

[[hooks]]
evento = "despues_herramienta"   # antes_herramienta | despues_herramienta | turno_terminado
herramientas = ["editar", "escribir_archivo"]
comando = ["ruff", "format", "--quiet", "."]
nombre = "formatear"
ubicacion = "local"              # sin esto, el modo privado no lo ejecuta"""


def cmd_hooks(estado: repl.Estado) -> None:
    c = estado.consola
    if estado.hooks is None:
        c.print(AYUDA_HOOKS, markup=False, highlight=False)
        return
    tabla = Table()
    for columna in ("Nº", "Nombre", "Evento", "Herramientas", "Comando", "Tiempo", "Ubicación"):
        tabla.add_column(columna, overflow="fold")
    for n, h in enumerate(estado.hooks.declaraciones, 1):
        herramientas = "" if h.evento == "turno_terminado" else ", ".join(h.herramientas)
        # Se redacta cada argumento antes de unirlos: las comillas de shlex podrían partir un secreto.
        comando = shlex.join(estado.redactor(a) for a in h.comando)
        tabla.add_row(
            str(n), h.nombre, h.evento, escape(herramientas), escape(repl.visible(comando)), f"{h.timeout_s} s",
            h.ubicacion,
        )  # fmt: skip
    c.print(tabla)
    for problema in estado.problemas_hooks(con_mcp=True):
        c.print(f"[yellow]Aviso:[/] {escape(repl.visible(problema))}", highlight=False)
