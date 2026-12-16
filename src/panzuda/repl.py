"""REPL de consola (RF-01, RF-02; comandos de F1: /model, /proveedor url, /ayuda, /salir)."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

from rich.console import Console
from rich.markup import escape

from panzuda.config import (
    Config,
    ErrorConfig,
    Perfil,
    comprobar_envio_clave,
    separar_modelo,
    validar_url,
)
from panzuda.conversacion import Conversacion, ResultadoTurno
from panzuda.mensajes import ErrorProveedor, Evento, RazonamientoDelta, TextoDelta
from panzuda.proveedores import ErrorListado, Provider, crear_proveedor
from panzuda.seguridad import Redactor

T = TypeVar("T")

AYUDA = """\
Comandos:
  /model                     lista perfiles y modelos configurados
  /model <perfil>            pregunta al servidor qué modelos tiene (no gasta tokens)
  /model <perfil>:<modelo>   cambia de modelo en caliente (se conserva el historial)
  /proveedor url <perfil> <url>   fija la URL de un perfil (p. ej. el túnel de Kaggle/Colab)
  /ayuda                     esta ayuda
  /salir                     termina (también Ctrl+D)
Ctrl+C durante una respuesta la cancela sin cerrar la sesión. Alt+Enter inserta un salto de línea."""

FabricaProveedor = Callable[[Perfil, Config, Redactor, str | None], Provider]


class Estado:
    def __init__(self, config: Config, consola: Console, fabrica: FabricaProveedor = crear_proveedor) -> None:
        self.config = config
        self.consola = consola
        self.redactor = Redactor()
        self.conversacion = Conversacion()
        self.urls: dict[str, str] = {}
        self.perfil: str | None = None
        self.modelo: str | None = None
        self._fabrica = fabrica
        self._proveedores: dict[str, Provider] = {}
        # Todas las claves cargadas se redactan, no solo la del perfil en uso (spec §3.3).
        for perfil in config.perfiles.values():
            try:
                self.redactor.registrar(config.clave(perfil))
            except ErrorConfig:
                pass

    @property
    def etiqueta(self) -> str:
        return f"{self.perfil}:{self.modelo}" if self.perfil and self.modelo else "sin modelo"

    def proveedor(self, nombre: str) -> Provider:
        if nombre not in self._proveedores:
            perfil = self.config.perfiles[nombre]
            self._proveedores[nombre] = self._fabrica(perfil, self.config, self.redactor, self.urls.get(nombre))
        return self._proveedores[nombre]

    def elegir_modelo(self, texto: str) -> None:
        perfil, modelo = separar_modelo(texto, self.config.perfiles)
        self.perfil, self.modelo = perfil, modelo

    def fijar_url(self, nombre: str, url: str) -> None:
        if nombre not in self.config.perfiles:
            raise ErrorConfig(f"no existe el perfil '{nombre}'.")
        perfil = self.config.perfiles[nombre]
        validar_url(url, "/proveedor url")
        comprobar_envio_clave(perfil, url, perfil.clave_env is not None)
        self.urls[nombre] = url
        self._proveedores.pop(nombre, None)


# --- Salida -------------------------------------------------------------------


class Pintor:
    """Muestra el stream: texto normal y razonamiento atenuado, siempre redactado."""

    def __init__(self, consola: Console, redactor: Redactor) -> None:
        self._c = consola
        self._r = redactor
        self._modo: str | None = None

    def __call__(self, evento: Evento) -> None:
        if isinstance(evento, RazonamientoDelta):
            self._cambiar("razonamiento")
            self._c.print(escape(self._r(evento.texto)), end="", style="dim italic", highlight=False, soft_wrap=True)
        elif isinstance(evento, TextoDelta):
            self._cambiar("texto")
            self._c.print(escape(self._r(evento.texto)), end="", highlight=False, soft_wrap=True)

    def _cambiar(self, modo: str) -> None:
        if self._modo is not None and self._modo != modo:
            self._c.print()
        self._modo = modo

    def cerrar(self) -> None:
        if self._modo is not None:
            self._c.print()


def mostrar_error(consola: Console, redactor: Redactor, error: ErrorProveedor | ErrorConfig | str) -> None:
    if isinstance(error, ErrorProveedor):
        texto = f"[{error.tipo}] {error.mensaje}"
    else:
        texto = str(error)
    consola.print(f"[bold red]Error:[/] {escape(redactor(texto))}")


# --- Cancelación con Ctrl+C (spec §2.2) -----------------------------------------


async def ejecutar_cancelable(coro: Awaitable[T]) -> tuple[T | None, bool]:
    """Ejecuta ``coro`` como tarea; Ctrl+C (SIGINT) la cancela sin cerrar el REPL.

    Devuelve (resultado, cancelado). Usa ``signal.signal`` + ``call_soon_threadsafe`` porque
    ``loop.add_signal_handler`` no existe en Windows.
    """
    loop = asyncio.get_running_loop()
    tarea = asyncio.ensure_future(coro)

    def manejador(_signum: int, _frame: object) -> None:
        loop.call_soon_threadsafe(tarea.cancel)

    anterior = signal.signal(signal.SIGINT, manejador)
    try:
        return await tarea, False
    except asyncio.CancelledError:
        actual = asyncio.current_task()
        if tarea.cancelled() and (actual is None or not actual.cancelling()):
            return None, True
        raise
    finally:
        signal.signal(signal.SIGINT, anterior)


# --- Comandos -------------------------------------------------------------------


async def comando(estado: Estado, linea: str) -> bool:
    """Ejecuta un comando de barra. Devuelve False si hay que salir."""
    c = estado.consola
    partes = linea.split()
    nombre, args = partes[0].lower(), partes[1:]
    try:
        if nombre in ("/salir", "/exit", "/quit"):
            return False
        if nombre in ("/ayuda", "/help"):
            c.print(AYUDA, markup=False, highlight=False)
        elif nombre == "/model":
            await _cmd_model(estado, args)
        elif nombre == "/proveedor":
            _cmd_proveedor(estado, args)
        else:
            c.print(f"Comando desconocido: {escape(nombre)}. Escribe /ayuda.")
    except ErrorConfig as e:
        mostrar_error(c, estado.redactor, e)
    return True


async def _cmd_model(estado: Estado, args: list[str]) -> None:
    c = estado.consola
    if not args:
        if not estado.config.perfiles:
            c.print(f"No hay perfiles. Configúralos en {escape(str(estado.config.ruta))}.")
            return
        c.print(f"Modelo activo: [bold]{escape(estado.etiqueta)}[/]")
        for nombre, perfil in sorted(estado.config.perfiles.items()):
            modelos = ", ".join(perfil.modelos) or "(sin lista; usa /model " + nombre + ")"
            c.print(f"  [cyan]{escape(nombre)}[/] ({perfil.tipo}): {escape(modelos)}")
        return
    objetivo = args[0]
    if ":" not in objetivo:
        if objetivo not in estado.config.perfiles:
            raise ErrorConfig(f"no existe el perfil '{objetivo}'.")
        try:
            modelos = await estado.proveedor(objetivo).listar_modelos()
        except ErrorListado as e:
            mostrar_error(c, estado.redactor, e.error)
            return
        c.print(f"Modelos en '{escape(objetivo)}': {escape(', '.join(modelos)) or '(ninguno)'}")
        return
    estado.elegir_modelo(objetivo)
    perfil = estado.config.perfiles[estado.perfil or ""]
    aviso = ""
    if perfil.modelos and estado.modelo not in perfil.modelos:
        aviso = " (no está en la lista del perfil; se intentará igualmente)"
    c.print(f"Modelo activo: [bold]{escape(estado.etiqueta)}[/]{escape(aviso)}. Historial conservado.")


def _cmd_proveedor(estado: Estado, args: list[str]) -> None:
    c = estado.consola
    if len(args) == 3 and args[0] == "url":
        estado.fijar_url(args[1], args[2])
        c.print(f"URL de '{escape(args[1])}' actualizada para esta sesión.")
    elif args and args[0] == "arrancar":
        c.print("/proveedor arrancar llegará en F3.")
    else:
        c.print("Uso: /proveedor url <perfil> <url>")


# --- Turno y bucle principal --------------------------------------------------------


async def turno(estado: Estado, entrada: str) -> ResultadoTurno | None:
    c = estado.consola
    if not estado.perfil or not estado.modelo:
        mostrar_error(
            c,
            estado.redactor,
            "No hay modelo activo. Elige uno con /model perfil:modelo (lista con /model). No se simulan respuestas.",
        )
        return None
    pintor = Pintor(c, estado.redactor)
    try:
        proveedor = estado.proveedor(estado.perfil)
    except ErrorConfig as e:
        mostrar_error(c, estado.redactor, e)
        return None
    try:
        resultado, cancelado = await ejecutar_cancelable(
            estado.conversacion.turno(proveedor, estado.modelo, entrada, pintor)
        )
    except Exception as e:  # noqa: BLE001 - un fallo inesperado no debe cerrar la sesión (RF-01)
        pintor.cerrar()
        mostrar_error(c, estado.redactor, f"Fallo inesperado ({type(e).__name__}): {e}. La sesión sigue abierta.")
        return None
    pintor.cerrar()
    if cancelado:
        c.print("[yellow]Turno cancelado.[/] La respuesta parcial no se guardó en el historial.")
        return None
    assert resultado is not None
    if resultado.error:
        mostrar_error(c, estado.redactor, resultado.error)
    elif resultado.uso:
        c.print(f"[dim]tokens: entrada {resultado.uso.entrada} · salida {resultado.uso.salida}[/]")
    return resultado


def _ignorar_sigint(_signum: int, _frame: object) -> None:
    pass


def _dir_datos() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "panzuda"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "panzuda"


async def bucle(estado: Estado) -> int:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings

    datos = _dir_datos()
    datos.mkdir(parents=True, exist_ok=True)
    teclas = KeyBindings()

    @teclas.add("escape", "enter")
    def _salto(evento) -> None:  # type: ignore[no-untyped-def]
        evento.current_buffer.insert_text("\n")

    sesion: PromptSession[str] = PromptSession(
        history=FileHistory(str(datos / "historial_entrada")), key_bindings=teclas
    )
    c = estado.consola
    # Fuera de un turno, un SIGINT que llegue antes de que prompt_toolkit tome el terminal no debe
    # cerrar la sesión (el manejador de asyncio.run cancelaría el programa entero).
    signal.signal(signal.SIGINT, _ignorar_sigint)
    c.print(f"[bold]panzuda[/] · modelo: [bold]{escape(estado.etiqueta)}[/] · /ayuda para ver los comandos")
    for aviso in estado.config.avisos:
        c.print(f"[yellow]Aviso:[/] {escape(aviso)}")
    while True:
        try:
            linea = await sesion.prompt_async(f"[{estado.etiqueta}] > ")
        except KeyboardInterrupt:
            continue
        except EOFError:
            return 0
        linea = linea.strip()
        if not linea:
            continue
        if linea.startswith("/"):
            try:
                seguir, cancelado = await ejecutar_cancelable(comando(estado, linea))
            except Exception as e:  # noqa: BLE001
                mostrar_error(c, estado.redactor, f"Fallo inesperado en el comando ({type(e).__name__}): {e}")
                continue
            if cancelado:
                c.print("[yellow]Comando cancelado.[/]")
            elif not seguir:
                return 0
            continue
        await turno(estado, linea)
