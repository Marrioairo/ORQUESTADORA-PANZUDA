"""Herramienta ejecutar_comando (spec §5): shell del sistema, sin stdin, entorno filtrado y árbol matado."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import errno
import locale
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from typing import Any

from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta

ES_WINDOWS = sys.platform == "win32"
TIMEOUT_DEFECTO = 120
TIMEOUT_MAX = 600
# Lista de la spec (§5) ampliada tras la revisión Goldfish: PGPASSWORD, MYKEY, DATABASE_URL, CI_JOB_JWT…
# No incluye *AUTH*, que quitaría SSH_AUTH_SOCK y rompería git por ssh.
ENTORNO_EXCLUIR_DEFECTO = (
    "*_KEY",
    "*_KEY_*",
    "*KEY",
    "*APIKEY*",
    "*API_KEY*",
    "*TOKEN*",
    "*SECRET*",
    "*PASSWORD*",
    "*PASSWD*",
    "*_PAT",
    "*CREDENTIAL*",
    "DATABASE_URL",
    "*_DSN",
    "*_URI",
    "REDIS_URL",
    "*JWT*",
    "*_PASS",
    "PGPASS*",
    "*COOKIE*",
    "*_AUTH",
    "*__AUTH",
    "*AUTH_CONFIG*",
)
# Se conserva el principio y, sobre todo, el final (donde pytest y los compiladores resumen).
CABEZA = 4_000
COLA = 14_000
GRACIA_CIERRE_S = 2.0


def entorno_filtrado(
    base: Mapping[str, str], nombres: frozenset[str] | set[str], patrones: tuple[str, ...] | list[str]
) -> dict[str, str]:
    """Copia de ``base`` sin las variables nombradas ni las que coinciden con los patrones (sin mayúsculas)."""
    excluidos = {n.upper() for n in nombres}
    pats = [p.upper() for p in patrones]
    return {
        k: v for k, v in base.items() if k.upper() not in excluidos and not any(fnmatchcase(k.upper(), p) for p in pats)
    }


def argumentos_shell(comando: str, windows: bool = ES_WINDOWS) -> list[str]:
    if windows:
        prefijo = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $OutputEncoding=[Text.Encoding]::UTF8; "
        # Con -Command el código de salida es solo 0/1 según $?; se propaga el del último programa.
        sufijo = "\n$__pz = $?; if (-not $__pz) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }"
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", prefijo + comando + sufijo]
    return ["bash", "-c", comando]  # forma lógica: _ejecutar_comando pone la ruta absoluta (ruta_shell)


def ruta_sistema(*partes: str, entorno: Mapping[str, str] | None = None) -> str:
    """``%SystemRoot%\\System32\\<partes>`` como ruta de Windows, en cualquier plataforma.

    No busca en el PATH ni en el directorio actual, donde el modelo podría plantar un ejecutable.
    SystemRoot lo controla el usuario, no el modelo; si falta o no es ``X:\\…``, se usa C:\\Windows.
    """
    valores = os.environ if entorno is None else entorno
    raiz = next((v for k, v in valores.items() if k.upper() == "SYSTEMROOT"), "")
    ruta = PureWindowsPath(raiz)
    if not (ruta.drive and ruta.drive[1:] == ":" and ruta.is_absolute()):  # ni UNC ni relativa
        ruta = PureWindowsPath("C:\\Windows")
    return str(ruta.joinpath("System32", *partes))


def argumentos_taskkill(pid: int, entorno: Mapping[str, str] | None = None) -> list[str]:
    return [ruta_sistema("taskkill.exe", entorno=entorno), "/T", "/F", "/PID", str(pid)]


def ruta_shell(raiz: Path, windows: bool = ES_WINDOWS, entorno: Mapping[str, str] | None = None) -> str:
    """Ruta absoluta del shell de ejecutar_comando, nunca uno plantado en el proyecto."""
    if windows:
        return ruta_sistema("WindowsPowerShell", "v1.0", "powershell.exe", entorno=entorno)
    # Importación diferida: cli importa este módulo en su nivel superior.
    from panzuda.herramientas.cli import resolver_programa

    valores = os.environ if entorno is None else entorno
    try:
        return resolver_programa("bash", path=valores.get("PATH", ""), raiz=raiz, windows=False)
    except ErrorHerramienta:
        if Path("/bin/bash").is_file():  # ubicación del sistema: no se compara con la raíz
            return "/bin/bash"
        raise ErrorHerramienta(
            "no se encontró bash en el PATH (solo directorios absolutos, fuera del proyecto)."
        ) from None


def matar_arbol(proc: asyncio.subprocess.Process) -> None:
    """Mata el proceso y todos sus descendientes (spec §5)."""
    if ES_WINDOWS:
        if proc.returncode is None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    argumentos_taskkill(proc.pid),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        return
    # start_new_session=True: el pid del shell es también el id de su grupo de procesos.
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def _es_utf8(datos: bytes, *, cortado_inicio: bool = False, cortado_fin: bool = False) -> bool:
    """UTF-8 válido, tolerando un carácter cortado solo en los bordes donde se recortó la salida."""
    inicio = 0
    if cortado_inicio:
        while inicio < min(3, len(datos)) and 0x80 <= datos[inicio] <= 0xBF:
            inicio += 1  # bytes de continuación: el carácter empezó antes del corte
    try:
        codecs.getincrementaldecoder("utf-8")().decode(datos[inicio:], final=not cortado_fin)
    except UnicodeDecodeError:
        return False
    return True


def decodificar(
    datos: bytes, alternativa: str | None = None, *, cortado_inicio: bool = False, cortado_fin: bool = False
) -> str:
    """UTF-8; si no lo es, la codificación ``alternativa`` (la local: cp1252 en muchos Windows).

    En Windows, muchos programas (Python incluido) escriben en un tubo con la codificación local.
    Si la salida ya contiene caracteres UTF-8 multibyte válidos, es UTF-8 con algún byte suelto:
    se reemplaza ese byte en lugar de convertir todo el texto en mojibake.
    """
    utf8 = datos.decode("utf-8", errors="replace")
    if not alternativa or _es_utf8(datos, cortado_inicio=cortado_inicio, cortado_fin=cortado_fin):
        return utf8
    if any(c > "\x7f" and c != "\ufffd" for c in utf8):
        return utf8
    try:
        return datos.decode(alternativa)
    except (UnicodeDecodeError, LookupError):
        return utf8


class _Salida:
    """Acumula la salida conservando cabeza y cola, sin límite de memoria."""

    def __init__(self) -> None:
        self.cabeza = bytearray()
        self.cola = bytearray()
        self.omitidos = 0

    def agregar(self, datos: bytes) -> None:
        if len(self.cabeza) < CABEZA:
            falta = CABEZA - len(self.cabeza)
            self.cabeza += datos[:falta]
            datos = datos[falta:]
        self.cola += datos
        if len(self.cola) > COLA:
            exceso = len(self.cola) - COLA
            self.omitidos += exceso
            del self.cola[:exceso]

    def texto(self) -> str:
        alternativa = locale.getpreferredencoding(False)

        def dec(b: bytes, inicio: bool = False, fin: bool = False) -> str:
            texto = decodificar(b, alternativa, cortado_inicio=inicio, cortado_fin=fin)
            return texto.replace("\r\n", "\n")

        if self.omitidos:
            aviso = f"\n[… omitidos {self.omitidos} bytes de salida …]\n"
            return dec(bytes(self.cabeza), fin=True) + aviso + dec(bytes(self.cola), inicio=True)
        return dec(bytes(self.cabeza + self.cola))


@dataclass
class ResultadoProceso:
    codigo: int | None
    salida: str
    errores: str
    agotado: bool


def _error_lanzamiento(e: Exception) -> ErrorHerramienta:
    if isinstance(e, ValueError) and "null" in str(e).lower():
        return ErrorHerramienta("un argumento contiene un carácter nulo (\\0).")
    if isinstance(e, OSError) and (e.errno == errno.E2BIG or getattr(e, "winerror", None) == 206):
        return ErrorHerramienta("la línea de órdenes es demasiado larga; usa la entrada estándar.")
    if isinstance(e, FileNotFoundError):
        return ErrorHerramienta(f"no se encontró el programa o el directorio de trabajo ({e.filename}).")
    return ErrorHerramienta(f"no se pudo lanzar el programa: {e}")


async def ejecutar_proceso(
    argv: list[str],
    ctx: Contexto,
    timeout_s: int,
    *,
    entrada: bytes | None = None,
    separar_stderr: bool = False,
    entorno_extra: Mapping[str, str] | None = None,
    entorno: Mapping[str, str] | None = None,
) -> ResultadoProceso:
    """Ejecuta ``argv`` sin shell (F5.5 §2.1): entorno filtrado, cwd en la raíz y árbol matado.

    ``entrada`` se escribe en stdin desde una tarea concurrente con la lectura, para no bloquearse si
    el programa escribe antes de leer. ``entorno_extra`` se añade después del filtrado;
    ``entorno`` lo sustituye entero (F12.1 §2.2).
    """
    if entorno is not None and entorno_extra is not None:
        raise ValueError("entorno y entorno_extra no se pueden dar a la vez")
    if entorno is None:
        patrones = (*ENTORNO_EXCLUIR_DEFECTO, *ctx.entorno_patrones)  # la configuración solo añade
        entorno = {**entorno_filtrado(os.environ, ctx.entorno_nombres, patrones), **(entorno_extra or {})}
    extra: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if ES_WINDOWS
        else {"start_new_session": True}
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.DEVNULL if entrada is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if separar_stderr else subprocess.STDOUT,
            cwd=str(ctx.confinamiento.raiz),
            env=dict(entorno),
            **extra,
        )
    except (ValueError, OSError) as e:
        raise _error_lanzamiento(e) from None

    salida, errores = _Salida(), _Salida()

    async def leer(flujo: asyncio.StreamReader, destino: _Salida) -> None:
        while datos := await flujo.read(65536):
            destino.agregar(datos)

    async def escribir(datos: bytes) -> None:
        assert proc.stdin is not None
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(datos)
            await proc.stdin.drain()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            proc.stdin.close()

    async def salir() -> None:
        # No se usa proc.wait(): en Python 3.11 no vuelve hasta que se cierran los tubos, y un
        # proceso en segundo plano puede heredarlos. returncode se fija en cuanto el programa termina.
        while proc.returncode is None:
            await asyncio.sleep(0.05)

    assert proc.stdout is not None
    lectores = [asyncio.ensure_future(leer(proc.stdout, salida))]
    if proc.stderr is not None:
        lectores.append(asyncio.ensure_future(leer(proc.stderr, errores)))
    escritor = asyncio.ensure_future(escribir(entrada)) if entrada is not None else None
    tareas = [*lectores, *([escritor] if escritor else [])]
    lectura = asyncio.gather(*lectores)
    agotado = False
    try:
        try:
            await asyncio.wait_for(salir(), timeout_s)
        except TimeoutError:
            agotado = True
            matar_arbol(proc)
            await asyncio.wait_for(salir(), 10)
        # Un proceso en segundo plano puede heredar la salida y mantener el tubo abierto.
        try:
            await asyncio.wait_for(asyncio.shield(lectura), GRACIA_CIERRE_S)
        except TimeoutError:
            matar_arbol(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(lectura), GRACIA_CIERRE_S)
    except asyncio.CancelledError:
        matar_arbol(proc)  # Ctrl+C: no deja procesos huérfanos
        raise
    finally:
        if not ES_WINDOWS:
            matar_arbol(proc)  # restos en segundo plano del mismo grupo
        for tarea in tareas:
            if not tarea.done():
                tarea.cancel()
        if not lectura.done():
            lectura.cancel()
        # Sin suprimir CancelledError: un Ctrl+C que llegue aquí no se pierde (m5).
        await asyncio.gather(*tareas, return_exceptions=True)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

    return ResultadoProceso(proc.returncode, salida.texto().rstrip("\n"), errores.texto().rstrip("\n"), agotado)


async def _ejecutar_comando(args: dict[str, Any], ctx: Contexto) -> str:
    comando: str = args["comando"]
    if not comando.strip():
        raise ErrorHerramienta("el comando está vacío.")
    timeout = int(args.get("timeout_s") or TIMEOUT_DEFECTO)
    argv = argumentos_shell(comando)
    argv[0] = ruta_shell(ctx.confinamiento.raiz)
    try:
        r = await ejecutar_proceso(argv, ctx, timeout)
    except ErrorHerramienta as e:
        if "no se encontró el programa" in str(e):
            raise ErrorHerramienta(str(e).replace("el programa", "el shell")) from None
        raise
    return formatear_resultado(r, timeout)


def formatear_resultado(r: ResultadoProceso, timeout: int) -> str:
    """Cabecera con el código (o el tiempo agotado) y la salida, como ejecutar_comando."""
    if r.agotado:
        cabecera = f"Tiempo agotado tras {timeout} s; el proceso se mató."
    else:
        cabecera = f"Código de salida: {r.codigo}."
    return cabecera + ("\n" + r.salida if r.salida else "\n(sin salida)")


EJECUTAR_COMANDO = Herramienta(
    nombre="ejecutar_comando",
    descripcion=(
        "Ejecuta un comando en el directorio de trabajo ("
        + ("PowerShell" if ES_WINDOWS else "bash")
        + ") y devuelve el código de salida con stdout y stderr juntos. No hay entrada estándar: los "
        f"comandos interactivos terminan. Tiempo máximo por defecto {TIMEOUT_DEFECTO} s (hasta {TIMEOUT_MAX})."
    ),
    parametros={
        "type": "object",
        "properties": {
            "comando": {"type": "string", "description": "Comando completo."},
            "timeout_s": {"type": "integer", "minimum": 1, "maximum": TIMEOUT_MAX},
        },
        "required": ["comando"],
        "additionalProperties": False,
    },
    categoria="ejecucion",
    ejecutar=_ejecutar_comando,
    comando=lambda a: a.get("comando") if isinstance(a.get("comando"), str) else None,
    vista_previa=lambda a, _ctx: f"$ {a.get('comando', '')}",
)
