"""Registro de herramientas que el modelo puede pedir (spec §5)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from panzuda.herramientas.rutas import Confinamiento

Categoria = Literal["lectura", "escritura", "ejecucion"]


class ErrorHerramienta(Exception):
    """Fallo esperado de una herramienta; su mensaje se devuelve al modelo."""


@dataclass
class Contexto:
    confinamiento: Confinamiento


@dataclass
class Herramienta:
    nombre: str
    descripcion: str
    parametros: dict[str, Any]
    categoria: Categoria
    ejecutar: Callable[[dict[str, Any], Contexto], Awaitable[str]]
    # Rutas (relativas o absolutas, tal como las pide el modelo) que la herramienta va a leer o
    # escribir; la política de permisos las usa para detectar archivos sensibles.
    rutas_objetivo: Callable[[dict[str, Any]], list[str]] = field(default=lambda _a: [])

    def esquema(self) -> dict[str, Any]:
        return {"nombre": self.nombre, "descripcion": self.descripcion, "parametros": self.parametros}


class Registro:
    def __init__(self, herramientas: list[Herramienta] | None = None) -> None:
        self._h: dict[str, Herramienta] = {}
        for h in herramientas or []:
            self.agregar(h)

    def agregar(self, h: Herramienta) -> None:
        if h.nombre in self._h:
            raise ValueError(f"herramienta duplicada: {h.nombre}")
        self._h[h.nombre] = h

    def obtener(self, nombre: str) -> Herramienta | None:
        return self._h.get(nombre)

    def todas(self) -> list[Herramienta]:
        return list(self._h.values())

    def esquemas(self) -> list[dict[str, Any]]:
        return [h.esquema() for h in self._h.values()]


def registro_lectura() -> Registro:
    from panzuda.herramientas.lectura import BUSCAR, LEER_ARCHIVO, LISTAR

    return Registro([LEER_ARCHIVO, LISTAR, BUSCAR])
