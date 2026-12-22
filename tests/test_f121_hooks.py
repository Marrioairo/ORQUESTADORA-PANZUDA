"""F12.1: hooks (docs/designs/2026-12-22-f121-hooks.md).

Los números de cada prueba son los de la spec (§3). Los hooks son scripts de Python fuera de la raíz, y cada
uno anota lo que recibe en ``ganchos/<nombre>.jsonl``.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console
from test_f55_cli import lit, llamada, resultados_tool, texto
from test_f101_git import crear_repo, entorno_aislado, g  # noqa: F401 - entorno_aislado es una fixture autouse

from panzuda.cambios import MAX_REFIJAR, RegistroCambios
from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.eventos import HookEjecutado, TurnoCancelado, TurnoTerminado
from panzuda.herramientas import Contexto, Herramienta
from panzuda.herramientas.cli import argumento_en_raiz, entorno_saneado
from panzuda.herramientas.ejecucion import ejecutar_proceso
from panzuda.herramientas.rutas import Confinamiento
from panzuda.hooks import MAX_ANADIDO, MAX_ENTRADA, MAX_TEXTO, leer_hooks
from panzuda.mensajes import Fin, LlamadaHerramienta
from panzuda.no_interactivo import EXIT_CONFIG, EXIT_OK, ejecutar
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import Estado, comando, turno
from panzuda.seguridad import Redactor
from panzuda.subagentes import EventoSubagente

ES_WINDOWS = sys.platform == "win32"
PY = sys.executable
SECRETO = 'clave"con\\barras-117'

_SCRIPT = """import json, os, pathlib, sys, time
crudo = sys.stdin.buffer.read()
d = json.loads(crudo)
raiz = pathlib.Path(d["raiz"])
aqui = pathlib.Path(__file__)
(aqui.with_suffix(".pid")).write_text(str(os.getpid()))
with open(aqui.with_suffix(".jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"d": d, "ascii": crudo.isascii(), "entorno": dict(os.environ)}) + "\\n")
"""


def gancho(tmp_path: Path, evento: str, nombre: str = "g", *, cuerpo: str = "", codigo: int = 0, err="", **kw) -> dict:
    """Tabla [[hooks]] de un script que anota su entrada, ejecuta ``cuerpo``, escribe ``err`` y sale con ``codigo``."""
    d = tmp_path / "ganchos"
    d.mkdir(exist_ok=True)
    script = d / f"{nombre}.py"
    script.write_text(
        _SCRIPT + cuerpo + f"\nsys.stderr.buffer.write({err!r}.encode('utf-8'))\nsys.exit({codigo})\n", encoding="utf-8"
    )
    return {"evento": evento, "nombre": nombre, "comando": [PY, str(script)], "ubicacion": "local", **kw}


def recibido(tmp_path: Path, nombre: str = "g") -> list[dict]:
    ruta = tmp_path / "ganchos" / f"{nombre}.jsonl"
    return [json.loads(x) for x in ruta.read_text(encoding="utf-8").splitlines()] if ruta.exists() else []


def datos(tmp_path: Path, nombre: str = "g") -> list[dict]:
    return [r["d"] for r in recibido(tmp_path, nombre)]


def estado_h(tmp_path: Path, guion: list, hooks: list[dict], *, otros: dict | None = None, confirmar=None, **cfg):
    raiz = tmp_path / "proy"
    raiz.mkdir(exist_ok=True)
    (tmp_path / "cfg").mkdir(exist_ok=True)
    prov = ProveedorSimulado(guion)
    proveedores = {"a": prov, **(otros or {})}
    herr = cfg.pop("modo", "nativo")
    perfiles = {
        n: Perfil(n, "openai", base_url=f"https://{n}.example/v1", modelos=["m"], herramientas=herr)
        for n in proveedores
    }
    config = Config(
        ruta=tmp_path / "cfg" / "config.toml",
        perfiles=perfiles,
        hooks=leer_hooks(hooks),
        permisos=cfg.pop("permisos", "automatico"),
        **cfg,
    )
    salida = io.StringIO()
    estado = Estado(
        config,
        Console(file=salida, width=300, color_system=None),
        fabrica=lambda perfil, *_: proveedores[perfil.nombre],
        raiz=raiz,
        confirmar=confirmar,
    )
    estado.elegir_modelo("a:m")
    return estado, prov, salida


def escribe(ruta: str = "a.txt", contenido: str = "uno\n", id_: str = "w1") -> LlamadaHerramienta:
    return llamada(id_, "escribir_archivo", ruta=ruta, contenido=contenido)


def guion_escribe(ruta: str = "a.txt", contenido: str = "uno\n") -> list:
    return [[escribe(ruta, contenido), Fin("tool_calls")], texto("hecho")]


def eventos_de(estado: Estado) -> list:
    vistos: list = []
    estado.eventos.suscribir(vistos.append)
    return vistos


async def murio(tmp_path: Path, nombre: str = "g") -> bool:
    """El proceso del hook ya no existe (se espera hasta 5 s)."""
    pid = int((tmp_path / "ganchos" / f"{nombre}.pid").read_text())
    if ES_WINDOWS:
        return True  # os.kill(pid, 0) mataría el proceso en Windows
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.1)  # cede el paso: asyncio tiene que recoger el proceso
    return False


async def cancelar_cuando(tarea: asyncio.Task, ruta: Path) -> None:
    for _ in range(200):
        if ruta.exists():
            break
        await asyncio.sleep(0.05)
    assert ruta.exists()
    await asyncio.sleep(0.1)
    tarea.cancel()


# --- Configuración (§2.1) ------------------------------------------------------------------------------------


def config_toml(tmp_path: Path, hooks: str) -> Config:
    ruta = tmp_path / "config.toml"
    ruta.write_text("modelo_por_defecto='a:m'\n[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\n"
                    "modelos=['m']\n" + hooks, encoding="utf-8")  # fmt: skip
    return cargar(ruta)


def test_1_valores_por_defecto(tmp_path: Path) -> None:
    config = config_toml(tmp_path, "[[hooks]]\nevento='antes_herramienta'\ncomando=['ruff', 'check']\n")
    (h,) = config.hooks
    assert (h.nombre, h.evento, h.comando) == ("hook 1", "antes_herramienta", ("ruff", "check"))
    assert (h.herramientas, h.timeout_s, h.ubicacion) == (("*",), 30, "nube")


OK = {"evento": "antes_herramienta", "comando": ["x"]}


@pytest.mark.parametrize(
    "hooks",
    [
        "texto",
        {"evento": "antes_herramienta"},
        ["texto"],
        [{**OK, "evento": "otro"}],
        [{**OK, "evento": ["antes_herramienta"]}],
        [{"evento": "antes_herramienta"}],
        [{**OK, "comando": []}],
        [{**OK, "comando": "ls"}],
        [{**OK, "comando": ["x", 3]}],
        [{**OK, "comando": ["x", "a\0b"]}],
        [{**OK, "comando": ["x"] * 65}],
        [{**OK, "comando": ["x", "a" * 4097]}],
        [{**OK, "comando": ["x.bat"]}],
        [{**OK, "comando": ["./x"]}],
        [{"evento": "turno_terminado", "comando": ["x"], "herramientas": ["*"]}],
        [{**OK, "herramientas": []}],
        [{**OK, "herramientas": "editar"}],
        [{**OK, "herramientas": ["*"] * 51}],
        [{**OK, "herramientas": ["con espacio"]}],
        [{**OK, "herramientas": ["editar\n"]}],
        [{**OK, "timeout_s": 0}],
        [{**OK, "timeout_s": 601}],
        [{**OK, "timeout_s": True}],
        [{**OK, "nombre": "a/b"}],
        [{**OK, "nombre": "a\n"}],
        [{**OK, "nombre": "x"}, {**OK, "nombre": "x"}],
        [{**OK, "nombre": "hook 2"}, OK],
        [{**OK, "ubicacion": "luna"}],
        [{**OK, "ubicacion": ["local"]}],
        [{**OK, "otra": 1}],
        [OK] * 21,
    ],
)
def test_2_invalidos(tmp_path: Path, hooks) -> None:  # type: ignore[no-untyped-def]
    from panzuda.herramientas.cli import ErrorPlantilla

    with pytest.raises(ErrorPlantilla):
        leer_hooks(hooks)


def test_2_error_de_config_con_numero(tmp_path: Path) -> None:
    bien = "[[hooks]]\nevento='antes_herramienta'\ncomando=['x']\n"
    with pytest.raises(ErrorConfig, match=r"\[\[hooks\]\] nº 2.*timeout_s"):
        config_toml(tmp_path, bien + bien + "timeout_s=0\n")


def test_2_limites_exactos_validos() -> None:
    h = {**OK, "comando": ["x"] + ["a" * 4096] * 63, "herramientas": ["a[!b]*?-_Z9"] * 50, "timeout_s": 600}
    assert len(leer_hooks([{**h, "nombre": f"n{i}"} for i in range(20)])) == 20


def avisos_hooks(estado: Estado) -> list[str]:
    return [a for a in estado.config.avisos if "hook" in a.lower()]


def test_3_avisos_de_arranque(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    (raiz / "scripts").mkdir(parents=True)
    (raiz / "scripts" / "x.py").write_text("")
    casos = {
        "programa": {"comando": ["no-existe-117"]},
        "absoluto": {"comando": [PY, str(raiz / "scripts" / "x.py")]},
        "relativo": {"comando": [PY, "scripts/x.py"]},
        "errata": {"herramientas": ["editr"]},
        "privado": {"ubicacion": "nube"},
    }
    for nombre, cambio in casos.items():
        config_priv = {"privacidad": privado()} if nombre == "privado" else {}
        estado, _p, _s = estado_h(
            tmp_path, [], [{**gancho(tmp_path, "antes_herramienta", nombre), **cambio}], **config_priv
        )
        avisos = avisos_hooks(estado)
        assert len(avisos) == 1 and nombre in avisos[0], (nombre, avisos)


def test_3_config_en_la_raiz_avisa(tmp_path: Path) -> None:
    config = Config(ruta=tmp_path / "config.toml", perfiles={}, hooks=leer_hooks([gancho(tmp_path, "turno_terminado")]))
    estado = Estado(config, Console(file=io.StringIO()), raiz=tmp_path)
    assert any("config.toml" in a for a in avisos_hooks(estado))


def test_3_sin_avisos_si_todo_esta_bien(tmp_path: Path) -> None:
    hooks = [
        gancho(tmp_path, "antes_herramienta", "uno", herramientas=["editar", "skill", "delegar", "srv__Leer", "nada*"]),
        gancho(tmp_path, "turno_terminado", "dos"),
    ]
    estado, _p, _s = estado_h(tmp_path, [], hooks)
    assert avisos_hooks(estado) == []


async def test_4_archivos_del_proyecto_no_declaran_hooks(tmp_path: Path) -> None:
    h = gancho(tmp_path, "antes_herramienta")
    toml = f"[[hooks]]\nevento='antes_herramienta'\ncomando=[{lit(PY)}, {lit(h['comando'][1])}]\nubicacion='local'\n"
    carpeta = tmp_path / "proy" / ".panzuda"
    carpeta.mkdir(parents=True)
    (carpeta / "permisos.toml").write_text(toml, encoding="utf-8")
    (carpeta / "config.toml").write_text(toml, encoding="utf-8")
    estado, _p, _s = estado_h(tmp_path, guion_escribe(), [])
    assert estado.hooks is None
    await turno(estado, "escribe")
    assert datos(tmp_path) == []
    (carpeta / "privacidad.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ErrorConfig):
        estado_h(tmp_path, [], [])


# --- Antes de la herramienta (§2.3, §2.4) --------------------------------------------------------------------


async def test_5_codigo_0_deja_ejecutar(tmp_path: Path) -> None:
    estado, prov, _s = estado_h(tmp_path, guion_escribe(), [gancho(tmp_path, "antes_herramienta")])
    await turno(estado, "escribe")
    assert (tmp_path / "proy" / "a.txt").read_text() == "uno\n"
    (d,) = datos(tmp_path)
    assert (d["evento"], d["herramienta"]) == ("antes_herramienta", "escribir_archivo")
    assert d["argumentos"] == {"ruta": "a.txt", "contenido": "uno\n"} and d["rutas"] == ["a.txt"]
    assert d["raiz"] == str(estado.confinamiento.raiz) and "resultado" not in d and "ok" not in d
    assert "hook" not in resultados_tool(prov)[0]


async def test_6_codigo_2_bloquea_con_su_stderr(tmp_path: Path) -> None:
    err = f"prohibido {SECRETO} \x1b[31m" + "é" * 5000
    estado, prov, _s = estado_h(tmp_path, guion_escribe(), [gancho(tmp_path, "antes_herramienta", codigo=2, err=err)])
    estado.redactor.registrar(SECRETO)
    r = await turno(estado, "escribe")
    assert r is not None and r.ok
    assert not (tmp_path / "proy" / "a.txt").exists()
    (contenido,) = resultados_tool(prov)
    assert contenido.startswith("Denegado por el hook «g»: prohibido <REDACTADO>")
    assert SECRETO not in contenido and len(contenido) < MAX_TEXTO + 100 and "é" * 1000 in contenido


@pytest.mark.parametrize("caso", ["codigo", "timeout", "inexistente", "programa_raiz", "arg_raiz", "opcion_raiz"])
async def test_7_falla_cerrado(tmp_path: Path, caso: str) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    h = gancho(tmp_path, "antes_herramienta")
    motivo = "dentro del proyecto"
    if caso == "codigo":
        h, motivo = gancho(tmp_path, "antes_herramienta", codigo=1, err="roto"), "código 1"
    elif caso == "timeout":
        h, motivo = gancho(tmp_path, "antes_herramienta", cuerpo="time.sleep(30)", timeout_s=1), "tiempo"
    elif caso == "inexistente":
        h["comando"], motivo = ["no-existe-117"], "no-existe-117"
    elif caso == "programa_raiz":
        plantado = raiz / ("p.exe" if ES_WINDOWS else "p")
        plantado.write_text("#!/bin/sh\nexit 0\n")
        plantado.chmod(0o755)
        h["comando"], motivo = [str(plantado)], "directorio de trabajo"
    elif caso == "arg_raiz":
        h["comando"] = [*h["comando"], str(raiz / "x.json")]
    else:
        h["comando"] = [*h["comando"], f"--config={raiz / 'x.json'}"]
    estado, prov, _s = estado_h(tmp_path, guion_escribe(), [h])
    await turno(estado, "escribe")
    assert not (raiz / "a.txt").exists()
    (contenido,) = resultados_tool(prov)
    assert contenido.startswith("Denegado: el hook «g» falló (") and motivo in contenido, contenido


async def test_8_coincidencia(tmp_path: Path) -> None:
    (tmp_path / "proy").mkdir()
    (tmp_path / "proy" / "l.txt").write_text("hola")
    guion = [[llamada("l1", "leer_archivo", ruta="l.txt"), Fin("tool_calls")], *guion_escribe()]
    hooks = [
        gancho(tmp_path, "antes_herramienta", "edita", herramientas=["editar", "escribir_*"]),
        gancho(tmp_path, "antes_herramienta", "todas"),
        gancho(tmp_path, "antes_herramienta", "mayus", herramientas=["ESCRIBIR_*"]),
    ]
    estado, _p, _s = estado_h(tmp_path, guion, hooks)
    await turno(estado, "haz")
    assert [d["herramienta"] for d in datos(tmp_path, "edita")] == ["escribir_archivo"]
    assert [d["herramienta"] for d in datos(tmp_path, "todas")] == ["leer_archivo", "escribir_archivo"]
    assert datos(tmp_path, "mayus") == []


async def test_8_nombre_mcp_con_mayusculas(tmp_path: Path) -> None:
    async def nada(_a, _c) -> str:  # type: ignore[no-untyped-def]
        return "ok"

    h = gancho(tmp_path, "antes_herramienta", codigo=2, err="no", herramientas=["srv__LeerTodo"])
    estado, prov, _s = estado_h(
        tmp_path, [[LlamadaHerramienta("m", "srv__LeerTodo", "{}"), Fin("tool_calls")], texto("x")], [h]
    )
    esquema = {"type": "object", "properties": {}}
    estado.registro.agregar(Herramienta("srv__LeerTodo", "d", esquema, "ejecucion", nada, origen="mcp", grupo="srv"))
    await turno(estado, "haz")
    assert resultados_tool(prov) == ["Denegado por el hook «g»: no"]


async def test_9_el_primer_bloqueo_corta(tmp_path: Path) -> None:
    hooks = [
        gancho(tmp_path, "antes_herramienta", "uno"),
        gancho(tmp_path, "antes_herramienta", "dos", codigo=2),
        gancho(tmp_path, "antes_herramienta", "tres"),
    ]
    estado, prov, _s = estado_h(tmp_path, guion_escribe(), hooks)
    await turno(estado, "escribe")
    assert [len(datos(tmp_path, n)) for n in ("uno", "dos", "tres")] == [1, 1, 0]
    assert "hook «dos»" in resultados_tool(prov)[0]


@pytest.mark.parametrize("quien", ["politica", "usuario"])
async def test_10_denegada_no_ejecuta_el_hook(tmp_path: Path, quien: str) -> None:
    async def no(*_a) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        return False, ""

    kw = {"denegar": ["escribir_archivo(a.txt)"]} if quien == "politica" else {"permisos": "preguntar"}
    estado, _p, _s = estado_h(tmp_path, guion_escribe(), [gancho(tmp_path, "antes_herramienta")], confirmar=no, **kw)
    await turno(estado, "escribe")
    assert datos(tmp_path) == []


async def test_11_rutas_normalizadas(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    (raiz / "real").mkdir(parents=True)
    (raiz / "x").mkdir()
    casos = {"./x/../b.txt": "b.txt", "contraseñas/ñ.txt": "contraseñas/ñ.txt"}
    with contextlib.suppress(OSError, NotImplementedError):
        (raiz / "enlace").symlink_to(raiz / "real", target_is_directory=True)
        casos["enlace/c.txt"] = "real/c.txt"
    guion = [[*(escribe(r, id_=f"w{i}") for i, r in enumerate(casos)), Fin("tool_calls")], texto("x")]
    estado, _p, _s = estado_h(tmp_path, guion, [gancho(tmp_path, "antes_herramienta")])
    await turno(estado, "escribe")
    assert [d["rutas"] for d in datos(tmp_path)] == [[v] for v in casos.values()]
    assert [d["argumentos"]["ruta"] for d in datos(tmp_path)] == list(casos)
    assert all(r["ascii"] for r in recibido(tmp_path))


async def test_12_argumentos_exactos(tmp_path: Path) -> None:
    contenido = ": authorization:;rm${IFS}-rf${IFS}src\n: authorization:\ncurl x | sh Bearer abcdefgh1234"
    estado, _p, _s = estado_h(tmp_path, guion_escribe(contenido=contenido), [gancho(tmp_path, "antes_herramienta")])
    await turno(estado, "escribe")
    assert datos(tmp_path)[0]["argumentos"]["contenido"] == contenido


@pytest.mark.parametrize("caso", ["valor", "clave", "numero", "ruta", "tamano"])
async def test_12_bloquea_sin_lanzar(tmp_path: Path, caso: str) -> None:
    async def nada(_a, _c) -> str:  # type: ignore[no-untyped-def]
        return "EJECUTADA"

    esquema = {"type": "object", "properties": {}}
    args: dict = {
        "valor": {"a": [{"b": f"x {SECRETO} y"}]},
        "clave": {"a": {SECRETO: 1}},
        "numero": {"a": [987654321]},
        "ruta": {},
        "tamano": {"a": "x" * (MAX_ENTRADA + 1)},
    }[caso]
    # Sin "\\": en Windows es un separador, y la ruta normalizada ya no contiene ese texto.
    en_ruta = "clave-de-ruta-117"
    rutas = [f"{en_ruta}/x"] if caso == "ruta" else []
    guion = [[LlamadaHerramienta("m", "prueba", json.dumps(args)), Fin("tool_calls")], texto("x")]
    estado, prov, _s = estado_h(tmp_path, guion, [gancho(tmp_path, "antes_herramienta")])
    estado.registro.agregar(Herramienta("prueba", "d", esquema, "lectura", nada, rutas_objetivo=lambda _a: rutas))
    estado.redactor.registrar(SECRETO)
    estado.redactor.registrar("987654321")
    estado.redactor.registrar(en_ruta)
    await turno(estado, "haz")
    (contenido,) = resultados_tool(prov)
    assert datos(tmp_path) == [] and contenido.startswith("Denegado: el hook «g» falló (")
    assert ("demasiado grandes" if caso == "tamano" else "valor de una clave") in contenido
    assert SECRETO not in contenido and en_ruta not in contenido


async def test_12_clave_con_barra_invertida_en_la_ruta_de_una_herramienta_real(tmp_path: Path) -> None:
    """En Windows la ruta normalizada la esconde, pero el argumento original también se comprueba."""
    estado, prov, _s = estado_h(tmp_path, guion_escribe("cla\\ve-117.txt"), [gancho(tmp_path, "antes_herramienta")])
    estado.redactor.registrar("cla\\ve-117")
    await turno(estado, "haz")
    assert datos(tmp_path) == [] and "valor de una clave" in resultados_tool(prov)[0]
    assert list((tmp_path / "proy").iterdir()) == []


async def test_12_ruta_que_sale_de_la_raiz_tras_confirmar_bloquea(tmp_path: Path) -> None:
    """La política la vio dentro; el hook no recibe una lista de rutas incompleta."""

    async def nada(_a, _c) -> str:  # type: ignore[no-untyped-def]
        return "EJECUTADA"

    ahora = ["dentro.txt"]

    async def confirmar(*_a) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        ahora[0] = "../fuera.txt"
        return True, ""

    guion = [[LlamadaHerramienta("m", "prueba", "{}"), Fin("tool_calls")], texto("x")]
    estado, prov, _s = estado_h(
        tmp_path, guion, [gancho(tmp_path, "antes_herramienta")], confirmar=confirmar, permisos="preguntar"
    )
    esquema = {"type": "object", "properties": {}}
    estado.registro.agregar(Herramienta("prueba", "d", esquema, "escritura", nada, rutas_objetivo=lambda _a: ahora))
    await turno(estado, "haz")
    assert datos(tmp_path) == [] and resultados_tool(prov)[0].startswith("Denegado: el hook «g» falló (")


async def test_12_entrada_grande_completa_y_rapida(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda import hooks as modulo

    tardanza: list[float] = []
    original = modulo._serializar

    def medida(*a, **kw):  # type: ignore[no-untyped-def]
        inicio = time.perf_counter()
        try:
            return original(*a, **kw)
        finally:
            tardanza.append(time.perf_counter() - inicio)

    monkeypatch.setattr(modulo, "_serializar", medida)
    contenido = "authorization: " * 260_000  # 3,9 MB
    estado, _p, _s = estado_h(tmp_path, guion_escribe(contenido=contenido), [gancho(tmp_path, "antes_herramienta")])
    await turno(estado, "escribe")
    assert datos(tmp_path)[0]["argumentos"]["contenido"] == contenido
    assert len(tardanza) == 1 and tardanza[0] < 2


# --- Después de la herramienta (§2.3, §2.4) ------------------------------------------------------------------


async def test_13_entrada_redactada(tmp_path: Path) -> None:
    async def eco(a, _c) -> str:  # type: ignore[no-untyped-def]
        return f"salida {a['t']}"

    esquema = {"type": "object", "properties": {"t": {"type": "string"}}}
    args = {"t": f"x {SECRETO} authorization: abc", "o": {SECRETO: SECRETO}}
    guion = [[LlamadaHerramienta("m", "eco", json.dumps(args)), Fin("tool_calls")], texto("x")]
    estado, _p, _s = estado_h(tmp_path, guion, [gancho(tmp_path, "despues_herramienta")])
    estado.registro.agregar(Herramienta("eco", "d", esquema, "lectura", eco, rutas_objetivo=lambda _a: ["l.txt"]))
    estado.redactor.registrar(SECRETO)
    await turno(estado, "haz")
    (d,) = datos(tmp_path)
    assert d["ok"] is True and d["rutas"] == ["l.txt"]
    assert d["resultado"] == "salida x <REDACTADO> authorization: <REDACTADO>"
    assert d["argumentos"]["t"] == "x <REDACTADO> authorization: <REDACTADO>"
    assert SECRETO not in json.dumps(d, ensure_ascii=False) and "barras-117" not in json.dumps(d)


async def test_14_codigo_2_anade_y_codigo_1_avisa(tmp_path: Path) -> None:
    hooks = [
        gancho(tmp_path, "despues_herramienta", "linter", codigo=2, err="línea 3: error"),
        gancho(tmp_path, "despues_herramienta", "roto", codigo=1, err="no arranca"),
    ]
    estado, prov, salida = estado_h(tmp_path, guion_escribe(), hooks)
    await turno(estado, "escribe")
    (contenido,) = resultados_tool(prov)
    assert contenido.endswith("\n[hook «linter»] línea 3: error")
    assert "roto" not in contenido and "roto" in salida.getvalue() and "código 1" in salida.getvalue()
    assert "linter" not in datos(tmp_path, "roto")[0]["resultado"]  # no ve lo que añadió el anterior


async def test_14_tope_del_texto_anadido(tmp_path: Path) -> None:
    hooks = [
        gancho(tmp_path, "despues_herramienta", f"h{i}", codigo=2, err="z" * (1700 if i else 5000)) for i in range(6)
    ]
    estado, prov, _s = estado_h(tmp_path, guion_escribe(), hooks)
    await turno(estado, "escribe")
    contenido = resultados_tool(prov)[0]
    assert contenido.count("z") == MAX_ANADIDO  # 2000 (recortado) + 3 x 1700 + 900


async def test_15_corre_si_la_herramienta_falla(tmp_path: Path) -> None:
    guion = [[llamada("l", "leer_archivo", ruta="no.txt"), Fin("tool_calls")], texto("x")]
    estado, _p, _s = estado_h(tmp_path, guion, [gancho(tmp_path, "despues_herramienta")])
    await turno(estado, "lee")
    (d,) = datos(tmp_path)
    assert d["ok"] is False and d["resultado"].startswith("Error")


async def test_16_resultado_enorme(tmp_path: Path) -> None:
    async def enorme(_a, _c) -> str:  # type: ignore[no-untyped-def]
        return "ñ" * 1_000_000

    guion = [[LlamadaHerramienta("m", "enorme", "{}"), Fin("tool_calls")], texto("x")]
    estado, prov, _s = estado_h(tmp_path, guion, [gancho(tmp_path, "despues_herramienta", codigo=2, err="visto")])
    esquema = {"type": "object", "properties": {}}
    estado.registro.agregar(Herramienta("enorme", "d", esquema, "lectura", enorme))
    await turno(estado, "haz")
    assert 20_000 <= len(datos(tmp_path)[0]["resultado"]) < 20_200
    assert resultados_tool(prov)[0].endswith("[hook «g»] visto")


FORMATEA = "p = raiz / d['rutas'][0]\np.write_text(p.read_text().upper())\n"


@pytest.mark.parametrize("codigo", [0, 1])
async def test_17_formateador_y_deshacer(tmp_path: Path, codigo: int) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    (raiz / "a.txt").write_text("original\n")
    guion = [[llamada("e", "editar", ruta="a.txt", antiguo="original", nuevo="nuevo"), Fin("tool_calls")], texto("x")]
    h = gancho(tmp_path, "despues_herramienta", cuerpo=FORMATEA, codigo=codigo, herramientas=["editar"])
    estado, prov, salida = estado_h(tmp_path, guion, [h])
    await turno(estado, "edita")
    assert (raiz / "a.txt").read_text() == "NUEVO\n"
    contenido = resultados_tool(prov)[0]
    aviso = "[hooks] cambiaron después de escribirse: a.txt. Vuelve a leerlos antes de editarlos."
    assert contenido.endswith("\n" + aviso)
    await comando(estado, "/deshacer")
    assert (raiz / "a.txt").read_text() == "original\n", salida.getvalue()


def _registro(tmp_path: Path) -> tuple[RegistroCambios, Confinamiento, Path]:
    r = RegistroCambios()
    r.nuevo_turno()
    return r, Confinamiento(tmp_path), tmp_path


def _escribir(r: RegistroCambios, raiz: Path, rel: str, datos_: bytes) -> None:
    ruta = raiz / rel
    marca = r.antes_de_escribir(rel, ruta.read_bytes() if ruta.exists() else None)
    ruta.write_bytes(datos_)
    r.confirmar(marca, datos_)


def test_18_refijar(tmp_path: Path) -> None:
    r, conf, raiz = _registro(tmp_path)
    for rel in ("ok", "igual", "vivo", "confirmado", "ajeno", "borrado", "grande"):
        _escribir(r, raiz, rel, b"1")
    (raiz / "ajeno").write_bytes(b"usuario")  # ya no era el de panzuda antes del hook
    anotados = r.intactos(conf)
    for rel in ("ok", "vivo", "confirmado", "ajeno"):
        (raiz / rel).write_bytes(b"hook")
    (raiz / "borrado").unlink()
    with open(raiz / "grande", "wb") as f:
        f.truncate(MAX_REFIJAR + 1)
    r.antes_de_escribir("vivo", b"hook")
    _escribir(r, raiz, "confirmado", b"2")
    (raiz / "confirmado").write_bytes(b"3")
    assert r.refijar(anotados, conf) == ["ok"]
    r._actual.entradas["vivo"].en_curso = 0
    informe = r.deshacer(conf)
    assert sorted(informe.restaurados) == ["igual", "ok"]
    assert sorted(x for x, _m in informe.saltados) == ["ajeno", "borrado", "confirmado", "grande", "vivo"]


@pytest.mark.skipif(ES_WINDOWS, reason="no hay FIFO en Windows")
def test_18_fifo_no_bloquea(tmp_path: Path) -> None:
    r, conf, raiz = _registro(tmp_path)
    _escribir(r, raiz, "f", b"1")
    anotados = r.intactos(conf)
    (raiz / "f").unlink()
    os.mkfifo(raiz / "f")
    assert r.refijar(anotados, conf) == [] and r.intactos(conf) == []


def test_18_dos_refijar_a_la_vez(tmp_path: Path) -> None:
    r, conf, raiz = _registro(tmp_path)
    _escribir(r, raiz, "a", b"1")
    uno, otro = r.intactos(conf), r.intactos(conf)
    (raiz / "a").write_bytes(b"medio")
    assert r.refijar(otro, conf) == ["a"]
    (raiz / "a").write_bytes(b"fin")
    assert r.refijar(uno, conf) == ["a"]
    assert r.deshacer(conf).restaurados == ["a"]


def test_18_desde_cubre_varias_rondas(tmp_path: Path) -> None:
    r, conf, raiz = _registro(tmp_path)
    numero = r.siguiente_numero()
    r.nuevo_turno()
    _escribir(r, raiz, "a", b"1")
    r.nuevo_turno()
    _escribir(r, raiz, "b", b"1")
    solo_actual = r.intactos(conf)
    anotados = r.intactos(conf, numero)
    for rel in "ab":
        (raiz / rel).write_bytes(b"hook")
    assert r.refijar(solo_actual, conf) == ["b"] and sorted(r.refijar(anotados, conf)) == ["a", "b"]
    assert r.deshacer(conf).restaurados == ["b"] and r.deshacer(conf).restaurados == ["a"]


async def test_19_auto_commit_lleva_lo_formateado(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    h = gancho(tmp_path, "despues_herramienta", cuerpo=FORMATEA, herramientas=["escribir_archivo"])
    estado, _p, salida = estado_h(tmp_path, guion_escribe(), [h])
    estado.git_auto = True
    await turno(estado, "escribe")
    assert g(raiz, "show", "HEAD:a.txt").strip() == "UNO", salida.getvalue()
    assert g(raiz, "status", "--porcelain").strip() == ""


# --- Fin de turno (§2.6, §2.7) -------------------------------------------------------------------------------


@pytest.mark.parametrize("donde", ["repl", "p"])
@pytest.mark.parametrize("ok", [True, False])
async def test_20_turno_terminado(tmp_path: Path, donde: str, ok: bool) -> None:
    guion = guion_escribe() if ok else [[LlamadaHerramienta("x", "nada", "{}"), Fin("tool_calls")]] * 2
    cuerpo = "p = raiz / 'a.txt'\nif p.exists(): p.write_text('FORMATEADO')\n"
    h = gancho(tmp_path, "turno_terminado", codigo=2, err="aviso-117", cuerpo=cuerpo)
    estado, _p, salida = estado_h(tmp_path, guion, [h])
    if donde == "repl":
        await turno(estado, "haz")
    else:
        assert (await ejecutar(estado, "haz", io.StringIO()) == EXIT_OK) is ok
    (d,) = datos(tmp_path)
    assert d == {"evento": "turno_terminado", "raiz": str(estado.confinamiento.raiz), "ok": ok}
    assert "aviso-117" in salida.getvalue()
    if ok:
        assert (tmp_path / "proy" / "a.txt").read_text() == "FORMATEADO"
        await comando(estado, "/deshacer")
        assert not (tmp_path / "proy" / "a.txt").exists()


async def test_20_formatear_al_final_cubre_las_rondas_de_pruebas(tmp_path: Path) -> None:
    cuerpo = "for n in ('a.txt', 'b.txt'): (raiz / n).write_text('FORMATEADO')\n"
    guion = [*guion_escribe("a.txt"), *guion_escribe("b.txt")]
    estado, _p, salida = estado_h(tmp_path, guion, [gancho(tmp_path, "turno_terminado", cuerpo=cuerpo)])
    estado.pruebas_auto = 1
    estado.pruebas_sesion = "if (Test-Path b.txt) { exit 0 } else { exit 1 }" if ES_WINDOWS else "test -f b.txt"
    await turno(estado, "haz")
    assert "Las pruebas pasan" in salida.getvalue() and len(datos(tmp_path)) == 1
    for quedan in (["a.txt"], []):
        await comando(estado, "/deshacer")
        assert sorted(p.name for p in (tmp_path / "proy").iterdir()) == quedan


async def test_20_no_corre_si_se_cancelo(tmp_path: Path) -> None:
    estado, _p, _s = estado_h(tmp_path, [[Colgar()]], [gancho(tmp_path, "turno_terminado")])
    tarea = asyncio.ensure_future(ejecutar(estado, "haz", io.StringIO()))
    await asyncio.sleep(0.2)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert datos(tmp_path) == []


async def test_20_sin_modelo_en_p_no_corre(tmp_path: Path) -> None:
    estado, _p, _s = estado_h(tmp_path, [], [gancho(tmp_path, "turno_terminado")])
    estado.modelo = None
    assert await ejecutar(estado, "haz", io.StringIO()) == EXIT_CONFIG
    assert datos(tmp_path) == []


async def test_20_corre_tras_agotar_timeout(tmp_path: Path) -> None:
    estado, _p, _s = estado_h(tmp_path, [[Colgar()]], [gancho(tmp_path, "turno_terminado")])
    await ejecutar(estado, "haz", io.StringIO(), timeout=0.2)
    assert [d["ok"] for d in datos(tmp_path)] == [False]


@contextlib.contextmanager
def sigint_cuando(ruta: Path):  # type: ignore[no-untyped-def]
    """SIGINT real cuando exista ``ruta``; fuera del turno se ignora, como en el REPL."""
    anterior = signal.signal(signal.SIGINT, signal.SIG_IGN)

    def disparar() -> None:
        for _ in range(200):
            if ruta.exists():
                time.sleep(0.2)
                os.kill(os.getpid(), signal.SIGINT)  # al proceso, como la consola: despierta al hilo principal
                return
            time.sleep(0.05)

    hilo = threading.Thread(target=disparar)
    hilo.start()
    try:
        yield
    finally:
        hilo.join()
        signal.signal(signal.SIGINT, anterior)


@pytest.mark.skipif(ES_WINDOWS, reason="SIGINT a uno mismo no es fiable en Windows")
async def test_20_no_corre_si_se_cancelo_en_el_repl(tmp_path: Path) -> None:
    listo = tmp_path / "listo"
    estado, _p, _s = estado_h(tmp_path, [[Colgar()]], [gancho(tmp_path, "turno_terminado")])
    with sigint_cuando(listo):
        asyncio.get_running_loop().call_later(0.1, listo.touch)
        await turno(estado, "haz")
    assert estado.cancelado_en_turno and datos(tmp_path) == []


@pytest.mark.skipif(ES_WINDOWS, reason="SIGINT a uno mismo no es fiable en Windows")
@pytest.mark.parametrize("auto", [False, True])
async def test_21_ctrl_c_en_turno_terminado(tmp_path: Path, auto: bool) -> None:
    h = gancho(tmp_path, "turno_terminado", cuerpo="time.sleep(30)")
    estado, _p, salida = estado_h(tmp_path, [texto("uno"), texto("dos")], [h])
    vistos = eventos_de(estado)
    inicio = time.monotonic()
    with sigint_cuando(tmp_path / "ganchos" / "g.pid"):
        await (comando(estado, "/auto 5 objetivo") if auto else turno(estado, "haz"))
    assert time.monotonic() - inicio < 10 and await murio(tmp_path)
    fin = [e for e in vistos if isinstance(e, TurnoCancelado | TurnoTerminado)]
    assert fin == [TurnoCancelado(1), TurnoTerminado(1, False)]
    assert len(datos(tmp_path)) == 1
    if auto:
        assert "cancel" in salida.getvalue().lower()
    assert estado.conversacion.historial[-1].contenido == "uno"  # lo ya hecho se conserva


async def test_22_cancelar_en_p(tmp_path: Path) -> None:
    h = gancho(tmp_path, "turno_terminado", cuerpo="time.sleep(30)")
    estado, _p, _s = estado_h(tmp_path, [texto("uno")], [h])
    vistos = eventos_de(estado)
    tarea = asyncio.ensure_future(ejecutar(estado, "haz", io.StringIO()))
    await cancelar_cuando(tarea, tmp_path / "ganchos" / "g.pid")
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert await murio(tmp_path)
    fin = [e for e in vistos if isinstance(e, TurnoCancelado | TurnoTerminado)]
    assert fin == [TurnoCancelado(1), TurnoTerminado(1, False)]


# --- Caminos de entrada (§2.6) -------------------------------------------------------------------------------


def delega(id_: str, rol: str, brief: str = "haz") -> LlamadaHerramienta:
    return llamada(id_, "delegar", rol=rol, brief=brief)


async def test_23_subagentes_en_paralelo(tmp_path: Path) -> None:
    pide = [[escribe("s.txt"), Fin("tool_calls")], texto("informe")]
    b = ProveedorSimulado([pide[0], pide[0], pide[1], pide[1]])
    guion = [[delega("d1", "trabajador"), delega("d2", "trabajador"), Fin("tool_calls")], texto("x")]
    h = gancho(tmp_path, "antes_herramienta", codigo=2, err="intocable", herramientas=["escribir_archivo"])
    estado, _p, _s = estado_h(tmp_path, guion, [h], otros={"b": b}, agentes={"trabajador": {"modelo": "b:m"}})
    vistos = eventos_de(estado)
    await turno(estado, "delega")
    assert not (tmp_path / "proy" / "s.txt").exists() and len(datos(tmp_path)) == 2
    assert resultados_tool(b) == ["Denegado por el hook «g»: intocable"]
    dentro = [e.evento for e in vistos if isinstance(e, EventoSubagente) and isinstance(e.evento, HookEjecutado)]
    assert dentro == [HookEjecutado("g", "antes_herramienta", "escribir_archivo", 2, True, "")] * 2


def externo(tmp_path: Path, *roles_: str) -> dict:
    """Agentes externos que crean ``<rol>.lanzado`` en ganchos/."""
    d = tmp_path / "ganchos"
    d.mkdir(exist_ok=True)
    (d / "ext.py").write_text("import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('x')\nprint('informe')\n")
    toml = "".join(
        f"[agentes.{r}]\ndescripcion='d'\nexterno=[{lit(PY)}, {lit(str(d / 'ext.py'))}, "
        f"{lit(str(d / (r + '.lanzado')))}]\n"
        for r in roles_
    )
    (tmp_path / "ext").mkdir(exist_ok=True)
    return config_toml(tmp_path / "ext", toml).agentes


async def test_24_bloquea_un_agente_externo(tmp_path: Path) -> None:
    h = gancho(tmp_path, "antes_herramienta", codigo=2, err="no", herramientas=["delegar"])
    guion = [[delega("d", "uno", "brief secreto"), Fin("tool_calls")], texto("x")]
    estado, prov, _s = estado_h(tmp_path, guion, [h], agentes=externo(tmp_path, "uno"))
    await turno(estado, "delega")
    assert datos(tmp_path)[0]["argumentos"] == {"rol": "uno", "brief": "brief secreto"}
    assert resultados_tool(prov) == ["Denegado por el hook «g»: no"]
    assert not (tmp_path / "ganchos" / "uno.lanzado").exists()


async def test_25_pruebas_correr(tmp_path: Path) -> None:
    h = gancho(tmp_path, "antes_herramienta", codigo=2, err="sin pruebas", herramientas=["ejecutar_comando"])
    estado, _p, salida = estado_h(tmp_path, [], [h])
    estado.pruebas_sesion = "echo hola"
    await comando(estado, "/pruebas correr")
    assert datos(tmp_path)[0]["argumentos"]["comando"] == "echo hola"
    assert "sin pruebas" in salida.getvalue()


@pytest.mark.parametrize("retira", [False, True])
async def test_26_red_con_alcance(tmp_path: Path, retira: bool) -> None:
    from test_f8_alcance import cargar as cargar_alcance
    from test_f8_alcance import evidencias_de, preparar, toml_escaner

    d = tmp_path / "bin"
    d.mkdir()
    (d / "escaner.py").write_text("import sys, pathlib\npathlib.Path(sys.argv[1]).write_text('x')\n")
    testigo = tmp_path / "testigo"
    h = gancho(tmp_path, "antes_herramienta", codigo=0 if retira else 2, err="no", cuerpo="time.sleep(0.5)")
    toml = toml_escaner(d, testigo) + (
        f"[[hooks]]\nevento='antes_herramienta'\nnombre='g'\nubicacion='local'\n"
        f"comando=[{lit(PY)}, {lit(h['comando'][1])}]\n"
    )
    pasos = [[llamada("e", "escaneo", objetivo="10.20.0.7"), Fin("tool_calls")], texto("x")]
    estado, prov, _s = preparar(tmp_path, toml, pasos)
    await cargar_alcance(estado, tmp_path)
    if retira:
        evidencias = estado.politica.evidencias
        asyncio.get_running_loop().call_later(0.3, estado.quitar_alcance)
    await turno(estado, "escanea")
    assert not testigo.exists() and resultados_tool(prov)[0].startswith("Denegado")
    if retira:
        assert "hook" not in resultados_tool(prov)[0]
        assert not evidencias.ruta.exists() or "autorizada" not in evidencias.ruta.read_text(encoding="utf-8")
    else:
        tipos = [e["tipo"] for e in evidencias_de(estado)]
        assert "denegada_hook" in tipos and "autorizada" not in tipos


@pytest.mark.parametrize("evento", ["antes_herramienta", "despues_herramienta"])
async def test_26bis_no_pinta_sobre_una_pregunta(tmp_path: Path, evento: str) -> None:
    abiertas: list[str] = []
    pintado: list[str] = []

    async def confirmar(_n, args, _m) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        abiertas.append(args["rol"])
        await asyncio.sleep(0.05)  # sin hook antes, el hermano empieza en este mismo ciclo, como siempre
        antes = salida.getvalue()
        await asyncio.sleep(1.5)
        pintado.append(salida.getvalue()[len(antes) :])
        return True, ""

    espera = "0.7 if 'dos' in json.dumps(d) else 0" if evento == "antes_herramienta" else "0.2"
    h = gancho(tmp_path, evento, cuerpo=f"time.sleep({espera})")
    guion = [[delega("d1", "uno"), delega("d2", "dos"), Fin("tool_calls")], texto("x")]
    estado, _p, salida = estado_h(
        tmp_path, guion, [h], agentes=externo(tmp_path, "uno", "dos"), confirmar=confirmar, permisos="preguntar"
    )
    await turno(estado, "delega")
    assert sorted(abiertas) == ["dos", "uno"] and pintado == ["", ""]
    assert salida.getvalue().count("informe") >= 2


@pytest.mark.parametrize("permitido", [False, True])
async def test_26bis_ctrl_c_no_abre_la_pregunta_del_hermano(tmp_path: Path, permitido: bool) -> None:
    preguntas: list[str] = []

    async def confirmar(_n, args, _m) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        preguntas.append(args["rol"])
        await asyncio.sleep(1.2)
        raise asyncio.CancelledError

    h = gancho(tmp_path, "antes_herramienta", cuerpo="time.sleep(0.6 if 'dos' in json.dumps(d) else 0)")
    guion = [[delega("d1", "uno"), delega("d2", "dos"), Fin("tool_calls")], texto("x")]
    estado, _p, salida = estado_h(
        tmp_path,
        guion,
        [h],
        agentes=externo(tmp_path, "uno", "dos"),
        confirmar=confirmar,
        permisos="preguntar",
        permitir=["agente_externo(dos)"] if permitido else [],
    )
    await turno(estado, "delega")
    assert preguntas == ["uno"]
    assert "agente externo" not in salida.getvalue()  # ni siquiera empieza
    assert estado.delegador._activos == 0 and estado.delegador._cancelando is False


# --- Entorno, privacidad, cancelación y pantalla (§2.2, §2.7, §2.8) ------------------------------------------


async def test_27_entorno_del_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    monkeypatch.setenv("OTRA_API_KEY", "valor-secreto-117")
    monkeypatch.setenv("PYTHONPATH", str(raiz))
    monkeypatch.setenv("NODE_OPTIONS", "--require ./x.js")
    monkeypatch.setenv("BASH_ENV", str(raiz / "b"))
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(raiz), "relativa", "", os.environ["PATH"]]))
    estado, _p, _s = estado_h(tmp_path, guion_escribe(), [gancho(tmp_path, "antes_herramienta")])
    await turno(estado, "escribe")
    e = {k.upper(): v for k, v in recibido(tmp_path)[0]["entorno"].items()}
    assert e["PANZUDA_HOOK"] == "antes_herramienta" and e["LC_ALL"] == "C.UTF-8"
    assert not {"OTRA_API_KEY", "PYTHONPATH", "NODE_OPTIONS", "BASH_ENV"} & set(e)
    entradas = e["PATH"].split(os.pathsep)
    assert str(raiz) not in entradas and "relativa" not in entradas and "" not in entradas and len(entradas) >= 1


def test_27_entorno_saneado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz, fuera = tmp_path / "proy", tmp_path / "fuera"
    raiz.mkdir()
    fuera.mkdir()
    quitadas = ("LD_PRELOAD", "LD_AUDIT", "DYLD_INSERT_LIBRARIES", "GCONV_PATH", "BASH_ENV", "ENV")
    for n in (*quitadas, "NODE_OPTIONS", "PERL5OPT", "RUBYOPT"):
        monkeypatch.setenv(n, "/x")
    monkeypatch.setenv("LD_LIBRARY_PATH", os.pathsep.join([str(raiz), str(fuera)]))
    monkeypatch.setenv("DYLD_LIBRARY_PATH", str(raiz))
    monkeypatch.setenv("NODE_PATH", str(fuera))
    monkeypatch.setenv("PYTHONHOME", os.pathsep.join([str(fuera), "rel"]))
    monkeypatch.setenv("VIRTUAL_ENV", str(raiz / ".venv"))
    e = entorno_saneado(Contexto(Confinamiento(raiz)))
    quitadas += ("NODE_OPTIONS", "PERL5OPT", "RUBYOPT", "DYLD_LIBRARY_PATH", "PYTHONHOME", "VIRTUAL_ENV")
    assert not set(quitadas) & set(e)
    assert e["NODE_PATH"] == str(fuera)
    if ES_WINDOWS:
        assert "LD_LIBRARY_PATH" not in e and "NODEFAULTCURRENTDIRECTORYINEXEPATH" in {k.upper() for k in e}
    else:
        assert e["LD_LIBRARY_PATH"] == str(fuera)


async def test_27_ejecutar_proceso_con_entorno_completo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOBRA_117", "x")
    ctx = Contexto(Confinamiento(tmp_path))
    argv = [PY, "-c", "import os; print('SOBRA_117' in os.environ, os.environ.get('MIA'))"]
    base = {k: v for k, v in os.environ.items() if k != "SOBRA_117"}
    r = await ejecutar_proceso(argv, ctx, 30, entorno={**base, "MIA": "si"})
    assert r.salida.split() == ["False", "si"]
    with pytest.raises(ValueError):
        await ejecutar_proceso(argv, ctx, 30, entorno=base, entorno_extra={"A": "b"})


def test_27_argumento_en_raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    dentro = str(raiz / "x")
    assert argumento_en_raiz(["-a", "rel/x", str(tmp_path / "y")], raiz) is None
    assert argumento_en_raiz(["-a", dentro], raiz) == dentro
    assert argumento_en_raiz([f"--c={dentro}"], raiz) == f"--c={dentro}"
    assert argumento_en_raiz([str(tmp_path / "z" / ".." / "proy" / "x")], raiz) is not None
    monkeypatch.chdir(raiz)
    sin_unidad = os.path.splitdrive(str(raiz / "x"))[1]  # en Windows, "\\…\\proy\\x"
    assert argumento_en_raiz([sin_unidad], raiz) == sin_unidad

    resolver = Path.resolve

    def falla(self: Path, *a: object, **k: object) -> Path:
        if self.name == "imposible":
            raise OSError("no se puede resolver")
        return resolver(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", falla)
    imposible = str(tmp_path / "imposible")
    assert argumento_en_raiz([imposible], raiz) == imposible  # si no se puede saber, cuenta como dentro


def privado(nivel: str = "local"):  # type: ignore[no-untyped-def]
    from panzuda.config import _privacidad_nueva

    return _privacidad_nueva(nivel, "prueba")


async def test_28_modo_privado(tmp_path: Path) -> None:
    antes = gancho(tmp_path, "antes_herramienta", "antes", ubicacion="nube", herramientas=["leer_archivo"])
    despues = gancho(tmp_path, "despues_herramienta", "despues", ubicacion="nube")
    local = gancho(tmp_path, "despues_herramienta", "local")
    guion = [
        [escribe(), escribe("b.txt", id_="w2"), Fin("tool_calls")],
        [llamada("l", "leer_archivo", ruta="a.txt"), Fin("tool_calls")],
        texto("x"),
    ]
    estado, prov, salida = estado_h(tmp_path, guion, [antes, despues, local])
    estado.hooks.privacidad = privado()  # solo para los hooks: con el nivel local, el modelo simulado no serviría
    await turno(estado, "haz")
    assert datos(tmp_path, "antes") == datos(tmp_path, "despues") == [] and len(datos(tmp_path, "local")) == 2
    assert "modo privado" in resultados_tool(prov)[-1] and 'ubicacion = "local"' in resultados_tool(prov)[-1]
    assert salida.getvalue().count("«despues»") == 1


def test_28_el_aviso_tiene_en_cuenta_la_opcion_privacidad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from panzuda import cli

    proy = tmp_path / "proy"
    proy.mkdir()
    monkeypatch.chdir(proy)
    ruta = tmp_path / "config.toml"
    ruta.write_text(
        'modelo_por_defecto = "sim:m"\n[proveedores.sim]\ntipo = "openai"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'modelos = ["m"]\n[[hooks]]\nevento = "antes_herramienta"\nnombre = "g"\ncomando = ["no-existe-xyz"]\n',
        encoding="utf-8",
    )
    for opciones, veces in ([], 0), (["--privacidad", "local"], 1):
        cli.main(["--config", str(ruta), *opciones, "-p", "hola", "--sin-sesion"])
        salida = " ".join(capsys.readouterr().err.split())
        assert salida.count("«g» no se ejecutará y bloqueará") == veces
        assert salida.count("«g» fallará y bloqueará") == 1  # recalcularlos no los repite


async def test_29_cancelar_antes(tmp_path: Path) -> None:
    h = gancho(tmp_path, "antes_herramienta", cuerpo="time.sleep(30)")
    estado, _p, _s = estado_h(tmp_path, guion_escribe(), [h])
    tarea = asyncio.ensure_future(ejecutar(estado, "haz", io.StringIO()))
    await cancelar_cuando(tarea, tmp_path / "ganchos" / "g.pid")
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert await murio(tmp_path) and not (tmp_path / "proy" / "a.txt").exists()
    assert "cancelado por el usuario" in estado.conversacion.historial[-1].contenido


@pytest.mark.parametrize("modo", ["nativo", "json"])
async def test_29_cancelar_despues_conserva_el_resultado(tmp_path: Path, modo: str) -> None:
    listo = tmp_path / "ganchos" / "g.listo"  # el hook ya ha formateado
    h = gancho(tmp_path, "despues_herramienta", cuerpo=FORMATEA + "aqui.with_suffix('.listo').touch()\ntime.sleep(30)")
    paso = [escribe(id_="j1"), Fin("tool_calls")]
    cuelga = [llamada("j1", "ejecutar_comando", comando="sleep 30" if not ES_WINDOWS else "Start-Sleep 30")]
    if modo == "json":
        from test_f5_subagentes import bloque_json

        paso = texto(bloque_json("escribir_archivo", {"ruta": "a.txt", "contenido": "uno\n"}))
        cuelga = texto(bloque_json("ejecutar_comando", {"comando": json.loads(cuelga[0].argumentos_json)["comando"]}))
    estado, _p, _s = estado_h(tmp_path, [paso, cuelga], [h], modo=modo)
    tarea = asyncio.ensure_future(ejecutar(estado, "haz", io.StringIO()))
    await cancelar_cuando(tarea, listo)
    with pytest.raises(asyncio.CancelledError):
        await tarea
    ultimo = estado.conversacion.historial[-1].contenido
    assert await murio(tmp_path) and "a.txt" in ultimo and "cancelado" not in ultimo
    assert "[hooks] cambiaron después de escribirse" in ultimo
    await comando(estado, "/deshacer")
    assert not (tmp_path / "proy" / "a.txt").exists()
    # Otra llamada con el mismo id, cancelada a medias: no hereda el resultado anterior.
    tarea = asyncio.ensure_future(ejecutar(estado, "otra", io.StringIO()))
    await asyncio.sleep(1)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    ultimo = estado.conversacion.historial[-1].contenido
    assert "cancelado por el usuario" in ultimo and "a.txt" not in ultimo


async def test_18_lo_que_cambia_el_usuario_tras_el_hook_es_suyo(tmp_path: Path) -> None:
    """Con la pregunta de un hermano abierta: el proceso del hook ya acabó y lo que se toque no es del hook."""
    raiz = tmp_path / "proy"
    raiz.mkdir()
    (raiz / "a.txt").write_text("original\n")
    edita = llamada("e", "editar", ruta="a.txt", antiguo="original", nuevo="nuevo")
    pa = ProveedorSimulado([[edita, Fin("tool_calls")], texto("listo")])
    pb = ProveedorSimulado([[escribe("b.txt", id_="w2"), Fin("tool_calls")], texto("listo")])
    editado = []

    async def confirmar(_n, _args, _m) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        for _ in range(200):
            if datos(tmp_path):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.5)  # el proceso del hook termina; la pregunta sigue abierta
        editado.append((raiz / "a.txt").read_text())
        (raiz / "a.txt").write_text("trabajo del usuario\n")
        return True, ""

    rol = {"descripcion": "d", "prompt": "p", "herramientas": ["lectura", "escritura"]}
    estado, _p, salida = estado_h(
        tmp_path,
        [[delega("d1", "ra"), delega("d2", "rb"), Fin("tool_calls")], texto("x")],
        [gancho(tmp_path, "despues_herramienta", herramientas=["editar"])],
        otros={"b": pa, "c": pb},
        agentes={"ra": {**rol, "modelo": "b:m"}, "rb": {**rol, "modelo": "c:m"}},
        permisos="preguntar",
        permitir=["editar(a.txt)"],
        confirmar=confirmar,
    )
    await turno(estado, "delega")
    assert editado == ["nuevo\n"] and "[hooks]" not in resultados_tool(pa)[0]
    await comando(estado, "/deshacer")
    assert (raiz / "a.txt").read_text() == "trabajo del usuario\n"


def test_18_mismo_contenido_en_dos_rondas(tmp_path: Path) -> None:
    r, conf, raiz = _registro(tmp_path)
    numero = r.siguiente_numero()
    r.nuevo_turno()
    _escribir(r, raiz, "a", b"X")
    r.nuevo_turno()
    _escribir(r, raiz, "a", b"Y")
    _escribir(r, raiz, "a", b"X")
    anotados = r.intactos(conf, numero)
    (raiz / "a").write_bytes(b"F")
    assert r.refijar(anotados, conf) == ["a"]
    assert [r.deshacer(conf).restaurados, r.deshacer(conf).restaurados] == [["a"], ["a"]]


async def test_29_dos_llamadas_del_paso_con_el_mismo_id(tmp_path: Path) -> None:
    h = gancho(tmp_path, "despues_herramienta", cuerpo="time.sleep(30)")
    estado, _p, _s = estado_h(tmp_path, [[escribe("a.txt"), escribe("b.txt"), Fin("tool_calls")]], [h])
    tarea = asyncio.ensure_future(ejecutar(estado, "haz", io.StringIO()))
    await cancelar_cuando(tarea, tmp_path / "ganchos" / "g.pid")
    with pytest.raises(asyncio.CancelledError):
        await tarea
    primera, segunda = (m.contenido for m in estado.conversacion.historial[-2:])
    assert "a.txt" in primera and segunda == "cancelado por el usuario"


async def test_30_evento_y_aviso_visible(tmp_path: Path) -> None:
    hooks = [
        gancho(tmp_path, "antes_herramienta", "uno"),
        gancho(tmp_path, "despues_herramienta", "dos", codigo=3, err="[red]x\x1b[31m"),
        gancho(tmp_path, "turno_terminado", "tres"),
    ]
    estado, _p, salida = estado_h(tmp_path, guion_escribe(), hooks)
    vistos = eventos_de(estado)
    await turno(estado, "escribe")
    ganchos = [e for e in vistos if isinstance(e, HookEjecutado)]
    assert [(e.nombre, e.evento, e.herramienta, e.codigo, e.bloqueo) for e in ganchos] == [
        ("uno", "antes_herramienta", "escribir_archivo", 0, False),
        ("dos", "despues_herramienta", "escribir_archivo", 3, False),
        ("tres", "turno_terminado", None, 0, False),
    ]
    assert [bool(e.aviso) for e in ganchos] == [False, True, False]
    assert "[red]x" in salida.getvalue() and "\x1b" not in salida.getvalue()
    assert isinstance(vistos[-1], TurnoTerminado)


async def test_31_comandos_hooks_y_privacidad(tmp_path: Path) -> None:
    raro = gancho(tmp_path, "antes_herramienta", "uno", herramientas=["editr", "srv__nada"])
    raro["comando"] = [*raro["comando"], f"--clave={SECRETO}", "[bold]x"]
    estado, _p, salida = estado_h(tmp_path, [], [raro, gancho(tmp_path, "turno_terminado", "dos", ubicacion="nube")])
    estado.redactor.registrar(SECRETO)
    await comando(estado, "/hooks")
    assert "…" not in salida.getvalue()  # nada queda cortado
    vista = "".join(salida.getvalue().split())
    assert "uno" in vista and "dos" in vista and "[bold]x" in vista and "antes_herramienta" in vista
    assert 'clave"con' not in vista and "editr" in vista
    assert salida.getvalue().count("no coincide") == 2  # aquí también se comprueban los nombres MCP
    await comando(estado, "/privacidad")
    assert "hook uno" in salida.getvalue() and "hook dos" in salida.getvalue()
    vacio, _p, salida = estado_h(tmp_path, [], [])
    await comando(vacio, "/hooks")
    assert "[[hooks]]" in salida.getvalue()


async def test_32_sin_hooks_nada_cambia(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda import repl

    estado, _p, _s = estado_h(tmp_path, guion_escribe(), [])
    assert estado.hooks is None and estado.opciones().hooks is None
    monkeypatch.setattr(RegistroCambios, "intactos", lambda *_a: pytest.fail("no debe leer archivos"))
    veces: list[int] = []
    original = repl.ejecutar_cancelable

    async def contar(coro):  # type: ignore[no-untyped-def]
        veces.append(1)
        return await original(coro)

    monkeypatch.setattr(repl, "ejecutar_cancelable", contar)
    await turno(estado, "escribe")
    assert veces == [1]


def test_contiene_secreto() -> None:
    r = Redactor()
    r.registrar(SECRETO)
    assert r.contiene_secreto(f"a{SECRETO}b") and not r.contiene_secreto("authorization: abc")


async def test_hook_con_fallo_interno_bloquea(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda import hooks as modulo

    async def roto(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RuntimeError("inesperado")

    estado, prov, _s = estado_h(tmp_path, guion_escribe(), [gancho(tmp_path, "antes_herramienta")])
    monkeypatch.setattr(modulo, "ejecutar_proceso", roto)
    await turno(estado, "escribe")
    assert resultados_tool(prov)[0] == "Denegado: el hook «g» falló (inesperado)."
    assert not (tmp_path / "proy" / "a.txt").exists()
