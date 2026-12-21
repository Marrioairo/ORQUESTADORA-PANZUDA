"""Modo plan (F11 §2.1, §7.1 Minor 5): el único punto que prepara la entrada y propone el plan.

Lo usan las tres rutas de un turno en modo plan: el texto libre del REPL, ``/plan <tarea>`` y ``-p --plan``.
La restricción de herramientas vive en otro único punto, ``Estado.registro_activo()``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from panzuda.conversacion import truncar_extremos
from panzuda.eventos import PlanPropuesto

if TYPE_CHECKING:
    from panzuda.repl import Estado

PREFIJO_PLAN = (
    "[MODO PLAN] Investiga solo leyendo: en este modo no tienes herramientas de escritura ni de ejecución, "
    "así que no intentes cambiar nada. Termina tu respuesta con una sección «## Plan» con pasos numerados, "
    "los archivos afectados y cómo se comprobará el resultado.\n\nTarea: "
)
AVISO_PLAN = "Plan listo: /plan aprobar para ejecutarlo, /plan salir para descartarlo, o escribe para ajustarlo."
MAX_PLAN = 8000  # caracteres del plan que lleva el mensaje de /plan aprobar (§7 Minor 3)


def entrada_plan(texto: str) -> str:
    return PREFIJO_PLAN + texto


def proponer(estado: Estado, id_turno: int, texto: str) -> None:
    """Guarda el plan pendiente y emite PlanPropuesto (sin redactar, como el resto de los eventos)."""
    estado.plan_pendiente = texto
    estado.eventos.emitir(PlanPropuesto(id_turno, texto))


def mensaje_aprobar(plan: str) -> str:
    return f"Ejecuta este plan aprobado; si algo ha cambiado, adáptalo y dilo:\n\n{truncar_extremos(plan, MAX_PLAN)}"
