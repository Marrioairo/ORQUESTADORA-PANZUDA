"""Modo autónomo (F11 §2.3, §7.1 y §7.2): turnos seguidos hacia un objetivo, con límites y sin elevar permisos."""

from __future__ import annotations

import asyncio
import contextlib
import string
from typing import TYPE_CHECKING

from rich.markup import escape

from panzuda import repl
from panzuda.eventos import (
    AutoIniciado,
    AutoTerminado,
    MotivoAuto,
    PruebasTerminadas,
    TurnoCancelado,
    TurnoTerminado,
)

if TYPE_CHECKING:
    from panzuda.repl import Estado

MARCADOR = "OBJETIVO CUMPLIDO"
COLA_MARCADOR = 200  # solo se miran los últimos caracteres del texto (§6.3: texto hostil)
MAX_TURNOS = 50
SIN_AVANCES = 2  # turnos seguidos sin cambios de archivos que detienen el bucle

PROMPT_AUTO_INICIO = (
    "[MODO AUTÓNOMO] Trabaja hacia este objetivo sin esperar al usuario entre turnos:\n\n{objetivo}\n\n"
    "Cuando el objetivo esté completo y comprobado, termina tu respuesta con la línea exacta "
    f"{MARCADOR}. No la escribas antes."
)
PROMPT_AUTO_SEGUIR = (
    f"Continúa hacia el objetivo. Recuerda: termina con {MARCADOR} solo cuando esté completo y comprobado."
)
PROMPT_AUTO_PRUEBAS = (
    "Las pruebas no pasan: el objetivo no está cumplido. Corrige los fallos y comprueba de nuevo "
    f"antes de escribir {MARCADOR}."
)
AVISO_PREGUNTAR = (
    "Modo preguntar: te pediré permiso en cada escritura o comando. Para que avance solo, usa "
    "/permisos automatico o reglas permitir."
)
MOTIVOS: dict[MotivoAuto, str] = {
    "cumplido": "objetivo cumplido",
    "fallo": "el turno no terminó bien",
    "sin_avances": f"sin avances ({SIN_AVANCES} turnos seguidos sin cambiar archivos)",
    "limite_turnos": "límite de turnos",
    "limite_tiempo": "límite de tiempo",
    "cancelado": "cancelado",
    "sin_verificar": (
        "sin verificar: el modelo da el objetivo por cumplido, pero el bucle de pruebas se detuvo sin "
        "confirmar que pasan"
    ),
}
_RECORTE = string.whitespace + "*_`."


def tiene_marcador(texto: str) -> bool:
    """La última línea no vacía de la cola, sin espacios ni *, _, ` o . en los extremos, es el marcador."""
    lineas = [ln.strip(_RECORTE) for ln in texto[-COLA_MARCADOR:].splitlines()]
    lineas = [ln for ln in lineas if ln]
    return bool(lineas) and lineas[-1] == MARCADOR


def analizar(resto: str, por_defecto: int) -> tuple[int, str]:
    """``[N] <objetivo>``: N solo si es un entero ASCII de 1 a 50; si no, forma parte del objetivo."""
    partes = resto.strip().split(maxsplit=1)
    if partes and partes[0].isascii() and partes[0].isdigit() and 1 <= int(partes[0]) <= MAX_TURNOS:
        return int(partes[0]), partes[1].strip() if len(partes) > 1 else ""
    return por_defecto, resto.strip()


def _uso(estado: Estado) -> str:
    cfg = estado.config
    return (
        f"Uso: /auto [N] <objetivo> (N de 1 a {MAX_TURNOS}; ahora {cfg.autonomo_max_turnos} turnos y "
        f"{cfg.autonomo_max_minutos} min como máximo, en config.toml: autonomo_max_turnos y autonomo_max_minutos)."
    )


def _impedimento(estado: Estado) -> str | None:
    if not estado.perfil or not estado.modelo:
        return "No hay modelo activo. Elige uno con /model perfil:modelo."
    if estado.modo_plan:
        return "Sal del modo plan o aprueba el plan antes (/plan salir o /plan aprobar)."
    if estado.politica.modo == "solo_lectura":
        return "El modo solo_lectura no puede avanzar solo; cambia el modo con /permisos."
    return None


async def cmd_auto(estado: Estado, resto: str) -> None:
    c = estado.consola
    max_turnos, objetivo = analizar(resto, estado.config.autonomo_max_turnos)
    if not objetivo:
        c.print(escape(_uso(estado)))
        return
    impedimento = _impedimento(estado)
    if impedimento:
        c.print(f"[yellow]{escape(impedimento)}[/]")
        return
    if estado.politica.modo == "preguntar":
        c.print(f"[yellow]{escape(AVISO_PREGUNTAR)}[/]")
    await ejecutar(estado, objetivo, max_turnos)


async def ejecutar(estado: Estado, objetivo: str, max_turnos: int) -> MotivoAuto:
    """Encadena turnos hasta una parada (§7.2 Minor 2). Emite AutoTerminado pase lo que pase (§2.3.5)."""
    max_minutos = estado.config.autonomo_max_minutos
    inicio = estado.reloj()
    numero_inicial = estado.cambios.siguiente_numero()
    cancelados: set[int] = set()
    terminados: dict[int, bool] = {}
    pruebas: list[str] = []  # resultados de PruebasTerminadas de toda la ejecución (§7.1 R2-M2)

    def escuchar(evento: object) -> None:
        if isinstance(evento, TurnoCancelado):
            cancelados.add(evento.id)
        elif isinstance(evento, TurnoTerminado):
            terminados[evento.id] = evento.ok
        elif isinstance(evento, PruebasTerminadas):
            pruebas.append(evento.resultado)

    quitar = estado.eventos.suscribir(escuchar)
    estado.eventos.emitir(AutoIniciado(objetivo, max_turnos, max_minutos))
    turnos, sin_cambios = 0, 0
    motivo: MotivoAuto = "fallo"
    entrada = PROMPT_AUTO_INICIO.format(objetivo=objetivo)
    try:
        while True:
            numero = estado.cambios.siguiente_numero()
            await repl.turno(estado, entrada, titulo=objetivo)
            turnos += 1
            id_ = estado.turnos
            if id_ in cancelados:
                motivo = "cancelado"
                break
            if not terminados.get(id_, False):
                motivo = "fallo"
                break
            entrada = PROMPT_AUTO_SEGUIR
            if tiene_marcador(estado.ultimo_texto):
                ultimo = pruebas[-1] if pruebas else None
                if ultimo in (None, "pasan"):
                    motivo = "cumplido"
                    break
                if ultimo == "paradas":
                    motivo = "sin_verificar"
                    break
                entrada = PROMPT_AUTO_PRUEBAS
            sin_cambios = 0 if estado.cambios.rutas_desde(numero) else sin_cambios + 1
            if sin_cambios >= SIN_AVANCES:
                motivo = "sin_avances"
                break
            if turnos >= max_turnos:
                motivo = "limite_turnos"
                break
            if estado.reloj() - inicio >= max_minutos * 60:
                motivo = "limite_tiempo"
                break
    except asyncio.CancelledError:
        motivo = "cancelado"
        raise
    except Exception:
        motivo = "fallo"
        raise
    finally:
        quitar()
        estado.eventos.emitir(AutoTerminado(motivo, turnos))
        with contextlib.suppress(Exception):  # el resumen no sustituye a la excepción original (revisión, n1)
            _resumen(estado, motivo, turnos, inicio, numero_inicial)
    return motivo


def _resumen(estado: Estado, motivo: MotivoAuto, turnos: int, inicio: float, numero_inicial: int) -> None:
    minutos = f"{(estado.reloj() - inicio) / 60:.1f} min"
    archivos = len(estado.cambios.rutas_desde(numero_inicial))
    color = "green" if motivo == "cumplido" else "yellow"
    estado.consola.print(
        f"[{color}]Modo autónomo terminado: {escape(MOTIVOS[motivo])}[/] · {turnos} turno(s) · {minutos} · "
        f"al menos {archivos} archivo(s) cambiado(s)"
    )
