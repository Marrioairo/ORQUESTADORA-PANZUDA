"""Cliente MCP por stdio y herramientas MCP (spec F5.6).

JSON-RPC 2.0 con un mensaje por línea. panzuda no declara capacidades de cliente: no hay sampling, roots
ni elicitation. Solo se usan ``initialize``, ``tools/list`` y ``tools/call``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from panzuda import __version__
from panzuda.alcance import NoReconocible, extraer_libre
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.cli import (
    RESERVADOS,
    ErrorPlantilla,
    _es_absoluta,
    entorno_pasado,
    leer_entorno_pasar,
    resolver_programa,
    ruta_path,
    validar_programa,
)
from panzuda.herramientas.ejecucion import (
    CABEZA,
    COLA,
    ENTORNO_EXCLUIR_DEFECTO,
    ES_WINDOWS,
    GRACIA_CIERRE_S,
    _error_lanzamiento,
    decodificar,
    entorno_filtrado,
    matar_arbol,
)
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import texto_valido
from panzuda.privacidad import DESCRIPCION, Privacidad

VERSION_CLIENTE = "2025-06-18"
VERSIONES = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
LIMITE_LINEA = 16 * 1024 * 1024
MAX_PAGINAS = 20
MAX_HERRAMIENTAS = 100
MAX_LOTE = 100
MAX_ARGUMENTOS = 1024 * 1024
MAX_ESQUEMA = 16 * 1024
MAX_DESCRIPCION = 1024
MAX_ERRORES = 4096
MAX_VISTA = 4000
MAX_PROFUNDIDAD = 32
TOPE_HERRAMIENTAS_PROVEEDOR = 128
TIMEOUT_DEFECTO = 120
TIMEOUT_MAX = 3600
ARRANQUE_DEFECTO = 30
ARRANQUE_MAX = 120
NOMBRE_SERVIDOR = re.compile(r"[a-z][a-z0-9]{0,19}")
NOMBRE_REMOTO = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_NOMBRE = 64
# Controles (salvo \n) e invisibles: bidi y anchura cero, que pueden esconder texto al usuario.
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
# Variables que hacen que un intérprete cargue código de un directorio (F5.6 §3, Goldfish de la diff M2).
_VARIABLES_DE_CARGA = ("VIRTUAL_ENV", "PYTHONPATH", "NODE_PATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE")
_CLAVES = {
    "comando",
    "timeout_s",
    "arranque_s",
    "auto",
    "entorno_pasar",
    "lectura",
    "incluir",
    "excluir",
    "directorio",
    "red",
    "objetivos",
    "cuerpo",
    "ubicacion",
}


# --- Configuración (§2.1) ---------------------------------------------------------------------


@dataclass(frozen=True)
class DeclaracionMcp:
    nombre: str
    comando: list[str] | tuple[str, ...]
    timeout_s: int = TIMEOUT_DEFECTO
    arranque_s: int = ARRANQUE_DEFECTO
    auto: bool = True
    entorno_pasar: tuple[str, ...] = ()
    lectura: frozenset[str] = frozenset()
    incluir: tuple[str, ...] = ("*",)
    excluir: tuple[str, ...] = ()
    directorio: str | None = None
    red: tuple[str, ...] = ()  # F8 §2.2: patrones de herramientas remotas de red
    objetivos: frozenset[str] = frozenset()  # claves de argumentos que son objetivos
    red_declarada: bool = False  # si la config trae 'red' (aunque sea vacía)
    cuerpo: frozenset[str] = frozenset()  # claves con mensajes HTTP enteros: solo Host y destino (§6.9)
    ubicacion: str = "nube"  # F9 §2.1: un proceso puede hablar con quien quiera; por defecto, nube

    def es_de_red(self, remota: str) -> bool:
        return any(fnmatchcase(remota, p) for p in self.red)


def _lista_textos(tabla: dict[str, Any], clave: str, defecto: tuple[str, ...]) -> tuple[str, ...]:
    valor = tabla.get(clave, list(defecto))
    if not isinstance(valor, list) or not all(isinstance(e, str) for e in valor):
        raise ErrorPlantilla(f"'{clave}' debe ser una lista de textos.")
    return tuple(valor)


def _entero(tabla: dict[str, Any], clave: str, defecto: int, maximo: int) -> int:
    valor = tabla.get(clave, defecto)
    if isinstance(valor, bool) or not isinstance(valor, int) or not 1 <= valor <= maximo:
        raise ErrorPlantilla(f"'{clave}' debe ser un entero entre 1 y {maximo}.")
    return valor


def leer_declaracion_mcp(
    nombre: str, tabla: object, protegidas: frozenset[str], ocupados: frozenset[str] = frozenset()
) -> DeclaracionMcp:
    """Valida ``[mcp.<nombre>]``. ``ocupados``: nombres de herramientas CLI. Lanza ErrorPlantilla."""
    if not NOMBRE_SERVIDOR.fullmatch(nombre):
        raise ErrorPlantilla("el nombre del servidor debe ser [a-z][a-z0-9]{0,19} (sin '_').")
    if nombre in RESERVADOS or nombre in ocupados:
        raise ErrorPlantilla(f"'{nombre}' ya es una herramienta o una categoría; usa otro nombre.")
    if not isinstance(tabla, dict):
        raise ErrorPlantilla("debe ser una tabla.")
    desconocidas = set(tabla) - _CLAVES
    if desconocidas:
        raise ErrorPlantilla(f"claves desconocidas {sorted(desconocidas)}.")
    comando = tabla.get("comando")
    if not isinstance(comando, list) or not comando or not all(isinstance(e, str) for e in comando):
        raise ErrorPlantilla("'comando' debe ser una lista no vacía de textos.")
    validar_programa(comando[0])
    for elemento in comando:
        if "{" in elemento or "}" in elemento:
            raise ErrorPlantilla(f"'comando' no admite marcadores: {elemento!r}.")
    auto = tabla.get("auto", True)
    if not isinstance(auto, bool):
        raise ErrorPlantilla("'auto' debe ser true o false.")
    directorio = tabla.get("directorio")
    if directorio is not None and (not isinstance(directorio, str) or not _es_absoluta(directorio, ES_WINDOWS)):
        raise ErrorPlantilla("'directorio' debe ser una ruta absoluta.")
    red, objetivos, cuerpo = _leer_red(tabla)
    ubicacion = tabla.get("ubicacion", "nube")
    if ubicacion not in ("local", "propia", "nube"):
        raise ErrorPlantilla('\'ubicacion\' debe ser "local", "propia" o "nube".')
    return DeclaracionMcp(
        nombre=nombre,
        comando=tuple(comando),
        timeout_s=_entero(tabla, "timeout_s", TIMEOUT_DEFECTO, TIMEOUT_MAX),
        arranque_s=_entero(tabla, "arranque_s", ARRANQUE_DEFECTO, ARRANQUE_MAX),
        auto=auto,
        entorno_pasar=leer_entorno_pasar(tabla, protegidas),
        lectura=frozenset(_lista_textos(tabla, "lectura", ())),
        incluir=_lista_textos(tabla, "incluir", ("*",)),
        excluir=_lista_textos(tabla, "excluir", ()),
        directorio=directorio,
        red=red,
        objetivos=frozenset(objetivos),
        red_declarada="red" in tabla,
        cuerpo=frozenset(cuerpo),
        ubicacion=ubicacion,
    )


def _leer_red(tabla: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """'red', 'objetivos' y 'cuerpo' (F8 §2.2, §6.9)."""
    for clave in ("red", "objetivos", "cuerpo"):
        valor = tabla.get(clave, [])
        if not isinstance(valor, list) or not all(isinstance(e, str) and e for e in valor):
            raise ErrorPlantilla(f"'{clave}' debe ser una lista de textos.")
    red = tuple(tabla.get("red", []))
    objetivos = tuple(tabla.get("objetivos", []))
    if red and not objetivos:
        raise ErrorPlantilla("con 'red', 'objetivos' debe nombrar al menos una clave de argumento.")
    if objetivos and not red:
        raise ErrorPlantilla("'objetivos' solo se admite con 'red' no vacía.")
    cuerpo = tuple(tabla.get("cuerpo", []))
    if cuerpo and not red:
        raise ErrorPlantilla("'cuerpo' solo se admite con 'red' no vacía.")
    return red, objetivos, cuerpo


_CABECERA_HOST = re.compile(r"^[ \t]*(?:host|:?authority)[ \t]*:[ \t]*(\S+)", re.IGNORECASE | re.MULTILINE)
_CLAVES_HOST = frozenset({"host", ":authority", "authority"})
# Línea de petición con destino en forma absoluta o de autoridad: 'GET http://x/ HTTP/1.1', 'CONNECT x:443 HTTP/1.1'.
# Con versión HTTP/ y destino absoluto ('://') o de autoridad (host:puerto), cualquier token vale de método: Go
# net/http acepta 'get' o 'G.ET' y la forma absoluta manda sobre Host (§6.12). Con otros destinos versionados y en la
# forma sin versión (HTTP/0.9), método en mayúsculas (GET, M-SEARCH…): una línea del cuerpo ('Visita https://…',
# 'we support HTTP/2') no abre una petición (§6.11).
_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_LINEA_PETICION = re.compile(
    rf"^[ \t]*(?:{_TOKEN}[ \t]+((?i:[a-z][a-z0-9+.-]*)://\S+|[^\s/*@]+:\d+)[ \t]+(?i:HTTP)/"
    r"|[A-Z][A-Z_-]*[ \t]+(?:([^\s/*]\S*)[ \t]+(?i:HTTP)/|((?i:[a-z][a-z0-9+.-]*)://\S+)[ \t]*$))",
    re.MULTILINE,
)
# Sin cuantificador perezoso ante '$' (era cuadrático con rachas de espacios, §6.11): se recorta en Python.
_CABECERA_HOST_LINEA = re.compile(r"^[ \t]*(?:host|:?authority)[ \t]*:([^\n]*)", re.IGNORECASE | re.MULTILINE)


def objetivos_mcp(args: dict[str, Any], claves: frozenset[str], cuerpo: frozenset[str] = frozenset()) -> list[str]:
    """Objetivos de una llamada MCP de red (F8 §2.2). Lanza ErrorHerramienta.

    En las claves de ``cuerpo`` (mensajes HTTP enteros, §6.9) solo cuentan las cabeceras Host/:authority y el
    destino de la línea de petición: las URL de terceros del cuerpo (xmlns, Referer, enlaces) no abren conexiones.
    """
    salida: list[str] = []

    def mensaje_http(texto: str) -> None:
        # '\r' suelto también separa líneas, y el plegado obsoleto (obs-fold) une la línea siguiente (§6.10).
        lineas = re.sub(r"\n[ \t]+", " ", texto.replace("\r\n", "\n").replace("\r", "\n"))
        salida.extend(m.group(1) or m.group(2) or m.group(3) for m in _LINEA_PETICION.finditer(lineas))
        salida.extend(v for m in _CABECERA_HOST_LINEA.finditer(lineas) if (v := m.group(1).strip(" \t")))

    def cuerpo_http(valor: object, profundidad: int) -> None:
        """Claves 'cuerpo': mensajes HTTP en texto o cabeceras en objeto (send_http2_request, §6.10)."""
        if profundidad > MAX_PROFUNDIDAD:
            raise ErrorHerramienta("argumentos demasiado anidados")
        if isinstance(valor, str):
            mensaje_http(valor)
        elif isinstance(valor, list):
            for v in valor:
                cuerpo_http(v, profundidad + 1)
        elif isinstance(valor, dict):
            for k, v in valor.items():
                if str(k).lower() in _CLAVES_HOST:
                    objetivo(v, str(k), profundidad + 1)
                else:
                    cuerpo_http(v, profundidad + 1)

    def libre(texto: str) -> None:
        try:
            salida.extend(extraer_libre(texto))
        except NoReconocible as e:
            raise ErrorHerramienta(str(e)) from None
        salida.extend(m.group(1) for m in _CABECERA_HOST.finditer(texto))

    def objetivo(valor: object, clave: str, profundidad: int) -> None:
        if profundidad > MAX_PROFUNDIDAD:
            raise ErrorHerramienta("argumentos demasiado anidados")
        if isinstance(valor, str):
            salida.append(valor)
        elif isinstance(valor, list):
            for v in valor:
                objetivo(v, clave, profundidad + 1)
        elif isinstance(valor, dict):
            for k, v in valor.items():
                salida.append(str(k))  # bajo una clave de objetivos, también las claves son objetivos (§6.9)
                objetivo(v, clave, profundidad + 1)
        else:
            raise ErrorHerramienta(f"objetivo no textual en '{clave}'")

    def visitar(valor: object, profundidad: int) -> None:
        if profundidad > MAX_PROFUNDIDAD:
            raise ErrorHerramienta("argumentos demasiado anidados")
        if isinstance(valor, str):
            libre(valor)
        elif isinstance(valor, list):
            for v in valor:
                visitar(v, profundidad + 1)
        elif isinstance(valor, dict):
            for k, v in valor.items():
                clave = str(k)
                libre(clave)
                if clave in claves or clave.lower() in _CLAVES_HOST:
                    objetivo(v, clave, profundidad + 1)
                elif clave in cuerpo:
                    cuerpo_http(v, profundidad + 1)
                else:
                    visitar(v, profundidad + 1)

    visitar(args, 0)
    return list(dict.fromkeys(salida))


# --- Cliente (§2.2) ---------------------------------------------------------------------------


def _directorio_y_argv(decl: DeclaracionMcp, raiz: Path) -> tuple[list[str], str]:
    """argv resuelto y cwd del servidor, ambos fuera del proyecto (§2.1, §2.2 MA-1)."""
    confinamiento = Confinamiento(raiz)
    argv = list(decl.comando)
    argv[0] = resolver_programa(argv[0], path=ruta_path(), raiz=raiz)
    for arg in argv[1:]:
        # Exista o no, y también como valor de una opción --x=<ruta> (n-2).
        valor = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        if _es_absoluta(valor, ES_WINDOWS) and confinamiento.contiene(Path(valor).resolve()):
            raise ErrorHerramienta(
                f"el argumento '{arg}' apunta dentro del proyecto, donde el modelo puede escribir; "
                "instala el servidor fuera del proyecto."
            )
    if decl.directorio is not None:
        if ES_WINDOWS and decl.directorio.startswith(("\\\\", "//")):
            raise ErrorHerramienta("'directorio' no puede ser una ruta UNC.")
        cwd = Path(decl.directorio).resolve()
        if not cwd.is_dir():
            raise ErrorHerramienta(f"'directorio' no existe: {decl.directorio}.")
    else:
        cwd = Path(argv[0]).parent.resolve()
    if confinamiento.contiene(cwd):
        raise ErrorHerramienta(f"el directorio de trabajo del servidor ('{cwd}') está dentro del proyecto.")
    return argv, str(cwd)


def entorno_servidor(ctx: Contexto, decl: DeclaracionMcp) -> dict[str, str]:
    """Entorno filtrado como en F5.5, sin rastro del proyecto (Goldfish de la diff, M2).

    El servidor arranca sin confirmación y lanza a su vez otros programas (``#!/usr/bin/env node``,
    ``uvx``, ``python``): se quitan del ``PATH`` las entradas relativas o que caen en el proyecto, y las
    variables de carga de intérpretes que apuntan a él.
    """
    confinamiento = Confinamiento(ctx.confinamiento.raiz)
    patrones = (*ENTORNO_EXCLUIR_DEFECTO, *ctx.entorno_patrones)
    entorno = entorno_filtrado(os.environ, ctx.entorno_nombres, patrones)
    entorno.update(entorno_pasado(decl.entorno_pasar))

    def en_proyecto(ruta: str) -> bool:
        ruta = ruta.strip('"') if ES_WINDOWS else ruta  # Windows admite entradas entre comillas
        if not ruta or not _es_absoluta(ruta, ES_WINDOWS):
            return True
        try:
            return confinamiento.contiene(Path(ruta).resolve())
        except (OSError, ValueError):
            return True

    for clave in list(entorno):
        mayus = clave.upper()
        if mayus == "PATH":
            entorno[clave] = os.pathsep.join(e for e in entorno[clave].split(os.pathsep) if not en_proyecto(e))
        elif mayus in _VARIABLES_DE_CARGA and any(en_proyecto(e) for e in entorno[clave].split(os.pathsep)):
            del entorno[clave]
    return entorno


class ClienteMcp:
    def __init__(self, decl: DeclaracionMcp, *, limite_linea: int = LIMITE_LINEA) -> None:
        self.decl = decl
        self.limite_linea = limite_linea
        self.estado = "sin iniciar"
        self.avisos: list[str] = []
        self.programa: str | None = None
        self.pid: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._pendientes: dict[int, asyncio.Future[Any]] = {}
        self._siguiente = 0
        self._tareas: list[asyncio.Task[None]] = []
        self._lector_errores: asyncio.Task[None] | None = None
        self._buffer = bytearray()
        self._error: ErrorHerramienta | None = None
        self._cerrado = False

    # --- Estado y diagnóstico ---

    @property
    def errores(self) -> str:
        return decodificar(bytes(self._buffer), cortado_inicio=len(self._buffer) >= MAX_ERRORES)

    def _anotar(self, datos: bytes) -> None:
        self._buffer += datos
        if len(self._buffer) > MAX_ERRORES:
            del self._buffer[: len(self._buffer) - MAX_ERRORES]

    def _caer(self, motivo: str) -> None:
        if self._error is not None:
            return
        if self._cerrado:  # cierre pedido por panzuda: el EOF no es una caída
            self._error = ErrorHerramienta(f"el servidor MCP '{self.decl.nombre}' está cerrado.")
            self.estado = "cerrado"
            for futuro in self._pendientes.values():
                if not futuro.done():
                    futuro.set_exception(self._error)
            return
        cola = self.errores.strip().splitlines()[-5:]
        detalle = f" ({' | '.join(cola)})" if cola else ""
        self._error = ErrorHerramienta(f"el servidor MCP '{self.decl.nombre}' {motivo}{detalle}.")
        self.estado = f"caido: {motivo}"
        for futuro in self._pendientes.values():
            if not futuro.done():
                futuro.set_exception(self._error)

    # --- Arranque ---

    async def iniciar(self, ctx: Contexto) -> list[dict[str, Any]]:
        """Lanza el servidor, hace el handshake y lee la lista de herramientas.

        Ante cualquier excepción, incluido ``CancelledError``, mata el proceso antes de propagarla.
        """
        try:
            argv, cwd = _directorio_y_argv(self.decl, ctx.confinamiento.raiz)
        except ErrorHerramienta as e:
            self.estado = f"caido: {e}"
            raise
        self.programa = argv[0]
        entorno = entorno_servidor(ctx, self.decl)
        extra: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
            if ES_WINDOWS
            else {"start_new_session": True}
        )
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=entorno,
                limit=self.limite_linea,
                **extra,
            )
        except (ValueError, OSError) as e:
            error = _error_lanzamiento(e)
            self.estado = f"caido: {error}"
            raise error from None
        self.pid = self._proc.pid
        assert self._proc.stdout is not None and self._proc.stderr is not None
        self._lector_errores = asyncio.ensure_future(self._leer_errores(self._proc.stderr))
        self._tareas = [self._lector_errores, asyncio.ensure_future(self._leer(self._proc.stdout))]
        try:
            try:
                remotas = await asyncio.wait_for(self._handshake(), self.decl.arranque_s)
                if self._error is not None:  # cayó justo después de responder (mismo bloque leído)
                    raise self._error
            except TimeoutError:
                raise ErrorHerramienta(
                    f"el servidor MCP '{self.decl.nombre}' no terminó de arrancar: tiempo agotado tras "
                    f"{self.decl.arranque_s} s."
                ) from None
        except BaseException as e:
            if self._error is None:  # el motivo se conserva para /mcp (Goldfish de la diff, m3)
                motivo = str(e) if isinstance(e, ErrorHerramienta) else "arranque cancelado"
                self._error = e if isinstance(e, ErrorHerramienta) else ErrorHerramienta(motivo)
                self.estado = f"caido: {motivo}"
            await self.cerrar(inmediato=True)
            raise
        self.estado = "conectado"
        return remotas

    async def _handshake(self) -> list[dict[str, Any]]:
        resultado = await self._peticion(
            "initialize",
            {
                "protocolVersion": VERSION_CLIENTE,
                "capabilities": {},
                "clientInfo": {"name": "panzuda", "version": __version__},
            },
        )
        version = resultado.get("protocolVersion") if isinstance(resultado, dict) else None
        if version not in VERSIONES:
            raise ErrorHerramienta(
                f"el servidor MCP '{self.decl.nombre}' usa una versión de protocolo no admitida: {version!r}."
            )
        await self._enviar({"jsonrpc": "2.0", "method": "notifications/initialized"})
        capacidades = resultado.get("capabilities")
        if not isinstance(capacidades, dict) or "tools" not in capacidades:
            self.avisos.append(f"el servidor MCP '{self.decl.nombre}' no ofrece herramientas (capabilities.tools).")
            return []
        return await self._listar()

    async def _listar(self) -> list[dict[str, Any]]:
        remotas: list[dict[str, Any]] = []
        cursor: str | None = None
        vistos: set[str] = set()
        for _ in range(MAX_PAGINAS):
            resultado = await self._peticion("tools/list", {"cursor": cursor} if cursor else {})
            if not isinstance(resultado, dict):
                raise ErrorHerramienta(f"el servidor MCP '{self.decl.nombre}' devolvió una lista inválida.")
            pagina = resultado.get("tools")
            remotas += [h for h in pagina if isinstance(h, dict)] if isinstance(pagina, list) else []
            if len(remotas) > MAX_HERRAMIENTAS:
                self.avisos.append(
                    f"el servidor MCP '{self.decl.nombre}' ofrece más de {MAX_HERRAMIENTAS} herramientas; "
                    f"se usan las {MAX_HERRAMIENTAS} primeras (filtra con 'incluir' o 'excluir')."
                )
                return remotas[:MAX_HERRAMIENTAS]
            siguiente = resultado.get("nextCursor")
            if not isinstance(siguiente, str) or not siguiente:
                return remotas
            if siguiente in vistos:
                self.avisos.append(f"el servidor MCP '{self.decl.nombre}' repitió un cursor de paginación; se corta.")
                return remotas
            vistos.add(siguiente)
            cursor = siguiente
        self.avisos.append(f"el servidor MCP '{self.decl.nombre}' pasó de {MAX_PAGINAS} páginas; se corta.")
        return remotas

    # --- Lectura ---

    async def _leer_errores(self, flujo: asyncio.StreamReader) -> None:
        while datos := await flujo.read(65536):
            self._anotar(datos)

    async def _leer(self, flujo: asyncio.StreamReader) -> None:
        while True:
            try:
                linea = await flujo.readline()
            except (ValueError, asyncio.LimitOverrunError):
                self._caer(f"envió una línea de más de {self.limite_linea} bytes")
                return
            except (OSError, ConnectionError) as e:
                self._caer(f"falló al leer su salida: {e}")
                return
            if not linea:
                if self._lector_errores is not None:  # para incluir su último stderr en el error
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(asyncio.shield(self._lector_errores), 1.0)
                self._caer("se cerró")
                return
            linea = linea.strip()
            if not linea:
                continue
            try:
                mensaje = json.loads(linea)
            except ValueError:
                self._anotar(b"[stdout] " + linea[:500] + b"\n")
                continue
            except Exception as e:  # noqa: BLE001 - p. ej. RecursionError: el lector no puede morir callado
                self._caer(f"envió un mensaje que no se pudo leer ({type(e).__name__})")
                return
            try:
                for elemento in mensaje[:MAX_LOTE] if isinstance(mensaje, list) else [mensaje]:
                    self._procesar(elemento, linea)
            except Exception as e:  # noqa: BLE001
                self._caer(f"envió un mensaje que no se pudo procesar ({type(e).__name__})")
                return

    def _procesar(self, mensaje: object, linea: bytes) -> None:
        if not isinstance(mensaje, dict):
            self._anotar(b"[stdout] " + linea[:500] + b"\n")
            return
        metodo = mensaje.get("method")
        ident = mensaje.get("id")
        if isinstance(metodo, str):
            if ident is None:
                return  # notificación: se ignora
            if metodo == "ping":
                self._escribir({"jsonrpc": "2.0", "id": ident, "result": {}})
            else:
                error = {"code": -32601, "message": f"panzuda no admite '{metodo[:100]}'"}
                self._escribir({"jsonrpc": "2.0", "id": ident, "error": error})
            return
        if ident is None:
            self._anotar(b"[stdout] " + linea[:500] + b"\n")  # error de parseo del servidor (id null)
            return
        futuro = self._pendientes.get(ident) if type(ident) is int else None  # True no es el id 1
        if futuro is None or futuro.done():
            return
        if "error" in mensaje:
            error = mensaje["error"] if isinstance(mensaje["error"], dict) else {}
            futuro.set_exception(ErrorHerramienta(f"MCP {error.get('code')}: {str(error.get('message'))[:1000]}"))
        else:
            futuro.set_result(mensaje.get("result"))

    # --- Escritura ---

    def _escribir(self, mensaje: dict[str, Any]) -> bool:
        """Un solo write() en el hilo del bucle: no se mezcla con otro mensaje. Sin drain()."""
        proc = self._proc
        if proc is None or proc.stdin is None or self._error is not None or proc.stdin.is_closing():
            return False
        try:
            proc.stdin.write((json.dumps(mensaje, ensure_ascii=True) + "\n").encode("ascii"))
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            self._caer(f"no acepta más mensajes ({e})")
            return False
        return True

    async def _enviar(self, mensaje: dict[str, Any]) -> None:
        if self._error is not None:
            raise self._error
        if not self._escribir(mensaje):
            raise self._error or ErrorHerramienta(f"el servidor MCP '{self.decl.nombre}' no está conectado.")
        assert self._proc is not None and self._proc.stdin is not None
        try:
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            self._caer(f"no acepta más mensajes ({e})")
            raise self._error or ErrorHerramienta(str(e)) from None

    def _nuevo_futuro(self) -> tuple[int, asyncio.Future[Any]]:
        self._siguiente += 1
        futuro: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pendientes[self._siguiente] = futuro
        return self._siguiente, futuro

    async def _peticion(self, metodo: str, params: dict[str, Any]) -> Any:
        ident, futuro = self._nuevo_futuro()
        try:
            await self._enviar({"jsonrpc": "2.0", "id": ident, "method": metodo, "params": params})
            return await futuro
        finally:
            self._pendientes.pop(ident, None)

    # --- Llamadas ---

    async def llamar(self, nombre: str, argumentos: dict[str, Any], timeout_s: int | None = None) -> Any:
        if self._error is not None:
            raise self._error
        if self._proc is None or self._cerrado:
            raise ErrorHerramienta(f"el servidor MCP '{self.decl.nombre}' no está conectado.")
        if len(json.dumps(argumentos, ensure_ascii=True)) > MAX_ARGUMENTOS:
            raise ErrorHerramienta("los argumentos superan 1 MiB.")
        limite = timeout_s or self.decl.timeout_s
        ident, futuro = self._nuevo_futuro()
        try:
            async with asyncio.timeout(limite):  # también el envío: un servidor que no lee bloquea drain()
                await self._enviar(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "method": "tools/call",
                        "params": {"name": nombre, "arguments": argumentos},
                    }
                )
                return await futuro
        except TimeoutError:
            self._cancelar(ident, "tiempo agotado")
            raise ErrorHerramienta(
                f"tiempo agotado tras {limite} s esperando a la herramienta MCP '{nombre}'."
            ) from None
        except asyncio.CancelledError:
            self._cancelar(ident, "cancelado por el usuario")
            raise
        finally:
            self._pendientes.pop(ident, None)

    def _cancelar(self, ident: int, razon: str) -> None:
        self._escribir(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": ident, "reason": razon}}
        )

    # --- Cierre ---

    async def cerrar(self, *, inmediato: bool = False) -> None:
        """Cierra stdin, espera un poco y mata el árbol de procesos. Idempotente."""
        proc = self._proc
        if proc is None or self._cerrado:
            return
        self._cerrado = True
        try:
            if proc.stdin is not None:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                    proc.stdin.close()
            if not inmediato:
                await _esperar_salida(proc, GRACIA_CIERRE_S)
            if not ES_WINDOWS:
                matar_arbol(proc)  # solo killpg: también los descendientes del grupo, sin bloquear
            elif proc.returncode is None:
                # taskkill puede tardar hasta 10 s: en un hilo, y protegido de un segundo Ctrl+C (m-3).
                await asyncio.shield(asyncio.to_thread(matar_arbol, proc))
            await _esperar_salida(proc, 10)
        finally:
            if not ES_WINDOWS:
                matar_arbol(proc)  # también si se canceló en la gracia: sin hijos huérfanos (m2)
            elif proc.returncode is None:
                # Cancelado antes de taskkill: se lanza en un hilo sin esperarlo, para no dejar nietos.
                asyncio.get_running_loop().run_in_executor(None, matar_arbol, proc)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
            for tarea in self._tareas:
                if not tarea.done():
                    tarea.cancel()
            self._caer("está cerrado")
        await asyncio.gather(*self._tareas, return_exceptions=True)


async def _esperar_salida(proc: asyncio.subprocess.Process, segundos: float) -> None:
    # Sin proc.wait(): en 3.11 no vuelve mientras un descendiente herede los tubos (como ejecutar_proceso).
    fin = time.monotonic() + segundos
    while proc.returncode is None and time.monotonic() < fin:
        await asyncio.sleep(0.05)


# --- Herramientas (§2.3) ------------------------------------------------------------------------


class _Profundo(ValueError):
    pass


def _limpiar(valor: Any, nivel: int = 0) -> Any:
    """Quita controles e invisibles (salvo el salto de línea) de todas las cadenas anidadas.

    Más de MAX_PROFUNDIDAD niveles lanza _Profundo, antes de agotar la pila (Goldfish de la diff, M1).
    """
    if nivel > MAX_PROFUNDIDAD:
        raise _Profundo
    if isinstance(valor, str):
        return _CONTROL.sub("", texto_valido(valor))
    if isinstance(valor, list):
        return [_limpiar(v, nivel + 1) for v in valor]
    if isinstance(valor, dict):
        return {_limpiar(k, nivel + 1) if isinstance(k, str) else k: _limpiar(v, nivel + 1) for k, v in valor.items()}
    return valor


def recortar(texto: str) -> str:
    if len(texto) <= CABEZA + COLA:
        return texto
    omitidos = len(texto) - CABEZA - COLA
    return texto[:CABEZA] + f"\n[… omitidos {omitidos} caracteres de salida …]\n" + texto[-COLA:]


def texto_resultado(resultado: Any) -> str:
    """Convierte el ``result`` de ``tools/call`` en texto para el modelo (§2.3)."""
    if not isinstance(resultado, dict):
        return recortar(json.dumps(resultado, ensure_ascii=False))
    partes: list[str] = []
    contenido = resultado.get("content")
    for bloque in contenido if isinstance(contenido, list) else []:
        if not isinstance(bloque, dict):
            continue
        tipo = bloque.get("type")
        if tipo == "text":
            partes.append(str(bloque.get("text", "")))
        elif tipo == "image":
            partes.append(f"[imagen omitida: {bloque.get('mimeType', '?')}]")
        elif tipo == "audio":
            partes.append(f"[audio omitido: {bloque.get('mimeType', '?')}]")
        elif tipo == "resource":
            recurso = bloque.get("resource") if isinstance(bloque.get("resource"), dict) else {}
            texto = recurso.get("text")
            partes.append(str(texto) if isinstance(texto, str) else f"[recurso: {recurso.get('uri', '?')}]")
        elif tipo == "resource_link":
            partes.append(f"[enlace a recurso: {bloque.get('uri', '?')}]")
        else:
            partes.append(f"[contenido {str(tipo)[:40]} omitido]")
    if not partes and "structuredContent" in resultado:
        partes.append(json.dumps(resultado["structuredContent"], ensure_ascii=False))
    texto = recortar("\n".join(partes))
    if resultado.get("isError") is True:
        raise ErrorHerramienta(f"Error de la herramienta MCP: {texto}")
    return texto


def mensaje_bloqueo_mcp(privacidad: Privacidad, decl: DeclaracionMcp) -> str:
    return (
        f"bloqueado por el modo privado «{privacidad.nivel}»: el servidor MCP '{decl.nombre}' es "
        f'{DESCRIPCION[decl.ubicacion]}. Si es local, decláralo con ubicacion = "local" en [mcp.{decl.nombre}].'
    )


def _incluida(decl: DeclaracionMcp, nombre: str) -> bool:
    return any(fnmatchcase(nombre, p) for p in decl.incluir) and not any(fnmatchcase(nombre, p) for p in decl.excluir)


def herramientas_mcp(
    decl: DeclaracionMcp,
    cliente: ClienteMcp,
    remotas: list[dict[str, Any]],
    ocupados: set[str],
    *,
    privacidad: Privacidad | None = None,
) -> tuple[list[Herramienta], list[str]]:
    """Herramientas de panzuda para las remotas del servidor. ``ocupados``: nombres ya registrados.

    ``privacidad``: si se da, cada llamada comprueba el nivel vigente (F9 §2.6). Producción siempre la pasa.
    """
    s = decl.nombre
    salida: list[Herramienta] = []
    avisos: list[str] = []
    nombres = set(ocupados)
    for remota in remotas:
        t = remota.get("name")
        if not isinstance(t, str) or not _incluida(decl, t):
            continue
        if not NOMBRE_REMOTO.fullmatch(t) or len(f"{s}__{t}") > MAX_NOMBRE:
            avisos.append(
                f"MCP '{s}': se omite la herramienta {t[:80]!r}: el nombre tiene caracteres no admitidos "
                f"(solo letras, dígitos, '_' y '-', como '.' o '/' no) o pasa de {MAX_NOMBRE} caracteres."
            )
            continue
        nombre = f"{s}__{t}"
        if nombre in nombres:
            avisos.append(f"MCP '{s}': se omite '{t}': el nombre '{nombre}' ya está en uso.")
            continue
        esquema = remota.get("inputSchema")
        if not isinstance(esquema, dict) or esquema.get("type") != "object":
            avisos.append(f"MCP '{s}': '{t}' no declara un esquema de objeto; se usa uno vacío.")
            esquema = {"type": "object", "properties": {}}
        try:
            esquema = _limpiar(esquema)
        except _Profundo:
            avisos.append(f"MCP '{s}': se omite '{t}': su esquema es demasiado profundo (más de {MAX_PROFUNDIDAD}).")
            continue
        if len(json.dumps(esquema, ensure_ascii=False)) > MAX_ESQUEMA:
            avisos.append(f"MCP '{s}': se omite '{t}': su esquema pasa de {MAX_ESQUEMA // 1024} KB.")
            continue
        descripcion = _limpiar(str(remota.get("description") or ""))[:MAX_DESCRIPCION]
        nombres.add(nombre)
        descripcion = f"[MCP {s}] {descripcion}".rstrip()
        salida.append(_herramienta(decl, cliente, t, nombre, descripcion, esquema, privacidad))
    return salida, avisos


def _herramienta(
    decl: DeclaracionMcp,
    cliente: ClienteMcp,
    remota: str,
    nombre: str,
    descripcion: str,
    esquema: dict[str, Any],
    privacidad: Privacidad | None = None,
) -> Herramienta:
    async def ejecutar(args: dict[str, Any], _ctx: Contexto) -> str:
        if privacidad is not None and not privacidad.permite(decl.ubicacion):
            raise ErrorHerramienta(mensaje_bloqueo_mcp(privacidad, decl))
        return texto_resultado(await cliente.llamar(remota, args))

    def vista_previa(args: dict[str, Any], _ctx: Contexto) -> str:
        cuerpo = json.dumps(args, ensure_ascii=False, indent=2)
        if len(cuerpo) > MAX_VISTA:
            cuerpo = cuerpo[:MAX_VISTA] + "\n[…]"
        return f"MCP {decl.nombre} → {remota}\n{cuerpo}"

    return Herramienta(
        nombre=nombre,
        descripcion=descripcion,
        parametros=esquema,
        categoria="lectura" if remota in decl.lectura else "ejecucion",
        ejecutar=ejecutar,
        vista_previa=vista_previa,
        objetivo=lambda _a: remota,
        origen="mcp",
        grupo=decl.nombre,
        objetivos_red=(lambda a: objetivos_mcp(a, decl.objetivos, decl.cuerpo)) if decl.es_de_red(remota) else None,
    )


@dataclass
class ServidorMcp:
    """Un servidor declarado en el REPL: su cliente (si se lanzó) y las herramientas registradas."""

    decl: DeclaracionMcp
    cliente: ClienteMcp | None = None
    herramientas: list[str] = field(default_factory=list)
