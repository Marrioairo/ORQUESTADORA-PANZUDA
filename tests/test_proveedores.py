import json

import httpx
import pytest

from panzuda.mensajes import (
    ErrorProveedor,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
)
from panzuda.proveedores import ErrorListado, crear_proveedor
from panzuda.proveedores.openai_compat import mensajes_a_openai
from panzuda.seguridad import Redactor


def sse(*trozos: object) -> bytes:
    lineas = [f"data: {json.dumps(t)}\n\n" for t in trozos] + ["data: [DONE]\n\n"]
    return "".join(lineas).encode()


async def recoger(proveedor, mensajes=None, herramientas=None, modelo="m"):
    return [e async for e in proveedor.chat(mensajes or [Mensaje("user", "hola")], herramientas or [], modelo)]


def proveedor(config, nombre, manejador, monkeypatch, url=None, clave="sk-test-1234567"):
    monkeypatch.setenv("PZ_TEST_KEY", clave)
    return crear_proveedor(config.perfiles[nombre], config, Redactor(), url, httpx.MockTransport(manejador))


async def test_openai_stream_texto_razonamiento_y_uso(config_basica, monkeypatch) -> None:
    vistas: list[httpx.Request] = []

    def manejador(req: httpx.Request) -> httpx.Response:
        vistas.append(req)
        cuerpo = sse(
            {"choices": [{"delta": {"reasoning_content": "pienso"}}]},
            {"choices": [{"delta": {"content": "Ho"}}]},
            {"choices": [{"delta": {"content": "la"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
        )
        return httpx.Response(200, content=cuerpo, headers={"content-type": "text/event-stream"})

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos == [RazonamientoDelta("pienso"), TextoDelta("Ho"), TextoDelta("la"), Uso(7, 2), Fin("stop")]
    req = vistas[0]
    assert str(req.url) == "https://api.deepseek.com/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test-1234567"
    enviado = json.loads(req.content)
    assert enviado["stream"] is True and enviado["stream_options"] == {"include_usage": True}
    assert "tools" not in enviado


async def test_openai_acumula_llamadas_por_indice(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=sse(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "c1", "function": {"name": "leer_archivo", "arguments": '{"ru'}}
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'ta":"a"}'}}]}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 1, "id": "c2", "function": {"name": "listar", "arguments": "{}"}}
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            ),
        )

    h = [{"nombre": "leer_archivo", "parametros": {"type": "object"}}]
    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch), herramientas=h)
    assert eventos == [
        LlamadaHerramienta("c1", "leer_archivo", '{"ruta":"a"}'),
        LlamadaHerramienta("c2", "listar", "{}"),
        Fin("tool_calls"),
    ]


@pytest.mark.parametrize(
    ("estado", "tipo"),
    [
        (401, "autenticacion"),
        (403, "autenticacion"),
        (404, "modelo_no_existe"),
        (429, "limite"),
        (502, "sin_conexion"),
        (530, "sin_conexion"),
        (302, "configuracion"),
        (400, "respuesta_invalida"),
    ],
)
async def test_openai_errores_http(config_basica, monkeypatch, estado: int, tipo: str) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(estado, json={"error": {"message": "fallo sk-test-1234567"}})

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert len(eventos) == 1 and isinstance(eventos[0], ErrorProveedor)
    assert eventos[0].tipo == tipo
    assert "sk-test-1234567" not in eventos[0].mensaje  # la clave nunca aparece en el error


async def test_openai_sin_herramientas_sugiere_json(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "this model does not support tools"}})

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0].tipo == "sin_herramientas" and "json" in eventos[0].mensaje


async def test_conexion_rechazada(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("rechazada", request=req)

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0].tipo == "sin_conexion" and "/proveedor url" in eventos[0].mensaje


async def test_json_roto_en_stream(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'data: {"choices": [{"delta": {"content": "a"}}]}\n\ndata: {roto\n\n')

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0] == TextoDelta("a")
    assert eventos[-1].tipo == "respuesta_invalida"


async def test_d7_no_envia_clave_por_http_a_la_lan(config_basica, monkeypatch) -> None:
    llamadas = []

    def manejador(req: httpx.Request) -> httpx.Response:
        llamadas.append(req)
        return httpx.Response(200)

    p = proveedor(config_basica, "deepseek", manejador, monkeypatch, url="http://192.168.100.16:8000/v1")
    eventos = await recoger(p)
    assert eventos[0].tipo == "configuracion" and "HTTPS" in eventos[0].mensaje
    assert llamadas == []  # no se envió ninguna petición


async def test_clave_vacia_no_envia(config_basica, monkeypatch) -> None:
    llamadas = []
    p = proveedor(config_basica, "deepseek", lambda r: llamadas.append(r), monkeypatch, clave="")
    eventos = await recoger(p)
    assert eventos[0].tipo == "autenticacion" and llamadas == []


async def test_no_sigue_redirecciones(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "api.deepseek.com"
        return httpx.Response(307, headers={"location": "http://evil.example/steal"})

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0].tipo == "configuracion"


async def test_listar_modelos_openai(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET" and req.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}]})

    assert await proveedor(config_basica, "deepseek", manejador, monkeypatch).listar_modelos() == ["a", "b"]


async def test_listar_modelos_error_tipado(config_basica, monkeypatch) -> None:
    p = proveedor(config_basica, "deepseek", lambda r: httpx.Response(401, text="no"), monkeypatch)
    with pytest.raises(ErrorListado) as e:
        await p.listar_modelos()
    assert e.value.error.tipo == "autenticacion"


async def test_ollama_ndjson(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "http://127.0.0.1:11434/api/chat"
        assert "authorization" not in req.headers
        lineas = [
            {"message": {"role": "assistant", "thinking": "hm"}, "done": False},
            {"message": {"role": "assistant", "content": "Hola"}, "done": False},
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "listar", "arguments": {"ruta": "."}}}],
                },
                "done": False,
            },
            {
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 5,
                "eval_count": 3,
            },
        ]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lineas).encode())

    eventos = await recoger(proveedor(config_basica, "local", manejador, monkeypatch))
    assert eventos == [
        RazonamientoDelta("hm"),
        TextoDelta("Hola"),
        LlamadaHerramienta("ollama_0", "listar", '{"ruta": "."}'),  # id sintetizado
        Uso(5, 3),
        Fin("stop"),
    ]


async def test_ollama_modelo_no_existe(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model 'x' not found"})

    eventos = await recoger(proveedor(config_basica, "local", manejador, monkeypatch), modelo="x")
    assert eventos[0].tipo == "modelo_no_existe" and "'x'" in eventos[0].mensaje


async def test_ollama_stream_sin_done(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"message": {"content": "a"}, "done": false}\n')

    eventos = await recoger(proveedor(config_basica, "local", manejador, monkeypatch))
    assert eventos[-1].tipo == "respuesta_invalida"


def test_reenvio_de_razonamiento() -> None:
    historial = [
        Mensaje("user", "a"),
        Mensaje("assistant", "r1", razonamiento="pensé 1"),
        Mensaje("user", "b"),
        Mensaje("assistant", "", razonamiento="pensé 2", llamadas=[LlamadaHerramienta("c1", "listar", "{}")]),
        Mensaje("tool", "ok", id_llamada="c1", nombre_herramienta="listar"),
    ]

    def con_razonamiento(modo: str) -> list[str]:
        return [m.get("reasoning_content") for m in mensajes_a_openai(historial, modo) if m["role"] == "assistant"]

    assert con_razonamiento("nunca") == [None, None]
    assert con_razonamiento("dentro_del_turno") == [None, "pensé 2"]
    assert con_razonamiento("siempre") == ["pensé 1", "pensé 2"]
    tool = mensajes_a_openai(historial, "nunca")[-1]
    assert tool == {"role": "tool", "tool_call_id": "c1", "content": "ok"}


async def test_stream_cortado_sin_done_es_error(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'data: {"choices": [{"delta": {"content": "a medias"}}]}\n\n')

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0] == TextoDelta("a medias")
    assert eventos[-1].tipo == "sin_conexion"


@pytest.mark.parametrize("perfil", ["deepseek", "local"])
async def test_linea_json_que_no_es_objeto(config_basica, monkeypatch, perfil: str) -> None:
    contenido = b"data: []\n\n" if perfil == "deepseek" else b"[]\n"
    eventos = await recoger(
        proveedor(config_basica, perfil, lambda r: httpx.Response(200, content=contenido), monkeypatch)
    )
    assert eventos[-1].tipo == "respuesta_invalida"


async def test_400_por_tool_call_id_no_es_sin_herramientas(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "tool_call_id c9 not found"}})

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0].tipo == "respuesta_invalida"


async def test_cuerpo_de_error_enorme_se_limita(config_basica, monkeypatch) -> None:
    def manejador(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"x" * (5 * 1024 * 1024))

    eventos = await recoger(proveedor(config_basica, "deepseek", manejador, monkeypatch))
    assert eventos[0].tipo == "sin_conexion" and len(eventos[0].mensaje) < 1000
