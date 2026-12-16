import asyncio
import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from panzuda.conversacion import MAX_RESULTADO, Conversacion, OpcionesAgente
from panzuda.herramientas import Contexto, registro_lectura
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import Fin, LlamadaHerramienta, Mensaje, TextoDelta
from panzuda.permisos import Politica
from panzuda.proveedores.openai_compat import mensajes_a_openai
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, comando, turno
from panzuda.seguridad import Redactor


@pytest.fixture
def proyecto(tmp_path: Path) -> Path:
    (tmp_path / "README.md").write_text("Proyecto panzuda\nsegunda línea\n", encoding="utf-8")
    (tmp_path / ".env").write_text("X_API_KEY=sk-de-entorno-123\n", encoding="utf-8")
    return tmp_path


def opciones(raiz: Path, modo: str = "nativo", confirmar=None, permisos: str = "preguntar", **kw) -> OpcionesAgente:
    conf = Confinamiento(raiz)
    return OpcionesAgente(registro_lectura(), Politica(permisos, conf), Contexto(conf), confirmar, modo, **kw)


def llamada(id_: str, nombre: str, **args) -> LlamadaHerramienta:
    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def bloque(nombre: str, **args) -> str:
    return f"```herramienta\n{json.dumps({'nombre': nombre, 'argumentos': args})}\n```"


async def test_una_llamada_nativa_y_respuesta(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [llamada("c1", "leer_archivo", ruta="README.md"), Fin("tool_calls")],
            [TextoDelta("Se llama panzuda."), Fin("stop")],
        ]
    )
    conv = Conversacion()
    eventos = []
    r = await conv.turno(p, "m", "¿cómo se llama?", eventos.append, opciones(proyecto))
    assert r.ok and r.texto == "Se llama panzuda." and r.pasos == 2
    assert [m.rol for m in conv.historial] == ["user", "assistant", "tool", "assistant"]
    tool = conv.historial[2]
    assert tool.id_llamada == "c1" and "1\tProyecto panzuda" in tool.contenido
    # La segunda petición lleva el sistema, la llamada y su resultado, y las herramientas nativas.
    mensajes, esquemas, _ = p.peticiones[1]
    assert mensajes[0].rol == "system" and "Directorio de trabajo" in mensajes[0].contenido
    assert {e["nombre"] for e in esquemas} == {"leer_archivo", "listar", "buscar"}
    assert any(type(e).__name__ == "EjecucionHerramienta" for e in eventos)


async def test_varias_llamadas_y_varios_pasos(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [llamada("a", "listar"), llamada("b", "buscar", regex="panzuda"), Fin("tool_calls")],
            [llamada("c", "leer_archivo", ruta="README.md", desde=2), Fin("tool_calls")],
            [TextoDelta("listo"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, opciones(proyecto))
    assert r.ok and r.pasos == 3
    assert [m.rol for m in conv.historial] == ["user", "assistant", "tool", "tool", "assistant", "tool", "assistant"]
    # Formato OpenAI válido: cada tool_call tiene su respuesta tool con el mismo id.
    enviado = mensajes_a_openai(conv.historial, "nunca")
    assert [tc["id"] for tc in enviado[1]["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in enviado if m["role"] == "tool"] == ["a", "b", "c"]


async def test_limite_de_pasos(proyecto: Path) -> None:
    p = ProveedorSimulado([[llamada(f"c{i}", "listar"), Fin("tool_calls")] for i in range(3)])
    r = await Conversacion().turno(p, "m", "x", None, opciones(proyecto, max_pasos=3))
    assert not r.ok and r.error.tipo == "limite" and "3 pasos" in r.error.mensaje


async def test_llamada_invalida_y_correccion(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [LlamadaHerramienta("c1", "leer_archivo", "{roto"), Fin("tool_calls")],
            [llamada("c2", "leer_archivo", ruta="README.md"), Fin("tool_calls")],
            [TextoDelta("ok"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, opciones(proyecto))
    assert r.ok
    assert "no son JSON válido" in conv.historial[2].contenido


@pytest.mark.parametrize(
    "mala",
    [
        LlamadaHerramienta("c", "borrar_todo", "{}"),
        LlamadaHerramienta("c", "leer_archivo", "{}"),
        LlamadaHerramienta("c", "leer_archivo", '{"ruta": 5}'),
    ],
)
async def test_dos_respuestas_invalidas_seguidas_terminan(proyecto: Path, mala: LlamadaHerramienta) -> None:
    p = ProveedorSimulado([[mala, Fin("tool_calls")], [mala, Fin("tool_calls")]])
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, opciones(proyecto))
    assert not r.ok and r.error.tipo == "respuesta_invalida" and "2 respuestas" in r.error.mensaje
    assert conv.historial[-1].rol == "tool"  # los pasos se conservan con su resultado


async def test_herramienta_que_falla_no_termina_el_turno(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [llamada("c1", "leer_archivo", ruta="no_existe.txt"), Fin("tool_calls")],
            [llamada("c2", "leer_archivo", ruta="no_existe.txt"), Fin("tool_calls")],
            [TextoDelta("no está"), Fin("stop")],
        ]
    )
    r = await Conversacion().turno(p, "m", "x", None, opciones(proyecto))
    assert r.ok  # fallar no es una llamada inválida


async def test_escape_del_directorio_denegado(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [llamada("c1", "leer_archivo", ruta="../../etc/passwd"), Fin("tool_calls")],
            [TextoDelta("no puedo"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto))
    assert conv.historial[2].contenido.startswith("Error: Denegado")


# --- permisos y confirmación -----------------------------------------------------------


async def test_leer_env_pregunta_y_el_usuario_deniega(proyecto: Path) -> None:
    preguntas = []

    async def confirmar(nombre, args, motivo):
        preguntas.append((nombre, args, motivo))
        return False, "no toques eso"

    p = ProveedorSimulado(
        [[llamada("c1", "leer_archivo", ruta=".env"), Fin("tool_calls")], [TextoDelta("vale"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto, confirmar=confirmar, permisos="automatico"))
    assert preguntas and "secretos" in preguntas[0][2]
    assert conv.historial[2].contenido == "Denegado por el usuario. Motivo: no toques eso"
    assert "sk-de-entorno" not in json.dumps([m.contenido for m in conv.historial])


async def test_leer_env_sin_confirmador_se_deniega(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [[llamada("c1", "leer_archivo", ruta=".env"), Fin("tool_calls")], [TextoDelta("vale"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto))
    assert "requiere confirmación" in conv.historial[2].contenido


async def test_leer_env_permitido_por_el_usuario(proyecto: Path) -> None:
    async def si(*_):
        return True, ""

    p = ProveedorSimulado(
        [[llamada("c1", "leer_archivo", ruta=".env"), Fin("tool_calls")], [TextoDelta("vale"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto, confirmar=si))
    assert "X_API_KEY" in conv.historial[2].contenido


# --- redacción y truncado ------------------------------------------------------------


async def test_resultado_redactado_y_truncado(proyecto: Path) -> None:
    (proyecto / "grande.txt").write_text("sk-clave-conocida-999\n" + "x" * (MAX_RESULTADO * 2), encoding="utf-8")
    redactor = Redactor()
    redactor.registrar("sk-clave-conocida-999")
    p = ProveedorSimulado(
        [[llamada("c1", "leer_archivo", ruta="grande.txt"), Fin("tool_calls")], [TextoDelta("ok"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto, redactar=redactor))
    contenido = conv.historial[2].contenido
    assert "sk-clave-conocida-999" not in contenido and "<REDACTADO>" in contenido
    assert "truncado" in contenido and len(contenido) < MAX_RESULTADO + 100


# --- protocolo JSON de respaldo ----------------------------------------------------------


async def test_json_bloque_valido(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [TextoDelta("Voy a leer.\n" + bloque("leer_archivo", ruta="README.md")), Fin("stop")],
            [TextoDelta("Se llama panzuda."), Fin("stop")],
        ]
    )
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, opciones(proyecto, modo="json"))
    assert r.ok
    assert [m.rol for m in conv.historial] == ["user", "assistant", "user", "assistant"]
    assert conv.historial[1].llamadas == []  # en modo json no se envían tool_calls
    resultado = conv.historial[2].contenido
    assert resultado.startswith("```resultado id=j1 nombre=leer_archivo\n") and "Proyecto panzuda" in resultado
    mensajes, esquemas, _ = p.peticiones[0]
    assert esquemas == [] and "```herramienta" in mensajes[0].contenido


async def test_json_invalido_y_correccion(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [
            [TextoDelta("```herramienta\n{no es json}\n```"), Fin("stop")],
            [TextoDelta(bloque("listar")), Fin("stop")],
            [TextoDelta("hecho"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, opciones(proyecto, modo="json"))
    assert r.ok
    assert "JSON inválido" in conv.historial[2].contenido and "Corrige" in conv.historial[2].contenido


async def test_json_dos_invalidos_seguidos(proyecto: Path) -> None:
    malo = [TextoDelta("```herramienta\n[]\n```"), Fin("stop")]
    p = ProveedorSimulado([malo, malo])
    r = await Conversacion().turno(p, "m", "x", None, opciones(proyecto, modo="json"))
    assert not r.ok and "2 respuestas" in r.error.mensaje


async def test_json_bloque_sin_cerrar(proyecto: Path) -> None:
    p = ProveedorSimulado(
        [[TextoDelta('```herramienta\n{"nombre": "listar"}'), Fin("stop")], [TextoDelta("perdón"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto, modo="json"))
    assert "sin cerrar" in conv.historial[2].contenido


async def test_resultado_con_comillas_invertidas_no_rompe_la_valla(proyecto: Path) -> None:
    (proyecto / "doc.md").write_text("```python\nprint(1)\n```\n", encoding="utf-8")
    p = ProveedorSimulado(
        [[TextoDelta(bloque("leer_archivo", ruta="doc.md")), Fin("stop")], [TextoDelta("ok"), Fin("stop")]]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "x", None, opciones(proyecto, modo="json"))
    assert conv.historial[2].contenido.startswith("````resultado")


async def test_modo_ninguno_no_ofrece_herramientas(proyecto: Path) -> None:
    p = ProveedorSimulado([[TextoDelta("hola"), Fin("stop")]])
    r = await Conversacion().turno(p, "m", "x", None, opciones(proyecto, modo="ninguno"))
    mensajes, esquemas, _ = p.peticiones[0]
    assert r.ok and esquemas == [] and [m.rol for m in mensajes] == ["user"]


# --- cancelación a mitad de paso ---------------------------------------------------------


async def test_cancelar_entre_llamada_y_resultado_deja_historial_valido(proyecto: Path) -> None:
    bloqueo, llamado = asyncio.Event(), asyncio.Event()

    async def confirmar_que_cuelga(*_):
        llamado.set()
        await bloqueo.wait()
        return True, ""

    p = ProveedorSimulado(
        [
            [llamada("c1", "listar"), llamada("c2", "leer_archivo", ruta=".env"), Fin("tool_calls")],
            [TextoDelta("seguimos"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    tarea = asyncio.ensure_future(conv.turno(p, "m", "x", None, opciones(proyecto, confirmar=confirmar_que_cuelga)))
    await asyncio.wait_for(llamado.wait(), 5)  # la llamada sensible está esperando confirmación
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    roles = [m.rol for m in conv.historial]
    assert roles == ["user", "assistant", "tool", "tool"]
    assert conv.historial[3].id_llamada == "c2" and conv.historial[3].contenido == "cancelado por el usuario"
    # El siguiente turno es válido para la API: tool → user.
    r = await conv.turno(p, "m", "sigue", None, opciones(proyecto))
    assert r.ok


async def test_cancelar_en_modo_json_y_fusion_de_users(proyecto: Path) -> None:
    bloqueo, llamado = asyncio.Event(), asyncio.Event()

    async def cuelga(*_):
        llamado.set()
        await bloqueo.wait()
        return True, ""

    p = ProveedorSimulado(
        [[TextoDelta(bloque("leer_archivo", ruta=".env")), Fin("stop")], [TextoDelta("ok"), Fin("stop")]]
    )
    conv = Conversacion()
    tarea = asyncio.ensure_future(conv.turno(p, "m", "x", None, opciones(proyecto, modo="json", confirmar=cuelga)))
    await asyncio.wait_for(llamado.wait(), 5)  # la llamada sensible está esperando confirmación
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert [m.rol for m in conv.historial] == ["user", "assistant", "user"]
    assert "cancelado por el usuario" in conv.historial[2].contenido
    conv.historial.append(Mensaje("user", "otra cosa"))
    roles = [m["role"] for m in mensajes_a_openai(conv.historial, "nunca")]
    assert roles == ["user", "assistant", "user"]  # los dos user seguidos se fusionan


# --- REPL ------------------------------------------------------------------------------


async def test_repl_muestra_llamadas_y_tools(config_basica, proyecto: Path) -> None:
    salida = io.StringIO()
    p = ProveedorSimulado([[llamada("c1", "listar"), Fin("tool_calls")], [TextoDelta("hay un README"), Fin("stop")]])
    estado = Estado(
        config_basica, Console(file=salida, width=120, color_system=None), fabrica=lambda *_: p, raiz=proyecto
    )
    estado.elegir_modelo("deepseek:deepseek-chat")
    r = await turno(estado, "¿qué hay?")
    await comando(estado, "/tools")
    texto = salida.getvalue()
    assert r.ok and "→ listar()" in texto and "✓" in texto and "hay un README" in texto
    assert "leer_archivo" in texto and "permisos preguntar" in texto


# --- correcciones de la revisión Goldfish de F2 ----------------------------------------


async def test_fallo_interno_de_herramienta_no_termina_el_turno(proyecto: Path) -> None:
    from panzuda.herramientas import Herramienta, Registro

    async def explota(_a, _c):
        raise RuntimeError("bug")

    rota = Herramienta("rota", "", {"type": "object"}, "lectura", explota)
    op = opciones(proyecto)
    op.registro = Registro([rota])
    p = ProveedorSimulado([[llamada("c1", "rota"), Fin("tool_calls")], [TextoDelta("vaya"), Fin("stop")]])
    conv = Conversacion()
    r = await conv.turno(p, "m", "x", None, op)
    assert r.ok and "Error interno en rota (RuntimeError)" in conv.historial[2].contenido


async def test_cancelar_en_json_conserva_resultados_ya_obtenidos(proyecto: Path) -> None:
    bloqueo, llamado = asyncio.Event(), asyncio.Event()

    async def cuelga(*_):
        llamado.set()
        await bloqueo.wait()
        return True, ""

    texto = bloque("leer_archivo", ruta="README.md") + "\n" + bloque("leer_archivo", ruta=".env")
    p = ProveedorSimulado([[TextoDelta(texto), Fin("stop")]])
    conv = Conversacion()
    tarea = asyncio.ensure_future(conv.turno(p, "m", "x", None, opciones(proyecto, modo="json", confirmar=cuelga)))
    await asyncio.wait_for(llamado.wait(), 5)  # la llamada sensible está esperando confirmación
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    ultimo = conv.historial[-1]
    assert ultimo.es_resultado and "Proyecto panzuda" in ultimo.contenido  # resultado de j1 conservado
    assert "id=j2" in ultimo.contenido and "cancelado por el usuario" in ultimo.contenido


def test_dentro_del_turno_en_modo_json_conserva_razonamiento() -> None:
    historial = [
        Mensaje("user", "pregunta"),
        Mensaje("assistant", bloque("listar"), razonamiento="pienso paso 1"),
        Mensaje("user", "```resultado id=j1 nombre=listar\nREADME.md\n```", es_resultado=True),
    ]
    enviado = mensajes_a_openai(historial, "dentro_del_turno")
    assert enviado[1]["reasoning_content"] == "pienso paso 1"


@pytest.mark.parametrize(
    ("respuesta", "esperado"),
    [
        ("s", (True, "")),
        ("sí", (True, "")),
        ("n", (False, "")),
        ("no", (False, "")),
        ("n mejor no", (False, "mejor no")),
        ("no gracias", (False, "gracias")),
        ("quizá", (False, "quizá")),
        ("s pero", (False, "s pero")),
        ("", (False, "")),
    ],
)
async def test_confirmador_interpreta_respuestas(respuesta: str, esperado: tuple) -> None:
    from panzuda.repl import confirmador_de_consola

    class Sesion:
        async def prompt_async(self, _texto):
            return respuesta

    confirmar = confirmador_de_consola(Console(file=io.StringIO()), Redactor(), Sesion())
    assert await confirmar("leer_archivo", {"ruta": ".env"}, "motivo") == esperado


async def test_confirmador_ctrl_c_cancela_el_turno() -> None:
    from panzuda.repl import confirmador_de_consola

    class Sesion:
        async def prompt_async(self, _texto):
            raise KeyboardInterrupt

    confirmar = confirmador_de_consola(Console(file=io.StringIO()), Redactor(), Sesion())
    with pytest.raises(asyncio.CancelledError):
        await confirmar("leer_archivo", {"ruta": ".env"}, "")
