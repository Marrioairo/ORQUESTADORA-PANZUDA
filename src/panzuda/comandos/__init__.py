"""Registro de comandos de barra (F11.0 §2.2).

Cada manejador recibe la línea completa y hace su propio análisis, igual que antes en ``repl.comando()``.
Los submódulos se importan al construir la tabla (no al importar este paquete) para que ``repl`` pueda
importar el paquete sin ciclo; ellos usan ``repl.x`` en tiempo de llamada (un ``monkeypatch`` sigue surtiendo
efecto).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from panzuda.repl import Estado

Manejador = Callable[["Estado", str], Awaitable[None] | None]


@dataclass(frozen=True)
class Comando:
    nombres: tuple[str, ...]
    ejecutar: Manejador


def _palabras(linea: str) -> list[str]:
    return linea.split()[1:]


def _resto(linea: str, partes: int) -> list[str]:
    return linea.strip().split(maxsplit=partes)[1:]


def _comandos() -> list[Comando]:
    from panzuda import autonomo, comandos_git
    from panzuda.comandos import cambios, hooks, inspeccion, modelo, plan, seguridad, sesion, skills

    return [
        Comando(("/model",), lambda e, ln: modelo.cmd_model(e, _palabras(ln))),
        Comando(("/proveedor",), lambda e, ln: modelo.cmd_proveedor(e, _palabras(ln))),
        Comando(("/tools",), lambda e, _l: inspeccion.cmd_tools(e)),
        Comando(("/permisos",), lambda e, ln: seguridad.cmd_permisos(e, _palabras(ln))),
        Comando(("/sesion",), lambda e, ln: sesion.cmd_sesion(e, _palabras(ln))),
        Comando(("/privacidad",), lambda e, ln: seguridad.cmd_privacidad(e, _palabras(ln))),
        Comando(("/contexto",), lambda e, ln: sesion.cmd_contexto(e, _palabras(ln))),
        Comando(("/skills",), lambda e, ln: skills.cmd_skills(e, _palabras(ln))),
        Comando(("/compactar",), lambda e, ln: sesion.cmd_compactar(e, _palabras(ln))),
        Comando(("/agentes",), lambda e, _l: inspeccion.cmd_agentes(e)),
        Comando(("/mcp",), lambda e, ln: inspeccion.cmd_mcp(e, _palabras(ln))),
        Comando(("/hooks",), lambda e, _l: hooks.cmd_hooks(e)),
        Comando(("/alcance",), lambda e, ln: seguridad.cmd_alcance(e, _resto(ln, 2))),
        Comando(("/evidencias",), lambda e, _l: seguridad.cmd_evidencias(e)),
        Comando(("/hallazgos",), lambda e, _l: seguridad.cmd_hallazgos(e)),
        Comando(("/informe",), lambda e, ln: seguridad.cmd_informe(e, _resto(ln, 1))),
        Comando(("/deshacer",), lambda e, ln: cambios.cmd_deshacer(e, _palabras(ln))),
        Comando(("/commit",), lambda e, ln: comandos_git.cmd_commit(e, "".join(_resto(ln, 1)))),
        Comando(("/git",), lambda e, ln: comandos_git.cmd_git(e, [a.lower() for a in _palabras(ln)])),
        Comando(("/rama",), lambda e, ln: comandos_git.cmd_rama(e, _palabras(ln))),
        Comando(("/diff",), lambda e, ln: cambios.cmd_diff(e, _palabras(ln))),
        Comando(("/pruebas",), lambda e, ln: cambios.cmd_pruebas(e, _resto(ln, 2))),
        Comando(("/plan",), lambda e, ln: plan.cmd_plan(e, "".join(_resto(ln, 1)))),
        Comando(("/auto",), lambda e, ln: autonomo.cmd_auto(e, "".join(_resto(ln, 1)))),
    ]


def construir(comandos: list[Comando]) -> dict[str, Comando]:
    """Tabla nombre → comando; un nombre repetido es un error de programación."""
    tabla: dict[str, Comando] = {}
    for comando in comandos:
        for nombre in comando.nombres:
            if nombre in tabla:
                raise ValueError(f"comando duplicado: {nombre}")
            tabla[nombre] = comando
    return tabla


@cache
def tabla() -> dict[str, Comando]:
    return construir(_comandos())
