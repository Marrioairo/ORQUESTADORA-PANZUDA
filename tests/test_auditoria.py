"""Regresiones de la auditoría del repositorio (docs/designs/2026-12-22-auditoria.md).

El nombre de cada prueba lleva el id del hallazgo (A1…A12). A13 es test_git_log_n_y_limites.
"""

from __future__ import annotations

import asyncio
import io
import json
import multiprocessing
import os
import random
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from rich.console import Console
from test_f5_subagentes import bloque_json, delegar, estado_f5, resultados_tool, texto

from panzuda import protocolo_json, sesiones
from panzuda.config import ErrorConfig, cargar
from panzuda.contexto import compactar
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta, lectura, registro_completo
from panzuda.herramientas.esquema import validar
from panzuda.herramientas.rutas import (
    Confinamiento,
    FueraDelDirectorio,
    coincide_ruta,
    es_sensible,
    expandir_glob,
)
from panzuda.mensajes import (
    BloquesProveedor,
    ErrorProveedor,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    TextoDelta,
    texto_valido,
)
from panzuda.permisos import Decision, Politica, Reglas, comando_denegado, parsear_reglas
from panzuda.proveedores.anthropic import mensajes_a_anthropic
from panzuda.proveedores.ollama import ProveedorOllama, mensajes_a_ollama
from panzuda.proveedores.openai_compat import ProveedorOpenAI, mensajes_a_openai
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Pintor, turno
from panzuda.seguridad import Redactor

ES_WINDOWS = sys.platform == "win32"
SUELTO = "\ud800"


def llamada(id_: str, nombre: str, **args: object) -> LlamadaHerramienta:
    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def _llamar(funcion, args) -> None:  # type: ignore[no-untyped-def]
    funcion(*args)


def termina(funcion, *args, limite: float = 10.0) -> bool:  # type: ignore[no-untyped-def]
    """Ejecuta en otro proceso: una regex colgada no suelta el GIL y bloquearía pytest entero."""
    p = multiprocessing.get_context("spawn").Process(target=_llamar, args=(funcion, args), daemon=True)
    p.start()
    p.join(limite)
    vivo = p.is_alive()
    if vivo:
        p.kill()
    p.join()
    return not vivo and p.exitcode == 0


# --- A1: comandos hostiles contra la política ----------------------------------------

COMANDOS_HOSTILES = [
    "rm " + "--aa " * 28 + "x",
    "rm " + "-r " * 60_000,
    "rm -" + "r" * 200_000 + "!",
    "rm " * 60_000,
    "rm / " * 40_000,
    "rm -r " * 30_000,
    "rm -x / " * 25_000,
    "git push " * 22_000,
    "git " * 50_000 + "push",
    "git push -" + "f" * 200_000 + "!",
    "dd " * 60_000,
    "rm /home/" + "a" * 200_000,
    "; rm" * 50_000,
    "rm " + "-rm " * 50_000 + "x",
    "rm -" + "r" * 200_000 + "0 /",
    "rm -rf " + "/home/" * 33_000,
    "git push -" + "f" * 200_000 + "0",
]


def _todos_los_hostiles() -> None:
    for comando in COMANDOS_HOSTILES:
        inicio = time.perf_counter()
        comando_denegado(comando)
        tardo = time.perf_counter() - inicio
        if tardo > 2:
            raise AssertionError(f"{comando[:20]!r}… tardó {tardo:.1f} s")


def test_a1_presupuesto_con_comandos_hostiles() -> None:
    assert termina(_todos_los_hostiles, limite=40)


_FIN = r"(?=\s|$|[;&|)'\"])"
_RAIZ = (
    # /home/ también es raíz, y el nombre no se traga los separadores: lo único que cambia respecto a antes.
    r"(?:/|/\*|~|~/|~/\*|\$home|\$\{home\}|\$home/\*?|/home(?:/[^\s/;&|]*)?/?|/root/?"
    r"|[a-z]:\\?|[a-z]:\\\*|\$env:userprofile\\?|\$env:homedrive\\?|%userprofile%\\?)"
)
_BORRAR = r"\b(?:remove-item|ri|rm|rmdir|rd|del|erase)\b"
# Copia de las expresiones anteriores a la auditoría: son el oráculo de la equivalencia.
ANTIGUAS = [
    re.compile(p)
    for p in (
        r"\brm\s+(?:-{1,2}[\w-]+\s+)*(?:-[a-z]*r[a-z]*|--recursive)\s+(?:-{1,2}[\w-]+\s+)*['\"]?"
        + _RAIZ
        + r"['\"]?"
        + _FIN,
        r"--no-preserve-root\b",
        _BORRAR + r"[^;&|\n]*?\s['\"]?" + _RAIZ + r"['\"]?" + _FIN + r"[^;&|\n]*\s[-/](?:r|s|recurse)\b",
        _BORRAR + r"[^;&|\n]*\s[-/](?:r|s|recurse)\b[^;&|\n]*?\s['\"]?" + _RAIZ + r"['\"]?" + _FIN,
        r"\b(?:mkfs(?:\.\w+)?|format-volume|clear-disk|diskpart)\b",
        r"\bformat(?:\.com)?\s+[a-z]:",
        r"\bdd\b[^;&|\n]*\bof=/dev/",
        r"\bgit\b[^;&|\n]*\bpush\b[^;&|\n]*\s(?:--force\S*|-[a-z]*f[a-z]*|\+\S+)" + _FIN,
    )
]
PIEZAS = (
    "rm ri rmdir rd del Remove-Item git push dd format format.com mkfs.ext4 diskpart sudo cd echo origin main x "
    "-r -R -rf -fr -f -x --recursive --force --force-with-lease --no-preserve-root -Recurse /s /q /r -s "
    "/ /* ~ ~/ $HOME ${HOME} $home/ /home /home/ /home/; /home/;x -rm --rm x-rm "
    "/home /home/ana /home/ana/ /home/ana/x /root /root/ /etc C:\\ c: C:\\* C:\\x "
    "$env:USERPROFILE %userprofile% of=/dev/sda if=/dev/zero of=x +main '/' \"/\" '~ /' ./x "
    "; & | && || ;rm /; -rf; -f; /) (rm $(rm -f) --force; +main| a;b"
).split(" ")


def test_a1_equivale_a_las_expresiones_anteriores() -> None:
    azar = random.Random(20261222)
    positivos = 0
    for _ in range(20_000):
        comando = " ".join(azar.choice(PIEZAS) for _ in range(azar.randint(1, 7)))
        normal = " ".join(comando.lower().split())
        antes = any(p.search(normal) for p in ANTIGUAS)
        positivos += antes
        assert bool(comando_denegado(comando)) == antes, comando
    assert 2_000 < positivos < 18_000  # el generador ejercita los dos lados


@pytest.mark.parametrize(
    "comando",
    ["rm -rf /home/", "rm -rf /home/;", "ri -r /home/;ls", "remove-item -recurse /home/;", "rm -r -f '/home/'"],
)
def test_a1_la_carpeta_home_es_raiz(comando: str) -> None:
    assert comando_denegado(comando)


@pytest.mark.parametrize("comando", ["rm -rf ./x", "rm /home/ana/x -r", "rm x; ls -r /", "git push origin main"])
def test_a1_lo_normal_se_permite(comando: str) -> None:
    assert comando_denegado(comando) is None


# --- A2: denegar una lectura vale para todas las herramientas de lectura -----------------------------------


@pytest.fixture
def con_privado(tmp_path: Path) -> Path:
    raiz = tmp_path / "proy"
    (raiz / "privado").mkdir(parents=True)
    (raiz / "privado" / "clientes.txt").write_text("MARCA privada\n", encoding="utf-8")
    (raiz / "publico.txt").write_text("MARCA publica\n", encoding="utf-8")
    return raiz


@pytest.fixture(params=["rg", "python"])
def motor(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "python":
        monkeypatch.setattr(lectura.shutil, "which", lambda _n: None)
    elif lectura.shutil.which("rg") is None:
        pytest.skip("rg no está instalado")
    return request.param


async def _pedir(raiz: Path, llamadas: list, denegar: list[str]) -> list[str]:
    a = ProveedorSimulado([llamadas, texto("fin")])
    estado, _ = estado_f5(raiz, {"a": a}, denegar=denegar)
    await turno(estado, "tarea")
    return resultados_tool(a)


@pytest.mark.parametrize("regla", ["lectura(privado/**)", "leer_archivo(privado/**)", "buscar(privado/**)"])
async def test_a2_buscar_no_revela_lo_denegado(con_privado: Path, motor: str, regla: str) -> None:
    (r,) = await _pedir(con_privado, [llamada("1", "buscar", regex="MARCA")], [regla])
    assert "publico.txt:1:MARCA publica" in r
    assert "privad" not in r


async def test_a2_buscar_sin_reglas_encuentra_todo(con_privado: Path, motor: str) -> None:
    (r,) = await _pedir(con_privado, [llamada("1", "buscar", regex="MARCA")], [])
    assert "publico.txt:1:" in r and "privado/clientes.txt:1:" in r


async def test_a2_una_regla_de_otra_herramienta_no_filtra(con_privado: Path, motor: str) -> None:
    (r,) = await _pedir(con_privado, [llamada("1", "buscar", regex="MARCA")], ["editar(privado/**)"])
    assert "privado/clientes.txt:1:" in r


async def test_a2_listar_oculta_lo_denegado(con_privado: Path) -> None:
    pedidas = [llamada("1", "listar", patron="**/*"), llamada("2", "listar", ruta="privado")]
    todo, dentro = await _pedir(con_privado, pedidas, ["lectura(privado/**)"])
    assert "publico.txt" in todo and "privado" not in todo
    assert "clientes" not in dentro


async def test_a2_denegar_leer_archivo_no_oculta_los_nombres(con_privado: Path) -> None:
    (r,) = await _pedir(con_privado, [llamada("1", "listar", patron="**/*")], ["leer_archivo(privado/**)"])
    assert "privado/clientes.txt" in r


@pytest.mark.skipif(ES_WINDOWS, reason="enlaces simbólicos solo en POSIX")
async def test_a2_un_enlace_no_esquiva_la_regla(con_privado: Path, motor: str) -> None:
    (con_privado / "alias").symlink_to(con_privado / "privado", target_is_directory=True)
    pedidas = [llamada("1", "buscar", regex="MARCA", ruta="alias"), llamada("2", "listar", patron="alias/*")]
    buscado, listado = await _pedir(con_privado, pedidas, ["lectura(privado/**)"])
    assert "privada" not in buscado and "clientes" not in listado


@pytest.mark.parametrize("regla", ["lectura(privado/**)", "leer_archivo(privado/**)"])
async def test_a2_el_diff_de_una_escritura_no_revela_lo_denegado(con_privado: Path, regla: str) -> None:
    pedidas = [
        llamada("1", "escribir_archivo", ruta="privado/clientes.txt", contenido="uno\ndos\n"),
        llamada("2", "editar", ruta="privado/clientes.txt", antiguo="uno", nuevo="tres"),
        llamada("3", "escribir_archivo", ruta="publico.txt", contenido="uno\n"),
    ]
    sobrescrito, editado, publico = await _pedir(con_privado, pedidas, [regla])
    assert sobrescrito.startswith("Sobrescrito") and "MARCA" not in sobrescrito
    assert editado.startswith("Editado") and "dos" not in editado
    assert "-MARCA publica" in publico


@pytest.mark.parametrize("pedido", ["notas.md", " notas.md", "./notas.md\\t", "x/../notas.md"], ids=repr)
@pytest.mark.parametrize("regla", ["lectura(**/notas.md)", "leer_archivo(**/notas.md)", "skill(**/notas.md)"])
async def test_a2_la_skill_no_revela_lo_denegado(con_privado: Path, regla: str, pedido: str) -> None:
    carpeta = con_privado / ".panzuda" / "skills" / "guia"
    carpeta.mkdir(parents=True)
    (carpeta / "SKILL.md").write_text("---\nname: guia\ndescription: d\n---\nCUERPO\n", encoding="utf-8")
    for nombre in ("notas.md", "otra.md"):
        (carpeta / nombre).write_text(f"TEXTO {nombre}\n", encoding="utf-8")
    pedidas = [
        LlamadaHerramienta("1", "skill", '{"nombre": "guia"}'),
        LlamadaHerramienta("2", "skill", f'{{"nombre": "guia", "archivo": "{pedido}"}}'),
    ]
    a = ProveedorSimulado([pedidas, texto("fin")])
    estado, _ = estado_f5(con_privado, {"a": a}, denegar=[regla])
    estado.recargar_skills()
    await turno(estado, "tarea")
    cuerpo, archivo = resultados_tool(a)
    assert "CUERPO" in cuerpo and "otra.md" in cuerpo and "notas.md" not in cuerpo
    assert "Denegado" in archivo
    assert "TEXTO" not in archivo


async def test_a2_tambien_en_un_subagente(con_privado: Path) -> None:
    b = ProveedorSimulado([[llamada("1", "buscar", regex="MARCA")], texto("informe")])
    a = ProveedorSimulado([[delegar("d", "planificador", "busca", modelo="b:m")], texto("fin")])
    estado, _ = estado_f5(con_privado, {"a": a, "b": b}, denegar=["lectura(privado/**)"], delegar_modelos=["b:m"])
    await turno(estado, "tarea")
    (r,) = resultados_tool(b)
    assert "publica" in r and "privad" not in r


@pytest.mark.parametrize("sujeto", ["lectura", "leer_archivo"])
async def test_a2_git_diff_y_git_estado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sujeto: str) -> None:
    from test_f101_git import GIT, estado_repo, g

    from panzuda import comandos_git

    if GIT is None:
        pytest.skip("git no está instalado")
    home = tmp_path / "home"
    home.mkdir()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "datos"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "datos"))
    pedidas = [llamada("1", "git_diff"), llamada("2", "git_estado")]
    estado, _salida, _sesion, prov = estado_repo(tmp_path, [pedidas, texto("fin")])
    raiz = tmp_path / "proy"
    (raiz / "privado").mkdir()
    for rel in ("privado/clientes.txt", "publico.txt"):
        (raiz / rel).write_text("antes\n", encoding="utf-8")
    g(raiz, "add", ".")
    g(raiz, "commit", "-q", "-m", "archivos")
    (raiz / "privado" / "clientes.txt").write_text("SECRETO\n", encoding="utf-8")
    (raiz / "publico.txt").write_text("VISIBLE\n", encoding="utf-8")
    estado.politica.reglas = Reglas([], parsear_reglas([f"{sujeto}(privado/**)"]))
    await turno(estado, "tarea")
    diff, situacion = resultados_tool(prov)
    paths = ["privado/clientes.txt", "publico.txt"]
    repo = await comandos_git.abrir_repo(estado.opciones().contexto)
    propuesta = await comandos_git._diff_para_modelo(estado, repo, paths, set())
    nueva = await comandos_git._diff_para_modelo(estado, repo, paths, {"privado/clientes.txt"})
    for enviado in (propuesta, nueva):
        assert "VISIBLE" in enviado and "SECRETO" not in enviado and "clientes" not in enviado
    assert "VISIBLE" in diff and "SECRETO" not in diff and "clientes" not in diff
    assert "1 archivo" in diff and "denegar" in diff
    assert "publico.txt" in situacion
    assert ("clientes" in situacion) is (sujeto == "leer_archivo")  # solo nombres: no es contenido


# --- A3: separadores de línea Unicode ----------------------------------------

SEPARADORES = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\r", "\r\n", "\n"]


@pytest.mark.parametrize("sep", SEPARADORES, ids=ascii)
def test_a3_la_sesion_se_relee_entera(tmp_path: Path, sep: str) -> None:
    s = sesiones.Sesion.crear(tmp_path, "p:m", lambda x: x, tmp_path / "s")
    s.guardar_historial([Mensaje("user", f"a{sep}b"), Mensaje("assistant", "ok")])
    s.cerrar()
    datos = sesiones.leer(s.ruta)
    assert datos.avisos == [] and [m.contenido for m in datos.historial] == [f"a{sep}b", "ok"]


class _Trozos(httpx.AsyncByteStream):
    """Entrega el cuerpo de ``n`` en ``n`` bytes: los caracteres quedan partidos entre trozos."""

    def __init__(self, cuerpo: bytes, n: int) -> None:
        self.cuerpo, self.n = cuerpo, n

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        for i in range(0, len(self.cuerpo), self.n):
            yield self.cuerpo[i : i + self.n]


@pytest.mark.parametrize("trozo", [1, 7, 100_000])
@pytest.mark.parametrize("sep", ["\u2028", "\x85", "ñ"], ids=ascii)
async def test_a3_el_stream_no_se_corta(config_basica, monkeypatch, sep: str, trozo: int) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("PZ_TEST_KEY", "clave-de-prueba")
    contenido = f"a{sep}b"
    sse = json.dumps({"choices": [{"delta": {"content": contenido}}]}, ensure_ascii=False)
    nd = json.dumps({"message": {"content": contenido}}, ensure_ascii=False)
    casos = [
        (ProveedorOpenAI, "deepseek", f"data: {sse}\r\n\r\ndata: [DONE]\r\n\r\n"),
        (ProveedorOllama, "local", f'{nd}\n{{"done": true}}'),  # sin salto final
    ]
    for clase, perfil, cuerpo in casos:
        respuesta = httpx.Response(200, stream=_Trozos(cuerpo.encode(), trozo))
        transporte = httpx.MockTransport(lambda _p, r=respuesta: r)
        prov = clase(config_basica.perfiles[perfil], config_basica, Redactor(), None, transporte)
        eventos = [e async for e in prov.chat([Mensaje("user", "x")], [], "m")]
        assert eventos[0] == TextoDelta(contenido) and isinstance(eventos[-1], Fin), eventos


# --- A4: sustitutos UTF-16 sueltos ----------------------------------------


def test_a4_texto_valido() -> None:
    assert texto_valido("normal ñ 😀") == "normal ñ 😀"
    assert texto_valido("\ud83d\ude00") == "😀"  # par partido entre dos deltas
    assert texto_valido(f"a{SUELTO}b") == "a\ufffdb"
    assert texto_valido("a\udcf1o") == "a\ufffdo"


def _codificable(historial: list[Mensaje]) -> bool:
    json.dumps([sesiones.mensaje_a_dict(m, lambda x: x) for m in historial], ensure_ascii=False).encode("utf-8")
    return True


async def test_a4_el_modelo_y_el_usuario_no_envenenan_el_historial(tmp_path: Path) -> None:
    cruda = LlamadaHerramienta("1", "leer_archivo", '{"ruta": "' + SUELTO + '"}')
    a = ProveedorSimulado([[TextoDelta(f"x{SUELTO}"), cruda], [TextoDelta(f"fin{SUELTO}"), Fin("stop")]])
    estado, salida = estado_f5(tmp_path, {"a": a}, guardar=True)
    r = await turno(estado, f"hola{SUELTO}")
    assert r is not None and r.ok and r.texto == "fin\ufffd"
    assert _codificable(estado.conversacion.historial) and _codificable(a.peticiones[-1][0])
    assert not estado.guardado_roto and "No se pudo guardar" not in salida.getvalue()


async def test_a4_escribir_un_sustituto_se_rechaza(tmp_path: Path) -> None:
    a = ProveedorSimulado([[llamada("1", "escribir_archivo", ruta="a.txt", contenido=SUELTO)], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    await turno(estado, "tarea")
    (r,) = resultados_tool(a)
    assert "argumentos inválidos" in r and "Unicode" in r
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.parametrize("suelto", [SUELTO, "\\ud800"], ids=["crudo", "escapado"])
async def test_a4_lo_rechazado_no_se_ejecuta_ni_envenena(tmp_path: Path, suelto: str) -> None:
    """El sustituto crudo no debe convertirse en U+FFFD y ejecutarse; el escapado no debe quedar en el historial."""
    cruda = LlamadaHerramienta(f"id{SUELTO}", "escribir_archivo", '{"ruta": "a.txt", "contenido": "' + suelto + '"}')
    bloques = [{"type": "tool_use", "id": "x", "name": "escribir_archivo", "input": {"contenido": SUELTO}}]
    a = ProveedorSimulado([[cruda, BloquesProveedor("anthropic", bloques)], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    await turno(estado, "tarea")
    assert not (tmp_path / "a.txt").exists()
    _enviable(estado.conversacion.historial)


def _enviable(historial: list[Mensaje]) -> None:
    """Se puede guardar y enviar a los tres tipos de proveedor."""
    assert _codificable(historial)
    for convertir in (mensajes_a_ollama, lambda h: mensajes_a_openai(h, "siempre"), mensajes_a_anthropic):
        json.dumps(convertir(historial), ensure_ascii=False, allow_nan=False).encode("utf-8")  # como httpx
    sin_extra = [replace(m, extra=None) for m in historial]
    json.dumps(mensajes_a_anthropic(sin_extra), ensure_ascii=False, allow_nan=False).encode("utf-8")


def test_a4_una_sesion_antigua_con_sustitutos_escapados_se_puede_enviar() -> None:
    antigua = Mensaje("assistant", "", llamadas=[LlamadaHerramienta("1", "leer_archivo", '{"ruta": "\\ud800"}')])
    _enviable([Mensaje("user", "x"), antigua, Mensaje("tool", "r", id_llamada="1", nombre_herramienta="leer_archivo")])


async def test_a4_un_id_numerico_no_corta_el_turno(tmp_path: Path) -> None:
    cruda = LlamadaHerramienta(7, "listar", "{}")  # type: ignore[arg-type]
    a = ProveedorSimulado([[cruda], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    r = await turno(estado, "tarea")
    assert r is not None and r.ok


def test_a4_pintar_un_sustituto_no_lanza() -> None:
    crudo = io.BytesIO()
    consola = Console(file=io.TextIOWrapper(crudo, encoding="utf-8", write_through=True), width=80)
    Pintor(consola, Redactor())(TextoDelta(f"a{SUELTO}b"))
    assert "a\ufffdb" in crudo.getvalue().decode()


async def test_a4_el_resumen_de_compactar_queda_limpio() -> None:
    historial = [Mensaje(rol, f"{rol} {i}") for i in range(6) for rol in ("user", "assistant")]
    prov = ProveedorSimulado([[TextoDelta(f"resumen{SUELTO}"), Fin("stop")]])
    r = await compactar(historial, prov, "m")
    assert r.resumen == "resumen\ufffd"


def test_a4_texto_de_mcp() -> None:
    from panzuda.mcp import _limpiar

    assert _limpiar({"d": [f"a{SUELTO}"]}) == {"d": ["a\ufffd"]}


@pytest.mark.skipif(sys.platform != "linux", reason="nombres de archivo que no son UTF-8: solo Linux")
async def test_a4_nombre_de_archivo_no_utf8(tmp_path: Path) -> None:
    try:
        Path(os.fsdecode(os.fsencode(tmp_path) + b"/a\xf1o.txt")).write_text("x", encoding="utf-8")
    except OSError:
        pytest.skip("el sistema de archivos solo admite UTF-8")
    a = ProveedorSimulado([[llamada("1", "listar")], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a}, guardar=True)
    await turno(estado, "tarea")
    assert "a\ufffdo.txt" in resultados_tool(a)[0]
    assert not estado.guardado_roto


# --- A5 y A6: argumentos y esquemas raros ----------------------------------------

HONDO = "[" * 200_000
ENORME = '{"ruta": ' + "9" * 5_000 + "}"


NO_FINITOS = ["NaN", '{"ruta": "a", "n": NaN}', '{"ruta": "a", "n": [1e999]}', '{"ruta": -Infinity}']


@pytest.mark.parametrize("args", [HONDO, ENORME, '{"ruta": ' + HONDO, *NO_FINITOS], ids=lambda a: a[:24])
async def test_a5_json_raro_es_una_llamada_invalida(tmp_path: Path, args: str) -> None:
    a = ProveedorSimulado([[LlamadaHerramienta("1", "leer_archivo", args)], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    r = await turno(estado, "tarea")
    assert r is not None and r.ok
    assert resultados_tool(a)[0].startswith("Error: los argumentos no son JSON válido")
    _enviable(estado.conversacion.historial)


async def test_a5_anidado_que_json_acepta_pero_los_recorridos_no(tmp_path: Path) -> None:
    hondo = '{"ruta": ' + "[" * 900 + "]" * 900 + "}"
    a = ProveedorSimulado([[LlamadaHerramienta("1", "leer_archivo", hondo)], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    await turno(estado, "tarea")
    assert "demasiados niveles" in resultados_tool(a)[0]
    _enviable(estado.conversacion.historial)


async def test_a5_nan_en_los_bloques_del_proveedor(tmp_path: Path) -> None:
    bloques = [{"type": "tool_use", "id": "1", "name": "listar", "input": {"n": float("nan")}}]
    pide = [LlamadaHerramienta("1", "listar", '{"n": NaN}'), BloquesProveedor("anthropic", bloques)]
    a = ProveedorSimulado([pide, texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    r = await turno(estado, "tarea")
    assert r is not None and r.ok
    _enviable(estado.conversacion.historial)


async def test_a5_un_error_de_recursion_en_el_stream_es_un_error_de_proveedor(config_basica, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("PZ_TEST_KEY", "clave-de-prueba")
    transporte = httpx.MockTransport(lambda _p: httpx.Response(200, content=f"data: {HONDO}\n\n".encode()))
    prov = ProveedorOpenAI(config_basica.perfiles["deepseek"], config_basica, Redactor(), None, transporte)
    eventos = [e async for e in prov.chat([Mensaje("user", "x")], [], "m")]
    assert isinstance(eventos[-1], ErrorProveedor) and eventos[-1].tipo == "respuesta_invalida"


@pytest.mark.parametrize("cuerpo", [HONDO, '{"nombre": "x", "argumentos": ' + ENORME + "}"], ids=["hondo", "entero"])
def test_a5_protocolo_json(cuerpo: str) -> None:
    llamadas, errores = protocolo_json.extraer(f"```herramienta\n{cuerpo}\n```")
    assert llamadas == [] and len(errores) == 1 and errores[0].startswith("Bloque 1: JSON inválido")


async def test_a5_protocolo_json_en_el_bucle(tmp_path: Path) -> None:
    pide = bloque_json("leer_archivo", {"ruta": "x"}).replace('"x"', "9" * 5_000)
    a = ProveedorSimulado([texto(pide), texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a}, modos={"a": "json"})
    r = await turno(estado, "tarea")
    assert r is not None and r.ok


def test_a5_tipos_de_json_schema() -> None:
    esquema = {"type": "object", "properties": {"a": {"type": ["string", "null"]}, "b": {"type": "null"}}}
    assert validar(esquema, {"a": "x", "b": None}) == [] and validar(esquema, {"a": None}) == []
    assert validar(esquema, {"a": 1}) == ["argumentos.a: se esperaba string o null, llegó int"]
    assert validar(esquema, {"b": 1}) == ["argumentos.b: se esperaba null, llegó int"]
    assert validar({"type": ["integer", "null"]}, 2.0) == []
    assert validar({"type": ["integer", "null"]}, True) != []
    assert validar({"type": "integer"}, "1") == ["argumentos: se esperaba integer, llegó str"]


@pytest.mark.parametrize(
    "esquema",
    [
        {"type": "raro"},
        {"type": ["raro", "string"]},
        {"type": 7},
        {"type": [["string"]]},
        {"pattern": "("},
        {"pattern": 3},
        {"enum": "abc"},
        {"minimum": "1"},
        {"properties": ["a"]},
        {"required": "a"},
        {"required": 3},
        {"required": None},
        {"maximum": "1"},
        {"properties": {"a": True}},
        {"items": [True]},
        {"items": True},
        True,
    ],
    ids=repr,
)
@pytest.mark.parametrize("valor", ["x", 1, None, [1], {"a": 1}], ids=repr)
def test_a5_un_esquema_ajeno_no_lanza(esquema: object, valor: object) -> None:
    assert isinstance(validar(esquema, valor), list)  # type: ignore[arg-type]


def test_a6_pattern_busca_solo_si_se_pide() -> None:
    esquema = {"type": "string", "pattern": "^https"}
    assert validar(esquema, "https://x") != [] and validar(esquema, "https://x", buscar=True) == []
    assert validar(esquema, "ftp://x", buscar=True) == ["argumentos: no cumple el patrón permitido"]
    anidado = {"type": "object", "properties": {"l": {"type": "array", "items": esquema}}}
    assert validar(anidado, {"l": ["https://x"]}, buscar=True) == []


@pytest.mark.parametrize(("origen", "pasa"), [("mcp", True), ("cli", False), ("integrada", False)])
async def test_a6_solo_para_mcp(tmp_path: Path, origen: str, pasa: bool) -> None:
    async def ejecutar(_a: dict, _c: Contexto) -> str:
        return "EJECUTADA"

    esquema = {"type": "object", "properties": {"url": {"type": "string", "pattern": "^https"}}}
    h = Herramienta("s__abrir", "x", esquema, "lectura", ejecutar, origen=origen)
    a = ProveedorSimulado([[llamada("1", "s__abrir", url="https://x")], texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    estado.registro.agregar(h)
    await turno(estado, "tarea")
    assert (resultados_tool(a)[0] == "EJECUTADA") is pasa


# --- A7: regex del modelo sin rg ----------------------------------------


def _sin_rg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lectura.shutil, "which", lambda _n: None)


async def _latidos(tarea: asyncio.Task, limite: float) -> int:
    """Vueltas del bucle de eventos mientras corre ``tarea``: con el GIL retenido serían casi cero."""
    n, fin = 0, time.monotonic() + limite
    while not tarea.done() and time.monotonic() < fin:
        await asyncio.sleep(0.02)
        n += 1
    return n


def _congelable(raiz: str) -> None:
    """Corre en otro proceso: con el código anterior se congelaba para siempre."""

    async def principal() -> None:
        lectura.shutil.which = lambda _n: None  # type: ignore[assignment]
        lectura.TIMEOUT_BUSCAR_S = 1
        contexto = Contexto(Confinamiento(Path(raiz)))
        tarea = asyncio.ensure_future(lectura.BUSCAR.ejecutar({"regex": "(a+)+$"}, contexto))
        assert await _latidos(tarea, 15) > 10
        try:
            await tarea
        except ErrorHerramienta as e:
            assert "superó 1 s" in str(e)
        else:
            raise AssertionError("debía agotar el tiempo")

    asyncio.run(principal())


def test_a7_una_regex_catastrofica_no_congela(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a" * 40 + "!", encoding="utf-8")
    assert termina(_congelable, str(tmp_path), limite=30)


@pytest.mark.skipif(ES_WINDOWS, reason="comprueba el proceso con /proc")
async def test_a7_cancelar_mata_el_proceso(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sin_rg(monkeypatch)
    (tmp_path / "a.txt").write_text("a" * 40 + "!", encoding="utf-8")
    pids: list[int] = []
    original = asyncio.create_subprocess_exec

    async def espiar(*a, **k):  # type: ignore[no-untyped-def]
        p = await original(*a, **k)
        pids.append(p.pid)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", espiar)
    tarea = asyncio.ensure_future(lectura.BUSCAR.ejecutar({"regex": "(a+)+$"}, Contexto(Confinamiento(tmp_path))))
    async with asyncio.timeout(20):
        while not pids and not tarea.done():
            await asyncio.sleep(0.01)
    assert pids
    await asyncio.sleep(0.3)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


async def test_a7_el_proyecto_no_puede_suplantar_modulos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """El proceso no importa nada del proyecto aunque sea el directorio actual o esté en PYTHONPATH."""
    _sin_rg(monkeypatch)
    marca = tmp_path.parent / f"{tmp_path.name}-marca"
    for modulo in ("json", "re", "sys", "sitecustomize", "usercustomize"):
        (tmp_path / f"{modulo}.py").write_text(f"open({str(marca)!r}, 'w').close()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "a.txt").write_text("hola ñ\n", encoding="utf-8")
    salida = await lectura.BUSCAR.ejecutar({"regex": "^hola ñ$"}, Contexto(Confinamiento(tmp_path)))
    assert salida == "a.txt:1:hola ñ"
    assert not marca.exists()


async def test_a7_nunca_un_interprete_del_proyecto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Con el .venv en el proyecto, el modelo podría escribir un .pth que buscar ejecutaría sin preguntar."""
    _sin_rg(monkeypatch)
    (tmp_path / "a.txt").write_text("hola\n", encoding="utf-8")
    dentro = tmp_path / ".venv" / "bin" / "python"
    dentro.parent.mkdir(parents=True)
    dentro.write_text("no es un programa", encoding="utf-8")
    base = sys._base_executable  # type: ignore[attr-defined]
    monkeypatch.setattr(sys, "executable", str(dentro))
    contexto = Contexto(Confinamiento(tmp_path))
    assert lectura._python_de_confianza(contexto) == base
    assert await lectura.BUSCAR.ejecutar({"regex": "hola", "ruta": "a.txt"}, contexto) == "a.txt:1:hola"
    monkeypatch.setattr(sys, "_base_executable", str(dentro))
    with pytest.raises(ErrorHerramienta, match="dentro del directorio de trabajo"):
        await lectura.BUSCAR.ejecutar({"regex": "hola"}, contexto)


async def test_a7_el_proceso_no_carga_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sin_rg(monkeypatch)
    (tmp_path / "a.txt").write_text("hola\n", encoding="utf-8")
    monkeypatch.setattr(lectura, "_BUSCADOR", "import sys\nprint('{\"error\": \"site=%s\"}' % ('site' in sys.modules))")
    with pytest.raises(ErrorHerramienta, match="site=False"):
        await lectura.BUSCAR.ejecutar({"regex": "hola"}, Contexto(Confinamiento(tmp_path)))


@pytest.mark.skipif(ES_WINDOWS or getattr(os, "geteuid", lambda: 0)() == 0, reason="root ignora los permisos")
async def test_a7_una_carpeta_sin_permiso_no_rompe_la_busqueda(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _sin_rg(monkeypatch)
    (tmp_path / "a.txt").write_text("hola\n", encoding="utf-8")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "x.txt").write_text("hola\n", encoding="utf-8")
    (tmp_path / "d").chmod(0o644)
    try:
        salida = await lectura.BUSCAR.ejecutar({"regex": "hola"}, Contexto(Confinamiento(tmp_path)))
    finally:
        (tmp_path / "d").chmod(0o755)
    assert salida == "a.txt:1:hola"


async def test_a7_is_file_que_falla_se_salta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lo mismo sin depender de los permisos (las pruebas pueden correr como root)."""
    _sin_rg(monkeypatch)
    for nombre in ("a.txt", "malo.txt"):
        (tmp_path / nombre).write_text("hola\n", encoding="utf-8")
    original = Path.is_file

    def is_file(self: Path, **k: bool) -> bool:
        if self.name == "malo.txt":
            raise PermissionError(13, "Permission denied")
        return original(self, **k)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert await lectura.BUSCAR.ejecutar({"regex": "hola"}, Contexto(Confinamiento(tmp_path))) == "a.txt:1:hola"


async def test_a7_tope_de_coincidencias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sin_rg(monkeypatch)
    (tmp_path / "a.txt").write_text("x\n" * 5_000, encoding="utf-8")
    salida = await lectura.BUSCAR.ejecutar({"regex": "x"}, Contexto(Confinamiento(tmp_path)))
    lineas = salida.splitlines()
    assert len(lineas) == lectura.MAX_COINCIDENCIAS + 1 and "más de" in lineas[-1]


# --- A8: configuración y datos de panzuda dentro de la raíz ----------------------------------------


async def test_a8_el_modelo_no_escribe_la_configuracion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "datos"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "datos"))
    rutas = [
        "config.toml",  # la config en uso: estado_f5 la pone en la raíz
        "CONFIG.TOML",
        ".config/panzuda/config.toml",
        ".config/panzuda/skills/x/SKILL.md",
        "skills/x/SKILL.md",  # junto a la config en uso: skills de usuario
        "datos/panzuda/pruebas_aceptadas.json",
    ]
    pedidas = [llamada(str(i), "escribir_archivo", ruta=r, contenido="x") for i, r in enumerate(rutas)]
    pedidas.append(llamada("ok", "escribir_archivo", ruta="src/config.toml", contenido="x"))
    a = ProveedorSimulado([pedidas, texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a}, permisos="automatico")
    await turno(estado, "tarea")
    *denegadas, permitida = resultados_tool(a)
    for ruta, r in zip(rutas, denegadas, strict=True):
        assert r.startswith("Denegado:") and "configuración" in r, (ruta, r)
        assert not (tmp_path / ruta).exists()
    assert permitida.startswith("Creado src/config.toml")


def test_a8_fuera_de_la_raiz_no_afecta(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    p = Politica("automatico", Confinamiento(raiz))
    p.proteger([tmp_path / "cfg", tmp_path])
    h = registro_completo().obtener("escribir_archivo")
    assert h is not None and p.evaluar(h, {"ruta": "a.txt", "contenido": ""})[0] is Decision.PERMITIR


# --- A9 y A10: rutas ----------------------------------------


def _patrones_hostiles() -> None:
    coincide_ruta("/".join(["**", "a"] * 14) + "/z", "/".join(["a"] * 40))
    coincide_ruta("/".join(["**"] * 200) + "/z", "/".join(["a"] * 400))
    for patron in ("**/.env*", "**/.git/**"):
        coincide_ruta(patron, "a/" * 100_000)
        coincide_ruta(patron, ".git/" * 40_000 + "x")


def _rutas_largas(raiz: str) -> None:
    politica = Politica("automatico", Confinamiento(Path(raiz)))
    h = registro_completo().obtener("leer_archivo")
    assert h is not None
    for ruta in ("a/" * 100_000, "../" * 70_000, "a" * 200_000):
        inicio = time.perf_counter()
        politica.evaluar(h, {"ruta": ruta})  # una lectura imposible la rechaza la propia herramienta
        with pytest.raises(ErrorHerramienta, match="supera"):
            asyncio.run(h.ejecutar({"ruta": ruta}, Contexto(Confinamiento(Path(raiz)))))
        assert time.perf_counter() - inicio < 2


def test_a9_rutas_de_200_kb(tmp_path: Path) -> None:
    assert termina(_rutas_largas, str(tmp_path), limite=20)


def _globs_hostiles(raiz: str) -> None:
    async def principal() -> None:
        lectura.shutil.which = lambda _n: None  # type: ignore[assignment]
        contexto = Contexto(Confinamiento(Path(raiz)))
        malo = "*a" * 14 + "*b"
        for patron in (malo, "**/" * 1_300 + malo, "**/*/" * 30 + malo, "/".join(["**", malo] * 30)):
            inicio = time.perf_counter()
            assert await lectura.LISTAR.ejecutar({"patron": patron}, contexto) == "(sin resultados)"
            assert time.perf_counter() - inicio < 5, patron[:30]
        assert await lectura.BUSCAR.ejecutar({"regex": "x", "glob": malo}, contexto) == "(sin coincidencias)"
        for largo in ("a/" * 99_999, "a/" * 65, "a" * 200_000):
            for h, args in ((lectura.LISTAR, {"patron": largo}), (lectura.BUSCAR, {"regex": "x", "glob": largo})):
                with pytest.raises(ErrorHerramienta, match="Patrón inválido.*supera"):
                    await h.ejecutar(args, contexto)

    asyncio.run(principal())


def test_a15_un_glob_hostil_no_congela(tmp_path: Path) -> None:
    (tmp_path / ("a" * 120)).write_text("x", encoding="utf-8")
    for i in range(40):
        carpeta = tmp_path / f"d{i % 5}" / f"e{i}"
        carpeta.mkdir(parents=True)
        for k in range(50):
            (carpeta / f"{k}.txt").write_text("", encoding="utf-8")
    assert termina(_globs_hostiles, str(tmp_path), limite=30)


@pytest.mark.parametrize(
    ("patron", "esperado"),
    [
        ("*", ["a.py", "b"]),
        ("*.py", ["a.py"]),
        ("**/*.py", ["a.py", "b/c.py", "b/d/e.py"]),
        ("b/*", ["b/c.py", "b/d"]),
        ("b/**/e.py", ["b/d/e.py"]),
        ("**/d", ["b/d"]),
        ("**/", [".", "b", "b/d"]),
        ("b/[cd]*", ["b/c.py", "b/d"]),
        ("a.py/*", []),
        ("noexiste/*", []),
        ("**/**/e.py", ["b/d/e.py"]),
        ("**/b/**/*.py", ["b/c.py", "b/d/e.py"]),
        ("**", [".", "a.py", "b", "b/c.py", "b/d", "b/d/e.py"]),
        ("./b/c.py", ["b/c.py"]),
        (".git/*", []),  # no se entra en las carpetas omitidas
        ("**/config", []),
    ],
)
def test_a15_semantica_del_glob(tmp_path: Path, patron: str, esperado: list[str]) -> None:
    (tmp_path / "b" / "d").mkdir(parents=True)
    (tmp_path / ".git").mkdir()
    for rel in ("a.py", "b/c.py", "b/d/e.py", ".git/config"):
        (tmp_path / rel).write_text("", encoding="utf-8")
    hallado = sorted(p.relative_to(tmp_path).as_posix() for p in expandir_glob(tmp_path, patron, {".git"}))
    assert [h for h in hallado if h != ".git"] == esperado


@pytest.mark.skipif(ES_WINDOWS, reason="enlaces simbólicos solo en POSIX")
def test_a15_enlaces_y_glob(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "d.py").write_text("", encoding="utf-8")
    (tmp_path / "enl").symlink_to("real")

    def hallar(patron: str) -> list[str]:
        return sorted(p.relative_to(tmp_path).as_posix() for p in expandir_glob(tmp_path, patron))

    assert hallar("**/*.py") == ["real/d.py"] and hallar("**/*") == ["enl", "real", "real/d.py"]
    assert hallar("enl/*") == ["enl/d.py"] and hallar("*/d.py") == ["enl/d.py", "real/d.py"]
    for nombre in ("a", "b", "c"):
        (tmp_path / nombre).symlink_to(".")
    vueltas = 0

    def contar() -> None:
        nonlocal vueltas
        vueltas += 1

    expandir_glob(tmp_path, "**/" * 40 + "x", vigilar=contar)
    assert vueltas < 20  # cada carpeta, una vez


def test_a15_una_carpeta_ilegible_se_salta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for nombre in ("a", "b"):
        (tmp_path / nombre).mkdir()
        (tmp_path / nombre / "x.py").write_text("", encoding="utf-8")
    original = os.scandir

    def scandir(ruta):  # type: ignore[no-untyped-def]
        if Path(ruta).name == "a":
            raise PermissionError(13, "Permission denied")
        return original(ruta)

    monkeypatch.setattr(os, "scandir", scandir)
    assert expandir_glob(tmp_path, "**/*.py") == [tmp_path / "b" / "x.py"]


def _bucle_de_enlaces(raiz: str) -> None:
    from panzuda.herramientas import rutas

    async def principal() -> None:
        lectura.TIMEOUT_BUSCAR_S = 1
        contexto = Contexto(Confinamiento(Path(raiz)))
        rutas.MAX_ENTRADAS_GLOB = 10**9  # aquí se prueba el plazo, no el tope
        with pytest.raises(ErrorHerramienta, match="listar superó 1 s"):
            await lectura.LISTAR.ejecutar({"patron": "/".join("*" * 40)}, contexto)
        lectura.TIMEOUT_BUSCAR_S = 1_000
        tarea = asyncio.ensure_future(lectura.LISTAR.ejecutar({"patron": "/".join("*" * 40)}, contexto))
        await asyncio.sleep(0.5)
        tarea.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarea

    asyncio.run(principal())  # al cerrar espera a los hilos: si el recorrido siguiera, no terminaría


@pytest.mark.parametrize("glob", ["./src/*.py", "/src/*.py", "src/./*.py", "**/**/b.py"])
async def test_a15_glob_de_buscar_sin_rg_se_normaliza(tmp_path: Path, monkeypatch, glob: str) -> None:  # type: ignore[no-untyped-def]
    _sin_rg(monkeypatch)
    (tmp_path / "src").mkdir()
    for rel in ("a.py", "src/b.py"):
        (tmp_path / rel).write_text("hola\n", encoding="utf-8")
    salida = await lectura.BUSCAR.ejecutar({"regex": "hola", "glob": glob}, Contexto(Confinamiento(tmp_path)))
    assert salida == "src/b.py:1:hola"


@pytest.mark.parametrize("patron", ["*", "*/*"], ids=["resultados", "carpetas pendientes"])
async def test_a15_tope_de_entradas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patron: str) -> None:
    from panzuda.herramientas import rutas

    for i in range(12):
        (tmp_path / f"d{i}").mkdir()
    monkeypatch.setattr(rutas, "MAX_ENTRADAS_GLOB", 10)
    with pytest.raises(ErrorHerramienta, match="alcanza más de 10 entradas"):
        await lectura.LISTAR.ejecutar({"patron": patron}, Contexto(Confinamiento(tmp_path)))


@pytest.mark.skipif(ES_WINDOWS, reason="enlaces simbólicos solo en POSIX")
def test_a15_plazo_y_cancelacion(tmp_path: Path) -> None:
    for nombre in ("a", "b", "c"):
        (tmp_path / nombre).symlink_to(".")
    assert termina(_bucle_de_enlaces, str(tmp_path), limite=25)


async def test_a15_plazo_de_buscar_sin_rg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sin_rg(monkeypatch)
    monkeypatch.setattr(lectura, "TIMEOUT_BUSCAR_S", -1)
    with pytest.raises(ErrorHerramienta, match="buscar superó .* una ruta o un patrón"):
        await lectura.BUSCAR.ejecutar({"regex": "x"}, Contexto(Confinamiento(tmp_path)))


@pytest.mark.parametrize("archivo", ["a\\u0000b", "y" * 40_000], ids=["nul", "40k"])
async def test_a10_skill_con_una_ruta_irresoluble(con_privado: Path, archivo: str) -> None:
    carpeta = con_privado / ".panzuda" / "skills" / "guia"
    carpeta.mkdir(parents=True)
    (carpeta / "SKILL.md").write_text("---\nname: guia\ndescription: d\n---\nCUERPO\n", encoding="utf-8")
    pide = LlamadaHerramienta("1", "skill", f'{{"nombre": "guia", "archivo": "{archivo}"}}')
    a = ProveedorSimulado([[pide], texto("fin")])
    estado, _ = estado_f5(con_privado, {"a": a})
    estado.recargar_skills()
    await turno(estado, "tarea")
    assert "Denegado" in resultados_tool(a)[0] and "interno" not in resultados_tool(a)[0]


@pytest.mark.parametrize("motor_", ["rg", "python"])
async def test_a15_glob_de_buscar_en_los_dos_motores(tmp_path: Path, monkeypatch, motor_: str) -> None:  # type: ignore[no-untyped-def]
    if motor_ == "python":
        _sin_rg(monkeypatch)
    elif lectura.shutil.which("rg") is None:
        pytest.skip("rg no está instalado")
    (tmp_path / "src" / "x").mkdir(parents=True)
    for rel in ("a.py", "src/b.py", "src/x/c.py", "src/d.txt"):
        (tmp_path / rel).write_text("hola\n", encoding="utf-8")
    for glob, n in (("*.py", 3), ("**/x/*.py", 1), ("*.md", 0), ("**.py", 3)):
        salida = await lectura.BUSCAR.ejecutar({"regex": "hola", "glob": glob}, Contexto(Confinamiento(tmp_path)))
        assert salida.count(":1:hola") == n, (glob, salida)


def test_a9_patrones_con_muchos_comodines() -> None:
    assert termina(_patrones_hostiles, limite=20)


@pytest.mark.parametrize(
    ("patron", "ruta", "casa"),
    [
        ("**", ".", True),
        ("**/a", "a", True),
        ("a/**", "a", True),
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/x/y/c", False),
        ("**/a/**/b", "x/a/a/b", True),
        ("a", "a/b", False),
        ("a/b", "a", False),
        ("*", "a/b", False),
        ("**/**", "a", True),
        ("", ".", True),
    ],
)
def test_a9_semantica_de_los_comodines(patron: str, ruta: str, casa: bool) -> None:
    assert coincide_ruta(patron, ruta, windows=False) is casa


def test_a10_rutas_irresolubles_quedan_fuera(tmp_path: Path) -> None:
    conf = Confinamiento(tmp_path)
    if ES_WINDOWS:
        # NTFS admite un sustituto suelto en un nombre: se resuelve y sigue confinado. Desde el modelo no llega,
        # porque protocolo_json.normalizar rechaza la llamada (test_a4_escribir_un_sustituto_se_rechaza).
        assert conf.contiene(conf.resolver(f"a{SUELTO}"))
        return
    with pytest.raises(FueraDelDirectorio):
        conf.resolver(f"a{SUELTO}")
    h = registro_completo().obtener("escribir_archivo")
    assert h is not None
    decision, _ = Politica("automatico", conf).evaluar(h, {"ruta": SUELTO, "contenido": ""})
    assert decision is Decision.DENEGAR


@pytest.mark.skipif(ES_WINDOWS, reason="enlaces simbólicos solo en POSIX")
async def test_a10_bucle_de_enlaces(tmp_path: Path) -> None:
    (tmp_path / "l1").symlink_to(tmp_path / "l2")
    (tmp_path / "l2").symlink_to(tmp_path / "l1")
    pedidas = [llamada("1", "leer_archivo", ruta="l1"), llamada("2", "listar", patron="**/*")]
    a = ProveedorSimulado([pedidas, texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    r = await turno(estado, "tarea")
    assert r is not None and r.ok and resultados_tool(a)[0].startswith("Error")


# --- A11 y A12: listas ----------------------------------------


@pytest.mark.parametrize(
    "ruta",
    [
        *("id_ecdsa", "a/id_dsa.bak", "id_ecdsa_sk", ".netrc", "_netrc", ".npmrc", "x/.pypirc", ".pgpass"),
        *(".htpasswd", "c.p12", "c.PFX", "c.ppk", "c.kdbx", "c.jks", "c.keystore", "infra/terraform.tfstate"),
        *(
            "prod.tfvars",
            ".kube/config",
            "terraform.tfstate.backup",
            ".git/config",
            "sub/.git/config",
            ".docker/config.json",
        ),
    ],
)
def test_a11_sensibles(ruta: str) -> None:
    assert es_sensible(ruta)


@pytest.mark.parametrize("ruta", ["config.json", "src/config", "llave.py", "netrc.md", "package.json", "main.tf"])
def test_a11_no_sensibles(ruta: str) -> None:
    assert not es_sensible(ruta)


def test_a12_ninguna_integrada_se_puede_redeclarar(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    for h in registro_completo().todas():
        ruta.write_text(f'[herramientas_cli.{h.nombre}]\ndescripcion="x"\ncomando=["ls"]\n', encoding="utf-8")
        with pytest.raises(ErrorConfig, match="nombre reservado"):
            cargar(ruta)
