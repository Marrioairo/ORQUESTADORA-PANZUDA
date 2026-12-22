"""Proceso aparte que aplica la regex de ``buscar`` cuando no hay ``rg`` (auditoría A7).

``re`` no suelta el GIL: una regex con retroceso catastrófico congelaría panzuda entero, Ctrl+C incluido.
Aquí solo congela este proceso, que panzuda mata al agotar el tiempo o al cancelar.

No se importa: ``lectura`` carga este texto al arrancar y lo pasa a ``python -I -S -c``, así que solo dispone de
la biblioteca estándar. Lee de stdin un JSON con ``regex``, ``archivos`` (pares ruta visible, ruta real),
``max_bytes`` y ``max_coincidencias``; escribe en stdout ``{"lineas": [...]}`` o ``{"error": "..."}``. Panzuda ya
ha filtrado los archivos.
"""

from __future__ import annotations

import json
import re
import sys


def buscar(datos: dict) -> dict:
    try:
        patron = re.compile(datos["regex"])
    except (re.error, OverflowError, RecursionError) as e:
        return {"error": str(e)}
    salida: list[str] = []
    for rel, real in datos["archivos"]:
        try:
            with open(real, "rb") as f:
                crudo = f.read(datos["max_bytes"] + 1)
        except OSError:
            continue
        if len(crudo) > datos["max_bytes"] or b"\x00" in crudo[:8192]:
            continue
        for n, linea in enumerate(crudo.decode("utf-8", "replace").splitlines(), 1):
            if patron.search(linea):
                salida.append(f"{rel}:{n}:{linea[:300]}")
                if len(salida) > datos["max_coincidencias"]:
                    return {"lineas": salida}
    return {"lineas": salida}


if __name__ == "__main__":
    # ASCII puro (ensure_ascii): no depende de la codificación de la consola y admite nombres que no son UTF-8.
    sys.stdout.write(json.dumps(buscar(json.loads(sys.stdin.buffer.read()))))
