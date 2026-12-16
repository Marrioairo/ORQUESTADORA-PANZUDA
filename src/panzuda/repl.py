"""REPL de consola (RF-01, RF-02). Comandos: /model, /proveedor, /tools, /permisos, /ayuda, /salir."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

from rich.console import Console
from rich.markup import escape

from panzuda.config import (
    MODOS_PERMISOS,
    Config,
    ErrorConfig,
    Perfil,
    comprobar_envio_clave,
    separar_modelo,
    validar_url,
)
from panzuda.conversacion import (
    Confirmador,
    Conversacion,
    EjecucionHerramienta,
    EventoTurno,
    OpcionesAgente,
    ResultadoHerramienta,
    ResultadoTurno,
)
from panzuda.herramientas import Contexto, registro_completo
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import ErrorProveedor, RazonamientoDelta, TextoDelta
from panzuda.permisos import Politica, Reglas, cargar_reglas_proyecto, parsear_reglas
from panzuda.proveedores import ErrorListado, Provider, crear_proveedor
from panzuda.seguridad import Redactor

T = TypeVar("T")

AYUDA = """\
Comandos:
  /model                     lista perfiles y modelos configurados
  /model <perfil>            pregunta al servidor qué modelos tiene (no gasta tokens)
  /model <perfil>:<modelo>   cambia de modelo en caliente (se conserva el historial)
  /proveedor url <perfil> <url>   fija la URL de un perfil (p. ej. el túnel de Kaggle/Colab)
  /proveedor arrancar <perfil>    arranca el servidor local del perfil (su 'arranque', p. ej. llama-server)
  /tools                     herramientas disponibles y modo de permisos
  /permisos                  modo y reglas de permisos
  /permisos <modo>           cambia a solo_lectura, preguntar o automatico
  /ayuda                     esta ayuda
  /salir                     termina (también Ctrl+D)
Ctrl+C durante una respuesta la cancela sin cerrar la sesión. Alt+Enter inserta un salto de línea."""

FabricaProveedor = Callable[[Perfil, Config, Redactor, str | None], Provider]
# (herramienta, argumentos) -> (vista previa, función que activa 't' o None si no se admite)
Preparador = Callable[[str, dict[str, object]], tuple[str, Callable[[], bool] | None]]

AVISO_AUTOMATICO = (
    "En modo automatico el agente escribe archivos y ejecuta comandos SIN preguntar (salvo las reglas "
    "denegar y la lista de denegados por defecto, que son una ayuda y no una barrera). Leer archivos de "
    "secretos sigue preguntando, pero un comando como 'cat .env' o 'Get-Content .env' NO se detecta."
)


class Estado:
    def __init__(
        self,
        config: Config,
        consola: Console,
        fabrica: FabricaProveedor = crear_proveedor,
        raiz: Path | None = None,
        confirmar: Confirmador | None = None,
    ) -> None:
        self.config = config
        self.confinamiento = Confinamiento(raiz or Path.cwd())
        self.registro = registro_completo()
        denegar_proyecto, avisos = cargar_reglas_proyecto(self.confinamiento.raiz)
        config.avisos.extend(avisos)
        reglas = Reglas(parsear_reglas(config.permitir), [*parsear_reglas(config.denegar), *denegar_proyecto])
        self.politica = Politica(config.permisos, self.confinamiento, reglas)
        if self.politica.modo == "automatico" and AVISO_AUTOMATICO not in config.avisos:
            config.avisos.append(AVISO_AUTOMATICO)  # también si viene de config.toml (p. ej. heredado de F2)
        self.confirmar = confirmar
        # Pregunta libre en la consola (p. ej. confirmar el paso a automatico); la fija bucle().
        self.preguntar: Callable[[str], Awaitable[str]] | None = None
        self.arrancados: dict[str, subprocess.Popen[bytes]] = {}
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

    def contexto(self) -> Contexto:
        return Contexto(
            self.confinamiento,
            entorno_nombres=self.config.variables_protegidas(),
            entorno_patrones=tuple(self.config.entorno_excluir),
        )

    def registro_activo(self):  # type: ignore[no-untyped-def]
        """En solo_lectura el modelo ni siquiera ve las herramientas de escritura y ejecución."""
        if self.politica.modo == "solo_lectura":
            return self.registro.filtrar(("lectura",))
        return self.registro

    def preparar(self, nombre: str, argumentos: dict[str, object]) -> tuple[str, Callable[[], bool] | None]:
        herramienta = self.registro.obtener(nombre)
        if herramienta is None:
            return "", None
        vista = herramienta.vista_previa(argumentos, self.contexto()) if herramienta.vista_previa else ""
        if self.politica.objetivo_sesion(herramienta, argumentos) is None:
            return vista, None
        return vista, lambda: self.politica.recordar(herramienta, argumentos)

    def opciones(self) -> OpcionesAgente:
        modo = self.config.perfiles[self.perfil].herramientas if self.perfil else "nativo"
        return OpcionesAgente(
            registro=self.registro_activo(),
            politica=self.politica,
            contexto=self.contexto(),
            confirmar=self.confirmar,
            modo=modo,
            redactar=self.redactor,
        )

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

    def __call__(self, evento: EventoTurno) -> None:
        if isinstance(evento, EjecucionHerramienta):
            self._cambiar(None)
            nombre, args = _seguro(self._r, evento.nombre), _seguro(self._r, _args_cortos(evento.argumentos))
            self._c.print(f"[cyan]→ {nombre}[/]({args})", emoji=False)
        elif isinstance(evento, ResultadoHerramienta):
            self._cambiar(None)
            marca = "[green]  ✓[/]" if evento.ok else "[red]  ✗[/]"
            self._c.print(f"{marca} [dim]{_seguro(self._r, evento.resumen)}[/]", emoji=False)
        elif isinstance(evento, RazonamientoDelta):
            self._cambiar("razonamiento")
            self._c.print(
                _seguro(self._r, evento.texto), end="", style="dim italic", highlight=False, soft_wrap=True, emoji=False
            )
        elif isinstance(evento, TextoDelta):
            self._cambiar("texto")
            self._c.print(_seguro(self._r, evento.texto), end="", highlight=False, soft_wrap=True, emoji=False)

    def _cambiar(self, modo: str | None) -> None:
        if self._modo is not None and self._modo != modo:
            self._c.print()
        self._modo = modo

    def cerrar(self) -> None:
        if self._modo is not None:
            self._c.print()


def _forma_visible(c: int) -> str:
    return f"\\x{c:02x}" if c <= 0xFF else f"\\u{c:04x}"


# Caracteres de control (C0 salvo \n y \t, DEL, C1) y de control bidireccional: un modelo podría
# usarlos para ocultar o reescribir lo que el usuario ve al confirmar (secuencias ANSI, \r, U+202E…).
_INVISIBLES = {
    c: _forma_visible(c)
    for c in [
        *range(0x00, 0x20),
        *range(0x7F, 0xA0),
        *range(0x202A, 0x202F),
        *range(0x2066, 0x206A),
        0x2028,
        0x2029,
        0x061C,
        *range(0x200B, 0x2010),
        *range(0x2060, 0x2065),  # WORD JOINER y operadores invisibles
        0xFEFF,
        0x00AD,  # guion blando
        0x3164,  # relleno Hangul
        *range(0xE0000, 0xE0080),  # etiquetas Unicode
    ]
    if c not in (0x0A, 0x09)
}


def visible(texto: str) -> str:
    """Sustituye los caracteres de control por su forma escapada (\\x1b, \\u202e…)."""
    return texto.translate(_INVISIBLES)


def _seguro(redactor: Redactor, texto: str) -> str:
    """Texto ajeno listo para rich: redactado, sin caracteres de control y sin markup."""
    return escape(visible(redactor(texto)))


def _args_cortos(argumentos: dict[str, object]) -> str:
    partes = []
    for k, v in argumentos.items():
        texto = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        partes.append(f"{k}={texto[:60]}")
    return ", ".join(partes)


def mostrar_error(consola: Console, redactor: Redactor, error: ErrorProveedor | ErrorConfig | str) -> None:
    if isinstance(error, ErrorProveedor):
        texto = f"[{error.tipo}] {error.mensaje}"
    else:
        texto = str(error)
    consola.print(f"[bold red]Error:[/] {_seguro(redactor, texto)}", emoji=False)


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
        elif nombre == "/tools":
            _cmd_tools(estado)
        elif nombre == "/permisos":
            await _cmd_permisos(estado, args)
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


def _cmd_tools(estado: Estado) -> None:
    c = estado.consola
    modo = estado.config.perfiles[estado.perfil].herramientas if estado.perfil else "nativo"
    if modo == "ninguno":
        c.print(f"El perfil '{escape(estado.perfil or '')}' tiene herramientas = \"ninguno\": solo chat.")
        return
    c.print(
        f"Herramientas (modo {escape(modo)}, permisos {escape(estado.politica.modo)}, "
        f"directorio {escape(str(estado.confinamiento.raiz))}):"
    )
    for h in estado.registro_activo().todas():
        c.print(f"  [cyan]{escape(h.nombre)}[/] [dim]({h.categoria})[/] {escape(h.descripcion)}")


async def _cmd_permisos(estado: Estado, args: list[str]) -> None:
    c = estado.consola
    if not args:
        for linea in estado.politica.describir():
            c.print(f"  {escape(linea)}")
        return
    modo = args[0].lower()
    if len(args) != 1 or modo not in MODOS_PERMISOS:
        c.print(f"Uso: /permisos [{' | '.join(MODOS_PERMISOS)}]")
        return
    if modo == "automatico" and estado.politica.modo != "automatico":
        c.print(f"[bold yellow]Aviso:[/] {escape(AVISO_AUTOMATICO)}")
        if estado.preguntar is None:
            c.print("No hay consola interactiva para confirmarlo; el modo no cambia.")
            return
        try:
            respuesta = await estado.preguntar("¿Pasar a automatico? [s/N] ")
        except (KeyboardInterrupt, EOFError):
            respuesta = ""
        if respuesta.strip().lower() not in ("s", "si", "sí", "y", "yes"):
            c.print(f"El modo sigue siendo {escape(estado.politica.modo)}.")
            return
    estado.politica.cambiar_modo(modo)
    c.print(f"Modo de permisos: [bold]{escape(modo)}[/].")


def _cmd_proveedor(estado: Estado, args: list[str]) -> None:
    c = estado.consola
    if len(args) == 3 and args[0] == "url":
        estado.fijar_url(args[1], args[2])
        c.print(f"URL de '{escape(args[1])}' actualizada para esta sesión.")
    elif len(args) == 2 and args[0] == "arrancar":
        _arrancar(estado, args[1])
    else:
        c.print("Uso: /proveedor url <perfil> <url> | /proveedor arrancar <perfil>")


def _arrancar(estado: Estado, nombre: str) -> None:
    """Arranca el servidor local del perfil. Solo lo hace este comando explícito del usuario (spec §1.2)."""
    c = estado.consola
    perfil = estado.config.perfiles.get(nombre)
    if perfil is None:
        raise ErrorConfig(f"no existe el perfil '{nombre}'.")
    if not perfil.arranque:
        raise ErrorConfig(f"el perfil '{nombre}' no define 'arranque'.")
    previo = estado.arrancados.get(nombre)
    if previo is not None and previo.poll() is None:
        c.print(f"'{escape(nombre)}' ya está en marcha (PID {previo.pid}).")
        return
    registro = _dir_datos() / f"arranque-{nombre}.log"
    registro.parent.mkdir(parents=True, exist_ok=True)
    extra: dict[str, object] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if sys.platform == "win32"
        else {"start_new_session": True}
    )
    with open(registro, "ab") as log:
        try:
            proc = subprocess.Popen(  # noqa: S603 - lista de argumentos del perfil, sin shell
                perfil.arranque, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **extra
            )
        except OSError as e:
            raise ErrorConfig(f"no se pudo arrancar '{nombre}': {e}") from None
    estado.arrancados[nombre] = proc
    c.print(
        f"Arrancado '{escape(nombre)}' (PID {proc.pid}); registro en {escape(str(registro))}. "
        "Se detendrá al salir de panzuda."
    )


def detener_arrancados(estado: Estado) -> None:
    from panzuda.herramientas.ejecucion import ES_WINDOWS

    for proc in estado.arrancados.values():
        if proc.poll() is not None:
            continue
        try:
            if ES_WINDOWS:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
            if not ES_WINDOWS:
                os.killpg(proc.pid, signal.SIGKILL)  # hijos del grupo que ignoraron SIGTERM
        except (OSError, subprocess.SubprocessError):
            try:
                if ES_WINDOWS:
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)  # todo el grupo, no solo el líder
            except OSError:
                pass
    estado.arrancados.clear()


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
            estado.conversacion.turno(proveedor, estado.modelo, entrada, pintor, estado.opciones())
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


def _pintar_vista(consola: Console, vista: str) -> None:
    """``vista`` ya viene redactada. Se divide solo por \\n: cualquier otro control se hace visible."""
    for linea in visible(vista).split("\n"):
        estilo = ""
        if linea.startswith("+") and not linea.startswith("+++"):
            estilo = "green"
        elif linea.startswith("-") and not linea.startswith("---"):
            estilo = "red"
        elif linea.startswith("@@"):
            estilo = "cyan"
        consola.print(f"  {escape(linea)}", style=estilo or None, markup=True, highlight=False, emoji=False)


def confirmador_de_consola(
    consola: Console, redactor: Redactor, sesion: object, preparar: Preparador | None = None
) -> Confirmador:
    """Pregunta s/n/t en la consola (spec §6.3). Ctrl+C cuenta como "n" y cancela el turno.

    ``preparar`` da la vista previa (diff o comando) y, si se admite, la acción de la opción 't'.
    """

    async def confirmar(nombre: str, argumentos: dict[str, object], motivo: str) -> tuple[bool, str]:
        vista, para_sesion = preparar(nombre, argumentos) if preparar else ("", None)
        consola.print(
            f"[bold yellow]Permiso:[/] {_seguro(redactor, nombre)}({_seguro(redactor, _args_cortos(argumentos))})",
            emoji=False,
        )
        if motivo:
            consola.print(f"  [yellow]{_seguro(redactor, motivo)}[/]", emoji=False)
        if vista:
            _pintar_vista(consola, redactor(vista))
        opciones = "s/N/t, o 'n <motivo>'" if para_sesion else "s/N, o 'n <motivo>'"
        while True:
            try:
                respuesta = await sesion.prompt_async(f"¿Permitir? [{opciones}] ")  # type: ignore[attr-defined]
            except (KeyboardInterrupt, EOFError):
                raise asyncio.CancelledError from None
            palabra, _, resto = respuesta.strip().partition(" ")
            if palabra.lower() in ("s", "si", "sí", "y", "yes") and not resto:
                return True, ""
            if palabra.lower() == "t" and not resto:
                if para_sesion is not None and para_sesion():
                    consola.print("  [dim]Permitido durante esta sesión (exactamente este comando o esta ruta).[/]")
                    return True, ""
                consola.print("  't' no está disponible para esta operación; responde s o n.")
                continue
            if palabra.lower() in ("n", "no"):
                return False, resto.strip()
            return False, respuesta.strip()  # cualquier otra cosa deniega y se envía como motivo

    return confirmar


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
    sesion_confirmar: PromptSession[str] = PromptSession()
    if estado.confirmar is None:
        estado.confirmar = confirmador_de_consola(c, estado.redactor, sesion_confirmar, estado.preparar)
    if estado.preguntar is None:
        estado.preguntar = sesion_confirmar.prompt_async
    # Fuera de un turno, un SIGINT que llegue antes de que prompt_toolkit tome el terminal no debe
    # cerrar la sesión (el manejador de asyncio.run cancelaría el programa entero).
    signal.signal(signal.SIGINT, _ignorar_sigint)
    c.print(f"[bold]panzuda[/] · modelo: [bold]{escape(estado.etiqueta)}[/] · /ayuda para ver los comandos")
    for aviso in estado.config.avisos:
        c.print(f"[yellow]Aviso:[/] {escape(aviso)}")
    try:
        return await _leer_ordenes(estado, sesion)
    finally:
        detener_arrancados(estado)


async def _leer_ordenes(estado: Estado, sesion: object) -> int:
    c = estado.consola
    while True:
        try:
            linea = await sesion.prompt_async(f"[{estado.etiqueta}] > ")  # type: ignore[attr-defined]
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
