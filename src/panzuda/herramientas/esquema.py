"""Validador mínimo del subconjunto de JSON Schema que usan las herramientas (spec §2.1).

Soporta: type (object, string, integer, number, boolean, array, null o una lista de ellos), properties,
required, enum, items, minimum, maximum, pattern (con re.fullmatch; F5.5) y additionalProperties=false.
"""

from __future__ import annotations

import re
from typing import Any

_TIPOS: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "null": (type(None),),
}


def _es_tipo(tipo: str, valor: Any) -> bool:
    # bool es subclase de int en Python: no debe pasar por integer/number.
    if isinstance(valor, bool):
        return tipo == "boolean"
    # Algunos modelos envían 1.0 en lugar de 1: un float entero cuenta como integer.
    if tipo == "integer" and isinstance(valor, float):
        return valor.is_integer()
    return isinstance(valor, _TIPOS[tipo])


def _tipos(tipo: Any) -> list[str]:
    """Tipos declarados, o [] si alguno no se conoce: entonces no se comprueba (auditoría A5)."""
    tipos = tipo if isinstance(tipo, list) else [tipo]
    return tipos if all(isinstance(t, str) and t in _TIPOS for t in tipos) else []


def _cumple_patron(patron: Any, valor: str, buscar: bool) -> bool:
    try:
        return bool(re.search(patron, valor) if buscar else re.fullmatch(patron, valor))
    except (re.error, TypeError, OverflowError, RecursionError):
        return True  # patrón que Python no entiende: solo puede venir de un servidor MCP, que valida lo suyo


def _numero(valor: Any) -> bool:
    return isinstance(valor, int | float) and not isinstance(valor, bool)


def validar(esquema: dict[str, Any], valor: Any, ruta: str = "argumentos", *, buscar: bool = False) -> list[str]:
    """Devuelve la lista de errores (vacía si ``valor`` cumple ``esquema``).

    Los esquemas de los servidores MCP son ajenos: lo que no se entiende no se comprueba, y nunca lanza.
    ``buscar``: ``pattern`` busca, como en JSON Schema (MCP); si no, debe casar el valor entero.
    """
    if not isinstance(esquema, dict):
        return []
    errores: list[str] = []
    tipos = _tipos(esquema["type"]) if "type" in esquema else []
    if tipos and not any(_es_tipo(t, valor) for t in tipos):
        llego = "null" if valor is None else type(valor).__name__
        return [f"{ruta}: se esperaba {' o '.join(tipos)}, llegó {llego}"]
    if isinstance(esquema.get("enum"), list) and valor not in esquema["enum"]:
        errores.append(f"{ruta}: debe ser uno de {esquema['enum']}")
    if isinstance(valor, str) and "pattern" in esquema and not _cumple_patron(esquema["pattern"], valor, buscar):
        errores.append(f"{ruta}: no cumple el patrón permitido")
    if _numero(valor):
        if _numero(esquema.get("minimum")) and valor < esquema["minimum"]:
            errores.append(f"{ruta}: debe ser >= {esquema['minimum']}")
        if _numero(esquema.get("maximum")) and valor > esquema["maximum"]:
            errores.append(f"{ruta}: debe ser <= {esquema['maximum']}")
    if isinstance(valor, dict):
        propiedades = esquema.get("properties")
        propiedades = propiedades if isinstance(propiedades, dict) else {}
        obligatorias = esquema.get("required")
        for nombre in obligatorias if isinstance(obligatorias, list) else []:
            if isinstance(nombre, str) and nombre not in valor:
                errores.append(f"{ruta}: falta '{nombre}'")
        for nombre, sub in valor.items():
            if nombre in propiedades:
                errores.extend(validar(propiedades[nombre], sub, f"{ruta}.{nombre}", buscar=buscar))
            elif esquema.get("additionalProperties") is False:
                errores.append(f"{ruta}: propiedad desconocida '{nombre}'")
    if isinstance(valor, list) and "items" in esquema:
        for i, item in enumerate(valor):
            errores.extend(validar(esquema["items"], item, f"{ruta}[{i}]", buscar=buscar))
    return errores
