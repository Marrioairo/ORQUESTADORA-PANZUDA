"""Validador mínimo del subconjunto de JSON Schema que usan las herramientas (spec §2.1).

Soporta: type (object, string, integer, number, boolean, array), properties, required, enum,
items, minimum, maximum, pattern (con re.fullmatch; F5.5) y additionalProperties=false.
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
}


def validar(esquema: dict[str, Any], valor: Any, ruta: str = "argumentos") -> list[str]:
    """Devuelve la lista de errores (vacía si ``valor`` cumple ``esquema``)."""
    errores: list[str] = []
    tipo = esquema.get("type")
    if tipo is not None:
        esperados = _TIPOS[tipo]
        # bool es subclase de int en Python: no debe pasar por integer/number.
        # Algunos modelos envían 1.0 en lugar de 1: un float entero cuenta como integer.
        entero_float = tipo == "integer" and isinstance(valor, float) and valor.is_integer()
        if not entero_float and (
            not isinstance(valor, esperados) or (tipo in ("integer", "number") and isinstance(valor, bool))
        ):
            return [f"{ruta}: se esperaba {tipo}, llegó {type(valor).__name__}"]
    if "enum" in esquema and valor not in esquema["enum"]:
        errores.append(f"{ruta}: debe ser uno de {esquema['enum']}")
    if isinstance(valor, str) and "pattern" in esquema and not re.fullmatch(esquema["pattern"], valor):
        errores.append(f"{ruta}: no cumple el patrón permitido")
    if isinstance(valor, int | float) and not isinstance(valor, bool):
        if "minimum" in esquema and valor < esquema["minimum"]:
            errores.append(f"{ruta}: debe ser >= {esquema['minimum']}")
        if "maximum" in esquema and valor > esquema["maximum"]:
            errores.append(f"{ruta}: debe ser <= {esquema['maximum']}")
    if isinstance(valor, dict):
        propiedades = esquema.get("properties", {})
        for nombre in esquema.get("required", []):
            if nombre not in valor:
                errores.append(f"{ruta}: falta '{nombre}'")
        for nombre, sub in valor.items():
            if nombre in propiedades:
                errores.extend(validar(propiedades[nombre], sub, f"{ruta}.{nombre}"))
            elif esquema.get("additionalProperties") is False:
                errores.append(f"{ruta}: propiedad desconocida '{nombre}'")
    if isinstance(valor, list) and "items" in esquema:
        for i, item in enumerate(valor):
            errores.extend(validar(esquema["items"], item, f"{ruta}[{i}]"))
    return errores
