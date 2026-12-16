"""F4.6: cadena con todos los proveedores y espera cuando fallan todos (spec F4.6 §3).

Las pruebas se escribieron antes que el código (TDD).
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from rich.console import Console

from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.conversacion import Conversacion
from panzuda.mensajes import ErrorProveedor, EsperaProveedor, Fin, Mensaje, TextoDelta
from panzuda.proveedores.respaldo import Eslabon, ProveedorConRespaldo
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, turno

SIN_SALDO = ErrorProveedor("sin_saldo", "sin crédito")
LIMITE = ErrorProveedor("limite", "429")
CAIDA = ErrorProveedor("sin_conexion", "caído")


class Dormir:
    """Sustituye a asyncio.sleep: registra las esperas sin esperar."""

    def __init__(self) -> None:
        self.esperas: list[float] = []

    async def __call__(self, segundos: float) -> None:
        self.esperas.append(segundos)


def cadena(*proveedores: ProveedorSimulado, espera_max: int = 1800, dormir=None) -> ProveedorConRespaldo:
    eslabones = [Eslabon(f"p{i}:m{i}", p, f"m{i}", "nativo") for i, p in enumerate(proveedores)]
    return ProveedorConRespaldo(eslabones, espera_max=espera_max, dormir=dormir or Dormir())


async def recoger(proveedor) -> list:
    return [e async for e in proveedor.chat([Mensaje("user", "hola")], [], "ignorado")]


# --- Configuración (§2.1) ---------------------------------------------------------------


def perfiles_toml() -> str:
    return (
        "[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\nmodelos=['m1', 'm2']\n"
        "[proveedores.b]\ntipo='openai'\nbase_url='https://b.example/v1'\nmodelos=['x']\n"
        "[proveedores.c]\ntipo='openai'\nbase_url='https://c.example/v1'\n"
    )


def test_asterisco_expande_todos_los_modelos_declarados(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text('respaldo = ["b:x", "*", "c:libre"]\n' + perfiles_toml(), encoding="utf-8")
    config = cargar(ruta)
    assert config.cadena("a:m1") == ["a:m1", "b:x", "a:m2", "c:libre"]
    assert config.cadena("b:x") == ["b:x", "a:m1", "a:m2", "c:libre"]
    assert config.espera_respaldo_max_s == 1800


def test_sin_respaldo_la_cadena_es_solo_el_principal(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(perfiles_toml(), encoding="utf-8")
    assert cargar(ruta).cadena("a:m1") == ["a:m1"]


@pytest.mark.parametrize(
    "malo", ['respaldo = ["*", "*"]\n', "espera_respaldo_max_s = -1\n", "espera_respaldo_max_s = 'mucho'\n"]
)
def test_config_invalida(tmp_path: Path, malo: str) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(malo + perfiles_toml(), encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar(ruta)


# --- Espera (§2.3) ----------------------------------------------------------------------


async def test_espera_y_reintenta_cuando_fallan_todos() -> None:
    dormir = Dormir()
    a = ProveedorSimulado([[LIMITE], [TextoDelta("ya"), Fin("stop")]])
    b = ProveedorSimulado([[CAIDA]])
    p = cadena(a, b, dormir=dormir)
    eventos = await recoger(p)
    esperas = [e for e in eventos if isinstance(e, EsperaProveedor)]
    assert len(esperas) == 1 and esperas[0].segundos == 10 and esperas[0].intento == 1
    assert dormir.esperas == [10]
    assert [e.texto for e in eventos if isinstance(e, TextoDelta)] == ["ya"]
    assert p.etiqueta_activa == "p0:m0"


async def test_espera_creciente_con_tope_total() -> None:
    dormir = Dormir()
    a = ProveedorSimulado([[LIMITE]] * 5)
    p = cadena(a, espera_max=35, dormir=dormir)
    eventos = await recoger(p)
    assert dormir.esperas == [10, 20]
    error = eventos[-1]
    assert isinstance(error, ErrorProveedor) and error.tipo == "limite" and "30 s" in error.mensaje


async def test_tope_de_cada_espera() -> None:
    dormir = Dormir()
    p = cadena(ProveedorSimulado([[CAIDA]] * 8), espera_max=100_000, dormir=dormir)
    await recoger(p)
    assert dormir.esperas[:6] == [10, 20, 40, 80, 160, 300]


async def test_solo_errores_permanentes_no_espera() -> None:
    dormir = Dormir()
    p = cadena(ProveedorSimulado([[SIN_SALDO]]), ProveedorSimulado([[ErrorProveedor("autenticacion", "x")]]), dormir=dormir)
    eventos = await recoger(p)
    assert dormir.esperas == [] and eventos[-1].tipo == "autenticacion"


async def test_espera_desactivada() -> None:
    dormir = Dormir()
    p = cadena(ProveedorSimulado([[LIMITE]]), espera_max=0, dormir=dormir)
    eventos = await recoger(p)
    assert dormir.esperas == [] and eventos[-1].tipo == "limite"


async def test_cancelar_durante_la_espera() -> None:
    a = ProveedorSimulado([[LIMITE]])

    async def eterno(_s: float) -> None:
        await asyncio.Event().wait()

    p = cadena(a, dormir=eterno)
    tarea = asyncio.ensure_future(recoger(p))
    await asyncio.sleep(0.05)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert len(a.peticiones) == 1


async def test_texto_parcial_antes_de_esperar_se_descarta() -> None:
    a = ProveedorSimulado([[TextoDelta("parcial "), LIMITE], [TextoDelta("bien"), Fin("stop")]])
    conv = Conversacion()
    resultado = await conv.turno(cadena(a), "ignorado", "hola")
    assert resultado.ok and resultado.texto == "bien"


# --- Estado: cadena persistente (§2.2) ----------------------------------------------------


def estado_para(raiz: Path, proveedores: dict[str, ProveedorSimulado], respaldo: list[str]):
    perfiles = {n: Perfil(n, "openai", base_url=f"https://{n}.example/v1", modelos=["m"]) for n in proveedores}
    config = Config(ruta=raiz / "config.toml", perfiles=perfiles, permisos="solo_lectura", respaldo=respaldo)
    salida = io.StringIO()
    estado = Estado(
        config,
        Console(file=salida, width=200, color_system=None),
        fabrica=lambda perfil, *_: proveedores[perfil.nombre],
        raiz=raiz,
    )
    estado.dormir = Dormir()
    estado.elegir_modelo("a:m")
    return estado, salida


async def test_el_principal_sigue_en_la_cadena_tras_un_salto(tmp_path: Path) -> None:
    a = ProveedorSimulado([[SIN_SALDO], [TextoDelta("a otra vez"), Fin("stop")]])
    b = ProveedorSimulado([[TextoDelta("b"), Fin("stop")], [SIN_SALDO]])
    estado, _ = estado_para(tmp_path, {"a": a, "b": b}, ["b:m"])
    await turno(estado, "uno")
    assert estado.etiqueta == "b:m" and estado.principal == "a:m"
    resultado = await turno(estado, "dos")
    assert resultado.ok and resultado.texto == "a otra vez" and estado.etiqueta == "a:m"


async def test_asterisco_lleva_a_un_perfil_no_nombrado(tmp_path: Path) -> None:
    a = ProveedorSimulado([[SIN_SALDO]])
    b = ProveedorSimulado([[TextoDelta("de b"), Fin("stop")]])
    estado, _ = estado_para(tmp_path, {"a": a, "b": b}, ["*"])
    resultado = await turno(estado, "uno")
    assert resultado.ok and estado.etiqueta == "b:m"


async def test_model_cambia_el_principal(tmp_path: Path) -> None:
    a = ProveedorSimulado([[TextoDelta("de a"), Fin("stop")]])
    b = ProveedorSimulado([[SIN_SALDO]])
    estado, _ = estado_para(tmp_path, {"a": a, "b": b}, ["*"])
    estado.elegir_modelo("b:m")
    assert estado.principal == "b:m"
    resultado = await turno(estado, "uno")
    assert resultado.ok and estado.etiqueta == "a:m" and estado.principal == "b:m"


async def test_el_repl_avisa_de_la_espera(tmp_path: Path) -> None:
    a = ProveedorSimulado([[LIMITE], [TextoDelta("ok"), Fin("stop")]])
    estado, salida = estado_para(tmp_path, {"a": a}, ["*"])
    await turno(estado, "uno")
    texto = salida.getvalue()
    assert "fallaron todos los modelos" in texto and "en 10 s" in texto and "Ctrl+C" in texto
    assert estado.dormir.esperas == [10]


async def test_sin_respaldo_no_hay_espera(tmp_path: Path) -> None:
    a = ProveedorSimulado([[LIMITE]])
    estado, _ = estado_para(tmp_path, {"a": a}, [])
    resultado = await turno(estado, "uno")
    assert resultado.error.tipo == "limite" and estado.dormir.esperas == []
