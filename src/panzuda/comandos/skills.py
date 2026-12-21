"""Comando /skills (spec F12 §2.5)."""

from __future__ import annotations

from rich.markup import escape
from rich.table import Table

from panzuda import repl
from panzuda.skills import DIR_PROYECTO


def cmd_skills(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if args == ["recargar"] or (len(args) == 1 and args[0].lower() == "recargar"):
        for aviso in estado.recargar_skills():
            c.print(f"[yellow]Aviso:[/] {escape(repl.visible(aviso))}")
        c.print(f"Skills recargadas: {len(estado.skills)}.")
    elif args:
        c.print("Uso: /skills [recargar]")
        return
    if not estado.skills:
        c.print(
            "No hay skills. Crea una carpeta con un SKILL.md (encabezado name y description) en "
            f"{escape('/'.join(DIR_PROYECTO))}/<nombre>/ (proyecto) o en "
            f"{escape(repl.visible(str(estado.dir_skills_usuario())))}/<nombre>/ (usuario)."
        )
        return
    tabla = Table("Skill", "Origen", "Descripción")
    for s in estado.skills.values():
        tabla.add_row(escape(repl.visible(s.nombre)), s.origen, escape(repl.visible(s.descripcion)))
    c.print(tabla)
