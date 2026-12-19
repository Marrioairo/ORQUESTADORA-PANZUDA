"""Respaldo automático entre proveedores (spec F4.5 §3 y F4.6 §2).

Si el proveedor activo falla por algo que otro puede resolver (sin saldo, clave, límite,
caída...), la petición se repite con el siguiente eslabón de la cadena y el cambio se queda.
Si fallan todos y algún fallo es pasajero, se espera y se vuelve a intentar.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass

from panzuda.mensajes import CambioProveedor, ErrorProveedor, EsperaProveedor, Evento, Fin, Mensaje
from panzuda.proveedores.base import EsquemaHerramienta, Provider

# Errores del proveedor, no de la tarea: otro proveedor puede resolverlos.
# respuesta_invalida no salta: suele depender de la petición y se repetiría igual.
TIPOS_QUE_SALTAN = frozenset(
    {
        "sin_saldo",
        "autenticacion",
        "limite",
        "sin_conexion",
        "modelo_no_existe",
        "configuracion",
        "sin_herramientas",
        "privacidad",  # F9 §2.5: permanente; se sigue con el siguiente eslabón
    }
)
# Los únicos que pueden arreglarse solos con el tiempo: los demás no se repiten tras esperar (F4.6 §2.3).
TIPOS_PASAJEROS = frozenset({"limite", "sin_conexion"})
ESPERA_INICIAL_S = 10
ESPERA_TOPE_S = 300


@dataclass
class Eslabon:
    etiqueta: str  # "perfil:modelo"
    proveedor: Provider
    modelo: str
    modo_herramientas: str


class ProveedorConRespaldo:
    """Provider que recorre una cadena de eslabones. Cumple la interfaz Provider.

    Por defecto no espera (``espera_max_s=0``): solo ``Estado`` activa la espera (F4.6 §2.3).
    """

    def __init__(
        self,
        eslabones: list[Eslabon],
        *,
        espera_max_s: float = 0,
        dormir: Callable[[float], Awaitable[None]] = asyncio.sleep,
        reloj: Callable[[], float] = time.monotonic,
        activo: str | None = None,
    ) -> None:
        if not eslabones:
            raise ValueError("la cadena de respaldo necesita al menos un eslabón")
        self._eslabones = eslabones
        etiquetas = [e.etiqueta for e in eslabones]
        self._activo = etiquetas.index(activo) if activo in etiquetas else 0
        self._espera_max_s = espera_max_s
        self._dormir = dormir
        self._reloj = reloj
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

    def fijar_activo(self, etiqueta: str) -> None:
        """El usuario eligió este modelo (/model): pasa a ser el activo sin avisar a ``al_cambiar``."""
        etiquetas = [e.etiqueta for e in self._eslabones]
        if etiqueta in etiquetas:
            self._activo = etiquetas.index(etiqueta)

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
        descartados: set[int] = set()  # fallaron con un error permanente en esta petición
        probados: list[str] = []
        ultimo_pasajero: ErrorProveedor | None = None
        inicio: float | None = None
        esperado = 0.0
        intento = 0
        while True:
            candidatos = [i for i in self._candidatos() if i not in descartados]
            ultimo: ErrorProveedor | None = None
            for posicion, indice in enumerate(candidatos):
                eslabon = self._eslabones[indice]
                if eslabon.etiqueta not in probados:
                    probados.append(eslabon.etiqueta)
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
                ultimo = error
                if error.tipo in TIPOS_PASAJEROS:
                    ultimo_pasajero = error
                else:
                    descartados.add(indice)
                if posicion + 1 < len(candidatos):
                    yield CambioProveedor(eslabon.etiqueta, self._eslabones[candidatos[posicion + 1]].etiqueta, error)

            # Vuelta completa sin éxito: esperar si queda algún eslabón pasajero y cabe en el tope.
            ahora = self._reloj()
            inicio = ahora if inicio is None else inicio
            espera = min(ESPERA_INICIAL_S * 2**intento, ESPERA_TOPE_S)
            quedan = any(i not in descartados for i in self._candidatos())
            if ultimo_pasajero is not None and quedan and (ahora - inicio) + espera <= self._espera_max_s:
                intento += 1
                yield EsperaProveedor(espera, intento, ultimo_pasajero)  # el motivo por el que se espera
                await self._dormir(espera)
                esperado += espera
                continue
            final = ultimo_pasajero or ultimo or ErrorProveedor("configuracion", "La cadena de respaldo está vacía.")
            yield _error_final(final, probados, esperado)
            return

    def _fijar(self, indice: int) -> None:
        if indice == self._activo:
            return
        self._activo = indice
        if self.al_cambiar:
            self.al_cambiar(self.activo.etiqueta)


def _error_final(error: ErrorProveedor, probados: list[str], esperado: float) -> ErrorProveedor:
    detalle = f"respaldo agotado; probados: {', '.join(probados)}"
    if esperado:
        detalle += f"; tras esperar {esperado:g} s"
    return ErrorProveedor(error.tipo, f"{error.mensaje} ({detalle})")
