"""Formato neutro de mensajes y eventos de streaming (spec §3.1).

Cada adaptador de proveedor traduce estos tipos al formato de su API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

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
    es_resultado: bool = False  # user que lleva resultados de herramientas (protocolo json)
    # Datos opacos por proveedor (F4.5 §2.3), p. ej. {"anthropic": [bloques con firma]}. Los demás lo ignoran.
    extra: dict[str, Any] | None = None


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
    "sin_saldo",  # créditos agotados o cuota de facturación (F4.5 §2.6)
    "privacidad",  # el modo privado no permite el destino (F9 §2.5)
]


@dataclass
class ErrorProveedor:
    tipo: TiposError
    mensaje: str


@dataclass
class BloquesProveedor:
    """Contenido completo de la respuesta en el formato del proveedor, para reenviarlo tal cual (F4.5 §2.4)."""

    proveedor: str
    bloques: list[dict[str, Any]]


@dataclass
class CambioProveedor:
    """El respaldo abandona ``desde`` por ``error`` y sigue con ``hacia`` (F4.5 §3.2)."""

    desde: str
    hacia: str
    error: ErrorProveedor


@dataclass
class EsperaProveedor:
    """Fallaron todos los de la cadena: se espera ``segundos`` antes de la vuelta ``intento`` + 1 (F4.6 §2.3)."""

    segundos: float
    intento: int
    error: ErrorProveedor


Evento = (
    TextoDelta
    | RazonamientoDelta
    | LlamadaHerramienta
    | Uso
    | Fin
    | ErrorProveedor
    | BloquesProveedor
    | CambioProveedor
    | EsperaProveedor
)


def fusionar_usuarios(mensajes: list[Mensaje]) -> list[Mensaje]:
    """Une mensajes ``user`` consecutivos (algunas plantillas exigen alternar roles).

    Pasa, por ejemplo, tras un turno interrumpido en modo JSON, donde los resultados de
    herramientas viajan como mensaje ``user``.
    """
    salida: list[Mensaje] = []
    for m in mensajes:
        if salida and m.rol == "user" and salida[-1].rol == "user":
            anterior = salida[-1]
            salida[-1] = Mensaje(
                "user",
                f"{anterior.contenido}\n\n{m.contenido}",
                es_resultado=anterior.es_resultado and m.es_resultado,
            )
        else:
            salida.append(m)
    return salida
