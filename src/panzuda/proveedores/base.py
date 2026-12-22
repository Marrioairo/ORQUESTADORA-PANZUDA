"""Interfaz Provider (spec §3.1): la única frontera entre el harness y los modelos."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx

from panzuda.config import Config, ErrorClaveAusente, ErrorConfig, Perfil, comprobar_envio_clave
from panzuda.mensajes import ErrorProveedor, Evento, Mensaje, texto_valido
from panzuda.privacidad import ErrorPrivacidad
from panzuda.seguridad import Redactor

EsquemaHerramienta = dict[str, Any]  # {"nombre", "descripcion", "parametros": JSON Schema}

_MAX_CUERPO_ERROR = 500
MAX_LECTURA_ERROR = 64 * 1024
_SALTO = re.compile(rb"[\r\n]")
_FRASES_SALDO = ("credit balance is too low", "insufficient balance", "insufficient_quota")
_FRASES_CUOTA = ("insufficient_quota", "exceeded your current quota", "billing", "credit balance")
_FRASES_SIN_HERRAMIENTAS = (
    "does not support tools",
    "tools is not supported",
    "tools are not supported",
    "tool calling is not supported",
    "tool use is not supported",
    "function calling is not supported",
)


async def leer_limitado(respuesta: httpx.Response, limite: int = MAX_LECTURA_ERROR) -> str:
    """Lee como mucho ``limite`` bytes del cuerpo (para errores; evita cuerpos enormes)."""
    trozos = bytearray()
    async for trozo in respuesta.aiter_bytes():
        trozos.extend(trozo)
        if len(trozos) >= limite:
            break
    return bytes(trozos[:limite]).decode("utf-8", errors="replace")


async def lineas(respuesta: httpx.Response) -> AsyncIterator[str]:
    """Líneas de un stream SSE o NDJSON, partidas solo por ``\\n`` y ``\\r`` (auditoría A3).

    ``aiter_lines`` de httpx también parte por U+2028 o U+0085, que un modelo puede escribir sin escapar dentro de
    una cadena JSON. El JSON siempre escapa los saltos de verdad.
    """
    partes: list[bytes] = []
    async for trozo in respuesta.aiter_bytes():
        *completas, resto = _SALTO.split(trozo)
        for linea in completas:
            partes.append(linea)
            yield b"".join(partes).decode("utf-8", errors="replace")
            partes = []
        partes.append(resto)
    if any(partes):
        yield b"".join(partes).decode("utf-8", errors="replace")


class Provider(Protocol):
    nombre: str

    async def listar_modelos(self) -> list[str]: ...

    def chat(
        self, mensajes: list[Mensaje], herramientas: list[EsquemaHerramienta], modelo: str
    ) -> AsyncIterator[Evento]: ...


class ErrorListado(Exception):
    def __init__(self, error: ErrorProveedor) -> None:
        super().__init__(error.mensaje)
        self.error = error


class ProveedorHTTP:
    """Base común de los adaptadores HTTP: URL, clave, cliente y mapeo de errores."""

    def __init__(
        self,
        perfil: Perfil,
        config: Config,
        redactor: Redactor,
        url_sobrescrita: str | None = None,
        transporte: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.perfil = perfil
        self.nombre = perfil.nombre
        self._config = config
        self._redactor = redactor
        self._url_sobrescrita = url_sobrescrita
        self._transporte = transporte

    # -- preparación (puede fallar sin enviar nada) --------------------------

    def _resolver_url(self) -> str:
        """URL efectiva, ya aprobada por el modo privado (F9 §2.4): antes de leer la clave o tocar la red."""
        url = self.perfil.resolver_url(self._url_sobrescrita)
        self._config.privacidad.comprobar_perfil(self.perfil, url)
        return url

    def _preparar(self) -> tuple[str, dict[str, str]]:
        """Devuelve (url_base, cabeceras). Lanza ErrorConfig si no es seguro o falta algo."""
        url = self._resolver_url()
        clave = self._config.clave(self.perfil)
        comprobar_envio_clave(self.perfil, url, clave is not None)
        self._redactor.registrar(clave)
        cabeceras = {"Accept": "application/json"}
        if clave:
            cabeceras["Authorization"] = f"Bearer {clave}"
        return url, cabeceras

    def _cliente(self, url: str) -> httpx.AsyncClient:
        timeout = httpx.Timeout(connect=10.0, read=self.perfil.timeout_lectura_s, write=30.0, pool=10.0)
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=self._transporte,
            trust_env=self._config.privacidad.trust_env(url),
        )

    # -- errores --------------------------------------------------------------

    def error_de_excepcion(self, e: Exception) -> ErrorProveedor:
        if isinstance(e, ErrorPrivacidad):  # antes que ErrorConfig: es subclase suya (F9 §2.4)
            return ErrorProveedor("privacidad", str(e))
        if isinstance(e, ErrorClaveAusente):
            return ErrorProveedor("autenticacion", str(e))
        if isinstance(e, ErrorConfig):
            return ErrorProveedor("configuracion", str(e))
        if isinstance(e, httpx.ReadTimeout):
            return ErrorProveedor(
                "sin_conexion", f"'{self.nombre}' no envió datos en {self.perfil.timeout_lectura_s:g} s."
            )
        if isinstance(e, httpx.TimeoutException | httpx.ConnectError | httpx.NetworkError):
            return ErrorProveedor(
                "sin_conexion",
                f"No se pudo conectar con '{self.nombre}' ({type(e).__name__}). "
                "¿Está encendido el servidor o el túnel? Si cambió la URL usa /proveedor url.",
            )
        if isinstance(e, ValueError | RecursionError | KeyError | TypeError | AttributeError):
            return ErrorProveedor("respuesta_invalida", f"'{self.nombre}' devolvió datos inválidos: {e}")
        if isinstance(e, httpx.HTTPError):
            return ErrorProveedor("sin_conexion", f"Error HTTP con '{self.nombre}': {type(e).__name__}.")
        raise e

    def error_de_estado(self, estado: int, cuerpo: str, modelo: str | None = None) -> ErrorProveedor:
        detalle = self._redactor(texto_valido(_extraer_mensaje(cuerpo)))[:_MAX_CUERPO_ERROR]
        if estado in (401, 403):
            return ErrorProveedor("autenticacion", f"'{self.nombre}' rechazó la clave ({estado}): {detalle}")
        if estado == 404:
            que = f"el modelo '{modelo}'" if modelo else "el recurso"
            return ErrorProveedor("modelo_no_existe", f"'{self.nombre}' no encuentra {que} (404): {detalle}")
        if estado == 402 or (estado == 429 and _es_cuota(cuerpo)) or (estado == 400 and _es_saldo(detalle)):
            return ErrorProveedor("sin_saldo", f"'{self.nombre}' no tiene saldo o agotó su cuota ({estado}): {detalle}")
        if estado == 429:
            return ErrorProveedor("limite", f"'{self.nombre}' aplicó límite de peticiones (429): {detalle}")
        if estado >= 500:
            return ErrorProveedor(
                "sin_conexion",
                f"El servidor de '{self.nombre}' respondió {estado}: {detalle}. Si es un túnel, puede estar caído.",
            )
        if estado in (300, 301, 302, 303, 307, 308):
            return ErrorProveedor(
                "configuracion",
                f"'{self.nombre}' respondió con una redirección ({estado}); no se sigue. Revisa la URL del perfil.",
            )
        bajo = detalle.lower()
        if any(f in bajo for f in _FRASES_SIN_HERRAMIENTAS):
            return ErrorProveedor(
                "sin_herramientas",
                f"'{self.nombre}' no admite herramientas nativas ({estado}): {detalle}. "
                'Prueba con herramientas = "json" en el perfil.',
            )
        return ErrorProveedor("respuesta_invalida", f"'{self.nombre}' respondió {estado}: {detalle}")


def _es_cuota(cuerpo: str) -> bool:
    """Un 429 por cuota o facturación agotada (no por ritmo de peticiones) se trata como sin_saldo."""
    bajo = cuerpo.lower()
    return any(f in bajo for f in _FRASES_CUOTA)


def _es_saldo(mensaje: str) -> bool:
    """Un 400 es sin_saldo solo con una frase específica en el mensaje, no en el cuerpo (puede citar la petición)."""
    bajo = mensaje.lower()
    return any(f in bajo for f in _FRASES_SALDO)


def _extraer_mensaje(cuerpo: str) -> str:
    try:
        datos = json.loads(cuerpo)
    except (json.JSONDecodeError, ValueError):
        return cuerpo.strip()
    if isinstance(datos, dict):
        err = datos.get("error", datos)
        if isinstance(err, dict):
            return str(err.get("message") or err)
        return str(err)
    return cuerpo.strip()
