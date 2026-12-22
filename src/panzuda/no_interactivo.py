"""Modo no interactivo ``panzuda -p`` (spec F4 §6): un turno, texto final a stdout, códigos de salida."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from typing import Any, TextIO

from rich.markup import escape

from panzuda import plan
from panzuda.config import ErrorConfig
from panzuda.eventos import TurnoCancelado, TurnoIniciado, TurnoTerminado
from panzuda.mensajes import ErrorProveedor
from panzuda.proveedores import Provider
from panzuda.repl import Estado, Pintor, al_evento, avisar_contexto, mostrar_error, visible

EXIT_OK = 0
EXIT_TAREA = 1
EXIT_CONFIG = 2
EXIT_CANCELADO = 130

# Errores que se arreglan cambiando la configuración o el proveedor, no reintentando la tarea (código 2).
ERRORES_CONFIG = frozenset(
    {
        "configuracion",
        "autenticacion",
        "sin_conexion",
        "modelo_no_existe",
        "sin_herramientas",
        "sin_saldo",
        "privacidad",
    }
)

MOTIVO_DENEGADO = (
    "denegado: en el modo no interactivo (-p) no se pregunta. Para permitirlo, el usuario debe añadir una regla "
    "'permitir' o usar --permisos automatico."
)


async def denegar_siempre(_nombre: str, _argumentos: dict[str, Any], _motivo: str) -> tuple[bool, str]:
    """Confirmador de -p: nunca pregunta, aunque haya terminal (F4 §6)."""
    return False, MOTIVO_DENEGADO


def leer_tarea(valor: str, entrada: TextIO) -> str:
    """``-p -`` lee stdin; con una terminal falla en vez de esperar. Lanza ValueError con el motivo."""
    if valor == "-":
        if entrada.isatty():
            raise ValueError("-p - lee la tarea de la entrada estándar, pero es una terminal; usa una tubería")
        valor = entrada.read()
    if not valor.strip():
        raise ValueError("la tarea está vacía")
    return valor


def codigo_de_error(error: ErrorProveedor) -> int:
    return EXIT_CONFIG if error.tipo in ERRORES_CONFIG else EXIT_TAREA


async def ejecutar(estado: Estado, tarea: str, salida: TextIO, timeout: float | None = None) -> int:
    """Ejecuta un turno. El progreso y los errores van a ``estado.consola`` (stderr)."""
    c = estado.consola
    if not estado.perfil or not estado.modelo:
        mostrar_error(c, estado.redactor, "No hay modelo activo: usa --model perfil:modelo o 'modelo' en config.toml.")
        return EXIT_CONFIG
    try:
        proveedor = estado.proveedor_turno()
    except ErrorConfig as e:
        mostrar_error(c, estado.redactor, e)
        return EXIT_CONFIG
    # F5.6 §2.5: antes de opciones() (en solo_lectura, registro_activo se construye ahí) y cerrando en
    # un finally dentro de asyncio.run. --timeout cuenta solo el turno; el arranque lo acota arranque_s.
    try:
        if estado.config.mcp:
            for aviso in await estado.conectar_mcp():
                c.print(f"[yellow]Aviso:[/] {escape(visible(estado.redactor(aviso)))}", highlight=False)
        return await _turno(estado, proveedor, tarea, salida, timeout)
    finally:
        await estado.cerrar_mcp()


async def _turno(estado: Estado, proveedor: Provider, tarea: str, salida: TextIO, timeout: float | None) -> int:
    """Un turno de -p entre TurnoIniciado y TurnoTerminado (ok solo con código 0; F11.0 §7 Minor 5).

    Con --plan, la tarea lleva el prefijo del modo plan (F11 §2.2). Solo una CancelledError emite TurnoCancelado;
    agotar --timeout es un fallo (F11 §7.1 R2-M1)."""
    estado.turnos += 1
    id_ = estado.turnos
    if estado.modo_plan:
        tarea = plan.entrada_plan(tarea)
    estado.eventos.emitir(TurnoIniciado(id_, tarea, "no_interactivo"))
    numero = estado.cambios.siguiente_numero()
    codigo: int | None = None
    cancelado = False
    try:
        codigo = await _turno_sin_eventos(estado, proveedor, tarea, salida, timeout, id_)
        await estado.hooks_turno(codigo == EXIT_OK, numero)  # fuera de --timeout: tienen el suyo (F12.1 §2.6)
        return codigo
    except asyncio.CancelledError:
        cancelado = True
        raise
    finally:
        if cancelado:
            estado.eventos.emitir(TurnoCancelado(id_))
        estado.eventos.emitir(TurnoTerminado(id_, codigo == EXIT_OK and not cancelado))


async def _turno_sin_eventos(
    estado: Estado, proveedor: Provider, tarea: str, salida: TextIO, timeout: float | None, id_: int
) -> int:
    c = estado.consola
    pintor = Pintor(c, estado.redactor, mostrar_texto=False)
    await estado.git.preparar(estado.contexto())  # F10.1 §6 B2
    estado.cambios.nuevo_turno()  # F10 §2.1
    coro = estado.conversacion.turno(proveedor, estado.modelo, tarea, al_evento(estado, pintor), estado.opciones())
    tarea_turno = asyncio.ensure_future(coro)
    try:
        if timeout:
            await asyncio.wait({tarea_turno}, timeout=timeout)
            if not tarea_turno.done():
                estado.conversacion.motivo_cancelacion = (
                    f"cancelado: se agotó el tiempo máximo (--timeout {timeout:g} s)"
                )
                tarea_turno.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tarea_turno
                raise TimeoutError
        resultado = await tarea_turno
    except TimeoutError:
        pintor.cerrar()
        estado.persistir()  # el historial ya está reparado: "cancelado"
        mostrar_error(c, estado.redactor, f"Se agotó el tiempo máximo (--timeout {timeout:g} s).")
        return EXIT_TAREA
    except asyncio.CancelledError:
        tarea_turno.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tarea_turno  # el turno repara el historial antes de guardar
        pintor.cerrar()
        estado.persistir()
        raise
    except Exception as e:  # noqa: BLE001 - fallo interno: historial ya reparado; sin traceback sin redactar
        pintor.cerrar()
        estado.persistir()
        mostrar_error(c, estado.redactor, f"Fallo inesperado ({type(e).__name__}): {e}.")
        return EXIT_TAREA
    pintor.cerrar()
    estado.ultimo_uso = resultado.uso
    estado.persistir()
    if resultado.error:
        mostrar_error(c, estado.redactor, resultado.error)
        return codigo_de_error(resultado.error)
    texto = estado.redactor(resultado.texto)  # sin visible(): stdout debe servir a scripts (F4 §6)
    salida.write(texto if texto.endswith("\n") else texto + "\n")
    salida.flush()
    if estado.modo_plan:
        plan.proponer(estado, id_, resultado.texto)
    avisar_contexto(estado)
    return EXIT_OK


def ejecutar_sincrono(estado: Estado, tarea: str, timeout: float | None) -> int:
    try:
        return asyncio.run(ejecutar(estado, tarea, sys.stdout, timeout))
    except KeyboardInterrupt:
        return EXIT_CANCELADO
    finally:
        if estado.sesion is not None and estado.sesion.existe:
            estado.consola.print(f"[dim]Sesión {estado.sesion.id}[/]", highlight=False)  # el id, a stderr
        estado.cerrar_sesion()
