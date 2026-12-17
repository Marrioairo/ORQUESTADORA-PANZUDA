"""Programas del sistema por ruta absoluta (spec 2026-12-17-programas-ruta-absoluta §3).

Las pruebas se escribieron antes que el código (TDD). Las de POSIX plantan en la raíz del proyecto un
ejecutable con el nombre del programa real que deja un testigo si llega a ejecutarse.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
from rich.console import Console

from panzuda.config import Config, Perfil
from panzuda.herramientas import Contexto
from panzuda.herramientas.ejecucion import EJECUTAR_COMANDO, argumentos_taskkill, ruta_shell, ruta_sistema
from panzuda.herramientas.lectura import BUSCAR
from panzuda.herramientas.rutas import Confinamiento
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, comando

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="ejecutable plantado de POSIX")
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="rutas reales de System32")


def plantar(directorio: Path, nombre: str, testigo: Path) -> Path:
    """Ejecutable falso que crea ``testigo`` si se ejecuta."""
    directorio.mkdir(parents=True, exist_ok=True)
    ruta = directorio / nombre
    ruta.write_text(f"#!/bin/sh\ntouch '{testigo}'\necho PLANTADO\n", encoding="utf-8")
    ruta.chmod(ruta.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return ruta


@pytest.fixture
def proyecto_con_path_relativo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Raíz del proyecto como directorio actual y un PATH con entradas vacías, '.' y relativas delante."""
    raiz = tmp_path / "proyecto"
    raiz.mkdir()
    testigo = tmp_path / "TESTIGO"
    monkeypatch.chdir(raiz)
    sistema = os.environ.get("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "bin", str(raiz), sistema]))
    return raiz, testigo


# --- 1-2. Herramientas del sistema de Windows -------------------------------------------------


def test_ruta_sistema_usa_systemroot() -> None:
    ruta = ruta_sistema("WindowsPowerShell", "v1.0", "powershell.exe", entorno={"SystemRoot": "D:\\Win"})
    assert ruta == "D:\\Win\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"


@pytest.mark.parametrize("entorno", [{}, {"SystemRoot": ""}, {"SystemRoot": "Windows"}, {"SystemRoot": ".\\x"}])
def test_ruta_sistema_sin_systemroot_valido_usa_c_windows(entorno: dict[str, str]) -> None:
    assert ruta_sistema("taskkill.exe", entorno=entorno) == "C:\\Windows\\System32\\taskkill.exe"


def test_ruta_sistema_ignora_mayusculas_y_rechaza_unc() -> None:
    assert ruta_sistema("taskkill.exe", entorno={"SYSTEMROOT": "E:\\Win"}) == "E:\\Win\\System32\\taskkill.exe"
    unc = {"SystemRoot": "\\\\srv\\share"}
    assert ruta_sistema("taskkill.exe", entorno=unc) == "C:\\Windows\\System32\\taskkill.exe"


@WINDOWS
def test_rutas_de_system32_existen(tmp_path: Path) -> None:
    assert Path(argumentos_taskkill(1)[0]).is_file()
    assert Path(ruta_shell(tmp_path, windows=True)).is_file()


@WINDOWS
async def test_ejecutar_comando_no_usa_powershell_plantado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # CreateProcess busca un nombre sin ruta en el directorio actual DEL PADRE: chdir en pytest.
    raiz = tmp_path / "proyecto"
    raiz.mkdir()
    shutil.copy(ruta_sistema("whoami.exe"), raiz / "powershell.exe")
    monkeypatch.chdir(raiz)
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "echo hola"}, Contexto(Confinamiento(raiz)))
    assert "Código de salida: 0." in salida and "hola" in salida


def test_argumentos_taskkill_por_ruta_absoluta() -> None:
    argv = argumentos_taskkill(123, entorno={"SystemRoot": "C:\\WINDOWS"})
    assert argv == ["C:\\WINDOWS\\System32\\taskkill.exe", "/T", "/F", "/PID", "123"]


# --- 3. ruta_shell ------------------------------------------------------------------------------


def test_ruta_shell_windows_es_system32(tmp_path: Path) -> None:
    ruta = ruta_shell(tmp_path, windows=True, entorno={"SystemRoot": "C:\\Windows"})
    assert ruta == "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"


@POSIX
def test_ruta_shell_posix_ignora_bash_plantado(proyecto_con_path_relativo: tuple[Path, Path]) -> None:
    raiz, testigo = proyecto_con_path_relativo
    plantar(raiz, "bash", testigo)
    plantar(raiz / "bin", "bash", testigo)
    ruta = ruta_shell(raiz, windows=False)
    assert Path(ruta).is_absolute()
    assert not Path(ruta).resolve().is_relative_to(raiz.resolve())


# --- 4. ejecutar_comando --------------------------------------------------------------------------


@POSIX
async def test_ejecutar_comando_no_usa_bash_plantado(proyecto_con_path_relativo: tuple[Path, Path]) -> None:
    raiz, testigo = proyecto_con_path_relativo
    plantar(raiz, "bash", testigo)
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "echo hola"}, Contexto(Confinamiento(raiz)))
    assert "Código de salida: 0." in salida and "hola" in salida
    assert "PLANTADO" not in salida and not testigo.exists()


# --- 5-6. buscar --------------------------------------------------------------------------------


@POSIX
@pytest.mark.skipif(shutil.which("rg") is None, reason="rg no está instalado")
async def test_buscar_no_usa_rg_plantado(proyecto_con_path_relativo: tuple[Path, Path]) -> None:
    raiz, testigo = proyecto_con_path_relativo
    plantar(raiz, "rg", testigo)
    (raiz / "a.py").write_text("x = 1  # MARCA\n", encoding="utf-8")
    salida = await BUSCAR.ejecutar({"regex": "MARCA"}, Contexto(Confinamiento(raiz)))
    assert "a.py:1:" in salida
    assert "PLANTADO" not in salida and not testigo.exists()


@POSIX
async def test_buscar_con_solo_un_rg_plantado_usa_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = tmp_path / "proyecto"
    testigo = tmp_path / "TESTIGO"
    plantar(raiz, "rg", testigo)
    (raiz / "a.py").write_text("x = 1  # MARCA\n", encoding="utf-8")
    monkeypatch.chdir(raiz)
    monkeypatch.setenv("PATH", os.pathsep.join(["", str(raiz)]))  # el único rg está en el proyecto
    salida = await BUSCAR.ejecutar({"regex": "MARCA"}, Contexto(Confinamiento(raiz)))
    assert "a.py:1:" in salida
    assert not testigo.exists()


# --- 7. /proveedor arrancar ------------------------------------------------------------------------


def estado_con_arranque(raiz: Path, arranque: list[str]) -> tuple[Estado, io.StringIO]:
    perfiles = {
        "sim": Perfil("sim", "openai", base_url="https://sim.example/v1", modelos=["m"]),
        "bonsai": Perfil("bonsai", "openai", base_url="http://127.0.0.1:8080/v1", arranque=arranque),
    }
    salida = io.StringIO()
    estado = Estado(
        Config(ruta=raiz / "config.toml", perfiles=perfiles),
        Console(file=salida, width=200, color_system=None),
        fabrica=lambda *_: ProveedorSimulado([]),
        raiz=raiz,
    )
    return estado, salida


@POSIX
async def test_arranque_no_ejecuta_un_programa_del_proyecto(
    proyecto_con_path_relativo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, testigo = proyecto_con_path_relativo
    monkeypatch.setenv("XDG_DATA_HOME", str(raiz.parent / "datos"))
    plantar(raiz, "pz-servidor-solo-en-proyecto", testigo)
    estado, salida = estado_con_arranque(raiz, ["pz-servidor-solo-en-proyecto", "--host", "127.0.0.1"])
    await comando(estado, "/proveedor arrancar bonsai")
    assert "bonsai" not in estado.arrancados
    assert "no se encontró el programa" in salida.getvalue()
    for _ in range(20):  # por si se hubiera lanzado en segundo plano
        if testigo.exists():
            break
        await asyncio.sleep(0.01)
    assert not testigo.exists()


@pytest.mark.parametrize("programa", ["./llama-server", "bin/llama-server"])
async def test_arranque_con_ruta_relativa_da_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, programa: str
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "datos"))
    estado, salida = estado_con_arranque(tmp_path, [programa, "--host", "127.0.0.1"])
    await comando(estado, "/proveedor arrancar bonsai")
    assert "bonsai" not in estado.arrancados
    assert "ruta absoluta" in salida.getvalue()


# --- Quién lanza taskkill (revisión Goldfish de la diff, Minor 1) ------------------------------------


class _ProcesoFalso:
    pid = 123
    returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def test_matar_arbol_y_detener_arrancados_usan_taskkill_de_system32(monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda.herramientas import ejecucion
    from panzuda.repl import detener_arrancados

    lanzados: list[list[str]] = []
    monkeypatch.setattr(ejecucion, "ES_WINDOWS", True)  # detener_arrancados lo importa al llamarse
    monkeypatch.setattr(ejecucion.subprocess, "run", lambda argv, **_k: lanzados.append(argv))
    ejecucion.matar_arbol(_ProcesoFalso())  # type: ignore[arg-type]
    estado = type("E", (), {"arrancados": {"bonsai": _ProcesoFalso()}})()
    detener_arrancados(estado)  # type: ignore[arg-type]
    assert [argv[0] for argv in lanzados] == [ruta_sistema("taskkill.exe")] * 2
