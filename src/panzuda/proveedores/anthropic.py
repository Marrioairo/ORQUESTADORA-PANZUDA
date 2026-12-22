"""Adaptador nativo para la Messages API de Anthropic (Claude), con el SDK oficial (spec F4.5 §2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from typing import Any

import anthropic

from panzuda.config import comprobar_envio_clave
from panzuda.mensajes import (
    BloquesProveedor,
    ErrorProveedor,
    Evento,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
    valor_valido,
)
from panzuda.proveedores.base import ErrorListado, EsquemaHerramienta, ProveedorHTTP

BETA_VINCULACION = "thinking-binding-controls-2026-08-01"
BETA_RESPALDO = "server-side-fallback-2026-07-01"
# Modelos cuyos bloques de pensamiento van ligados a la conversación (pensamiento preservado).
MODELOS_VINCULADOS = frozenset(
    {
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-mythos-5-1",
        "claude-mythos-5-2",
    }
)
# Modelos que admiten el respaldo del servidor ante un rechazo (``fallbacks: "default"``).
MODELOS_CON_RESPALDO = frozenset(
    {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}
)
SIN_TEXTO = "(sin texto)"
_TIPOS_API = {
    "billing_error": "sin_saldo",
    "authentication_error": "autenticacion",
    "permission_error": "autenticacion",
    "not_found_error": "modelo_no_existe",
    "rate_limit_error": "limite",
    "overloaded_error": "sin_conexion",
    "api_error": "sin_conexion",
}


# --- Traducción del formato neutro al de Anthropic ------------------------------------


def id_seguro(id_: str) -> str:
    """Los ids de ``tool_use`` solo admiten ``[A-Za-z0-9_-]``; los de otros proveedores se sanean.

    Si hay que cambiar algo, se añade un resumen del original para que dos ids distintos no coincidan.
    """
    limpio = re.sub(r"[^A-Za-z0-9_-]", "_", id_)
    if limpio == id_ and id_:
        return id_
    return f"{limpio}_{hashlib.sha256(id_.encode()).hexdigest()[:8]}"


def herramientas_a_anthropic(esquemas: list[EsquemaHerramienta]) -> list[dict[str, Any]]:
    return [
        {
            "name": e["nombre"],
            "description": e["descripcion"],
            "input_schema": e["parametros"],
            "eager_input_streaming": True,
        }
        for e in esquemas
    ]


def mensajes_a_anthropic(mensajes: list[Mensaje]) -> list[dict[str, Any]]:
    """Historial neutro → ``messages``. Une turnos seguidos del mismo rol, como exige la API."""
    salida: list[dict[str, Any]] = []
    for m in mensajes:
        if m.rol == "system":
            continue
        rol = "assistant" if m.rol == "assistant" else "user"
        bloques = _bloques_asistente(m) if m.rol == "assistant" else _bloques_usuario(m)
        if salida and salida[-1]["role"] == rol:
            salida[-1]["content"].extend(bloques)
        else:
            salida.append({"role": rol, "content": bloques})
    return salida


def _bloques_usuario(m: Mensaje) -> list[dict[str, Any]]:
    if m.rol == "tool":
        return [{"type": "tool_result", "tool_use_id": id_seguro(m.id_llamada or ""), "content": m.contenido}]
    return [{"type": "text", "text": m.contenido or SIN_TEXTO}]


def _bloques_asistente(m: Mensaje) -> list[dict[str, Any]]:
    originales = (m.extra or {}).get("anthropic")
    if originales:
        return list(originales)  # se reenvían sin cambios: llevan la firma del pensamiento
    bloques: list[dict[str, Any]] = [{"type": "text", "text": m.contenido}] if m.contenido else []
    for ll in m.llamadas:
        bloques.append({"type": "tool_use", "id": id_seguro(ll.id), "name": ll.nombre, "input": _argumentos(ll)})
    return bloques or [{"type": "text", "text": SIN_TEXTO}]


def _argumentos(ll: LlamadaHerramienta) -> dict[str, Any]:
    try:
        valor = valor_valido(json.loads(ll.argumentos_json or "{}"))
    except (ValueError, RecursionError):
        return {"argumentos_invalidos": ll.argumentos_json}
    return valor if isinstance(valor, dict) else {"argumentos_invalidos": ll.argumentos_json}


# --- Proveedor -----------------------------------------------------------------------


class ProveedorAnthropic(ProveedorHTTP):
    """Habla con la Messages API mediante ``client.beta.messages.stream``."""

    def _cliente_sdk(self) -> anthropic.AsyncAnthropic:
        url = self._resolver_url()  # modo privado (F9 §2.4) antes de la clave
        clave = self._config.clave(self.perfil)
        # Sin clave_env, el SDK puede usar ANTHROPIC_API_KEY o el perfil de `ant auth login`:
        # se exige HTTPS (o loopback) siempre, haya o no clave declarada.
        comprobar_envio_clave(self.perfil, url, True)
        self._redactor.registrar(clave)
        if clave is None:  # el SDK leerá estas variables: también se redactan
            for nombre in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
                self._redactor.registrar(os.environ.get(nombre) or None)
        timeout = anthropic.Timeout(connect=10.0, read=self.perfil.timeout_lectura_s, write=30.0, pool=10.0)
        privacidad = self._config.privacidad
        # Cliente HTTP propio: sin redirecciones (el control vale para la única petición) y, con nivel
        # no abierto hacia la red local, sin proxies del entorno (F9 §2.4). El SDK usa httpx2, no httpx.
        http_client = anthropic.DefaultAsyncHttpxClient(follow_redirects=False, trust_env=privacidad.trust_env(url))
        extra: dict[str, Any] = {} if privacidad.nivel == "abierta" else {"open_telemetry": False}
        try:
            return anthropic.AsyncAnthropic(
                api_key=clave,
                base_url=url,
                max_retries=self.perfil.reintentos,
                timeout=timeout,
                http_client=http_client,
                **extra,
            )
        except BaseException:
            _cerrar_en_segundo_plano(http_client)
            raise

    def _error_al_preparar(self, e: Exception) -> ErrorProveedor:
        """Fallo al construir el cliente: nunca escapa (F9 §2.4)."""
        try:
            return self._error(e)
        except Exception:  # noqa: BLE001 - p. ej. FileNotFoundError por SSL_CERT_FILE
            return ErrorProveedor(
                "configuracion", f"'{self.nombre}': no se pudo preparar el cliente ({type(e).__name__})."
            )

    def _parametros(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": modelo,
            "max_tokens": self.perfil.max_tokens,
            "messages": mensajes_a_anthropic(mensajes),
            "cache_control": {"type": "ephemeral"},
        }
        betas: list[str] = []
        sistema = "\n\n".join(m.contenido for m in mensajes if m.rol == "system" and m.contenido)
        if sistema:
            params["system"] = sistema
        if herramientas:
            params["tools"] = herramientas_a_anthropic(herramientas)
        if self.perfil.esfuerzo:
            params["output_config"] = {"effort": self.perfil.esfuerzo}
        if self.perfil.pensamiento == "adaptativo":
            params["thinking"] = {"type": "adaptive", "display": "summarized"}
            if modelo in MODELOS_VINCULADOS:
                params["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
                betas.append(BETA_VINCULACION)
        if modelo in MODELOS_CON_RESPALDO:
            params["fallbacks"] = "default"
            betas.append(BETA_RESPALDO)
        if betas:
            params["betas"] = betas
        return params

    async def listar_modelos(self) -> list[str]:
        try:
            cliente = self._cliente_sdk()
        except Exception as e:  # noqa: BLE001
            raise ErrorListado(self._error_al_preparar(e)) from None
        try:
            async with cliente:
                return sorted([m.id async for m in cliente.models.list()])
        except Exception as e:  # noqa: BLE001 - se tipifica en _error o se relanza
            raise ErrorListado(self._error(e)) from None

    async def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]:
        try:
            cliente = self._cliente_sdk()
        except Exception as e:  # noqa: BLE001 - cualquier fallo al preparar es un error tipificado
            yield self._error_al_preparar(e)
            return
        try:
            async with cliente, cliente.beta.messages.stream(**self._parametros(mensajes, herramientas, modelo)) as s:
                async for evento in s:
                    delta = _delta(evento)
                    if delta is not None:
                        yield delta
                final = await s.get_final_message()
        except Exception as e:  # noqa: BLE001 - se tipifica en _error o se relanza
            yield self._error(e, modelo)
            return
        for evento in self._cierre(final):
            yield evento

    def _cierre(self, final: Any) -> list[Evento]:
        """Eventos tras el último delta: llamadas, uso, bloques originales y el fin (o un error)."""
        motivo = final.stop_reason or "end_turn"
        if motivo == "refusal":
            detalles = getattr(final, "stop_details", None)
            categoria = getattr(detalles, "category", None) or "sin categoría"
            return [
                ErrorProveedor("respuesta_invalida", f"'{self.nombre}' rechazó la petición (categoría: {categoria}).")
            ]
        contenido = _desde_el_ultimo_salto(final.content)
        llamadas = [
            LlamadaHerramienta(b.id, b.name, json.dumps(b.input, ensure_ascii=False))
            for b in contenido
            if b.type == "tool_use"
        ]
        if motivo == "max_tokens" and llamadas:
            return [
                ErrorProveedor(
                    "respuesta_invalida",
                    f"'{self.nombre}' cortó la respuesta por max_tokens a mitad de una llamada a herramienta. "
                    "Sube max_tokens en el perfil.",
                )
            ]
        u = final.usage
        entrada = u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
        # to_dict usa los nombres de la API (p. ej. "from" y no "from_" en los bloques fallback).
        bloques = [b.to_dict(mode="json", exclude_none=True) for b in contenido]
        return [*llamadas, Uso(entrada, u.output_tokens), BloquesProveedor("anthropic", bloques), Fin(motivo)]

    def _error(self, e: Exception, modelo: str | None = None) -> ErrorProveedor:
        if isinstance(e, anthropic.APIStatusError):
            cuerpo = json.dumps(e.body) if e.body is not None else str(e)
            tipo = _tipo_api(e.body)
            if tipo in _TIPOS_API:
                detalle = self._redactor(e.message)[:500]
                return ErrorProveedor(
                    _TIPOS_API[tipo], f"'{self.nombre}' respondió {tipo} ({e.status_code}): {detalle}"
                )
            return self.error_de_estado(e.status_code, cuerpo, modelo)
        if isinstance(e, anthropic.APIConnectionError):
            return ErrorProveedor(
                "sin_conexion", f"No se pudo conectar con '{self.nombre}' ({type(e).__name__}). ¿Hay red?"
            )
        if isinstance(e, TypeError) and "authentication" in str(e).lower():
            return ErrorProveedor(
                "autenticacion",
                f"'{self.nombre}' no tiene credencial: define clave_env en el perfil, "
                "exporta ANTHROPIC_API_KEY o ejecuta `ant auth login`.",
            )
        if isinstance(e, anthropic.APIResponseValidationError):
            return ErrorProveedor("respuesta_invalida", f"'{self.nombre}' devolvió una respuesta malformada.")
        if isinstance(e, anthropic.AnthropicError):
            return ErrorProveedor("configuracion", f"'{self.nombre}': {self._redactor(str(e))[:500]}")
        return self.error_de_excepcion(e)


_CIERRES: set[asyncio.Task[None]] = set()  # referencias hasta que terminan (asyncio solo guarda débiles)


def _cerrar_en_segundo_plano(cliente: Any) -> None:
    """Cierra un ``http_client`` que no llegó a usarse (aún no abrió conexiones)."""
    try:
        tarea = asyncio.get_running_loop().create_task(cliente.aclose())
    except RuntimeError:  # sin bucle en marcha: no hay conexiones que cerrar
        return
    _CIERRES.add(tarea)
    tarea.add_done_callback(_CIERRES.discard)


def _desde_el_ultimo_salto(contenido: list[Any]) -> list[Any]:
    """Con respaldo del servidor, lo anterior al último bloque ``fallback`` es del modelo que rechazó.

    Se conserva desde ese bloque (incluido, en su posición): así no se ejecutan herramientas
    pedidas por el modelo que rechazó ni se reenvían bloques que la API pide omitir.
    """
    saltos = [i for i, b in enumerate(contenido) if b.type == "fallback"]
    return list(contenido[saltos[-1] :]) if saltos else list(contenido)


def _delta(evento: Any) -> Evento | None:
    if evento.type != "content_block_delta":
        return None
    d = evento.delta
    if d.type == "text_delta":
        return TextoDelta(d.text)
    if d.type == "thinking_delta" and d.thinking:
        return RazonamientoDelta(d.thinking)
    return None


def _tipo_api(cuerpo: object) -> str | None:
    if isinstance(cuerpo, dict):
        error = cuerpo.get("error", cuerpo)
        if isinstance(error, dict) and isinstance(error.get("type"), str):
            return error["type"]
    return None
