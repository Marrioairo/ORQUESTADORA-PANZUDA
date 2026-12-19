"""Proveedor simulado con respuestas guionizadas (RNF-04). SOLO para pruebas.

Nunca se crea desde la configuración del usuario: el harness no simula modelos (RNF-05).
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator

from panzuda.mensajes import Evento, Fin, Mensaje
from panzuda.proveedores.base import EsquemaHerramienta


class Colgar:
    """Marcador de guion: el stream se queda esperando hasta que lo cancelen."""


class ProveedorSimulado:
    def __init__(
        self, guion: list[list[Evento | Colgar]], nombre: str = "simulado", modelos: list[str] | None = None
    ) -> None:
        self.nombre = nombre
        self._guion = list(guion)
        self._modelos = modelos or ["guion"]
        self.peticiones: list[tuple[list[Mensaje], list[EsquemaHerramienta], str]] = []

    async def listar_modelos(self) -> list[str]:
        return list(self._modelos)

    async def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]:
        self.peticiones.append((copy.deepcopy(mensajes), herramientas, modelo))
        if not self._guion:
            raise AssertionError("El guion del proveedor simulado se agotó.")
        for evento in self._guion.pop(0):
            if isinstance(evento, Colgar):
                await asyncio.Event().wait()
            else:
                yield evento
                await asyncio.sleep(0)
        # Un guion sin Fin explícito termina igualmente.
        yield Fin("stop")
