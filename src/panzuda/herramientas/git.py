"""Herramientas de lectura de git para el modelo: git_estado, git_diff y git_log (F10.1 §2.2)."""

from __future__ import annotations

from typing import Any

from panzuda.git import Repo, abrir_repo
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta, Registro
from panzuda.herramientas.rutas import FueraDelDirectorio, es_sensible

MAX_ARCHIVOS_DIFF = 200
MAX_LOG = 50
NOMBRES_GIT = frozenset({"git_estado", "git_diff", "git_log"})
NOTA_FILTROS = (
    "Nota: hay filtros git configurados (p. ej. LFS) que panzuda no ejecuta; los archivos que los usan pueden "
    "aparecer modificados sin estarlo."
)


def sin_git(registro: Registro) -> Registro:
    """Las herramientas git lanzan procesos: no se ofrecen en solo_lectura ni a roles de solo lectura (§7)."""
    return Registro([h for h in registro.todas() if h.nombre not in NOMBRES_GIT])


def _con_nota(repo: Repo, texto: str) -> str:
    return f"{texto}\n\n{NOTA_FILTROS}" if repo.filtros else texto


# --- git_estado ----------------------------------------------------------------------------------


async def _git_estado(_args: dict[str, Any], ctx: Contexto) -> str:
    repo = await abrir_repo(ctx)
    rama = await repo.rama()
    cabecera = f"Rama: {rama}" if rama else "Rama: HEAD separado"
    entradas = [e for e in await repo.estado() if not ctx.oculta(e.ruta, *([e.origen] if e.origen else []))]
    if not entradas:
        return _con_nota(repo, f"{cabecera}\nSin cambios.")
    lineas = [f"{e.xy} {e.origen} -> {e.ruta}" if e.origen is not None else f"{e.xy} {e.ruta}" for e in entradas]
    return _con_nota(repo, cabecera + "\n" + "\n".join(lineas))


GIT_ESTADO = Herramienta(
    nombre="git_estado",
    descripcion=(
        "Estado del repositorio git del directorio de trabajo: rama y archivos modificados, nuevos, borrados o "
        "renombrados (formato 'XY ruta' de git status --porcelain)."
    ),
    parametros={"type": "object", "properties": {}, "required": []},
    categoria="lectura",
    ejecutar=_git_estado,
)


# --- git_diff ------------------------------------------------------------------------------------


def _pathspec(ctx: Contexto, ruta: str | None) -> str:
    if not ruta:
        return "."
    try:
        real = ctx.confinamiento.resolver(ruta)
    except FueraDelDirectorio as e:
        raise ErrorHerramienta(f"Denegado: {e}.") from None
    return ctx.confinamiento.relativa(real) or "."


async def _git_diff(args: dict[str, Any], ctx: Contexto) -> str:
    spec = _pathspec(ctx, args.get("ruta"))
    repo = await abrir_repo(ctx)
    base = ["diff", *(["--cached"] if args.get("preparado") else []), "--no-renames", "--relative"]
    base += ["--ignore-submodules=all", "--no-ext-diff", "--no-textconv"]
    nombres = (await repo.git(*base, "--name-only", "-z", "--", spec)).decode("utf-8", errors="replace")
    archivos = [n for n in nombres.split("\0") if n]
    if not archivos:
        return _con_nota(repo, "Sin diferencias.")
    denegados = [a for a in archivos if ctx.oculta(a)]  # se cuentan sin nombrarlos (auditoría A2)
    archivos = [a for a in archivos if not ctx.oculta(a)]
    sensibles = [a for a in archivos if es_sensible(a)]
    visibles = [a for a in archivos if not es_sensible(a)]
    omitidos = visibles[MAX_ARCHIVOS_DIFF:]
    visibles = visibles[:MAX_ARCHIVOS_DIFF]
    partes = []
    if visibles:
        if not sensibles and not omitidos and not denegados:
            datos = await repo.git(*base, "--", spec)
        else:
            datos = await repo.git_por_lotes(*base, rutas=visibles)
        partes.append(datos.decode("utf-8", errors="replace").rstrip("\n"))
    if sensibles:
        partes.append("Omitidos por sensibles: " + ", ".join(sensibles))
    if denegados:
        partes.append(f"Omitidos por una regla denegar: {len(denegados)} archivo(s).")
    if omitidos:
        partes.append(f"[… {len(omitidos)} archivos más omitidos; pide una ruta concreta …]")
    return _con_nota(repo, "\n\n".join(partes))


GIT_DIFF = Herramienta(
    nombre="git_diff",
    descripcion=(
        "Diferencias de git en el directorio de trabajo (sin preparar) o, con preparado=true, las preparadas "
        "para commit. 'ruta' limita a un archivo o directorio. Los archivos sensibles no se muestran."
    ),
    parametros={
        "type": "object",
        "properties": {
            "ruta": {"type": "string", "description": "Archivo o directorio (opcional)."},
            "preparado": {"type": "boolean", "description": "Diferencias preparadas (git diff --cached)."},
        },
        "required": [],
    },
    categoria="lectura",
    ejecutar=_git_diff,
    rutas_objetivo=lambda a: [a["ruta"]] if a.get("ruta") else [],
)


# --- git_log -------------------------------------------------------------------------------------


async def _git_log(args: dict[str, Any], ctx: Contexto) -> str:
    try:
        n = int(args.get("n", 10))
    except (TypeError, ValueError):
        raise ErrorHerramienta("'n' debe ser un entero.") from None
    if not 1 <= n <= MAX_LOG:
        raise ErrorHerramienta(f"'n' debe estar entre 1 y {MAX_LOG}.")
    repo = await abrir_repo(ctx)
    if await repo.sin_commits():
        return "Sin commits todavía."
    formato = "--format=%h%x00%ad%x00%an%x00%s%x1e"
    datos = await repo.git("log", "-n", str(n), "--no-decorate", formato, "--date=short", "--", ".")
    lineas = []
    for registro in datos.decode("utf-8", errors="replace").split("\x1e"):
        campos = registro.strip("\n").split("\0")
        if len(campos) == 4:
            hash_, fecha, autor, asunto = campos
            lineas.append(f"{hash_} {fecha} {autor}: {asunto}")
    return "\n".join(lineas) or "Sin commits en el directorio de trabajo."


GIT_LOG = Herramienta(
    nombre="git_log",
    descripcion="Últimos commits que afectan al directorio de trabajo (hash, fecha, autor y asunto; sin diffs).",
    parametros={
        "type": "object",
        "properties": {"n": {"type": "integer", "description": f"Número de commits (1-{MAX_LOG}, por defecto 10)."}},
        "required": [],
    },
    categoria="lectura",
    ejecutar=_git_log,
)
