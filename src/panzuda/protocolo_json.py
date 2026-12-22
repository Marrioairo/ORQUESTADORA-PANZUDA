"""Protocolo de respaldo para modelos sin tool calling nativo (spec §3.4, herramientas = "json").

El modelo pide herramientas con bloques:

```herramienta
{"nombre": "leer_archivo", "argumentos": {"ruta": "README.md"}}
```

y recibe los resultados en un mensaje ``user`` con bloques ```resultado id=… nombre=…```.
"""

from __future__ import annotations

import json
import re
from typing import Any

from panzuda.mensajes import LlamadaHerramienta, texto_valido, tiene_sustitutos, valor_valido

MAX_INVALIDOS = 500  # caracteres de unos argumentos rechazados que se conservan en el historial
_BLOQUE = re.compile(r"```herramienta[ \t]*\r?\n(.*?)```", re.DOTALL)
_APERTURA = re.compile(r"```herramienta\b")


def motivo_json(e: ValueError | RecursionError) -> str:
    """Motivo corto por el que ``json.loads`` rechazó un texto del modelo."""
    if isinstance(e, json.JSONDecodeError):
        return e.msg
    return "demasiados niveles" if isinstance(e, RecursionError) else "número demasiado grande o no finito"


def normalizar(llamada: LlamadaHerramienta) -> LlamadaHerramienta:
    """La llamada del modelo tal como puede guardarse, enviarse y ejecutarse (auditoría A4 y A5).

    Se comprueba ANTES de sanear: escribir U+FFFD donde el modelo quiso otra cosa sería peor que rechazar. Los
    argumentos rechazados se sustituyen: quedan en el historial y volverían a fallar al guardarlo o enviarlo. Un
    JSON simplemente mal escrito se deja como está: lo rechaza ``Conversacion._ejecutar``.
    """
    crudo = llamada.argumentos_json
    invalida = None
    try:
        valor = json.loads(texto_valido(crudo) or "{}")
        if tiene_sustitutos(crudo) or valor_valido(valor) != valor:
            invalida = "argumentos inválidos: un texto lleva un carácter Unicode incompleto (sustituto UTF-16 suelto)"
    except json.JSONDecodeError:
        if tiene_sustitutos(crudo):
            invalida = "los argumentos no son JSON válido y llevan un carácter Unicode incompleto"
    except (ValueError, RecursionError) as e:
        invalida = f"los argumentos no son JSON válido ({motivo_json(e)})"
    argumentos = texto_valido(crudo)
    if invalida:
        argumentos = json.dumps({"argumentos_invalidos": argumentos[:MAX_INVALIDOS]}, ensure_ascii=False)
    return LlamadaHerramienta(texto_valido(str(llamada.id)), texto_valido(str(llamada.nombre)), argumentos, invalida)


def instrucciones(esquemas: list[dict[str, Any]]) -> str:
    lista = "\n".join(
        f"- {e['nombre']}: {e.get('descripcion', '')}\n  parámetros (JSON Schema): "
        f"{json.dumps(e.get('parametros', {}), ensure_ascii=False)}"
        for e in esquemas
    )
    return (
        "Para usar una herramienta responde con uno o varios bloques exactamente así:\n"
        "```herramienta\n"
        '{"nombre": "<herramienta>", "argumentos": {…}}\n'
        "```\n"
        "Después de pedir herramientas, detente y espera: recibirás los resultados en bloques "
        "```resultado```. Nunca escribas tú un bloque de resultado. Cuando tengas la respuesta final, "
        "contesta sin bloques de herramienta.\n"
        f"Herramientas disponibles:\n{lista}"
    )


def extraer(texto: str, primer_id: int = 1) -> tuple[list[LlamadaHerramienta], list[str]]:
    """Extrae las llamadas válidas y los errores de formato de una respuesta."""
    llamadas: list[LlamadaHerramienta] = []
    errores: list[str] = []
    bloques = _BLOQUE.findall(texto)
    if len(_APERTURA.findall(texto)) > len(bloques):
        errores.append("Hay un bloque ```herramienta sin cerrar con ```.")
    for i, cuerpo in enumerate(bloques):
        try:
            datos = json.loads(cuerpo)
        except json.JSONDecodeError as e:
            errores.append(f"Bloque {i + 1}: JSON inválido ({e.msg}, línea {e.lineno}).")
            continue
        except (ValueError, RecursionError) as e:  # un entero enorme o demasiados niveles (auditoría A5)
            errores.append(f"Bloque {i + 1}: JSON inválido ({motivo_json(e)}).")
            continue
        if not isinstance(datos, dict) or not isinstance(datos.get("nombre"), str):
            errores.append(f"Bloque {i + 1}: debe ser un objeto con 'nombre' (texto) y 'argumentos' (objeto).")
            continue
        argumentos = datos.get("argumentos", {})
        if not isinstance(argumentos, dict):
            errores.append(f"Bloque {i + 1}: 'argumentos' debe ser un objeto.")
            continue
        try:
            argumentos_json = json.dumps(argumentos, ensure_ascii=False)
        except RecursionError as e:
            errores.append(f"Bloque {i + 1}: JSON inválido ({motivo_json(e)}).")
            continue
        llamadas.append(LlamadaHerramienta(f"j{primer_id + len(llamadas)}", datos["nombre"], argumentos_json))
    return llamadas, errores


def _valla(contenido: str) -> str:
    mas_larga = max((len(m) for m in re.findall(r"`+", contenido)), default=0)
    return "`" * max(3, mas_larga + 1)


def formatear_resultados(resultados: list[tuple[str, str, str]], errores: list[str]) -> str:
    """``resultados``: lista de (id, nombre, contenido). Devuelve el texto del mensaje ``user``."""
    partes = []
    for id_, nombre, contenido in resultados:
        valla = _valla(contenido)
        partes.append(f"{valla}resultado id={id_} nombre={nombre}\n{contenido}\n{valla}")
    if errores:
        cuerpo = "\n".join(f"- {e}" for e in errores)
        partes.append(f"Errores de formato en tu respuesta:\n{cuerpo}\nCorrige el bloque y vuelve a intentarlo.")
    return "\n\n".join(partes)
