"""Adaptador para la API nativa de Ollama (/api/chat, /api/tags)."""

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
    valor_valido,
)
from panzuda.proveedores.base import ErrorListado, EsquemaHerramienta, ProveedorHTTP, leer_limitado, lineas
from panzuda.proveedores.openai_compat import herramientas_a_openai


def mensajes_a_ollama(mensajes: list[Mensaje]) -> list[dict[str, Any]]:
    salida: list[dict[str, Any]] = []
    for m in fusionar_usuarios(mensajes):
        if m.rol == "tool":
            salida.append({"role": "tool", "content": m.contenido, "tool_name": m.nombre_herramienta or ""})
            continue
        item: dict[str, Any] = {"role": m.rol, "content": m.contenido}
        if m.rol == "assistant" and m.llamadas:
            item["tool_calls"] = [
                {"function": {"name": ll.nombre, "arguments": _como_objeto(ll.argumentos_json)}} for ll in m.llamadas
            ]
        salida.append(item)
    return salida


def _como_objeto(argumentos_json: str) -> Any:
    try:
        return valor_valido(json.loads(argumentos_json or "{}"))
    except (ValueError, RecursionError):
        return {}


class ProveedorOllama(ProveedorHTTP):
    async def listar_modelos(self) -> list[str]:
        try:
            url, cabeceras = self._preparar()
            async with self._cliente(url) as cliente:
                r = await cliente.get(f"{url}/api/tags", headers=cabeceras)
            if r.status_code != 200:
                raise ErrorListado(self.error_de_estado(r.status_code, r.text))
            return sorted(str(m["name"]) for m in r.json()["models"])
        except ErrorListado:
            raise
        except Exception as e:  # noqa: BLE001
            raise ErrorListado(self.error_de_excepcion(e)) from None

    async def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]:
        try:
            url, cabeceras = self._preparar()
        except ErrorConfig as e:
            yield self.error_de_excepcion(e)
            return

        cuerpo: dict[str, Any] = {"model": modelo, "messages": mensajes_a_ollama(mensajes), "stream": True}
        if herramientas and self.perfil.herramientas == "nativo":
            cuerpo["tools"] = herramientas_a_openai(herramientas)
        try:
            async with (
                self._cliente(url) as cliente,
                cliente.stream("POST", f"{url}/api/chat", json=cuerpo, headers=cabeceras) as r,
            ):
                if r.status_code != 200:
                    texto = await leer_limitado(r)
                    yield self.error_de_estado(r.status_code, texto, modelo)
                    return
                async for evento in _parsear_ndjson(lineas(r)):
                    yield evento
        except Exception as e:  # noqa: BLE001
            yield self.error_de_excepcion(e)


async def _parsear_ndjson(lineas: AsyncIterator[str]) -> AsyncIterator[Evento]:
    contador = 0
    async for linea in lineas:
        linea = linea.strip()
        if not linea:
            continue
        trozo = json.loads(linea)
        if not isinstance(trozo, dict):
            yield ErrorProveedor("respuesta_invalida", "Ollama envió una línea que no es un objeto JSON.")
            return
        if "error" in trozo:
            yield ErrorProveedor("respuesta_invalida", f"Ollama: {trozo['error']}")
            return
        mensaje = trozo.get("message") or {}
        if mensaje.get("thinking"):
            yield RazonamientoDelta(mensaje["thinking"])
        if mensaje.get("content"):
            yield TextoDelta(mensaje["content"])
        for tc in mensaje.get("tool_calls") or []:
            funcion = tc.get("function") or {}
            argumentos = funcion.get("arguments", {})
            # Ollama entrega llamadas completas, con arguments como objeto y a veces sin id.
            yield LlamadaHerramienta(
                tc.get("id") or f"ollama_{contador}",
                funcion.get("name", ""),
                argumentos if isinstance(argumentos, str) else json.dumps(argumentos, ensure_ascii=False),
            )
            contador += 1
        if trozo.get("done"):
            yield Uso(int(trozo.get("prompt_eval_count") or 0), int(trozo.get("eval_count") or 0))
            yield Fin(trozo.get("done_reason") or "stop")
            return
    yield ErrorProveedor("respuesta_invalida", "Ollama cerró el stream sin marcar 'done'.")
