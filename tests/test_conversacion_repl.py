import asyncio
import io
import os
import signal
import sys

import pytest
from rich.console import Console

from panzuda.config import Config
from panzuda.conversacion import Conversacion
from panzuda.mensajes import ErrorProveedor, Fin, LlamadaHerramienta, TextoDelta, Uso
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import Estado, comando, ejecutar_cancelable, turno


def estado_con(config: Config, simulados: dict[str, ProveedorSimulado]) -> tuple[Estado, io.StringIO]:
    salida = io.StringIO()
    estado = Estado(
        config, Console(file=salida, width=120, color_system=None), fabrica=lambda perfil, *_: simulados[perfil.nombre]
    )
    return estado, salida


async def test_multiturno_conserva_historial() -> None:
    p = ProveedorSimulado([[TextoDelta("uno"), Fin("stop")], [TextoDelta("dos"), Fin("stop")]])
    conv = Conversacion()
    r1 = await conv.turno(p, "m", "hola")
    r2 = await conv.turno(p, "m", "otra")
    assert (r1.texto, r2.texto) == ("uno", "dos")
    assert [m.rol for m in conv.historial] == ["user", "assistant", "user", "assistant"]
    # La segunda petición incluye el primer intercambio.
    assert [m.contenido for m in p.peticiones[1][0]] == ["hola", "uno", "otra"]


async def test_error_no_guarda_respuesta() -> None:
    p = ProveedorSimulado([[TextoDelta("medio"), ErrorProveedor("sin_conexion", "caído")]])
    conv = Conversacion()
    r = await conv.turno(p, "m", "hola")
    assert not r.ok and r.error.tipo == "sin_conexion"
    assert conv.historial == []  # ni parcial ni user suelto (M1 Goldfish)


async def test_llamadas_sin_herramientas_ofrecidas_no_se_ejecutan() -> None:
    # F2: el mensaje ya no menciona F1; la garantía (no se ejecuta nada) se mantiene.
    p = ProveedorSimulado([[LlamadaHerramienta("c1", "listar", "{}"), Fin("tool_calls")]])
    conv = Conversacion()
    r = await conv.turno(p, "m", "x")
    assert not r.ok and "no se le ofrecieron" in r.error.mensaje
    assert conv.historial == []


async def test_sin_modelo_error_claro_y_sin_simular(config_basica) -> None:
    p = ProveedorSimulado([])
    estado, salida = estado_con(config_basica, {"deepseek": p})
    assert await turno(estado, "hola") is None
    assert "No hay modelo activo" in salida.getvalue()
    assert p.peticiones == []
    assert estado.conversacion.historial == []


async def test_model_cambia_en_caliente_y_conserva_historial(config_basica) -> None:
    a = ProveedorSimulado([[TextoDelta("de A"), Uso(3, 2), Fin("stop")]])
    b = ProveedorSimulado([[TextoDelta("de B"), Fin("stop")]])
    estado, salida = estado_con(config_basica, {"deepseek": a, "local": b})
    await comando(estado, "/model deepseek:deepseek-chat")
    await turno(estado, "pregunta 1")
    await comando(estado, "/model local:qwen2.5-coder:7b")
    assert estado.etiqueta == "local:qwen2.5-coder:7b"
    await turno(estado, "pregunta 2")
    mensajes, _, modelo = b.peticiones[0]
    assert modelo == "qwen2.5-coder:7b"
    # F2 antepone un prompt de sistema en cada petición; el historial se conserva igual.
    assert mensajes[0].rol == "system"
    assert [m.contenido for m in mensajes[1:]] == ["pregunta 1", "de A", "pregunta 2"]
    assert "entrada 3" in salida.getvalue()


async def test_model_lista_y_errores(config_basica) -> None:
    estado, salida = estado_con(config_basica, {"local": ProveedorSimulado([], modelos=["x", "y"])})
    await comando(estado, "/model")
    await comando(estado, "/model local")
    await comando(estado, "/model nadie:m")
    texto = salida.getvalue()
    assert "deepseek" in texto and "Modelos en 'local': x, y" in texto and "no existe el perfil" in texto


async def test_proveedor_url_valida_y_rechaza_http_con_clave(config_basica) -> None:
    estado, salida = estado_con(config_basica, {})
    await comando(estado, "/proveedor url deepseek http://192.168.1.5:8000/v1")
    assert "deepseek" not in estado.urls and "HTTPS" in salida.getvalue()
    await comando(estado, "/proveedor url deepseek https://abc.trycloudflare.com/v1")
    assert estado.urls["deepseek"] == "https://abc.trycloudflare.com/v1"
    await comando(estado, "/proveedor url local http://192.168.1.5:11434")  # LAN sin clave: permitido
    assert "local" in estado.urls


async def test_salir_y_desconocido(config_basica) -> None:
    estado, salida = estado_con(config_basica, {})
    assert await comando(estado, "/ayuda") is True
    assert await comando(estado, "/nada") is True
    assert await comando(estado, "/salir") is False
    assert "Comando desconocido" in salida.getvalue()


async def test_cancelar_turno_descarta_parcial(config_basica) -> None:
    p = ProveedorSimulado([[TextoDelta("parcial"), Colgar()], [TextoDelta("bien"), Fin("stop")]])
    estado, salida = estado_con(config_basica, {"deepseek": p})
    estado.elegir_modelo("deepseek:deepseek-chat")
    tarea = asyncio.ensure_future(estado.conversacion.turno(p, "m", "hola"))
    for _ in range(5):
        await asyncio.sleep(0)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert estado.conversacion.historial == []  # el turno cancelado no deja rastro
    r = await turno(estado, "otra vez")  # la sesión sigue utilizable
    assert r is not None and r.ok
    # La petición siguiente alterna roles: no hay dos 'user' seguidos.
    assert [m.rol for m in p.peticiones[1][0] if m.rol != "system"] == ["user"]


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(SIGINT) a sí mismo solo es fiable en POSIX")
async def test_sigint_real_cancela_turno_sin_cerrar(config_basica) -> None:
    p = ProveedorSimulado([[TextoDelta("parcial"), Colgar()], [TextoDelta("sigo"), Fin("stop")]])
    estado, salida = estado_con(config_basica, {"deepseek": p})
    estado.elegir_modelo("deepseek:deepseek-chat")
    previo = signal.getsignal(signal.SIGINT)
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, os.kill, os.getpid(), signal.SIGINT)
    assert await turno(estado, "hola") is None
    assert "Turno cancelado" in salida.getvalue()
    assert signal.getsignal(signal.SIGINT) == previo  # se restaura el manejador anterior
    r = await turno(estado, "después")
    assert r is not None and r.texto == "sigo"


async def test_ejecutar_cancelable_devuelve_resultado() -> None:
    async def vale() -> int:
        return 4

    assert await ejecutar_cancelable(vale()) == (4, False)


async def test_error_tras_turno_bueno_no_deja_user_suelto() -> None:
    p = ProveedorSimulado(
        [
            [TextoDelta("ok"), Fin("stop")],
            [ErrorProveedor("sin_conexion", "túnel caído")],
            [TextoDelta("de nuevo"), Fin("stop")],
        ]
    )
    conv = Conversacion()
    await conv.turno(p, "m", "uno")
    await conv.turno(p, "m", "dos")
    await conv.turno(p, "m", "dos")
    roles = [m.rol for m in p.peticiones[2][0]]
    assert roles == ["user", "assistant", "user"]  # el reintento no duplica la pregunta


class _Explota:
    nombre = "explota"

    async def listar_modelos(self):
        raise RuntimeError("boom")

    async def chat(self, mensajes, herramientas, modelo):
        raise RuntimeError("boom sk-oculta-12345")
        yield  # pragma: no cover


async def test_fallo_inesperado_no_cierra_la_sesion(config_basica, monkeypatch) -> None:
    monkeypatch.setenv("PZ_TEST_KEY", "sk-oculta-12345")
    estado, salida = estado_con(config_basica, {"deepseek": _Explota()})
    estado.elegir_modelo("deepseek:deepseek-chat")
    assert await turno(estado, "hola") is None
    texto = salida.getvalue()
    assert "Fallo inesperado (RuntimeError)" in texto and "sk-oculta-12345" not in texto
    assert estado.conversacion.historial == []
