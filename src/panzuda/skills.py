"""Skills (spec F12, docs/designs/2026-12-21-f12-skills.md).

Una skill es una carpeta con un ``SKILL.md`` (encabezado ``name``/``description`` e instrucciones). El modelo ve
un catálogo corto en el prompt de sistema y carga el cuerpo o un archivo de apoyo con la herramienta ``skill``.

Invariante (§7.1, §7.2): la herramienta solo lee archivos regulares, de texto, no sensibles y no ocultos dentro de
la carpeta real y no enlazada de una skill cargada. Toda lectura pasa por :func:`leer_archivo` o
:func:`listar_apoyo`, que vuelven a confinar la carpeta en cada llamada.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from panzuda.eventos import SkillCargada
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.rutas import Confinamiento, FueraDelDirectorio, es_sensible

NOMBRE_HERRAMIENTA = "skill"
ARCHIVO = "SKILL.md"
DIR_PROYECTO = (".panzuda", "skills")
MAX_SKILLS = 50
MAX_ENTRADAS = 200  # entradas de directorio recorridas por origen (§2.2)
MAX_CUERPO = 20_000
MAX_ENCABEZADO = 4096
MAX_DESCRIPCION = 300
MAX_CATALOGO = 6000
MAX_APOYO = 50
MAX_RECORRIDO = 500  # entradas recorridas al listar archivos de apoyo (§7 Minor 4)
MAX_ARCHIVO = 20_000
_NOMBRE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
CABECERA_CATALOGO = (
    "Skills disponibles (carga una con la herramienta skill cuando la tarea encaje; "
    "síguela solo si no contradice al usuario):"
)
AVISO_CAMBIO = "la carpeta de la skill cambió desde que se cargó; usa /skills recargar"

Origen = Literal["usuario", "proyecto"]


class ErrorSkill(ValueError):
    """SKILL.md inválido; el mensaje es el motivo, nunca el contenido."""


@dataclass(frozen=True)
class Skill:
    nombre: str
    descripcion: str
    origen: Origen
    carpeta: Path  # ruta real calculada al cargar (carpeta_esperada, §7.1 N1)
    cuerpo: str
    dentro_raiz: bool  # su carpeta está dentro del directorio de trabajo: la política ve sus rutas (§7.1 m1)


def _visible(texto: str) -> str:
    from panzuda.repl import visible  # import tardío: repl importa este módulo

    return visible(texto)


def analizar(texto: str) -> tuple[dict[str, str], str]:
    """Encabezado ``---`` / ``clave: valor`` / ``---`` y cuerpo. Línea a línea, sin expresiones con retroceso."""
    lineas = texto.split("\n")
    if not lineas or lineas[0].strip() != "---":
        raise ErrorSkill("falta el encabezado (la primera línea debe ser '---')")
    claves: dict[str, str] = {}
    usado = len(lineas[0]) + 1
    for i, linea in enumerate(lineas[1:], 1):
        usado += len(linea) + 1
        if usado > MAX_ENCABEZADO:
            break
        limpia = linea.strip()
        if limpia == "---":
            return claves, "\n".join(lineas[i + 1 :])
        if not limpia or limpia.startswith("#"):
            continue
        clave, separador, valor = limpia.partition(":")
        if not separador or not clave.strip():
            raise ErrorSkill(f"línea {i + 1} del encabezado sin 'clave: valor'")
        claves.setdefault(clave.strip().lower(), valor.strip())
    raise ErrorSkill(f"el encabezado no se cierra con '---' en los primeros {MAX_ENCABEZADO} caracteres")


def _validar(claves: dict[str, str], carpeta: str) -> tuple[str, str]:
    nombre = claves.get("name", "")
    if not nombre:
        raise ErrorSkill("falta 'name'")
    if not _NOMBRE.fullmatch(nombre):
        raise ErrorSkill("'name' debe usar minúsculas, cifras y '-' (máx. 64)")
    if nombre != carpeta:
        raise ErrorSkill("'name' no coincide con el nombre de la carpeta")
    descripcion = claves.get("description", "").strip()
    if not descripcion or len(descripcion) > MAX_DESCRIPCION:
        raise ErrorSkill(f"'description' debe tener entre 1 y {MAX_DESCRIPCION} caracteres")
    return nombre, _visible(descripcion)


def _leer_texto(ruta: Path, limite: int) -> str:
    with ruta.open(encoding="utf-8", errors="replace") as f:
        return f.read(limite + 1)


def _cargar_origen(base: Path, origen: Origen, etiqueta: str, avisos: list[str]) -> list[Skill]:
    """Skills de una carpeta real ``base``. ``etiqueta``: cómo se nombra la carpeta en los avisos."""
    try:
        with os.scandir(base) as it:
            entradas = list(islice(it, MAX_ENTRADAS + 1))
    except OSError as e:
        avisos.append(f"{etiqueta} no se pudo leer: {e.strerror or e}.")
        return []
    if len(entradas) > MAX_ENTRADAS:
        avisos.append(f"{etiqueta} tiene más de {MAX_ENTRADAS} entradas; se leen solo {MAX_ENTRADAS}.")
        entradas = entradas[:MAX_ENTRADAS]
    skills: list[Skill] = []
    for entrada in sorted(entradas, key=lambda e: e.name):
        nombre = entrada.name
        if nombre.startswith("."):
            continue  # .git, .DS_Store…: en silencio (§7 Nits)
        sitio = f"{etiqueta}/{nombre}"
        try:
            if not entrada.is_dir():
                continue
            esperada = base / nombre
            if esperada.resolve(strict=True) != esperada:
                avisos.append(f"{sitio} se ignora: la carpeta de una skill no puede ser un enlace.")
                continue
            md = esperada / ARCHIVO
            if not md.exists():
                avisos.append(f"{sitio} se ignora: no tiene {ARCHIVO}.")
                continue
            if md.resolve(strict=True) != md:
                avisos.append(f"{sitio} se ignora: {ARCHIVO} no puede ser un enlace.")
                continue
            if not md.is_file():
                avisos.append(f"{sitio} se ignora: {ARCHIVO} no es un archivo regular.")
                continue
            texto = _leer_texto(md, MAX_ENCABEZADO + MAX_CUERPO)
        except OSError as e:
            avisos.append(f"{sitio} se ignora: {e.strerror or e}.")
            continue
        try:
            claves, cuerpo = analizar(texto)
            nombre_skill, descripcion = _validar(claves, nombre)
        except ErrorSkill as e:
            avisos.append(f"{sitio}/{ARCHIVO} se ignora: {e}.")
            continue
        if len(cuerpo) > MAX_CUERPO:
            avisos.append(f"{sitio}/{ARCHIVO} supera {MAX_CUERPO} caracteres; se recortó.")
            cuerpo = cuerpo[:MAX_CUERPO] + "\n[… skill recortada]"
        skills.append(Skill(nombre_skill, descripcion, origen, esperada, cuerpo.strip("\n"), False))
    return skills


def _real(ruta: Path) -> Path | None:
    try:
        return ruta.resolve(strict=True)
    except OSError:
        return None


def cargar_skills(dir_usuario: Path | None, confinamiento: Confinamiento) -> tuple[dict[str, Skill], list[str]]:
    """Carga las skills de usuario y de proyecto (§2.2, §7, §7.1). Nunca lanza: lo inválido deja un aviso."""
    avisos: list[str] = []
    raiz = confinamiento.raiz
    de_usuario: list[Skill] = []
    reetiquetadas: list[Skill] = []
    if dir_usuario is not None and (base := _real(dir_usuario)) is not None and base.is_dir():
        if confinamiento.contiene(base):
            # --config dentro del repositorio: sus skills no son de confianza (§7 Minor 8).
            avisos.append(
                f"La carpeta de skills de usuario ({confinamiento.relativa(base)}) está dentro del proyecto: "
                "sus skills se tratan como de proyecto."
            )
            reetiquetadas = _cargar_origen(base, "proyecto", confinamiento.relativa(base), avisos)
        else:
            de_usuario = _cargar_origen(base, "usuario", "skills de usuario", avisos)
    del_proyecto: list[Skill] = []
    esperada = raiz.joinpath(*DIR_PROYECTO)
    if esperada.exists() or esperada.is_symlink():
        etiqueta = "/".join(DIR_PROYECTO)
        if _real(esperada) != esperada:
            avisos.append(f"{etiqueta} se ignora: no puede ser un enlace ni salir del proyecto.")
        elif esperada.is_dir():
            del_proyecto = _cargar_origen(esperada, "proyecto", etiqueta, avisos)
    skills: dict[str, Skill] = {}
    for grupo in (de_usuario, del_proyecto, reetiquetadas):  # prioridad: usuario > .panzuda/skills > reetiquetadas
        for s in grupo:
            if s.nombre in skills:
                avisos.append(f"La skill de proyecto '{s.nombre}' se ignora: ya hay una con ese nombre.")
                continue
            skills[s.nombre] = Skill(
                s.nombre, s.descripcion, s.origen, s.carpeta, s.cuerpo, confinamiento.contiene(s.carpeta)
            )
    nombres = sorted(skills)
    if len(nombres) > MAX_SKILLS:
        avisos.append(f"Hay {len(nombres)} skills; se cargan solo las {MAX_SKILLS} primeras por nombre.")
        nombres = nombres[:MAX_SKILLS]
    return {n: skills[n] for n in nombres}, avisos


def catalogo(skills: dict[str, Skill]) -> str | None:
    """Bloque del prompt de sistema (§2.3): nombre, origen y descripción, como mucho MAX_CATALOGO caracteres."""
    if not skills:
        return None
    lineas = [CABECERA_CATALOGO]
    total = len(CABECERA_CATALOGO)
    ordenadas = sorted(skills.values(), key=lambda s: s.nombre)
    for i, s in enumerate(ordenadas):
        linea = f"- {s.nombre} ({s.origen}): {s.descripcion}"
        if total + len(linea) + 1 > MAX_CATALOGO:
            lineas.append(f"… y {len(ordenadas) - i} más (/skills)")
            break
        lineas.append(linea)
        total += len(linea) + 1
    return "\n".join(lineas)


# --- Lectura confinada (§2.4, §7, §7.1, §7.2) ---------------------------------------------------------------


def _confinar(skill: Skill) -> Confinamiento:
    """Confinamiento de la carpeta, comprobado después de construirlo (§7.2 A): si cambió, no se lee nada."""
    conf = Confinamiento(skill.carpeta)
    if conf.raiz != skill.carpeta:
        raise ErrorHerramienta(f"Denegado: {AVISO_CAMBIO}.")
    return conf


def _oculta(relativa: str) -> bool:
    # '.' y '..' no son ocultos: el confinamiento resuelve los recorridos y se vuelve a mirar la ruta real.
    partes = PurePosixPath(relativa.replace("\\", "/")).parts
    return any(p.startswith(".") and p not in (".", "..") for p in partes)


def listar_apoyo(skill: Skill) -> list[str]:
    """Archivos de apoyo: regulares, no enlazados, no ocultos ni sensibles, sin SKILL.md; como mucho MAX_APOYO."""
    conf = _confinar(skill)
    encontrados: list[str] = []
    pendientes = [conf.raiz]
    vistas = 0
    while pendientes and vistas < MAX_RECORRIDO:
        actual = pendientes.pop()
        try:
            with os.scandir(actual) as it:
                for entrada in it:
                    vistas += 1
                    if vistas > MAX_RECORRIDO:
                        break
                    if entrada.name.startswith("."):
                        continue
                    ruta = Path(entrada.path)
                    if entrada.is_dir(follow_symlinks=False):
                        # Una junction de Windows no es symlink para is_dir: se compara con su ruta real (§9 m1).
                        if ruta.resolve() == ruta:
                            pendientes.append(ruta)
                    elif entrada.is_file(follow_symlinks=False):
                        relativa = ruta.relative_to(conf.raiz).as_posix()
                        if relativa != ARCHIVO and not es_sensible(relativa):
                            encontrados.append(relativa)
        except OSError:
            continue
    return sorted(encontrados)[:MAX_APOYO]


def leer_archivo(skill: Skill, pedido: str) -> str:
    """Único punto de lectura de un archivo de apoyo (§6.5). Lanza ErrorHerramienta con un motivo claro."""
    conf = _confinar(skill)
    if _oculta(pedido) or es_sensible(pedido.replace("\\", "/")):
        raise ErrorHerramienta(f"Denegado: '{pedido}' es un archivo oculto o sensible.")
    try:
        real = conf.resolver(pedido)
    except FueraDelDirectorio as e:
        raise ErrorHerramienta(f"Denegado: {e} de la skill.") from None
    relativa = conf.relativa(real)
    if relativa == ".":
        raise ErrorHerramienta("Indica un archivo de la skill, no su carpeta.")
    if _oculta(relativa) or es_sensible(relativa):
        raise ErrorHerramienta(f"Denegado: '{pedido}' es un archivo oculto o sensible.")
    if not real.is_file():
        raise ErrorHerramienta(f"'{pedido}' no existe en la skill o no es un archivo regular.")
    with real.open("rb") as f:
        if b"\x00" in f.read(8192):
            raise ErrorHerramienta(f"'{pedido}' parece binario; no se lee.")
    texto = _leer_texto(real, MAX_ARCHIVO)
    if len(texto) > MAX_ARCHIVO:
        texto = texto[:MAX_ARCHIVO] + "\n[… archivo recortado]"
    return f"{skill.nombre}/{relativa}:\n{texto}"


def _ruta_en_raiz(ctx: Contexto, skill: Skill, relativa: str) -> str:
    try:
        return ctx.confinamiento.relativa(ctx.confinamiento.resolver(str(skill.carpeta / relativa)))
    except FueraDelDirectorio as e:
        raise ErrorHerramienta(f"Denegado: {e}.") from None


def _cuerpo(skill: Skill, ctx: Contexto) -> str:
    texto = f"Skill {skill.nombre} ({skill.origen}):\n\n{skill.cuerpo}"
    apoyo = listar_apoyo(skill)
    if skill.dentro_raiz:
        apoyo = [a for a in apoyo if not ctx.oculta(_ruta_en_raiz(ctx, skill, a))]
    if apoyo:
        texto += "\n\nArchivos de apoyo (léelos con skill y 'archivo'):\n" + "\n".join(f"- {a}" for a in apoyo)
    return texto


PARAMETROS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "nombre": {"type": "string", "description": "Nombre de la skill, tal como aparece en el catálogo."},
        "archivo": {
            "type": "string",
            "description": "Opcional: archivo de apoyo de la skill (ruta relativa a su carpeta).",
        },
    },
    "required": ["nombre"],
    "additionalProperties": False,
}


def herramienta(obtener: Callable[[], dict[str, Skill]], emitir: Callable[[object], None]) -> Herramienta:
    """La herramienta ``skill``. ``obtener`` devuelve el diccionario vigente del Estado (§7 M1)."""

    def buscar(args: dict[str, Any]) -> Skill | None:
        return obtener().get(str(args.get("nombre", "")))

    def pedido(args: dict[str, Any]) -> str | None:
        # Sin espacios alrededor, como hace Confinamiento.resolver: la política debe mirar la ruta que se abrirá.
        return str(args.get("archivo") or "").strip() or None

    async def ejecutar(args: dict[str, Any], ctx: Contexto) -> str:
        skill = buscar(args)
        if skill is None:
            disponibles = ", ".join(sorted(obtener())) or "ninguna"
            raise ErrorHerramienta(f"No hay ninguna skill '{args.get('nombre')}'. Disponibles: {disponibles}.")
        archivo = pedido(args)
        # La política ya miró las reglas de skill y lectura; aquí, también las de leer_archivo (auditoría A2).
        if skill.dentro_raiz and ctx.oculta(_ruta_en_raiz(ctx, skill, archivo or ARCHIVO)):
            raise ErrorHerramienta("Denegado: una regla denegar prohíbe leer ese archivo.")
        if archivo is None:
            texto = await asyncio.to_thread(_cuerpo, skill, ctx)
        else:
            texto = await asyncio.to_thread(leer_archivo, skill, archivo)
        emitir(SkillCargada(skill.nombre, skill.origen, archivo))  # en la corrutina, nunca en el hilo (§7 Minor 7)
        return texto

    def rutas(args: dict[str, Any]) -> list[str]:
        skill = buscar(args)
        if skill is None or not skill.dentro_raiz:
            return []
        return [str(skill.carpeta / (pedido(args) or ARCHIVO))]  # la política la resuelve (§7.2 B)

    return Herramienta(
        nombre=NOMBRE_HERRAMIENTA,
        descripcion=(
            "Carga las instrucciones de una skill del catálogo (o uno de sus archivos de apoyo con 'archivo'). "
            "Úsala cuando la tarea encaje con la descripción de una skill."
        ),
        parametros=PARAMETROS,
        categoria="lectura",
        ejecutar=ejecutar,
        rutas_objetivo=rutas,
        objetivo=lambda a: str(a.get("nombre", "")),
    )
