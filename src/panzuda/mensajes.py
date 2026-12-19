"""Formato neutro de mensajes y eventos de streaming (spec §3.1).

Cada adaptador de proveedor traduce estos tipos al formato de su API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Rol = Literal["system", "user", "assistant", "tool"]


@dataclass
class LlamadaHerramienta:
    id: str
    nombre: str
    argumentos_json: str


@dataclass
class Mensaje:
    rol: Rol
    contenido: str = ""
    razonamiento: str | None = None
    llamadas: list[LlamadaHerramienta] = field(default_factory=list)
    id_llamada: str | None = None  # solo rol "tool"
    nombre_herramienta: str | None = None  # solo rol "tool"


# --- Eventos que emite Provider.chat ---------------------------------------


@dataclass
class TextoDelta:
    texto: str


@dataclass
class RazonamientoDelta:
    texto: str


@dataclass
class Uso:
    entrada: int
    salida: int


@dataclass
class Fin:
    motivo: str


TiposError = Literal[
    "sin_conexion",
    "autenticacion",
    "limite",
    "respuesta_invalida",
    "modelo_no_existe",
    "sin_herramientas",
    "configuracion",
]


@dataclass
class ErrorProveedor:
    tipo: TiposError
    mensaje: str


Evento = TextoDelta | RazonamientoDelta | LlamadaHerramienta | Uso | Fin | ErrorProveedor
