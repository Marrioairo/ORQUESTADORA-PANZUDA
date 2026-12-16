"""F4.5: respaldo automático entre proveedores y el error común sin_saldo (spec F4.5 §2.6 y §3).

Las pruebas se escribieron antes que el código (TDD).
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from panzuda import sesiones
from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.conversacion import Conversacion
from panzuda.mensajes import CambioProveedor, ErrorProveedor, Fin, LlamadaHerramienta, Mensaje, TextoDelta, Uso
from panzuda.proveedores import crear_proveedor
from panzuda.proveedores.respaldo import Eslabon, ProveedorConRespaldo
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import Estado, turno
from panzuda.seguridad import Redactor

SIN_SALDO = ErrorProveedor("sin_saldo", "Your credit balance is too low")


def cadena(*proveedores: ProveedorSimulado, modos=None) -> ProveedorConRespaldo:
    modos = modos or ["nativo"] * len(proveedores)
    eslabones = [
        Eslabon(f"p{i}:m{i}", p, f"m{i}", modo) for i, (p, modo) in enumerate(zip(proveedores, modos, strict=True))
    ]
    return ProveedorConRespaldo(eslabones)


async def recoger(proveedor, mensajes=None) -> list:
    return [e async for e in proveedor.chat(mensajes or [Mensaje("user", "hola")], [], "ignorado")]


# --- ProveedorConRespaldo ------------------------------------------------------------------


async def test_salta_por_sin_saldo_y_se_queda_en_el_nuevo() -> None:
    a = ProveedorSimulado([[SIN_SALDO]])
    b = ProveedorSimulado([[TextoDelta("de b"), Fin("stop")], [TextoDelta("otra vez b"), Fin("stop")]])
    cambios: list[str] = []
    p = cadena(a, b)
    p.al_cambiar = cambios.append
    eventos = await recoger(p)
    assert isinstance(eventos[0], CambioProveedor)
    assert (eventos[0].desde, eventos[0].hacia, eventos[0].error.tipo) == ("p0:m0", "p1:m1", "sin_saldo")
    assert [e.texto for e in eventos if isinstance(e, TextoDelta)] == ["de b"]
    assert b.peticiones[0][2] == "m1"  # se usa el modelo del eslabón, no el parámetro
    assert cambios == ["p1:m1"] and p.etiqueta_activa == "p1:m1"
    await recoger(p)
    assert len(a.peticiones) == 1 and len(b.peticiones) == 2  # el siguiente paso empieza por b


@pytest.mark.parametrize(
    "tipo",
    ["sin_saldo", "autenticacion", "limite", "sin_conexion", "modelo_no_existe", "configuracion", "sin_herramientas"],
)
async def test_errores_que_saltan(tipo) -> None:
    p = cadena(ProveedorSimulado([[ErrorProveedor(tipo, "x")]]), ProveedorSimulado([[TextoDelta("ok"), Fin("stop")]]))
    assert any(isinstance(e, TextoDelta) for e in await recoger(p))


async def test_respuesta_invalida_no_salta() -> None:
    b = ProveedorSimulado([])
    p = cadena(ProveedorSimulado([[ErrorProveedor("respuesta_invalida", "mal")]]), b)
    eventos = await recoger(p)
    assert eventos[-1].tipo == "respuesta_invalida" and b.peticiones == []


async def test_salta_perfiles_con_otro_modo_de_herramientas() -> None:
    json_ = ProveedorSimulado([])
    c = ProveedorSimulado([[TextoDelta("ok"), Fin("stop")]])
    p = cadena(ProveedorSimulado([[SIN_SALDO]]), json_, c, modos=["nativo", "json", "nativo"])
    eventos = await recoger(p)
    assert json_.peticiones == [] and p.etiqueta_activa == "p2:m2"
    assert [e.hacia for e in eventos if isinstance(e, CambioProveedor)] == ["p2:m2"]


async def test_toda_la_cadena_falla() -> None:
    p = cadena(ProveedorSimulado([[SIN_SALDO]]), ProveedorSimulado([[ErrorProveedor("sin_conexion", "caído")]]))
    eventos = await recoger(p)
    error = eventos[-1]
    assert isinstance(error, ErrorProveedor) and error.tipo == "sin_conexion"
    assert "p0:m0" in error.mensaje and "p1:m1" in error.mensaje
    assert p.etiqueta_activa == "p0:m0"  # ninguno funcionó: no cambia el activo


async def test_cancelar_no_salta() -> None:
    b = ProveedorSimulado([])
    p = cadena(ProveedorSimulado([[TextoDelta("a"), Colgar()]]), b)
    tarea = asyncio.ensure_future(recoger(p))
    await asyncio.sleep(0.05)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert b.peticiones == []


# --- Conversacion: salto a mitad de un paso y de un turno ----------------------------------


async def test_texto_parcial_se_descarta_y_el_historial_queda_coherente() -> None:
    a = ProveedorSimulado([[TextoDelta("parcial de a "), ErrorProveedor("sin_conexion", "se cayó")]])
    b = ProveedorSimulado([[TextoDelta("respuesta de b"), Uso(5, 2), Fin("stop")]])
    vistos = []
    conv = Conversacion()
    resultado = await conv.turno(cadena(a, b), "ignorado", "hola", vistos.append)
    assert resultado.ok and resultado.texto == "respuesta de b"
    assert [m.contenido for m in conv.historial] == ["hola", "respuesta de b"]
    assert any(isinstance(e, CambioProveedor) for e in vistos)


async def test_salto_entre_pasos_de_un_turno_con_herramientas(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llamada = LlamadaHerramienta("c1", "leer_archivo", json.dumps({"ruta": "a.txt"}))
    a = ProveedorSimulado([[llamada, Fin("tool_calls")], [SIN_SALDO]])
    b = ProveedorSimulado([[TextoDelta("leído"), Fin("stop")]])
    estado, _ = estado_con_respaldo(tmp_path, {"a": a, "b": b})
    await turno(estado, "lee a.txt")
    assert [m.rol for m in estado.conversacion.historial] == ["user", "assistant", "tool", "assistant"]
    enviados_a_b = b.peticiones[0][0]
    assert [m.rol for m in enviados_a_b if m.rol != "system"] == ["user", "assistant", "tool"]


# --- Estado y sesión ----------------------------------------------------------------------


def estado_con_respaldo(raiz: Path, proveedores: dict[str, ProveedorSimulado], guardar: bool = False):
    perfiles = {n: Perfil(n, "openai", base_url=f"https://{n}.example/v1", modelos=["m"]) for n in proveedores}
    config = Config(ruta=raiz / "config.toml", perfiles=perfiles, permisos="solo_lectura", respaldo=["b:m"])
    salida = io.StringIO()
    consola = Console(file=salida, width=200, color_system=None)
    estado = Estado(
        config,
        consola,
        fabrica=lambda perfil, *_: proveedores[perfil.nombre],
        raiz=raiz,
        guardar_sesion=guardar,
        dir_sesiones=raiz / "ses",
    )
    estado.elegir_modelo("a:m")
    return estado, salida


async def test_estado_cambia_de_modelo_avisa_y_registra_en_la_sesion(tmp_path: Path) -> None:
    a = ProveedorSimulado([[Uso(3, 0), SIN_SALDO]])
    b = ProveedorSimulado([[TextoDelta("hecho"), Uso(7, 1), Fin("stop")], [TextoDelta("sigo en b"), Fin("stop")]])
    estado, salida = estado_con_respaldo(tmp_path, {"a": a, "b": b}, guardar=True)
    await turno(estado, "tarea")
    assert estado.etiqueta == "b:m"
    texto = salida.getvalue()
    assert "a:m falló" in texto and "sin_saldo" in texto and "sigo con b:m" in texto
    await turno(estado, "otra")
    assert len(a.peticiones) == 1
    ruta = estado.sesion.ruta
    estado.cerrar_sesion()
    datos = sesiones.leer(ruta)
    assert datos.modelo == "b:m"
    assert datos.uso.get("b:m", [0, 0])[0] >= 7


async def test_uso_de_cada_modelo_se_atribuye_al_que_lo_produjo(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llamada = LlamadaHerramienta("c1", "leer_archivo", json.dumps({"ruta": "a.txt"}))
    a = ProveedorSimulado([[llamada, Uso(100, 10), Fin("tool_calls")], [SIN_SALDO]])
    b = ProveedorSimulado([[TextoDelta("leído"), Uso(7, 1), Fin("stop")]])
    estado, _ = estado_con_respaldo(tmp_path, {"a": a, "b": b}, guardar=True)
    estado.conversacion.al_paso = None  # sin guardado intermedio: todo el uso llega al final del turno
    await turno(estado, "lee a.txt")
    ruta = estado.sesion.ruta
    estado.cerrar_sesion()
    uso = sesiones.leer(ruta).uso
    assert uso.get("a:m") == [100, 10] and uso.get("b:m") == [7, 1]


async def test_error_que_no_salta_no_fija_el_eslabon() -> None:
    p = cadena(ProveedorSimulado([[SIN_SALDO]]), ProveedorSimulado([[ErrorProveedor("respuesta_invalida", "x")]]))
    eventos = [e async for e in p.chat([Mensaje("user", "x")], [], "m")]  # se lee hasta el final
    assert eventos[-1].tipo == "respuesta_invalida" and p.etiqueta_activa == "p0:m0"


async def test_salto_en_el_primer_paso_de_un_turno_fallido_no_rompe_el_guardado(tmp_path: Path) -> None:
    llamada = LlamadaHerramienta("c1", "listar", "{}")
    a = ProveedorSimulado([[SIN_SALDO]])
    b = ProveedorSimulado([[llamada, Fin("tool_calls")], [TextoDelta("ok"), Fin("stop")]])
    estado, salida = estado_con_respaldo(tmp_path, {"a": a, "b": b}, guardar=True)
    for perfil in estado.config.perfiles.values():
        perfil.herramientas = "ninguno"  # b pide una herramienta que no se ofreció: el turno falla sin assistant
    resultado = await turno(estado, "tarea")
    assert resultado.error is not None and estado.conversacion.historial == []
    await turno(estado, "otra")
    assert not estado.guardado_roto and "No se pudo guardar" not in salida.getvalue()


async def test_sin_respaldo_el_comportamiento_es_el_de_f4(tmp_path: Path) -> None:
    a = ProveedorSimulado([[SIN_SALDO]])
    estado, salida = estado_con_respaldo(tmp_path, {"a": a, "b": ProveedorSimulado([])})
    estado.config.respaldo = []
    resultado = await turno(estado, "tarea")
    assert resultado.error.tipo == "sin_saldo" and estado.etiqueta == "a:m"


def test_p_termina_bien_tras_un_salto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from panzuda.cli import main

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "datos"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "datos"))
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(
        'modelo_por_defecto = "a:m"\nrespaldo = ["b:m"]\n'
        "[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\nmodelos=['m']\n"
        "[proveedores.b]\ntipo='openai'\nbase_url='https://b.example/v1'\nmodelos=['m']\n",
        encoding="utf-8",
    )
    simulados = {"a": ProveedorSimulado([[SIN_SALDO]]), "b": ProveedorSimulado([[TextoDelta("ok de b"), Fin("stop")]])}
    monkeypatch.setattr(Estado, "proveedor", lambda self, nombre: simulados[nombre])
    assert main(["--config", str(config), "-p", "tarea"]) == 0
    salida = capsys.readouterr()
    assert salida.out == "ok de b\n" and "sigo con b:m" in salida.err


# --- Configuración ----------------------------------------------------------------------


def test_config_respaldo(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    perfiles = "[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\nmodelos=['m']\n"
    ruta.write_text('respaldo = ["a:m"]\n' + perfiles, encoding="utf-8")
    assert cargar(ruta).respaldo == ["a:m"]
    for malo in ('respaldo = ["zz:m"]\n', 'respaldo = ["sin-dos-puntos"]\n', "respaldo = 3\n"):
        ruta.write_text(malo + perfiles, encoding="utf-8")
        with pytest.raises(ErrorConfig):
            cargar(ruta)


# --- sin_saldo en el adaptador compatible con OpenAI (§2.6) ----------------------------------


@pytest.mark.parametrize(
    ("estado", "cuerpo", "esperado"),
    [
        (402, {"error": {"message": "Insufficient Balance"}}, "sin_saldo"),
        (429, {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}, "sin_saldo"),
        (429, {"error": {"message": "Rate limit reached"}}, "limite"),
        (400, {"error": {"message": "Your credit balance is too low"}}, "sin_saldo"),
        (400, {"error": {"message": "campo inválido; ver https://ejemplo.com/billing"}}, "respuesta_invalida"),
    ],
)
async def test_openai_sin_saldo(config_basica, monkeypatch, estado, cuerpo, esperado) -> None:
    monkeypatch.setenv("PZ_TEST_KEY", "sk-test-1234567")
    transporte = httpx.MockTransport(lambda _r: httpx.Response(estado, json=cuerpo))
    p = crear_proveedor(config_basica.perfiles["deepseek"], config_basica, Redactor(), None, transporte)
    eventos = [e async for e in p.chat([Mensaje("user", "x")], [], "deepseek-chat")]
    assert eventos[-1].tipo == esperado
