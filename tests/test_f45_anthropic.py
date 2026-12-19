"""F4.5: adaptador nativo para la API de Anthropic (Claude), probado con el SDK real contra un servidor falso.

Las pruebas se escribieron antes que el código (TDD, spec F4.5 §4).
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.mensajes import (
    BloquesProveedor,
    ErrorProveedor,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
)
from panzuda.proveedores import crear_proveedor
from panzuda.proveedores.anthropic import herramientas_a_anthropic, id_seguro, mensajes_a_anthropic
from panzuda.seguridad import Redactor
from panzuda.sesiones import mensaje_a_dict, mensaje_de_dict

CLAVE = "sk-ant-prueba-secreta-1234567890"


def llamada(id_: str, nombre: str, **args) -> LlamadaHerramienta:
    return LlamadaHerramienta(id_, nombre, json.dumps(args))


# --- Traducción del historial (§2.3) --------------------------------------------------


def test_traduce_usuario_asistente_y_resultados_agrupados() -> None:
    historial = [
        Mensaje("user", "lee dos"),
        Mensaje("assistant", "voy", llamadas=[llamada("c1", "leer_archivo", ruta="a"), llamada("c2", "listar")]),
        Mensaje("tool", "A", id_llamada="c1", nombre_herramienta="leer_archivo"),
        Mensaje("tool", "B", id_llamada="c2", nombre_herramienta="listar"),
        Mensaje("assistant", "listo"),
    ]
    salida = mensajes_a_anthropic(historial)
    assert [m["role"] for m in salida] == ["user", "assistant", "user", "assistant"]
    assert salida[0]["content"] == [{"type": "text", "text": "lee dos"}]
    assert salida[1]["content"] == [
        {"type": "text", "text": "voy"},
        {"type": "tool_use", "id": "c1", "name": "leer_archivo", "input": {"ruta": "a"}},
        {"type": "tool_use", "id": "c2", "name": "listar", "input": {}},
    ]
    assert salida[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": "A"},
        {"type": "tool_result", "tool_use_id": "c2", "content": "B"},
    ]


def test_ids_de_otro_proveedor_se_sanean_emparejados() -> None:
    historial = [
        Mensaje("user", "x"),
        Mensaje("assistant", "", llamadas=[llamada("call:abc/1", "listar")]),
        Mensaje("tool", "r", id_llamada="call:abc/1", nombre_herramienta="listar"),
    ]
    salida = mensajes_a_anthropic(historial)
    usado = salida[1]["content"][0]["id"]
    assert usado == id_seguro("call:abc/1") and usado.replace("_", "").replace("-", "").isalnum()
    assert salida[2]["content"][0]["tool_use_id"] == usado


def test_extra_de_claude_se_reenvia_tal_cual() -> None:
    bloques = [
        {"type": "thinking", "thinking": "pienso", "signature": "firma"},
        {"type": "text", "text": "voy"},
        {"type": "tool_use", "id": "toolu_1", "name": "listar", "input": {}},
    ]
    historial = [
        Mensaje("user", "x"),
        Mensaje("assistant", "voy", llamadas=[llamada("toolu_1", "listar")], extra={"anthropic": bloques}),
        Mensaje("tool", "r", id_llamada="toolu_1", nombre_herramienta="listar"),
    ]
    assert mensajes_a_anthropic(historial)[1]["content"] == bloques


def test_argumentos_invalidos_y_asistente_vacio() -> None:
    historial = [
        Mensaje("user", "x"),
        Mensaje("assistant", "", llamadas=[LlamadaHerramienta("c1", "listar", "{roto")]),
        Mensaje("tool", "error", id_llamada="c1", nombre_herramienta="listar"),
        Mensaje("assistant", ""),
        Mensaje("user", "y"),
    ]
    salida = mensajes_a_anthropic(historial)
    assert salida[1]["content"][0]["input"] == {"argumentos_invalidos": "{roto"}
    assert salida[3]["content"] == [{"type": "text", "text": "(sin texto)"}]


def test_usuarios_consecutivos_se_fusionan_y_resultados_json_van_como_texto() -> None:
    historial = [Mensaje("user", "a"), Mensaje("user", "resultados", es_resultado=True), Mensaje("assistant", "b")]
    salida = mensajes_a_anthropic(historial)
    assert [m["role"] for m in salida] == ["user", "assistant"]


def test_herramientas_con_streaming_de_argumentos() -> None:
    esquema = {"nombre": "leer_archivo", "descripcion": "Lee", "parametros": {"type": "object", "properties": {}}}
    assert herramientas_a_anthropic([esquema]) == [
        {
            "name": "leer_archivo",
            "description": "Lee",
            "input_schema": {"type": "object", "properties": {}},
            "eager_input_streaming": True,
        }
    ]


def test_extra_se_persiste_redactado() -> None:
    redactor = Redactor()
    redactor.registrar(CLAVE)
    m = Mensaje(
        "assistant", "ok", extra={"anthropic": [{"type": "thinking", "thinking": f"usa {CLAVE}", "signature": "s"}]}
    )
    d = mensaje_a_dict(m, redactor)
    assert CLAVE not in json.dumps(d)
    vuelta = mensaje_de_dict(json.loads(json.dumps(d)))
    assert vuelta.extra["anthropic"][0]["signature"] == "s"
    assert mensaje_de_dict({"rol": "user", "contenido": "x"}).extra is None


# --- Servidor falso de la Messages API -------------------------------------------------


def sse(*eventos: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in eventos).encode()


def inicio(entrada: int = 10, cache: int = 0) -> dict:
    uso = {
        "input_tokens": entrada,
        "output_tokens": 1,
        "cache_read_input_tokens": cache,
        "cache_creation_input_tokens": 0,
    }
    mensaje = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": []}
    return {"type": "message_start", "message": {**mensaje, "stop_reason": None, "stop_sequence": None, "usage": uso}}


def bloque(i: int, contenido: dict, *deltas: dict) -> list[dict]:
    return [
        {"type": "content_block_start", "index": i, "content_block": contenido},
        *({"type": "content_block_delta", "index": i, "delta": d} for d in deltas),
        {"type": "content_block_stop", "index": i},
    ]


def fin(motivo: str, salida: int = 20) -> list[dict]:
    return [
        {
            "type": "message_delta",
            "delta": {"stop_reason": motivo, "stop_sequence": None},
            "usage": {"output_tokens": salida},
        },
        {"type": "message_stop"},
    ]


def respuesta_con_herramienta() -> bytes:
    return sse(
        inicio(10, 5),
        *bloque(
            0,
            {"type": "thinking", "thinking": "", "signature": ""},
            {"type": "thinking_delta", "thinking": "miro el archivo"},
            {"type": "signature_delta", "signature": "FIRMA"},
        ),
        *bloque(
            1,
            {"type": "text", "text": ""},
            {"type": "text_delta", "text": "Leo "},
            {"type": "text_delta", "text": "a.txt"},
        ),
        *bloque(
            2,
            {"type": "tool_use", "id": "toolu_1", "name": "leer_archivo", "input": {}},
            {"type": "input_json_delta", "partial_json": '{"ruta": '},
            {"type": "input_json_delta", "partial_json": '"a.txt"}'},
        ),
        *fin("tool_use"),
    )


class Servidor:
    """Responde con un guion de (estado, cuerpo, tipo) y guarda cada petición."""

    def __init__(self) -> None:
        self.guion: list[tuple[int, bytes, str]] = []
        self.peticiones: list[tuple[str, dict[str, str], dict]] = []
        servidor = self

        class Manejador(BaseHTTPRequestHandler):
            def log_message(self, *_a) -> None:
                pass

            def _responder(self) -> None:
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = json.loads(self.rfile.read(largo) or b"{}")
                servidor.peticiones.append((self.path, dict(self.headers), cuerpo))
                estado, datos, tipo = servidor.guion.pop(0)
                self.send_response(estado)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(datos)))
                self.end_headers()
                self.wfile.write(datos)

            do_POST = _responder
            do_GET = _responder

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def stream(self, datos: bytes) -> None:
        self.guion.append((200, datos, "text/event-stream"))

    def error(self, estado: int, tipo: str, mensaje: str) -> None:
        cuerpo = json.dumps({"type": "error", "error": {"type": tipo, "message": mensaje}}).encode()
        self.guion.append((estado, cuerpo, "application/json"))


@pytest.fixture
def servidor():
    s = Servidor()
    yield s
    s.http.shutdown()


def proveedor_para(servidor: Servidor, monkeypatch, **campos):
    monkeypatch.setenv("PZ_ANT_KEY", CLAVE)
    perfil = Perfil("claude", "anthropic", base_url=servidor.url, clave_env="PZ_ANT_KEY", reintentos=0, **campos)
    config = Config(ruta=Path("config.toml"), perfiles={"claude": perfil})
    return crear_proveedor(perfil, config, Redactor())


async def recoger(proveedor, mensajes, herramientas=(), modelo="claude-opus-5-5") -> list:
    return [e async for e in proveedor.chat(mensajes, list(herramientas), modelo)]


ESQUEMA = {"nombre": "leer_archivo", "descripcion": "Lee", "parametros": {"type": "object", "properties": {}}}
SISTEMA = Mensaje("system", "Eres panzuda.")


async def test_stream_con_razonamiento_texto_herramienta_y_uso(servidor, monkeypatch) -> None:
    servidor.stream(respuesta_con_herramienta())
    p = proveedor_para(servidor, monkeypatch)
    eventos = await recoger(p, [SISTEMA, Mensaje("user", "lee a.txt")], [ESQUEMA])
    assert [e.texto for e in eventos if isinstance(e, RazonamientoDelta)] == ["miro el archivo"]
    assert "".join(e.texto for e in eventos if isinstance(e, TextoDelta)) == "Leo a.txt"
    llamadas = [e for e in eventos if isinstance(e, LlamadaHerramienta)]
    assert [(ll.id, ll.nombre, json.loads(ll.argumentos_json)) for ll in llamadas] == [
        ("toolu_1", "leer_archivo", {"ruta": "a.txt"})
    ]
    assert Uso(15, 20) in eventos
    bloques = [e for e in eventos if isinstance(e, BloquesProveedor)]
    assert bloques and bloques[0].proveedor == "anthropic"
    assert bloques[0].bloques[0]["type"] == "thinking" and bloques[0].bloques[0]["signature"] == "FIRMA"
    assert isinstance(eventos[-1], Fin) and eventos[-1].motivo == "tool_use"


async def test_peticion_lleva_sistema_herramientas_pensamiento_y_betas(servidor, monkeypatch) -> None:
    servidor.stream(
        sse(
            inicio(), *bloque(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": "hola"}), *fin("end_turn")
        )
    )
    p = proveedor_para(servidor, monkeypatch, esfuerzo="high", max_tokens=32000)
    await recoger(p, [SISTEMA, Mensaje("user", "hola")], [ESQUEMA])
    ruta, cabeceras, cuerpo = servidor.peticiones[0]
    assert ruta.startswith("/v1/messages")
    # El SDK 2.x manda la clave como Bearer; versiones anteriores usaban x-api-key.
    assert cabeceras.get("Authorization") == f"Bearer {CLAVE}" or cabeceras.get("x-api-key") == CLAVE
    betas = cabeceras.get("anthropic-beta", "")
    assert "thinking-binding-controls-2026-08-01" in betas and "server-side-fallback-2026-07-01" in betas
    assert cuerpo["model"] == "claude-opus-5-5" and cuerpo["max_tokens"] == 32000 and cuerpo["stream"] is True
    assert cuerpo["system"] == "Eres panzuda."
    assert cuerpo["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hola"}]}]
    assert cuerpo["tools"][0]["name"] == "leer_archivo" and cuerpo["tools"][0]["eager_input_streaming"] is True
    assert cuerpo["thinking"] == {
        "type": "adaptive",
        "display": "summarized",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert cuerpo["output_config"] == {"effort": "high"}
    assert cuerpo["fallbacks"] == "default"
    assert cuerpo["cache_control"] == {"type": "ephemeral"}


async def test_modelo_antiguo_sin_vinculacion_ni_fallbacks(servidor, monkeypatch) -> None:
    servidor.stream(
        sse(inicio(), *bloque(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}), *fin("end_turn"))
    )
    p = proveedor_para(servidor, monkeypatch, pensamiento="omitir")
    await recoger(p, [Mensaje("user", "hola")], modelo="claude-haiku-4-5")
    _, cabeceras, cuerpo = servidor.peticiones[0]
    assert "thinking" not in cuerpo and "fallbacks" not in cuerpo and "output_config" not in cuerpo
    assert "tools" not in cuerpo and "system" not in cuerpo
    assert "anthropic-beta" not in cabeceras


@pytest.mark.parametrize(
    ("estado", "tipo_api", "esperado"),
    [
        (401, "authentication_error", "autenticacion"),
        (402, "billing_error", "sin_saldo"),
        (403, "permission_error", "autenticacion"),
        (404, "not_found_error", "modelo_no_existe"),
        (429, "rate_limit_error", "limite"),
        (529, "overloaded_error", "sin_conexion"),
        (400, "invalid_request_error", "respuesta_invalida"),
    ],
)
async def test_errores_http(servidor, monkeypatch, estado, tipo_api, esperado) -> None:
    servidor.error(estado, tipo_api, f"fallo con {CLAVE}")
    p = proveedor_para(servidor, monkeypatch)
    eventos = await recoger(p, [Mensaje("user", "hola")])
    errores = [e for e in eventos if isinstance(e, ErrorProveedor)]
    assert len(errores) == 1 and errores[0].tipo == esperado
    assert CLAVE not in errores[0].mensaje


async def test_error_a_mitad_del_stream(servidor, monkeypatch) -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    servidor.stream(
        sse(inicio(), *bloque(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": "a"})) + sse(error)
    )
    p = proveedor_para(servidor, monkeypatch)
    eventos = await recoger(p, [Mensaje("user", "hola")])
    assert isinstance(eventos[-1], ErrorProveedor) and eventos[-1].tipo == "sin_conexion"


async def test_rechazo_y_max_tokens_con_herramienta(servidor, monkeypatch) -> None:
    rechazo = [
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": "refusal",
                "stop_sequence": None,
                "stop_details": {"type": "refusal", "category": "cyber", "explanation": "no"},
            },
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    servidor.stream(sse(inicio(), *rechazo))
    cortada = bloque(
        0,
        {"type": "tool_use", "id": "toolu_1", "name": "listar", "input": {}},
        {"type": "input_json_delta", "partial_json": "{"},
    )
    servidor.stream(sse(inicio(), *cortada, *fin("max_tokens")))
    p = proveedor_para(servidor, monkeypatch)
    primero = await recoger(p, [Mensaje("user", "a")])
    segundo = await recoger(p, [Mensaje("user", "b")])
    assert primero[-1].tipo == "respuesta_invalida" and "cyber" in primero[-1].mensaje
    assert segundo[-1].tipo == "respuesta_invalida" and "max_tokens" in segundo[-1].mensaje


async def test_listar_modelos(servidor, monkeypatch) -> None:
    datos = {
        "data": [
            {"type": "model", "id": "claude-opus-5-5", "display_name": "Opus", "created_at": "2026-01-01T00:00:00Z"}
        ],
        "has_more": False,
        "first_id": "claude-opus-5-5",
        "last_id": "claude-opus-5-5",
    }
    servidor.guion.append((200, json.dumps(datos).encode(), "application/json"))
    p = proveedor_para(servidor, monkeypatch)
    assert await p.listar_modelos() == ["claude-opus-5-5"]


# --- Seguridad y configuración --------------------------------------------------------


async def test_url_http_no_loopback_se_rechaza_aunque_no_haya_clave_env() -> None:
    perfil = Perfil("claude", "anthropic", base_url="http://ejemplo.com")
    config = Config(ruta=Path("c.toml"), perfiles={"claude": perfil})
    eventos = await recoger(crear_proveedor(perfil, config, Redactor()), [Mensaje("user", "x")])
    assert eventos[-1].tipo == "configuracion"


def test_config_valida_campos_de_anthropic(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    base = "[proveedores.claude]\ntipo='anthropic'\nmodelos=['claude-opus-5-5']\n"
    ruta.write_text(base + "esfuerzo='high'\nmax_tokens=1000\n", encoding="utf-8")
    perfil = cargar(ruta).perfiles["claude"]
    assert perfil.esfuerzo == "high" and perfil.max_tokens == 1000 and perfil.base_url is None
    for malo in ("esfuerzo='mucho'\n", "max_tokens=0\n", "herramientas='json'\n", "pensamiento='siempre'\n"):
        ruta.write_text(base + malo, encoding="utf-8")
        with pytest.raises(ErrorConfig):
            cargar(ruta)


# --- Hallazgos de la revisión Goldfish de la diff (F4.5 rev. 2) -------------------------


async def test_bloque_fallback_se_reenvia_con_from_y_solo_desde_el_ultimo_salto(servidor, monkeypatch) -> None:
    salto = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    servidor.stream(
        sse(
            inicio(),
            *bloque(0, {"type": "tool_use", "id": "toolu_antes", "name": "listar", "input": {}}),
            *bloque(1, salto),
            *bloque(2, {"type": "text", "text": ""}, {"type": "text_delta", "text": "sigo"}),
            *bloque(3, {"type": "tool_use", "id": "toolu_despues", "name": "listar", "input": {}}),
            *fin("tool_use"),
        )
    )
    p = proveedor_para(servidor, monkeypatch)
    eventos = await recoger(p, [Mensaje("user", "x")])
    assert [e.id for e in eventos if isinstance(e, LlamadaHerramienta)] == ["toolu_despues"]
    bloques = next(e for e in eventos if isinstance(e, BloquesProveedor)).bloques
    assert [b["type"] for b in bloques] == ["fallback", "text", "tool_use"]
    assert bloques[0]["from"] == {"model": "claude-opus-5-5"} and "from_" not in bloques[0]


async def test_400_por_saldo_insuficiente_es_sin_saldo(servidor, monkeypatch) -> None:
    servidor.error(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API.")
    eventos = await recoger(proveedor_para(servidor, monkeypatch), [Mensaje("user", "x")])
    assert eventos[-1].tipo == "sin_saldo"


async def test_sin_ninguna_credencial_es_autenticacion(servidor, monkeypatch, tmp_path) -> None:
    for nombre in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(nombre, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    perfil = Perfil("claude", "anthropic", base_url=servidor.url, reintentos=0)
    p = crear_proveedor(perfil, Config(ruta=Path("c.toml"), perfiles={"claude": perfil}), Redactor())
    eventos = await recoger(p, [Mensaje("user", "x")])
    assert eventos[-1].tipo == "autenticacion" and servidor.peticiones == []


async def test_clave_del_entorno_del_sdk_se_redacta(servidor, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAVE)
    servidor.error(400, "invalid_request_error", f"mala {CLAVE}")
    perfil = Perfil("claude", "anthropic", base_url=servidor.url, reintentos=0)
    p = crear_proveedor(perfil, Config(ruta=Path("c.toml"), perfiles={"claude": perfil}), Redactor())
    eventos = await recoger(p, [Mensaje("user", "x")])
    assert eventos[-1].tipo == "respuesta_invalida" and CLAVE not in eventos[-1].mensaje


def test_ids_saneados_distintos_no_chocan() -> None:
    assert id_seguro("call:1") != id_seguro("call_1")
    assert id_seguro("toolu_ABC-1") == "toolu_ABC-1"
