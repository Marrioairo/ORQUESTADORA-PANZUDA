"""Invocación segura de git (F10.1, spec 2026-12-19-f101-git.md §2.1 y §6–§6.5).

El modelo puede escribir cualquier archivo dentro de la raíz, incluido ``.git/``. Por eso cada llamada:

- usa un git de fuera de la raíz, con un PATH y un LD_LIBRARY_PATH sin directorios de la raíz;
- anula con ``-c`` hooks, fsmonitor, pager, diff externo, gpg y todos los filtros configurados;
- rechaza la configuración que puede ejecutar programas si viene de ``.git/config`` o de un archivo
  dentro de la raíz, y un repositorio que cambió de ubicación desde la instantánea de confianza.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from panzuda.herramientas import ErrorHerramienta
from panzuda.herramientas.cli import path_seguro, resolver_programa, ruta_path
from panzuda.herramientas.ejecucion import ENTORNO_EXCLUIR_DEFECTO, entorno_filtrado, matar_arbol
from panzuda.herramientas.rutas import ES_WINDOWS, Confinamiento

if TYPE_CHECKING:
    from panzuda.herramientas import Contexto

VERSION_MINIMA = (2, 26)
TIMEOUT_S = 30
MAX_SALIDA = 32 * 1024 * 1024
MAX_FILTROS = 64
MAX_MENSAJE = 200
MAX_STDERR = 2000

_PRIMEROS = {"include", "includeif", "filter", "credential", "gpg", "pager"}
_ULTIMOS = {
    "command",
    "cmd",
    "textconv",
    "driver",
    "clean",
    "smudge",
    "process",
    "program",
    "helper",
    "sshcommand",
    "gitproxy",
    "askpass",
    "editor",
    "fsmonitor",
    "hookspath",
    "pager",
    "alternaterefscommand",
    "packobjectshook",
    "external",
}
_COMPLETAS = {"core.worktree", "core.sshcommand", "sequence.editor", "uploadpack.packobjectshook"}
# Variables que pueden cargar bibliotecas o módulos desde la raíz (§6.2 MN3, §6.3).
_QUITAR = ("LD_PRELOAD", "LD_AUDIT", "DYLD_INSERT_LIBRARIES", "GCONV_PATH", "PATH")
_LISTAS_BIBLIOTECAS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH")
_OPERACIONES = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
_versiones: dict[str, tuple[int, ...]] = {}


class ErrorGit(ErrorHerramienta):
    """Fallo esperado de git; el mensaje nunca contiene valores de la configuración."""


# --- validaciones puras --------------------------------------------------------------------------


def clave_peligrosa(clave: str) -> bool:
    """Clave de configuración que puede hacer que git ejecute un programa (§2.1.5)."""
    clave = clave.lower()
    partes = clave.split(".")
    return partes[0] in _PRIMEROS or partes[-1] in _ULTIMOS or clave in _COMPLETAS


def _invisible(texto: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in texto)


def validar_mensaje(texto: str) -> str:
    """Mensaje de commit de una línea (§2.6). Devuelve el texto sin espacios en los extremos."""
    limpio = texto.strip()
    if not limpio:
        raise ValueError("el mensaje está vacío")
    if len(limpio) > MAX_MENSAJE:
        raise ValueError(f"el mensaje supera {MAX_MENSAJE} caracteres")
    if _invisible(limpio):
        raise ValueError("el mensaje tiene saltos de línea o caracteres de control o invisibles")
    return limpio


def validar_rama(nombre: str) -> None:
    if not nombre or nombre.startswith("-") or "@{" in nombre or _invisible(nombre) or " " in nombre:
        raise ErrorGit(f"nombre de rama no válido: {nombre!r}.")


# --- instantánea de confianza (§6 B2) ----------------------------------------------------------------


@dataclass(frozen=True)
class Instantanea:
    toplevel: Path
    git_dir: Path
    common_dir: Path
    alternates: str | None


@dataclass
class EstadoGit:
    """Lo que panzuda sabe del repositorio; vive en Estado y se comparte por referencia en Contexto."""

    tomada: bool = False
    instantanea: Instantanea | None = None

    async def preparar(self, ctx: Contexto) -> None:
        """Toma la instantánea antes del primer turno del modelo (idempotente)."""
        if self.tomada:
            return
        self.tomada = True
        try:
            base = await _Base.crear(ctx)
            self.instantanea = await base.instantanea()
        except ErrorGit:
            self.instantanea = None


def _huella_alternates(common_dir: Path) -> str | None:
    ruta = common_dir / "objects" / "info" / "alternates"
    try:
        return hashlib.sha256(ruta.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
    except OSError:
        return "ilegible"


# --- ejecución ---------------------------------------------------------------------------------------


@dataclass
class Resultado:
    codigo: int
    salida: bytes
    errores: str


def dir_hooks(confinamiento: Confinamiento) -> Path:
    """Directorio vacío de fuera de la raíz para ``core.hooksPath`` y ``gpg.program`` (§6.1 M-N2)."""
    from panzuda.sesiones import dir_datos

    ruta = dir_datos() / "git-sin-hooks"
    try:
        ruta.mkdir(parents=True, exist_ok=True)
        real = ruta.resolve()
        vacio = not any(real.iterdir())
    except OSError as e:
        raise ErrorGit(f"no se pudo preparar el directorio sin hooks ({e.strerror or e}).") from None
    if confinamiento.contiene(real) or not vacio:
        raise ErrorGit(
            f"el directorio sin hooks ({real}) está dentro del proyecto o no está vacío; panzuda no ejecuta git."
        )
    return real


def _entorno(ctx: Contexto) -> dict[str, str]:
    """Entorno de git: sin secretos, sin GIT_*, sin variables de carga de bibliotecas y con listas saneadas."""
    raiz = ctx.confinamiento.raiz
    base = entorno_filtrado(os.environ, ctx.entorno_nombres, (*ENTORNO_EXCLUIR_DEFECTO, *ctx.entorno_patrones))
    entorno = {k: v for k, v in base.items() if not k.upper().startswith("GIT_") and k.upper() not in _QUITAR}
    for nombre in _LISTAS_BIBLIOTECAS:
        entorno.pop(nombre, None)
        valor = path_seguro(os.environ.get(nombre, ""), raiz, windows=False) if not ES_WINDOWS else ""
        if valor:
            entorno[nombre] = valor
    entorno["PATH"] = path_seguro(ruta_path(), raiz)
    entorno.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_EDITOR": "true",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    if ES_WINDOWS:
        entorno["NoDefaultCurrentDirectoryInExePath"] = "1"
    return entorno


def _opciones_fijas(hooks: Path) -> list[str]:
    nada = str(hooks / "nada")
    pares = [
        "core.fsmonitor=false",
        f"core.hooksPath={hooks}",
        "core.pager=cat",
        "diff.external=",
        "core.quotepath=false",
        "color.ui=false",
        "core.untrackedCache=false",
        "protocol.allow=never",
        "diff.ignoreSubmodules=all",
        "submodule.recurse=false",
        "status.submoduleSummary=false",
        "gc.auto=0",
        "maintenance.auto=false",
        "safe.bareRepository=explicit",
        "commit.gpgSign=false",
        "tag.gpgSign=false",
        "log.showSignature=false",
        f"gpg.program={nada}",
        f"gpg.ssh.program={nada}",
        f"gpg.x509.program={nada}",
    ]
    return [x for par in pares for x in ("-c", par)]


async def _proceso(
    argv: list[str], cwd: Path, entorno: dict[str, str], entrada: bytes | None, timeout_s: int
) -> Resultado:
    extra: dict[str, object] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if ES_WINDOWS
        else {"start_new_session": True}
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.DEVNULL if entrada is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=entorno,
            **extra,  # type: ignore[arg-type]
        )
    except OSError as e:
        raise ErrorGit(f"no se pudo lanzar git ({e.strerror or e}).") from None
    try:
        salida, errores = await asyncio.wait_for(proc.communicate(entrada), timeout_s)
    except TimeoutError:
        matar_arbol(proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 10)
        raise ErrorGit(f"git no terminó en {timeout_s} s ({argv_corto(argv)}).") from None
    except asyncio.CancelledError:
        matar_arbol(proc)
        raise
    if len(salida) > MAX_SALIDA:
        raise ErrorGit("la salida de git es demasiado grande.")
    texto_err = errores.decode("utf-8", errors="replace").strip()
    return Resultado(proc.returncode if proc.returncode is not None else -1, salida, texto_err)


def argv_corto(argv: list[str]) -> str:
    sin_c = []
    saltar = False
    for x in argv[1:]:
        if saltar:
            saltar = False
            continue
        if x == "-c":
            saltar = True
            continue
        sin_c.append(x)
    return "git " + " ".join(a for a in sin_c if not a.startswith("--no-pager") and a != "--literal-pathspecs")[:120]


class _Base:
    """git resuelto y opciones fijas, sin comprobar aún la configuración ni la ubicación."""

    def __init__(self, ctx: Contexto, programa: str, hooks: Path) -> None:
        self.ctx = ctx
        self.raiz = ctx.confinamiento.raiz
        self.programa = programa
        self.entorno = _entorno(ctx)
        self.opciones = _opciones_fijas(hooks)

    @classmethod
    async def crear(cls, ctx: Contexto) -> _Base:
        raiz = ctx.confinamiento.raiz
        try:
            programa = resolver_programa("git", path=ruta_path(), raiz=raiz)
        except ErrorHerramienta:
            raise ErrorGit("git no está instalado o no está en el PATH (fuera del proyecto).") from None
        base = cls(ctx, programa, dir_hooks(ctx.confinamiento))
        await base._comprobar_version()
        return base

    async def _comprobar_version(self) -> None:
        if self.programa not in _versiones:
            r = await self.bruto("--version")
            m = re.search(rb"(\d+)\.(\d+)", r.salida)
            _versiones[self.programa] = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if _versiones[self.programa] < VERSION_MINIMA:
            v = ".".join(map(str, _versiones[self.programa]))
            raise ErrorGit(f"panzuda necesita git 2.26 o posterior (encontrado {v}).")

    async def bruto(self, *args: str, entrada: bytes | None = None, extra: list[str] | None = None) -> Resultado:
        argv = [self.programa, "--no-pager", "--literal-pathspecs", *self.opciones, *(extra or []), *args]
        return await _proceso(argv, self.raiz, self.entorno, entrada, TIMEOUT_S)

    async def instantanea(self) -> Instantanea:
        return (await self.ubicacion())[0]

    async def ubicacion(self) -> tuple[Instantanea, str]:
        """Instantánea y prefijo de la raíz respecto a toplevel (``rev-parse --show-prefix``)."""
        r = await self.bruto("rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir", "--show-prefix")
        lineas = r.salida.decode("utf-8", errors="replace").splitlines()
        if r.codigo != 0 or len(lineas) < 3:
            raise ErrorGit("el directorio de trabajo no es un repositorio git.")
        prefijo = lineas[3] if len(lineas) > 3 else ""
        toplevel = Path(lineas[0]).resolve()
        git_dir = Path(lineas[1]).resolve()
        comun = Path(lineas[2])
        common_dir = (comun if comun.is_absolute() else self.raiz / comun).resolve()
        return Instantanea(toplevel, git_dir, common_dir, _huella_alternates(common_dir)), prefijo


# --- repositorio ---------------------------------------------------------------------------------------


@dataclass
class EntradaEstado:
    xy: str
    ruta: str  # relativa a la raíz; «<fuera de la raíz>» si no lo está
    origen: str | None = None


@dataclass
class Repo:
    base: _Base
    toplevel: Path
    prefijo: str  # de la raíz respecto a toplevel, con «/» final o vacío
    filtros: tuple[str, ...] = field(default_factory=tuple)

    @property
    def raiz(self) -> Path:
        return self.base.raiz

    def _neutralizar(self) -> list[str]:
        extra = []
        for nombre in self.filtros:
            for var, valor in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")):
                extra += ["-c", f"filter.{nombre}.{var}={valor}"]
        return extra

    async def ejecutar(self, *args: str, entrada: bytes | None = None) -> Resultado:
        return await self.base.bruto(*args, entrada=entrada, extra=self._neutralizar())

    async def git(self, *args: str, entrada: bytes | None = None) -> bytes:
        r = await self.ejecutar(*args, entrada=entrada)
        if r.codigo != 0:
            raise ErrorGit(f"{argv_corto(['git', *args])} falló: {r.errores[:MAX_STDERR] or f'código {r.codigo}'}")
        return r.salida

    def relativa(self, ruta_top: str) -> str:
        if self.prefijo and not ruta_top.startswith(self.prefijo):
            return "<fuera de la raíz>"
        return ruta_top[len(self.prefijo) :]

    async def estado(self) -> list[EntradaEstado]:
        datos = await self.git(
            "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all", "--", "."
        )
        trozos = datos.decode("utf-8", errors="replace").split("\0")
        entradas: list[EntradaEstado] = []
        i = 0
        while i < len(trozos):
            t = trozos[i]
            i += 1
            if len(t) < 4:
                continue
            xy, ruta = t[:2], t[3:]
            origen = None
            if "R" in xy or "C" in xy:
                origen = self.relativa(trozos[i]) if i < len(trozos) else None
                i += 1
            entradas.append(EntradaEstado(xy, self.relativa(ruta), origen))
        return entradas

    async def git_por_lotes(self, *args: str, rutas: list[str], lote: int = 50) -> bytes:
        """``git <args> -- <rutas>`` en lotes, para no superar el límite de la línea de órdenes de Windows."""
        partes = [await self.git(*args, "--", *rutas[i : i + lote]) for i in range(0, len(rutas), lote)]
        return b"".join(partes)

    async def rama(self) -> str | None:
        r = await self.ejecutar("symbolic-ref", "--short", "-q", "HEAD")
        return r.salida.decode("utf-8", errors="replace").strip() or None if r.codigo == 0 else None

    async def sin_commits(self) -> bool:
        return (await self.ejecutar("rev-parse", "-q", "--verify", "HEAD")).codigo != 0

    async def _git_path(self, nombre: str) -> Path:
        ruta = Path((await self.git("rev-parse", "--git-path", nombre)).decode("utf-8", errors="replace").strip())
        return ruta if ruta.is_absolute() else self.raiz / ruta

    async def operacion_en_curso(self) -> str | None:
        for nombre in _OPERACIONES:
            if (await self._git_path(nombre)).exists():
                return nombre
        return None

    async def filtros_de(self, rutas: list[str]) -> dict[str, str]:
        """Ruta → valor del atributo ``filter`` (solo las que lo tienen activo; §6.4)."""
        entrada = b"".join(r.encode("utf-8") + b"\0" for r in rutas)
        datos = await self.git("check-attr", "filter", "-z", "--stdin", entrada=entrada)
        trozos = datos.decode("utf-8", errors="replace").split("\0")
        activos = {}
        for i in range(0, len(trozos) - 2, 3):
            ruta, valor = trozos[i], trozos[i + 2]
            if valor not in ("unspecified", "unset"):
                activos[ruta] = valor or "(vacío)"
        return activos

    async def arbol_vacio(self) -> str:
        return (await self.git("hash-object", "-t", "tree", "--stdin", entrada=b"")).decode().strip()

    async def commit(self, rutas: list[str], mensaje: str) -> str:
        """``add`` + ``commit --only`` de ``rutas`` (relativas a la raíz). Devuelve el hash corto."""
        lock = await self._git_path("index.lock")
        if lock.exists():
            raise ErrorGit(
                f"existe {lock.name} (otra operación de git en curso o un fallo anterior); si no hay ninguna, bórralo."
            )
        entrada = b"".join(r.encode("utf-8") + b"\0" for r in rutas)
        await self.git("add", "--pathspec-from-file=-", "--pathspec-file-nul", entrada=entrada)
        try:
            await self.git(
                "commit",
                "--only",
                "--no-verify",
                f"--message={mensaje}",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
                entrada=entrada,
            )
        except ErrorGit as e:
            raise ErrorGit(f"{e} Los archivos pueden quedar preparados en el índice (git restore --staged).") from None
        return (await self.git("rev-parse", "--short", "HEAD")).decode().strip()


def _carpetas_personales() -> list[Path]:
    rutas = [Path.home()]
    for nombre in ("HOME", "XDG_CONFIG_HOME", "GNUPGHOME"):
        if valor := os.environ.get(nombre):
            rutas.append(Path(valor))
    reales = []
    for r in rutas:
        with contextlib.suppress(OSError, RuntimeError):
            reales.append(r.resolve())
    return reales


def _adoptable(inst: Instantanea, raiz: Path) -> bool:
    punto_git = inst.toplevel / ".git"
    return (
        punto_git.is_dir()
        and not punto_git.is_symlink()
        and inst.git_dir == inst.common_dir == punto_git.resolve()
        and (raiz == inst.toplevel or raiz.is_relative_to(inst.toplevel))
        and inst.alternates is None
    )


def _leer_config(datos: bytes) -> list[tuple[str, str, str]]:
    """(ámbito, origen, clave) de ``config --list --show-origin --show-scope --null``."""
    trozos = datos.decode("utf-8", errors="replace").split("\0")
    entradas = []
    for i in range(0, len(trozos) - 2, 3):
        ambito, origen, clave_valor = trozos[i], trozos[i + 1], trozos[i + 2]
        entradas.append((ambito, origen, clave_valor.split("\n", 1)[0]))
    return entradas


def _dentro(confinamiento: Confinamiento, origen: str) -> Path | None:
    if not origen.startswith("file:"):
        return None
    ruta = Path(origen[5:])
    if not ruta.is_absolute():
        ruta = confinamiento.raiz / ruta
    try:
        real = ruta.resolve()
    except (OSError, RuntimeError):
        return None
    return real if confinamiento.contiene(real) else None


def _filtros(entradas: list[tuple[str, str, str]]) -> tuple[str, ...]:
    nombres: list[str] = []
    for ambito, _origen, clave in entradas:
        if ambito == "command" or not clave.lower().startswith("filter."):
            continue
        if clave.count(".") < 2:
            continue  # filter.<var> sin subsección: git no lo usa
        nombre = clave[len("filter.") : clave.rfind(".")]
        if "=" in nombre or _invisible(nombre) or "\ufffd" in nombre:
            raise ErrorGit(
                "la configuración de git tiene un nombre de filtro no válido; panzuda no puede neutralizarlo."
            )
        if nombre not in nombres:
            nombres.append(nombre)
    if len(nombres) > MAX_FILTROS:
        raise ErrorGit(f"la configuración de git tiene más de {MAX_FILTROS} filtros; panzuda no la usa.")
    return tuple(nombres)


async def abrir_repo(ctx: Contexto, *, adoptar: bool = False) -> Repo:
    """Repositorio de la raíz tras todas las comprobaciones (§2.1, §6–§6.5)."""
    confinamiento = ctx.confinamiento
    for carpeta in _carpetas_personales():
        if confinamiento.contiene(carpeta):
            raise ErrorGit(
                f"el directorio de trabajo contiene tu carpeta personal o tu configuración ({carpeta}): el modelo "
                "podría cambiar la configuración de git o gpg; panzuda no usa git aquí. Arranca panzuda en la "
                "carpeta del proyecto."
            )
    estado_git = ctx.git
    if estado_git is None:
        raise ErrorGit("git no está disponible en este contexto.")
    base = await _Base.crear(ctx)
    # Primero la configuración (no ejecuta nada): así el mensaje nombra la clave aunque, como core.worktree,
    # impida a rev-parse encontrar el repositorio.
    r = await base.bruto("config", "--list", "--show-origin", "--show-scope", "--null")
    if r.codigo != 0:
        raise ErrorGit(f"no se pudo leer la configuración de git: {r.errores[:MAX_STDERR]}")
    entradas = _leer_config(r.salida)
    for ambito, origen, clave in entradas:
        if "\ufffd" in clave:
            raise ErrorGit(
                "la configuración de git tiene un nombre que no es UTF-8 válido; panzuda no puede neutralizarlo."
            )
        if ambito == "command":
            continue
        dentro = _dentro(confinamiento, origen)
        if ambito in ("local", "worktree"):
            if clave_peligrosa(clave):
                archivo = origen[5:] if origen.startswith("file:") else origen
                raise ErrorGit(
                    f"la configuración de git del repositorio ({archivo}) contiene «{clave}», que puede ejecutar "
                    "programas; panzuda no usa git en este repositorio hasta que la quites."
                )
        elif dentro is not None:
            raise ErrorGit(
                f"la configuración de git incluye {confinamiento.relativa(dentro)}, que está dentro del proyecto; "
                "panzuda no usa git aquí."
            )
    filtros = _filtros(entradas)
    actual, prefijo = await base.ubicacion()
    if not estado_git.tomada:
        if not adoptar:  # las herramientas del modelo nunca toman la instantánea
            raise ErrorGit("panzuda aún no ha comprobado el repositorio git de esta sesión.")
        estado_git.tomada, estado_git.instantanea = True, actual  # orden del usuario antes del primer turno
    if estado_git.instantanea is None:
        if not adoptar:
            raise ErrorGit(
                "no había repositorio git al arrancar panzuda; si lo creaste tú, ejecuta /git para que panzuda lo use."
            )
        if not _adoptable(actual, confinamiento.raiz):
            raise ErrorGit("el repositorio git no tiene la forma estándar (.git como directorio); panzuda no lo usa.")
        estado_git.instantanea = actual
    elif actual != estado_git.instantanea:
        raise ErrorGit(
            f"el repositorio git cambió de ubicación durante la sesión ({actual.git_dir}); panzuda no lo usa. "
            "Reinicia panzuda si el cambio es tuyo."
        )

    return Repo(base, actual.toplevel, prefijo, filtros)
