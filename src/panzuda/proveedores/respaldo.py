"""Respaldo automático entre proveedores (spec F4.5 §3).

Si el proveedor activo falla por algo que otro puede resolver (sin saldo, clave, límite,
caída...), la petición se repite con el siguiente eslabón de la cadena y el cambio se queda.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass

from panzuda.mensajes import CambioProveedor, ErrorProveedor, Evento, Fin, Mensaje
from panzuda.proveedores.base import EsquemaHerramienta, Provider

# Errores del proveedor, no de la tarea: otro proveedor puede resolverlos.
# respuesta_invalida no salta: suele depender de la petición y se repetiría igual.
TIPOS_QUE_SALTAN = frozenset(
    {"sin_saldo", "autenticacion", "limite", "sin_conexion", "modelo_no_existe", "configuracion", "sin_herramientas"}
)


@dataclass
class Eslabon:
    etiqueta: str  # "perfil:modelo"
    proveedor: Provider
    modelo: str
    modo_herramientas: str


class ProveedorConRespaldo:
    """Provider que recorre una cadena de eslabones. Cumple la interfaz Provider."""

    def __init__(self, eslabones: list[Eslabon]) -> None:
        if not eslabones:
            raise ValueError("la cadena de respaldo necesita al menos un eslabón")
        self._eslabones = eslabones
        self._activo = 0
        self.al_cambiar: Callable[[str], None] | None = None

    @property
    def activo(self) -> Eslabon:
        return self._eslabones[self._activo]

    @property
    def etiqueta_activa(self) -> str:
        return self.activo.etiqueta

    @property
    def nombre(self) -> str:
        return self.activo.proveedor.nombre

    async def listar_modelos(self) -> list[str]:
        return await self.activo.proveedor.listar_modelos()

    def _candidatos(self) -> list[int]:
        """El activo y después el resto en orden circular, solo con su mismo modo de herramientas."""
        total = len(self._eslabones)
        orden = [(self._activo + i) % total for i in range(total)]
        modo = self.activo.modo_herramientas
        return [i for i in orden if self._eslabones[i].modo_herramientas == modo]

    async def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]:
        """``modelo`` se ignora: cada eslabón lleva el suyo."""
        candidatos = self._candidatos()
        for posicion, indice in enumerate(candidatos):
            eslabon = self._eslabones[indice]
            error: ErrorProveedor | None = None
            async with aclosing(eslabon.proveedor.chat(mensajes, herramientas, eslabon.modelo)) as flujo:
                async for evento in flujo:
                    if isinstance(evento, ErrorProveedor) and evento.tipo in TIPOS_QUE_SALTAN:
                        error = evento
                        break
                    if isinstance(evento, Fin):
                        self._fijar(indice)  # antes de entregarlo: quien consume puede parar en el Fin
                    yield evento
                    if isinstance(evento, ErrorProveedor):
                        return  # error de la petición, no del proveedor: termina aquí sin fijar
            if error is None:
                self._fijar(indice)
                return
            if posicion + 1 < len(candidatos):
                yield CambioProveedor(eslabon.etiqueta, self._eslabones[candidatos[posicion + 1]].etiqueta, error)
                continue
            probados = ", ".join(self._eslabones[i].etiqueta for i in candidatos)
            yield ErrorProveedor(error.tipo, f"{error.mensaje} (respaldo agotado; probados: {probados})")

    def _fijar(self, indice: int) -> None:
        if indice == self._activo:
            return
        self._activo = indice
        if self.al_cambiar:
            self.al_cambiar(self.activo.etiqueta)
