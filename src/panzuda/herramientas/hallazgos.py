"""Herramienta registrar_hallazgo (spec F8.1 §2.3): un hallazgo sin evidencia no existe."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from panzuda.alcance import forma_normalizada
from panzuda.evidencias import SEVERIDADES, objetivo_cubierto
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta

if TYPE_CHECKING:
    from panzuda.permisos import Politica

NOMBRE = "registrar_hallazgo"
MAX_TITULO = 200
MAX_OBJETIVO = 255
MAX_DESCRIPCION = 8000
MAX_RECOMENDACION = 4000
MAX_EVIDENCIAS = 20
MAX_VISTA = 2000

PARAMETROS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "titulo": {"type": "string", "description": "Título corto del hallazgo, en una línea (máx. 200)."},
        "severidad": {"type": "string", "enum": list(SEVERIDADES)},
        "objetivo": {
            "type": "string",
            "description": "Host, IP o URL afectado. Debe aparecer en las evidencias citadas.",
        },
        "descripcion": {"type": "string", "description": "Qué se encontró y cómo se comprobó (máx. 8000)."},
        "evidencias": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Números N de los resultados '[evidencia N]' que lo respaldan (de 1 a 20).",
        },
        "recomendacion": {"type": "string", "description": "Cómo corregirlo (opcional, máx. 4000)."},
    },
    "required": ["titulo", "severidad", "objetivo", "descripcion", "evidencias"],
    "additionalProperties": False,
}

DESCRIPCION = (
    "Registra un hallazgo de seguridad en el registro de evidencias del alcance. Cita en 'evidencias' los "
    "números de los resultados de herramientas de red de esta sesión que lo respaldan (aparecen como "
    "'[evidencia N]'); el objetivo debe aparecer en esas evidencias."
)


def _validar(args: dict[str, Any]) -> tuple[str, list[int]]:
    """Longitudes y citas (§2.3, paso 2). Devuelve el título sin espacios y las evidencias como int sin repetir."""
    titulo = args["titulo"].strip()
    if not titulo or len(titulo) > MAX_TITULO:
        raise ErrorHerramienta(f"el título debe tener entre 1 y {MAX_TITULO} caracteres")
    if "\n" in titulo or "\r" in titulo:
        raise ErrorHerramienta("el título debe ir en una sola línea")
    objetivo = args["objetivo"]
    if not objetivo.strip() or len(objetivo) > MAX_OBJETIVO:
        raise ErrorHerramienta(f"el objetivo debe tener entre 1 y {MAX_OBJETIVO} caracteres")
    descripcion = args["descripcion"]
    if not descripcion.strip() or len(descripcion) > MAX_DESCRIPCION:
        raise ErrorHerramienta(f"la descripción debe tener entre 1 y {MAX_DESCRIPCION} caracteres")
    recomendacion = args.get("recomendacion")
    if recomendacion is not None and len(recomendacion) > MAX_RECOMENDACION:
        raise ErrorHerramienta(f"la recomendación admite como mucho {MAX_RECOMENDACION} caracteres")
    # El esquema admite 3.0 como entero: se convierte antes de quitar repetidos (§2.3, paso 2).
    citas = sorted({int(n) for n in args["evidencias"]})
    if not citas or len(citas) > MAX_EVIDENCIAS:
        raise ErrorHerramienta(f"cita entre 1 y {MAX_EVIDENCIAS} evidencias distintas")
    return titulo, citas


def _vista(args: dict[str, Any], _ctx: Contexto) -> str:
    descripcion = str(args.get("descripcion", ""))
    if len(descripcion) > MAX_VISTA:
        descripcion = descripcion[:MAX_VISTA] + "…"
    # Título y objetivo en una sola línea (§2.9): la vista se muestra antes de validar.
    titulo = " ".join(str(args.get("titulo", "")).split())
    objetivo = " ".join(str(args.get("objetivo", "")).split())
    lineas = [
        f"Hallazgo [{args.get('severidad')}] {titulo}",
        f"Objetivo: {objetivo}",
        f"Evidencias: {', '.join(str(n) for n in args.get('evidencias', []))}",
        "",
        descripcion,
    ]
    if args.get("recomendacion"):
        lineas += ["", f"Recomendación: {args['recomendacion']}"]
    return "\n".join(lineas)


def registrar_hallazgo(politica: Callable[[], Politica]) -> Herramienta:
    """La herramienta, con un cierre que lee la política (alcance y evidencias) en cada llamada."""

    async def ejecutar(args: dict[str, Any], _ctx: Contexto) -> str:
        pol = politica()
        evidencias, alcance = pol.evidencias, pol.alcance
        if evidencias is None or alcance is None:
            raise ErrorHerramienta("no hay alcance cargado: un hallazgo necesita evidencias de herramientas de red")
        titulo, citas = _validar(args)
        objetivos: list[str] = []
        for n in citas:
            llamada = evidencias.llamada(n)
            if llamada is None:
                raise ErrorHerramienta(f"la evidencia {n} no es una llamada de red terminada de esta sesión")
            objetivos += llamada[1]
        normal = forma_normalizada(args["objetivo"].strip())
        if not objetivo_cubierto(evidencias.redactar(normal), objetivos):
            raise ErrorHerramienta(f"el objetivo {args['objetivo']} no aparece en las evidencias citadas")
        motivo = alcance.comprobar(normal)
        if motivo:
            raise ErrorHerramienta(motivo)
        try:
            n = evidencias.hallazgo(
                titulo=titulo,
                severidad=args["severidad"],
                objetivo=normal,
                objetivo_pedido=args["objetivo"],
                descripcion=args["descripcion"],
                evidencias=citas,
                recomendacion=args.get("recomendacion"),
            )
        except OSError as e:
            raise ErrorHerramienta(f"no se pudo registrar el hallazgo: {e.strerror or e}") from e
        return f"Hallazgo registrado en la línea {n} ({args['severidad']})."

    return Herramienta(
        nombre=NOMBRE,
        descripcion=DESCRIPCION,
        parametros=PARAMETROS,
        categoria="escritura",
        ejecutar=ejecutar,
        vista_previa=_vista,
        objetivo=lambda a: str(a.get("severidad", "")),
    )
