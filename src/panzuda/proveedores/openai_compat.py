"""Adaptador para APIs compatibles con OpenAI: DeepSeek, OpenRouter, Gemini (endpoint OpenAI),
OpenAI, Groq, abliteration.ai, LM Studio, vLLM, llama-server y el puente Kaggle/Colab."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from panzuda.config import ErrorConfig
from panzuda.mensajes import (
    ErrorProveedor,
    Evento,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
    fusionar_usuarios,
)
from panzuda.proveedores.base import ErrorListado, EsquemaHerramienta, ProveedorHTTP, leer_limitado, lineas


def mensajes_a_openai(mensajes: list[Mensaje], reenviar_razonamiento: str) -> list[dict[str, Any]]:
    """Traduce el historial neutro al formato de chat/completions.

    ``reenviar_razonamiento`` (spec §3.4):
    - "nunca": no se envía ``reasoning_content``.
    - "dentro_del_turno": solo en los mensajes del asistente posteriores al último mensaje del usuario.
    - "siempre": en todos los mensajes del asistente que lo tengan (lo exige DeepSeek con tools).
    """
    mensajes = fusionar_usuarios(mensajes)
    # El turno empieza en el último mensaje del usuario real (no en un resultado del protocolo json).
    ultimo_user = max((i for i, m in enumerate(mensajes) if m.rol == "user" and not m.es_resultado), default=-1)
    salida: list[dict[str, Any]] = []
    for i, m in enumerate(mensajes):
        if m.rol == "tool":
            salida.append({"role": "tool", "tool_call_id": m.id_llamada, "content": m.contenido})
            continue
        item: dict[str, Any] = {"role": m.rol, "content": m.contenido}
        if m.rol == "assistant":
            if m.llamadas:
                item["tool_calls"] = [
                    {"id": ll.id, "type": "function", "function": {"name": ll.nombre, "arguments": ll.argumentos_json}}
                    for ll in m.llamadas
                ]
            incluir = reenviar_razonamiento == "siempre" or (
                reenviar_razonamiento == "dentro_del_turno" and i > ultimo_user
            )
            if incluir and m.razonamiento:
                item["reasoning_content"] = m.razonamiento
        salida.append(item)
    return salida


def herramientas_a_openai(herramientas: list[EsquemaHerramienta]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": h["nombre"],
                "description": h.get("descripcion", ""),
                "parameters": h.get("parametros", {"type": "object", "properties": {}}),
            },
        }
        for h in herramientas
    ]


class ProveedorOpenAI(ProveedorHTTP):
    async def listar_modelos(self) -> list[str]:
        try:
            url, cabeceras = self._preparar()
            async with self._cliente(url) as cliente:
                r = await cliente.get(f"{url}/models", headers=cabeceras)
            if r.status_code != 200:
                raise ErrorListado(self.error_de_estado(r.status_code, r.text))
            return sorted(str(m["id"]) for m in r.json()["data"])
        except ErrorListado:
            raise
        except Exception as e:  # noqa: BLE001 - se tipifica abajo o se relanza
            raise ErrorListado(self.error_de_excepcion(e)) from None

    async def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]:
        try:
            url, cabeceras = self._preparar()
        except ErrorConfig as e:
            yield self.error_de_excepcion(e)
            return

        cuerpo: dict[str, Any] = {
            "model": modelo,
            "messages": mensajes_a_openai(mensajes, self.perfil.reenviar_razonamiento),
            "stream": True,
        }
        if self.perfil.uso_en_stream:
            cuerpo["stream_options"] = {"include_usage": True}
        if herramientas and self.perfil.herramientas == "nativo":
            cuerpo["tools"] = herramientas_a_openai(herramientas)

        cabeceras = {**cabeceras, "Accept": "text/event-stream"}
        try:
            async with (
                self._cliente(url) as cliente,
                cliente.stream("POST", f"{url}/chat/completions", json=cuerpo, headers=cabeceras) as r,
            ):
                if r.status_code != 200:
                    texto = await leer_limitado(r)
                    yield self.error_de_estado(r.status_code, texto, modelo)
                    return
                async for evento in _parsear_sse(lineas(r)):
                    yield evento
        except Exception as e:  # noqa: BLE001 - CancelledError no es Exception y se propaga
            yield self.error_de_excepcion(e)


async def _parsear_sse(lineas: AsyncIterator[str]) -> AsyncIterator[Evento]:
    """Convierte un stream SSE de chat/completions en eventos neutros."""
    llamadas: dict[int, dict[str, str]] = {}
    motivo = None
    terminado = False
    async for linea in lineas:
        linea = linea.strip()
        if not linea or linea.startswith(":") or not linea.startswith("data:"):
            continue
        datos = linea[len("data:") :].strip()
        if datos == "[DONE]":
            terminado = True
            break
        trozo = json.loads(datos)
        if not isinstance(trozo, dict):
            yield ErrorProveedor("respuesta_invalida", "Un fragmento del stream no es un objeto JSON.")
            return
        if "error" in trozo:
            err = trozo["error"]
            mensaje = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            yield ErrorProveedor("respuesta_invalida", f"Error a mitad del stream: {mensaje}")
            return
        uso = trozo.get("usage")
        if uso:
            yield Uso(int(uso.get("prompt_tokens") or 0), int(uso.get("completion_tokens") or 0))
        for opcion in trozo.get("choices") or []:
            delta = opcion.get("delta") or {}
            if delta.get("reasoning_content"):
                yield RazonamientoDelta(delta["reasoning_content"])
            if delta.get("content"):
                yield TextoDelta(delta["content"])
            for tc in delta.get("tool_calls") or []:
                acum = llamadas.setdefault(int(tc.get("index", 0)), {"id": "", "nombre": "", "args": ""})
                acum["id"] = tc.get("id") or acum["id"]
                funcion = tc.get("function") or {}
                acum["nombre"] = funcion.get("name") or acum["nombre"]
                acum["args"] += funcion.get("arguments") or ""
            if opcion.get("finish_reason"):
                motivo = opcion["finish_reason"]
    for indice in sorted(llamadas):
        acum = llamadas[indice]
        yield LlamadaHerramienta(acum["id"] or f"llamada_{indice}", acum["nombre"], acum["args"] or "{}")
    if not terminado and motivo is None:
        yield ErrorProveedor(
            "sin_conexion", "El stream se cortó antes de terminar (sin [DONE] ni finish_reason). ¿Se cayó el túnel?"
        )
        return
    yield Fin(motivo or "stop")
