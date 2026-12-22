"""Bus de eventos de la sesión (F11.0 §2.1): base de los modos plan y autónomo, hooks y otras interfaces.

Los eventos llevan los datos tal cual (entrada del usuario, argumentos de herramientas). Todo suscriptor que los
saque del proceso debe redactarlos antes con ``estado.redactor``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

MAX_PROFUNDIDAD = 8
MAX_FALLOS = 50

Suscriptor = Callable[[object], None]


class Bus:
    """Publicación y suscripción síncronas, en orden de suscripción.

    Un fallo (``Exception``) de un suscriptor no llega a los demás ni al turno: se anota en ``fallos`` (solo el
    tipo de evento y de excepción, nunca el mensaje). ``BaseException`` (cancelación, Ctrl+C) se propaga.
    """

    def __init__(self) -> None:
        self._suscriptores: list[Suscriptor] = []
        self._profundidad = 0
        self._fallos: deque[str] = deque(maxlen=MAX_FALLOS)

    @property
    def fallos(self) -> list[str]:
        return list(self._fallos)

    @property
    def tiene_suscriptores(self) -> bool:
        return bool(self._suscriptores)

    def anotar(self, fallo: str) -> None:
        self._fallos.append(fallo)

    def suscribir(self, fn: Suscriptor) -> Callable[[], None]:
        self._suscriptores.append(fn)

        def desuscribir() -> None:
            if fn in self._suscriptores:
                self._suscriptores.remove(fn)

        return desuscribir

    def emitir(self, evento: object) -> None:
        tipo = type(evento).__name__
        if self._profundidad >= MAX_PROFUNDIDAD:
            self._fallos.append(f"{tipo}: reentrancia > {MAX_PROFUNDIDAD}")
            return
        self._profundidad += 1
        try:
            for fn in list(self._suscriptores):
                try:
                    fn(evento)
                except Exception as e:  # noqa: BLE001 - un suscriptor nunca rompe el turno (§2.1)
                    self._fallos.append(f"{tipo}: {type(e).__name__}")
        finally:
            self._profundidad -= 1


@dataclass(frozen=True)
class TurnoIniciado:
    id: int
    entrada: str
    origen: Literal["repl", "no_interactivo"]


@dataclass(frozen=True)
class TurnoTerminado:
    id: int
    ok: bool


@dataclass(frozen=True)
class PruebasTerminadas:
    resultado: Literal["pasan", "fallan", "paradas"]
    rondas: int


@dataclass(frozen=True)
class CommitHecho:
    hash: str
    rama: str
    rutas: tuple[str, ...]
    automatico: bool


@dataclass(frozen=True)
class HookEjecutado:
    """Un hook de F12.1, también si no se llegó a lanzar (``codigo=None``). ``aviso``: lo que se enseña al usuario."""

    nombre: str
    evento: str
    herramienta: str | None
    codigo: int | None
    bloqueo: bool
    aviso: str


# --- F11: cancelación, modo plan y modo autónomo ------------------------------------------------------------


@dataclass(frozen=True)
class TurnoCancelado:
    """Se emite justo antes del TurnoTerminado(ok=False) de un turno cancelado (F11 §7.1 R2-M1)."""

    id: int


@dataclass(frozen=True)
class PlanPropuesto:
    id: int
    texto: str


@dataclass(frozen=True)
class AutoIniciado:
    objetivo: str
    max_turnos: int
    max_minutos: int


MotivoAuto = Literal["cumplido", "fallo", "sin_avances", "limite_turnos", "limite_tiempo", "cancelado", "sin_verificar"]


@dataclass(frozen=True)
class AutoTerminado:
    motivo: MotivoAuto
    turnos: int


@dataclass(frozen=True)
class SkillCargada:
    """La herramienta skill devolvió contenido (F12 §2.6). ``archivo``: None si fue el cuerpo."""

    nombre: str
    origen: str
    archivo: str | None
