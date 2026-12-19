"""Herramientas de solo lectura: leer_archivo, listar y buscar (spec §5, F2)."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any

from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.rutas import ES_WINDOWS, SENSIBLES, FueraDelDirectorio, es_sensible

MAX_LINEAS_SIN_RANGO = 2000
MAX_ENTRADAS_LISTAR = 500
MAX_COINCIDENCIAS = 200
MAX_BYTES_BUSQUEDA_PY = 2 * 1024 * 1024
TIMEOUT_BUSCAR_S = 30
IGNORADOS = {".git", "node_modules", ".venv", "__pycache__"}


def _resolver(ctx: Contexto, ruta: str | None) -> Path:
    try:
        return ctx.confinamiento.resolver(ruta)
    except FueraDelDirectorio as e:
        raise ErrorHerramienta(f"Denegado: {e}.") from None


def _es_binario(muestra: bytes) -> bool:
    return b"\x00" in muestra


# --- leer_archivo ------------------------------------------------------------------


async def _leer_archivo(args: dict[str, Any], ctx: Contexto) -> str:
    real = _resolver(ctx, args["ruta"])
    if not real.is_file():
        raise ErrorHerramienta(f"No existe el archivo '{args['ruta']}'.")
    desde = int(args.get("desde", 1))
    hasta_pedido = args.get("hasta")
    hasta = int(hasta_pedido) if hasta_pedido is not None else desde + MAX_LINEAS_SIN_RANGO - 1
    if hasta < desde:
        raise ErrorHerramienta("'hasta' debe ser mayor o igual que 'desde'.")

    def leer() -> tuple[list[str], int]:
        # Lectura en streaming: no se carga el archivo entero en memoria (equipos con poca RAM).
        seleccion: list[str] = []
        total = 0
        with real.open("rb") as f:
            if _es_binario(f.read(8192)):
                raise ErrorHerramienta(f"'{args['ruta']}' parece binario; no se lee.")
            f.seek(0)
            for total, linea in enumerate(f, 1):  # noqa: B007 - total se usa tras el bucle
                if desde <= total <= hasta:
                    seleccion.append(linea.decode("utf-8", errors="replace").rstrip("\r\n"))
        return seleccion, total

    lineas, total = await asyncio.to_thread(leer)
    rel = ctx.confinamiento.relativa(real)
    if total == 0:
        return f"{rel} está vacío."
    if desde > total:
        raise ErrorHerramienta(f"El archivo tiene {total} líneas; 'desde' = {desde} está fuera de rango.")
    hasta = min(hasta, total)
    ancho = len(str(hasta))
    cuerpo = "\n".join(f"{n:>{ancho}}\t{linea}" for n, linea in zip(range(desde, hasta + 1), lineas, strict=True))
    cabecera = f"{rel} (líneas {desde}-{hasta} de {total})"
    if hasta < total:
        cabecera += f". Hay más: pide desde={hasta + 1}."
    return f"{cabecera}\n{cuerpo}"


LEER_ARCHIVO = Herramienta(
    nombre="leer_archivo",
    descripcion=(
        "Lee un archivo de texto del directorio de trabajo con números de línea. "
        f"Sin rango devuelve como máximo {MAX_LINEAS_SIN_RANGO} líneas; usa desde/hasta (1 = primera línea)."
    ),
    parametros={
        "type": "object",
        "properties": {
            "ruta": {"type": "string", "description": "Ruta relativa al directorio de trabajo."},
            "desde": {"type": "integer", "minimum": 1},
            "hasta": {"type": "integer", "minimum": 1},
        },
        "required": ["ruta"],
        "additionalProperties": False,
    },
    categoria="lectura",
    ejecutar=_leer_archivo,
    rutas_objetivo=lambda a: [a.get("ruta", "")],
)


# --- listar --------------------------------------------------------------------------


async def _listar(args: dict[str, Any], ctx: Contexto) -> str:
    base = _resolver(ctx, args.get("ruta"))
    if not base.is_dir():
        raise ErrorHerramienta(f"'{args.get('ruta', '.')}' no es un directorio.")
    patron = args.get("patron") or "*"
    if patron.startswith(("/", "\\")) or ".." in Path(patron).parts:
        raise ErrorHerramienta("El patrón debe ser relativo y no puede contener '..'.")

    def recorrer() -> tuple[list[str], bool]:
        salida: list[str] = []
        try:
            encontrados = sorted(base.glob(patron))
        except (ValueError, NotImplementedError) as e:
            raise ErrorHerramienta(f"Patrón inválido '{patron}': {e}") from None
        for p in encontrados:
            if any(parte in IGNORADOS for parte in p.relative_to(base).parts):
                continue
            # El glob puede atravesar enlaces simbólicos: se filtra cada resultado por confinamiento.
            if not ctx.confinamiento.contiene(p.resolve()):
                continue
            rel = ctx.confinamiento.relativa(p)  # p cuelga de base, que ya está resuelta
            salida.append(rel + ("/" if p.is_dir() else ""))
            if len(salida) > MAX_ENTRADAS_LISTAR:
                return salida[:MAX_ENTRADAS_LISTAR], True
        return salida, False

    entradas, truncado = await asyncio.to_thread(recorrer)
    if not entradas:
        return "(sin resultados)"
    texto = "\n".join(entradas)
    if truncado:
        texto += f"\n[… más de {MAX_ENTRADAS_LISTAR} entradas; usa un patrón más concreto]"
    return texto


LISTAR = Herramienta(
    nombre="listar",
    descripcion=(
        "Lista archivos y carpetas (las carpetas terminan en '/'). 'patron' es un glob relativo a 'ruta': "
        "'*' para el nivel actual, '**/*.py' recursivo. Ignora .git, node_modules, .venv y __pycache__."
    ),
    parametros={
        "type": "object",
        "properties": {
            "ruta": {"type": "string", "description": "Directorio base (por defecto '.')."},
            "patron": {"type": "string", "description": "Glob, por defecto '*'."},
        },
        "additionalProperties": False,
    },
    categoria="lectura",
    ejecutar=_listar,
)


# --- buscar --------------------------------------------------------------------------


def _formatear_coincidencias(lineas: list[str]) -> str:
    if not lineas:
        return "(sin coincidencias)"
    texto = "\n".join(lineas[:MAX_COINCIDENCIAS])
    if len(lineas) > MAX_COINCIDENCIAS:
        texto += f"\n[… más de {MAX_COINCIDENCIAS} coincidencias; acota con 'ruta' o 'glob']"
    return texto


async def _buscar_rg(rg: str, regex: str, base: Path, glob: str | None, ctx: Contexto) -> str:
    # Lista de argumentos sin shell; '-e' y '--' impiden que regex o ruta se lean como opciones.
    # --null separa la ruta del resto con NUL para poder filtrarla de forma fiable.
    args = [rg, "--no-config", "-n", "--no-heading", "--null", "--color", "never", "--max-columns", "300"]
    # En rg gana el ÚLTIMO glob que coincide: el del modelo va primero y las exclusiones después.
    if glob:
        args += ["--glob", glob]
    opcion_exclusion = "--iglob" if ES_WINDOWS else "--glob"
    for patron in sorted(IGNORADOS):
        args += [opcion_exclusion, f"!**/{patron}/**"]
    for patron in SENSIBLES:
        args += [opcion_exclusion, f"!{patron}"]
    args += ["-e", regex, "--", str(base)]
    proceso = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(ctx.confinamiento.raiz),
    )
    assert proceso.stdout is not None and proceso.stderr is not None
    errores = asyncio.ensure_future(proceso.stderr.read())  # se drena entero: rg no puede bloquearse
    lineas: list[str] = []

    async def leer() -> bool:
        """Lee la salida de rg. Devuelve True si se cortó al llegar al tope de coincidencias."""
        assert proceso.stdout is not None
        while True:
            crudo = await proceso.stdout.readline()
            if not crudo:
                return False
            texto = crudo.decode("utf-8", "replace").rstrip("\r\n")
            ruta, sep, resto = texto.partition("\0")
            if not sep:
                continue
            real = Path(ruta) if Path(ruta).is_absolute() else ctx.confinamiento.raiz / ruta
            rel = ctx.confinamiento.relativa(real)
            # Post-filtro: la política de secretos manda, sea cual sea el glob del modelo.
            if es_sensible(rel):
                continue
            lineas.append(f"{rel}:{resto}")
            if len(lineas) > MAX_COINCIDENCIAS:
                return True

    cortado = True  # si algo falla o se cancela, hay que matar el proceso
    try:
        cortado = await asyncio.wait_for(leer(), TIMEOUT_BUSCAR_S)
    except TimeoutError:
        raise ErrorHerramienta(f"buscar superó {TIMEOUT_BUSCAR_S} s; acota con 'ruta' o 'glob'.") from None
    finally:
        # Solo se mata si se cortó la lectura antes de tiempo; si rg terminó solo, se espera
        # su código de salida real (matarlo aquí falsearía el código).
        if cortado and proceso.returncode is None:
            proceso.kill()
        codigo = await proceso.wait()
        error = await errores
    if lineas:
        return _formatear_coincidencias(lineas)
    if base.is_file() and es_sensible(ctx.confinamiento.relativa(base)):
        return "(excluido: el archivo puede contener secretos; usa leer_archivo, que pide permiso)"
    if codigo in (0, 1):  # 0: hubo coincidencias (quizá todas filtradas); 1: ninguna
        return "(sin coincidencias)"
    detalle = error.decode("utf-8", "replace").strip()[:500] or "sin mensaje"
    raise ErrorHerramienta(f"buscar falló (código {codigo}): {detalle}")


def _buscar_python(regex: str, base: Path, glob: str | None, ctx: Contexto) -> str:
    try:
        patron = re.compile(regex)
    except re.error as e:
        raise ErrorHerramienta(f"Expresión regular inválida: {e}") from None
    archivos = [base] if base.is_file() else []
    if base.is_dir():
        for raiz, dirs, nombres in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in IGNORADOS)
            archivos.extend(Path(raiz) / n for n in sorted(nombres))
    coincidencias: list[str] = []
    for archivo in archivos:
        real = archivo.resolve()
        if not ctx.confinamiento.contiene(real):
            continue
        rel = ctx.confinamiento.relativa(real)
        if es_sensible(rel) or (glob and not Path(rel).match(glob)):
            if base.is_file():
                return "(excluido: el archivo puede contener secretos; usa leer_archivo, que pide permiso)"
            continue
        try:
            if real.stat().st_size > MAX_BYTES_BUSQUEDA_PY:
                continue
            datos = real.read_bytes()
        except OSError:
            continue
        if _es_binario(datos[:8192]):
            continue
        for n, linea in enumerate(datos.decode("utf-8", "replace").splitlines(), 1):
            if patron.search(linea):
                coincidencias.append(f"{rel}:{n}:{linea[:300]}")
                if len(coincidencias) > MAX_COINCIDENCIAS:
                    return _formatear_coincidencias(coincidencias)
    return _formatear_coincidencias(coincidencias)


def _rg(ctx: Contexto) -> str | None:
    """Ruta absoluta de rg fuera del proyecto, o None para usar el motor de Python.

    La primera comprobación con ``shutil.which`` (llamada por el módulo) la necesita el fixture ``motor``
    de las pruebas, que fuerza el motor de Python sustituyéndola: no se debe quitar. La ruta que se
    ejecuta la da resolver_programa, que nunca devuelve un rg plantado en el proyecto.
    """
    if shutil.which("rg") is None:
        return None
    from panzuda.herramientas.cli import resolver_programa

    try:
        return resolver_programa("rg", path=os.environ.get("PATH", ""), raiz=ctx.confinamiento.raiz)
    except ErrorHerramienta:
        return None  # el único rg está en el proyecto (o no es ejecutable): motor de Python


async def _buscar(args: dict[str, Any], ctx: Contexto) -> str:
    base = _resolver(ctx, args.get("ruta"))
    if not base.exists():
        raise ErrorHerramienta(f"No existe '{args.get('ruta')}'.")
    rg = _rg(ctx)
    if rg:
        return await _buscar_rg(rg, args["regex"], base, args.get("glob"), ctx)
    return await asyncio.to_thread(_buscar_python, args["regex"], base, args.get("glob"), ctx)


BUSCAR = Herramienta(
    nombre="buscar",
    descripcion=(
        "Busca una expresión regular en los archivos del directorio de trabajo y devuelve 'ruta:línea:texto'. "
        f"Máximo {MAX_COINCIDENCIAS} coincidencias. Los archivos de secretos (.env, *.key, *.pem…) se excluyen."
    ),
    parametros={
        "type": "object",
        "properties": {
            "regex": {"type": "string"},
            "ruta": {"type": "string", "description": "Archivo o directorio (por defecto '.')."},
            "glob": {"type": "string", "description": "Filtra archivos, p. ej. '*.py'."},
        },
        "required": ["regex"],
        "additionalProperties": False,
    },
    categoria="lectura",
    ejecutar=_buscar,
    rutas_objetivo=lambda a: [a.get("ruta") or "."],
)
