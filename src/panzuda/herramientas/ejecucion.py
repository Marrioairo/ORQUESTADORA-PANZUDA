"""Herramienta ejecutar_comando (spec §5): shell del sistema, sin stdin, entorno filtrado y árbol matado."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from fnmatch import fnmatchcase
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
    return [shutil.which("bash") or "/bin/bash", "-c", comando]


def matar_arbol(proc: asyncio.subprocess.Process) -> None:
    """Mata el proceso y todos sus descendientes (spec §5)."""
    if ES_WINDOWS:
        if proc.returncode is None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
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
        def dec(b: bytes) -> str:
            return b.decode("utf-8", errors="replace").replace("\r\n", "\n")

        if self.omitidos:
            aviso = f"\n[… omitidos {self.omitidos} bytes de salida …]\n"
            return dec(bytes(self.cabeza)) + aviso + dec(bytes(self.cola))
        return dec(bytes(self.cabeza + self.cola))


async def _ejecutar_comando(args: dict[str, Any], ctx: Contexto) -> str:
    comando: str = args["comando"]
    if not comando.strip():
        raise ErrorHerramienta("el comando está vacío.")
    timeout = int(args.get("timeout_s") or TIMEOUT_DEFECTO)
    patrones = (*ENTORNO_EXCLUIR_DEFECTO, *ctx.entorno_patrones)  # la configuración solo añade
    entorno = entorno_filtrado(os.environ, ctx.entorno_nombres, patrones)
    extra: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if ES_WINDOWS
        else {"start_new_session": True}
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argumentos_shell(comando),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(ctx.confinamiento.raiz),
            env=entorno,
            **extra,
        )
    except FileNotFoundError as e:
        raise ErrorHerramienta(f"no se encontró el shell ({e.filename}).") from None

    salida = _Salida()
    assert proc.stdout is not None
    stdout = proc.stdout

    async def leer() -> None:
        while datos := await stdout.read(65536):
            salida.agregar(datos)

    async def salir() -> None:
        # No se usa proc.wait(): en Python 3.11 no vuelve hasta que se cierran los tubos, y un
        # proceso en segundo plano puede heredarlos. returncode se fija en cuanto el shell termina.
        while proc.returncode is None:
            await asyncio.sleep(0.05)

    lector = asyncio.ensure_future(leer())
    agotado = False
    try:
        try:
            await asyncio.wait_for(salir(), timeout)
        except TimeoutError:
            agotado = True
            matar_arbol(proc)
            await asyncio.wait_for(salir(), 10)
        # Un proceso en segundo plano puede heredar la salida y mantener el tubo abierto.
        try:
            await asyncio.wait_for(asyncio.shield(lector), GRACIA_CIERRE_S)
        except TimeoutError:
            matar_arbol(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(lector), GRACIA_CIERRE_S)
    except asyncio.CancelledError:
        matar_arbol(proc)  # Ctrl+C: no deja procesos huérfanos
        raise
    finally:
        if not ES_WINDOWS:
            matar_arbol(proc)  # restos en segundo plano del mismo grupo
        if not lector.done():
            lector.cancel()
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

    texto = salida.texto().rstrip("\n")
    if agotado:
        cabecera = f"Tiempo agotado tras {timeout} s; el proceso se mató."
    else:
        cabecera = f"Código de salida: {proc.returncode}."
    return cabecera + ("\n" + texto if texto else "\n(sin salida)")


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
