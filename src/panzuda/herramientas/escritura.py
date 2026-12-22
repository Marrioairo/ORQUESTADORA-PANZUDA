"""Herramientas de escritura: editar y escribir_archivo (spec §5). Siempre dentro del confinamiento."""

from __future__ import annotations

import asyncio
import difflib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.rutas import FueraDelDirectorio

MAX_BYTES_EDITAR = 5 * 1024 * 1024
MAX_LINEAS_DIFF = 400
MAX_LINEAS_CONTENIDO = 200
_BOM = b"\xef\xbb\xbf"
_BOM_TEXTO = "\ufeff"


# Este módulo debe importarse por primera vez desde el hilo principal (lo hace registro_completo()
# al crear Estado o al validar reglas): _leer_umask cambia el umask del proceso un instante.
def _leer_umask() -> int:
    # os.umask solo se puede leer cambiándolo, y afecta a todo el proceso: se hace una vez, al
    # importar (antes de que haya hilos escribiendo), nunca desde to_thread.
    actual = os.umask(0o077)
    os.umask(actual)
    return actual


_UMASK = _leer_umask()


def _sin_bom(texto: str) -> str:
    """leer_archivo muestra el BOM como U+FEFF y el modelo lo copia: no debe duplicarse."""
    return texto[1:] if texto.startswith(_BOM_TEXTO) else texto


@dataclass
class _Texto:
    contenido: str
    bom: bool
    crlf: bool
    crudo: bytes = b""  # bytes leídos: el original que guarda el registro de cambios (F10 §2.1)


def _resolver(ctx: Contexto, ruta: str) -> tuple[Path, str]:
    if not ruta.strip():
        raise ErrorHerramienta("falta la ruta del archivo.")
    try:
        real = ctx.confinamiento.resolver(ruta)
    except FueraDelDirectorio as e:
        raise ErrorHerramienta(f"Denegado: {e}.") from None
    if real == ctx.confinamiento.raiz or real.is_dir():
        raise ErrorHerramienta(f"'{ruta}' es un directorio.")
    return real, ctx.confinamiento.relativa(real)


def _leer_texto(real: Path, ruta: str) -> _Texto:
    if real.stat().st_size > MAX_BYTES_EDITAR:
        raise ErrorHerramienta(f"'{ruta}' supera {MAX_BYTES_EDITAR // (1024 * 1024)} MB; no se edita.")
    datos = real.read_bytes()
    if b"\x00" in datos[:8192]:
        raise ErrorHerramienta(f"'{ruta}' parece binario; no se edita.")
    bom = datos.startswith(_BOM)
    try:
        texto = datos[len(_BOM) :].decode("utf-8") if bom else datos.decode("utf-8")
    except UnicodeDecodeError:
        raise ErrorHerramienta(f"'{ruta}' no es UTF-8; no se edita.") from None
    return _Texto(texto, bom, "\r\n" in texto, datos)


def _escribir_atomico(real: Path, contenido: str, bom: bool) -> bytes:
    """Escribe el texto de forma atómica y devuelve los bytes escritos (F10 §2.1)."""
    return escribir_bytes_atomico(real, (_BOM if bom else b"") + contenido.encode("utf-8"))


def escribir_bytes_atomico(real: Path, datos: bytes) -> bytes:
    """Escribe en un temporal del mismo directorio y lo renombra; conserva los permisos si existía."""
    # Un archivo nuevo recibe los permisos normales (0666 & ~umask), no los 0600 de mkstemp.
    modo = stat.S_IMODE(real.stat().st_mode) if real.exists() else 0o666 & ~_UMASK
    real.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{real.name}.", suffix=".tmp", dir=real.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(datos)
        os.chmod(tmp, modo)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return datos


def _escribir_registrado(
    ctx: Contexto, real: Path, rel: str, original: _Texto | None, contenido: str, bom: bool
) -> None:
    """Escribe pasando por el registro de cambios si lo hay (F10 §2.1): sin registro no hay escritura."""
    cambios = ctx.cambios
    if cambios is None:
        _escribir_atomico(real, contenido, bom)
        return
    actual = original.crudo if original is not None else None
    marca = cambios.antes_de_escribir(rel, actual)
    try:
        escritos = _escribir_atomico(real, contenido, bom)
    except BaseException:
        cambios.anular(marca)
        raise
    if escritos == actual:
        cambios.anular(marca)  # escribir lo mismo no cuenta como cambio
    else:
        cambios.confirmar(marca, escritos)


def diff_unificado(antes: str, despues: str, rel: str, nuevo: bool = False) -> str:
    lineas = list(
        difflib.unified_diff(
            antes.splitlines(),
            despues.splitlines(),
            fromfile="/dev/null" if nuevo else f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
        )
    )
    if len(lineas) > MAX_LINEAS_DIFF:
        resto = len(lineas) - MAX_LINEAS_DIFF
        lineas = lineas[:MAX_LINEAS_DIFF] + [f"[… diff truncado: {resto} líneas más]"]
    return "\n".join(lineas)


def _contar(diff: str) -> tuple[int, int]:
    mas = sum(1 for linea in diff.splitlines() if linea.startswith("+") and not linea.startswith("+++"))
    menos = sum(1 for linea in diff.splitlines() if linea.startswith("-") and not linea.startswith("---"))
    return mas, menos


# --- editar --------------------------------------------------------------------------


def _preparar_edicion(args: dict[str, Any], ctx: Contexto) -> tuple[Path, str, _Texto, str]:
    """Devuelve (ruta real, relativa, texto original, texto nuevo) o lanza ErrorHerramienta."""
    ruta, antiguo, nuevo = args["ruta"], _sin_bom(args["antiguo"]), _sin_bom(args["nuevo"])
    real, rel = _resolver(ctx, ruta)
    if not real.exists():
        raise ErrorHerramienta(f"'{ruta}' no existe; para crearlo usa escribir_archivo.")
    if not antiguo:
        raise ErrorHerramienta("'antiguo' no puede estar vacío.")
    if antiguo == nuevo:
        raise ErrorHerramienta("'antiguo' y 'nuevo' son iguales; no hay nada que cambiar.")
    original = _leer_texto(real, ruta)
    texto = original.contenido
    veces = texto.count(antiguo)
    if veces == 0 and original.crlf and "\r" not in antiguo:
        # El modelo suele escribir \n aunque el archivo use \r\n.
        antiguo, nuevo = antiguo.replace("\n", "\r\n"), nuevo.replace("\r\n", "\n").replace("\n", "\r\n")
        veces = texto.count(antiguo)
    if veces == 0:
        raise ErrorHerramienta(
            f"el texto 'antiguo' no aparece en '{ruta}'. Léelo de nuevo y copia el fragmento exacto."
        )
    if veces > 1:
        raise ErrorHerramienta(
            f"el texto 'antiguo' aparece {veces} veces en '{ruta}'; añade líneas de contexto para que sea único."
        )
    return real, rel, original, texto.replace(antiguo, nuevo, 1)


def _vista_editar(args: dict[str, Any], ctx: Contexto) -> str:
    try:
        _real, rel, original, nuevo = _preparar_edicion(args, ctx)
    except (ErrorHerramienta, OSError) as e:
        return f"(no se puede mostrar el diff: {e})"
    return diff_unificado(original.contenido, nuevo, rel)


def _mostrable(ctx: Contexto, rel: str, diff: str) -> str:
    """El diff para el modelo, salvo si una regla ``denegar`` le prohíbe leer el archivo (auditoría A2)."""
    return "(diff omitido: una regla denegar prohíbe leer este archivo)" if ctx.oculta(rel) else diff


async def _editar(args: dict[str, Any], ctx: Contexto) -> str:
    def hacer() -> str:
        real, rel, original, nuevo = _preparar_edicion(args, ctx)
        _escribir_registrado(ctx, real, rel, original, nuevo, original.bom)
        diff = diff_unificado(original.contenido, nuevo, rel)
        mas, menos = _contar(diff)
        return f"Editado {rel} (+{mas} −{menos} líneas).\n{_mostrable(ctx, rel, diff)}"

    return await asyncio.to_thread(hacer)


EDITAR = Herramienta(
    nombre="editar",
    descripcion=(
        "Sustituye en un archivo de texto el fragmento 'antiguo' por 'nuevo'. 'antiguo' debe aparecer "
        "exactamente una vez: copia el texto exacto (con su sangría) y añade contexto si se repite. "
        "Devuelve el diff."
    ),
    parametros={
        "type": "object",
        "properties": {
            "ruta": {"type": "string", "description": "Ruta relativa al directorio de trabajo."},
            "antiguo": {"type": "string", "description": "Texto exacto a sustituir (aparece una sola vez)."},
            "nuevo": {"type": "string", "description": "Texto que lo reemplaza."},
        },
        "required": ["ruta", "antiguo", "nuevo"],
        "additionalProperties": False,
    },
    categoria="escritura",
    ejecutar=_editar,
    rutas_objetivo=lambda a: [a.get("ruta", "")],
    vista_previa=_vista_editar,
)


# --- escribir_archivo ----------------------------------------------------------------


def _preparar_escritura(args: dict[str, Any], ctx: Contexto) -> tuple[Path, str, _Texto | None, str]:
    real, rel = _resolver(ctx, args["ruta"])
    contenido = _sin_bom(args["contenido"])
    original = _leer_texto(real, args["ruta"]) if real.exists() else None
    if original is not None and original.crlf and "\r" not in contenido:
        contenido = contenido.replace("\n", "\r\n")  # conserva el estilo de saltos de línea del archivo
    return real, rel, original, contenido


def _vista_escribir(args: dict[str, Any], ctx: Contexto) -> str:
    try:
        _real, rel, original, contenido = _preparar_escritura(args, ctx)
    except (ErrorHerramienta, OSError) as e:
        return f"(no se puede mostrar la vista previa: {e})"
    if original is not None:
        return diff_unificado(original.contenido, contenido, rel) or "(sin cambios)"
    lineas = contenido.splitlines()
    texto = "\n".join(lineas[:MAX_LINEAS_CONTENIDO])
    if len(lineas) > MAX_LINEAS_CONTENIDO:
        texto += f"\n[… {len(lineas) - MAX_LINEAS_CONTENIDO} líneas más]"
    return f"(archivo nuevo: {rel}, {len(lineas)} líneas)\n{texto}"


async def _escribir_archivo(args: dict[str, Any], ctx: Contexto) -> str:
    def hacer() -> str:
        real, rel, original, contenido = _preparar_escritura(args, ctx)
        bom = original.bom if original else args["contenido"].startswith(_BOM_TEXTO)
        _escribir_registrado(ctx, real, rel, original, contenido, bom)
        lineas = len(contenido.splitlines())
        if original is None:
            return f"Creado {rel} ({lineas} líneas)."
        diff = diff_unificado(original.contenido, contenido, rel)
        mas, menos = _contar(diff)
        return f"Sobrescrito {rel} (+{mas} −{menos} líneas).\n{_mostrable(ctx, rel, diff)}"

    return await asyncio.to_thread(hacer)


ESCRIBIR_ARCHIVO = Herramienta(
    nombre="escribir_archivo",
    descripcion=(
        "Crea un archivo de texto o reemplaza su contenido completo. Para cambios parciales en un "
        "archivo existente usa editar. Crea los directorios que falten."
    ),
    parametros={
        "type": "object",
        "properties": {
            "ruta": {"type": "string", "description": "Ruta relativa al directorio de trabajo."},
            "contenido": {"type": "string", "description": "Contenido completo del archivo."},
        },
        "required": ["ruta", "contenido"],
        "additionalProperties": False,
    },
    categoria="escritura",
    ejecutar=_escribir_archivo,
    rutas_objetivo=lambda a: [a.get("ruta", "")],
    vista_previa=_vista_escribir,
)
