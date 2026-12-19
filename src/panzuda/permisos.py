"""Política de permisos (spec §6). F2: modos y archivos sensibles; las reglas permitir/denegar llegan en F3."""

from __future__ import annotations

from enum import Enum
from typing import Any

from panzuda.config import MODOS_PERMISOS
from panzuda.herramientas import Herramienta
from panzuda.herramientas.rutas import Confinamiento, FueraDelDirectorio, es_sensible


class Decision(Enum):
    PERMITIR = "permitir"
    PREGUNTAR = "preguntar"
    DENEGAR = "denegar"


_TABLA = {
    "solo_lectura": {"lectura": Decision.PERMITIR, "escritura": Decision.DENEGAR, "ejecucion": Decision.DENEGAR},
    "preguntar": {"lectura": Decision.PERMITIR, "escritura": Decision.PREGUNTAR, "ejecucion": Decision.PREGUNTAR},
    "automatico": {"lectura": Decision.PERMITIR, "escritura": Decision.PERMITIR, "ejecucion": Decision.PERMITIR},
}


class Politica:
    def __init__(self, modo: str, confinamiento: Confinamiento) -> None:
        if modo not in MODOS_PERMISOS:
            raise ValueError(f"modo de permisos desconocido: {modo}")
        self.modo = modo
        self._confinamiento = confinamiento

    def evaluar(self, herramienta: Herramienta, args: dict[str, Any]) -> tuple[Decision, str]:
        """Devuelve la decisión y su motivo (para mostrarlo o enviarlo al modelo)."""
        decision = _TABLA[self.modo][herramienta.categoria]
        if decision is Decision.DENEGAR:
            return decision, f"el modo '{self.modo}' no permite herramientas de {herramienta.categoria}"
        if herramienta.categoria == "lectura":
            for ruta in herramienta.rutas_objetivo(args):
                try:
                    rel = self._confinamiento.relativa(self._confinamiento.resolver(ruta))
                except FueraDelDirectorio:
                    continue  # la propia herramienta lo deniega con su motivo
                if es_sensible(rel):
                    # Archivos con secretos: se pregunta en TODOS los modos (spec §6.1).
                    return Decision.PREGUNTAR, f"'{rel}' puede contener secretos y su contenido iría al proveedor"
        return decision, ""
