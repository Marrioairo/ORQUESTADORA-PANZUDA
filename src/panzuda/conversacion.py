"""Historial multi-turno y ejecución de un turno de chat (F1).

En F2 este módulo crecerá hasta el bucle de agente con herramientas (spec §4).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from panzuda.mensajes import (
    ErrorProveedor,
    Evento,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
)
from panzuda.proveedores import Provider


@dataclass
class ResultadoTurno:
    ok: bool
    texto: str = ""
    error: ErrorProveedor | None = None
    uso: Uso | None = None


class Conversacion:
    def __init__(self) -> None:
        self.historial: list[Mensaje] = []

    async def turno(
        self,
        proveedor: Provider,
        modelo: str,
        entrada: str,
        al_evento: Callable[[Evento], None] | None = None,
    ) -> ResultadoTurno:
        """Envía ``entrada`` y transmite la respuesta.

        Garantías de coherencia del historial (spec §2.2):
        - El par user/assistant solo queda en el historial cuando el turno termina bien (``Fin``).
        - Si el turno falla o se cancela (Ctrl+C), el historial queda exactamente como estaba:
          ni respuesta parcial ni mensaje del usuario suelto, para que la petición siguiente sea
          válida también en plantillas que exigen alternar roles.
        La cancelación se propaga (CancelledError) después de restaurar el historial.
        """
        tamano_previo = len(self.historial)
        self.historial.append(Mensaje("user", entrada))
        try:
            resultado = await self._recibir(proveedor, modelo, al_evento)
        except BaseException:
            del self.historial[tamano_previo:]
            raise
        if not resultado.ok:
            del self.historial[tamano_previo:]
        return resultado

    async def _recibir(
        self, proveedor: Provider, modelo: str, al_evento: Callable[[Evento], None] | None
    ) -> ResultadoTurno:
        texto: list[str] = []
        razonamiento: list[str] = []
        llamadas: list[LlamadaHerramienta] = []
        uso: Uso | None = None
        async for evento in proveedor.chat(self.historial, [], modelo):
            if al_evento is not None:
                al_evento(evento)
            if isinstance(evento, TextoDelta):
                texto.append(evento.texto)
            elif isinstance(evento, RazonamientoDelta):
                razonamiento.append(evento.texto)
            elif isinstance(evento, LlamadaHerramienta):
                llamadas.append(evento)
            elif isinstance(evento, Uso):
                uso = evento
            elif isinstance(evento, ErrorProveedor):
                return ResultadoTurno(ok=False, error=evento, uso=uso)
            elif isinstance(evento, Fin):
                break
        completo = "".join(texto)
        if llamadas:
            # F1 no ofrece herramientas; si el modelo las pide igualmente, se dice y no se ejecutan.
            return ResultadoTurno(
                ok=False,
                error=ErrorProveedor(
                    "respuesta_invalida",
                    "El modelo pidió herramientas, pero esta versión (F1) aún no las ejecuta.",
                ),
                uso=uso,
            )
        self.historial.append(Mensaje("assistant", completo, razonamiento="".join(razonamiento) or None))
        return ResultadoTurno(ok=True, texto=completo, uso=uso)
