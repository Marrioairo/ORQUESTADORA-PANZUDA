"""F5.5: agentes externos por CLI y herramientas CLI declarativas (spec F5.5 §4).

Las pruebas se escribieron antes que el código (TDD). Los programas de prueba son scripts de Python
ejecutados con el intérprete por ruta absoluta (``sys.executable``): no hay red ni toolchain de Go.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from rich.console import Console

from panzuda.config import ErrorConfig, cargar
from panzuda.herramientas import Contexto, ErrorHerramienta
from panzuda.herramientas.cli import (
    ErrorPlantilla,
    marcadores,
    resolver_programa,
    sustituir,
    validar_programa,
)
from panzuda.herramientas.ejecucion import ejecutar_proceso
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import Fin, LlamadaHerramienta, TextoDelta
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, comando, confirmador_de_consola, turno

PY = sys.executable
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="ejecutable de shell POSIX")


def ctx(raiz: Path, **kw) -> Contexto:
    return Contexto(Confinamiento(raiz), **kw)


def script(directorio: Path, nombre: str, codigo: str) -> str:
    ruta = directorio / nombre
    ruta.write_text(codigo, encoding="utf-8")
    return str(ruta)


# --- 2. Ejecutor común ---------------------------------------------------------------------


async def test_proceso_recibe_entrada_por_stdin(tmp_path: Path) -> None:
    s = script(tmp_path, "eco.py", "import sys\nprint(sys.stdin.read().upper())\n")
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 30, entrada=b"hola mundo")
    assert r.codigo == 0 and not r.agotado
    assert r.salida.strip() == "HOLA MUNDO"


async def test_proceso_sin_entrada_ve_eof(tmp_path: Path) -> None:
    s = script(tmp_path, "lee.py", "import sys\nprint(repr(sys.stdin.read()))\n")
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 30)
    assert r.salida.strip() == "''"


async def test_entrada_grande_con_programa_que_escribe_antes_de_leer(tmp_path: Path) -> None:
    # Si stdin se escribiera antes de leer stdout, los dos tubos se llenarían y se bloquearía.
    s = script(
        tmp_path,
        "grande.py",
        "import sys\nsys.stdout.write('x' * 300000)\nsys.stdout.flush()\nd = sys.stdin.read()\nprint(len(d))\n",
    )
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 30, entrada=b"a" * 1_000_000)
    assert r.codigo == 0 and not r.agotado
    assert r.salida.rstrip().endswith("1000000")


async def test_programa_que_no_lee_stdin_no_rompe(tmp_path: Path) -> None:
    s = script(tmp_path, "nolee.py", "print('listo')\n")
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 30, entrada=b"z" * 2_000_000)
    assert r.codigo == 0
    assert "listo" in r.salida


async def test_separar_stderr(tmp_path: Path) -> None:
    s = script(tmp_path, "dos.py", "import sys\nprint('salida')\nprint('fallo', file=sys.stderr)\n")
    junto = await ejecutar_proceso([PY, s], ctx(tmp_path), 30)
    assert "salida" in junto.salida and "fallo" in junto.salida and junto.errores == ""
    separado = await ejecutar_proceso([PY, s], ctx(tmp_path), 30, separar_stderr=True)
    assert separado.salida.strip() == "salida"
    assert separado.errores.strip() == "fallo"


async def test_entorno_extra_llega_tras_el_filtrado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F55_SECRETO_KEY", "no-debe-llegar")
    s = script(
        tmp_path,
        "env.py",
        "import os\nprint(os.environ.get('PZ_F55_SECRETO_KEY'), os.environ.get('RECON_API_KEY'))\n",
    )
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 30, entorno_extra={"RECON_API_KEY": "propia"})
    assert r.salida.strip() == "None propia"


async def test_nulo_en_argumento_da_error_claro(tmp_path: Path) -> None:
    with pytest.raises(ErrorHerramienta, match="nulo"):
        await ejecutar_proceso([PY, "-c", "print(1)\0"], ctx(tmp_path), 30)


async def test_linea_demasiado_larga_da_error_claro(tmp_path: Path) -> None:
    enorme = "a" * (16 * 1024 * 1024)  # supera ARG_MAX en Linux y el límite de Windows
    with pytest.raises(ErrorHerramienta, match="demasiado larg"):
        await ejecutar_proceso([PY, "-c", "pass", enorme], ctx(tmp_path), 30)


async def test_tiempo_agotado_mata_el_proceso(tmp_path: Path) -> None:
    s = script(tmp_path, "duerme.py", "import time\nprint('empiezo', flush=True)\ntime.sleep(60)\n")
    r = await ejecutar_proceso([PY, s], ctx(tmp_path), 1)
    assert r.agotado and "empiezo" in r.salida


async def test_cwd_es_la_raiz(tmp_path: Path) -> None:
    r = await ejecutar_proceso([PY, "-c", "import os; print(os.getcwd())"], ctx(tmp_path), 30)
    assert Path(r.salida.strip()).resolve() == tmp_path.resolve()


# --- 3-8. Resolución del programa --------------------------------------------------------


def ejecutable(directorio: Path, nombre: str) -> Path:
    directorio.mkdir(parents=True, exist_ok=True)
    ruta = directorio / nombre
    ruta.write_text("#!/bin/sh\necho falso\n", encoding="utf-8")
    ruta.chmod(ruta.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return ruta


@POSIX
def test_nombre_se_resuelve_en_directorio_absoluto_del_path(tmp_path: Path) -> None:
    bueno = ejecutable(tmp_path / "bin", "herr")
    raiz = tmp_path / "proyecto"
    raiz.mkdir()
    assert resolver_programa("herr", path=str(tmp_path / "bin"), raiz=raiz) == str(bueno)


@POSIX
def test_ejecutable_plantado_en_el_proyecto_o_path_relativo_no_se_usa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz = tmp_path / "proyecto"
    ejecutable(raiz, "herr")
    ejecutable(raiz / "bin", "herr")
    bueno = ejecutable(tmp_path / "sistema", "herr")
    monkeypatch.chdir(raiz)
    path = os.pathsep.join(["", ".", "bin", str(tmp_path / "sistema")])
    assert resolver_programa("herr", path=path, raiz=raiz) == str(bueno)
    with pytest.raises(ErrorHerramienta, match="no se encontró el programa"):
        resolver_programa("herr", path=os.pathsep.join(["", ".", "bin"]), raiz=raiz)


@POSIX
def test_programa_resuelto_dentro_de_la_raiz_se_rechaza(tmp_path: Path) -> None:
    raiz = tmp_path / "proyecto"
    ejecutable(raiz / "herramientas", "herr")
    with pytest.raises(ErrorHerramienta, match="no se encontró el programa"):
        resolver_programa("herr", path=str(raiz / "herramientas"), raiz=raiz)


@POSIX
def test_entrada_del_path_dentro_de_la_raiz_se_salta(tmp_path: Path) -> None:
    raiz = tmp_path / "proyecto"
    ejecutable(raiz / ".venv" / "bin", "herr")
    bueno = ejecutable(tmp_path / "sistema", "herr")
    path = os.pathsep.join([str(raiz / ".venv" / "bin"), str(tmp_path / "sistema")])
    assert resolver_programa("herr", path=path, raiz=raiz) == str(bueno)


@POSIX
def test_enlace_simbolico_fuera_que_apunta_dentro_se_rechaza(tmp_path: Path) -> None:
    raiz = tmp_path / "proyecto"
    dentro = ejecutable(raiz, "herr")
    (tmp_path / "sistema").mkdir()
    (tmp_path / "sistema" / "herr").symlink_to(dentro)
    with pytest.raises(ErrorHerramienta, match="no se encontró el programa"):
        resolver_programa("herr", path=str(tmp_path / "sistema"), raiz=raiz)
    with pytest.raises(ErrorHerramienta, match="dentro del"):
        resolver_programa(str(tmp_path / "sistema" / "herr"), path="", raiz=raiz)


@POSIX
def test_ruta_absoluta_dentro_del_proyecto_se_rechaza(tmp_path: Path) -> None:
    raiz = tmp_path / "proyecto"
    dentro = ejecutable(raiz, "agente")
    with pytest.raises(ErrorHerramienta, match="dentro del"):
        resolver_programa(str(dentro), path="", raiz=raiz)
    fuera = ejecutable(tmp_path / "fuera", "agente")
    assert resolver_programa(str(fuera), path="", raiz=raiz) == str(fuera)


@pytest.mark.parametrize("programa", ["./x", "bin/x", "..\\x", "a\\b", "", "{brief}", "x{y}"])
def test_programa_relativo_o_con_marcador_no_se_admite(programa: str) -> None:
    with pytest.raises(ErrorPlantilla):
        validar_programa(programa)


@pytest.mark.parametrize("programa", ["C:/agentes/x.bat", "C:/agentes/X.CMD", "x.bat", "/opt/a.cmd"])
@pytest.mark.parametrize("windows", [True, False])
def test_bat_y_cmd_nunca(programa: str, windows: bool) -> None:
    with pytest.raises(ErrorPlantilla, match="bat"):
        validar_programa(programa, windows=windows)


@pytest.mark.parametrize(
    "programa",
    [
        "C:/a/x.bat.",
        "C:/a/x.cmd ",
        "x.cmd ",
        "C:/a/recon",
        "C:/a/x.exe.",
        "C:/a/x.exe:flujo",
        "x.",
        "C:x.exe",
        "//srv/c/x.exe",
        "\\\\srv\\c\\x.exe",
    ],
)
def test_windows_lista_blanca(programa: str) -> None:
    # m-E: Win32 quita puntos y espacios finales y añade .exe a una ruta sin extensión.
    with pytest.raises(ErrorPlantilla):
        validar_programa(programa, windows=True)


@pytest.mark.parametrize("programa", ["C:/agentes/recon.exe", "C:\\agentes\\RECON.COM", "nmap", "nmap.exe"])
def test_windows_admitidos(programa: str) -> None:
    validar_programa(programa, windows=True)


def test_posix_admite_ruta_sin_extension() -> None:
    validar_programa("/usr/bin/nmap", windows=False)


def test_windows_solo_busca_exe_y_com(tmp_path: Path) -> None:
    from panzuda.herramientas.cli import candidatos

    assert candidatos("recon", windows=True) == ["recon.exe", "recon.com"]
    assert candidatos("recon.exe", windows=True) == ["recon.exe"]
    assert candidatos("RECON.COM", windows=True) == ["RECON.COM"]
    assert candidatos("recon", windows=False) == ["recon"]


# --- 9-14. Plantillas ---------------------------------------------------------------------


def test_marcadores_y_sustitucion_dentro_del_elemento() -> None:
    assert marcadores("--top-ports={puertos}") == ["puertos"]
    assert sustituir("--top-ports={puertos}", {"puertos": "100"}) == "--top-ports=100"
    assert sustituir("{a}", {"a": "x y; z"}) == "x y; z"


def test_llaves_literales() -> None:
    assert marcadores("{{x}}") == []
    assert sustituir("{{x}}-{a}", {"a": "1"}) == "{x}-1"


@pytest.mark.parametrize("texto", ["{0}", "{x!r}", "{x:>5}", "{a.b}", "{", "}", "a}b", "{X}", "{1a}", "{}"])
def test_llaves_invalidas(texto: str) -> None:
    with pytest.raises(ErrorPlantilla):
        marcadores(texto)


def test_el_valor_no_se_vuelve_a_expandir() -> None:
    assert sustituir("{a}", {"a": "{b}", "b": "no"}) == "{b}"


# --- Ayudas para las pruebas con Estado ------------------------------------------------------


PERFILES = "[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\nmodelos=['m']\n"
# clave_env que no casa con ningún patrón por defecto: solo la quita variables_protegidas() (m4).
PERFIL_B = "[proveedores.b]\ntipo='openai'\nbase_url='https://b.example/v1'\nmodelos=['m']\nclave_env='MI_PROVEEDOR'\n"


class Respuestas:
    def __init__(self, *respuestas: str) -> None:
        self.respuestas = list(respuestas)
        self.preguntas: list[str] = []

    async def prompt_async(self, texto: str) -> str:
        self.preguntas.append(texto)
        return self.respuestas.pop(0)


def lit(ruta: str) -> str:
    """Cadena literal TOML (sin escapes): vale para rutas de Windows."""
    return "'" + ruta + "'"


def toml_cli(nombre: str, script_: str, *, extra: str = "", parametros: str = "") -> str:
    return (
        f"[herramientas_cli.{nombre}]\ndescripcion='Herramienta de prueba'\n"
        f"comando=[{lit(PY)}, {lit(script_)}, '--n', '{{n}}', '{{objetivo}}']\n{extra}"
        + (
            parametros
            or (
                f"[herramientas_cli.{nombre}.parametros.objetivo]\ndescripcion='Host'\npatron='[A-Za-z0-9.:-]+'\n"
                f"[herramientas_cli.{nombre}.parametros.n]\ntipo='entero'\nminimo=1\nmaximo=1000\ndefecto=100\n"
            )
        )
    )


def toml_externo(rol: str, script_: str, *, entrada: str = "stdin", extra: str = "") -> str:
    argv = f"{lit(PY)}, {lit(script_)}" + (", '--brief', '{brief}'" if entrada == "argumento" else "")
    return f"[agentes.{rol}]\ndescripcion='Agente en Go'\nexterno=[{argv}]\nentrada='{entrada}'\n{extra}"


def params_simples(nombre: str, n: int = 1, guion: bool = False) -> str:
    """Parámetro de texto ``objetivo`` (cualquier valor) y entero ``n`` con valor por defecto."""
    return (
        f"[herramientas_cli.{nombre}.parametros.objetivo]\npatron='.+'\n" + ("guion=true\n" if guion else "")
    ) + f"[herramientas_cli.{nombre}.parametros.n]\ntipo='entero'\ndefecto={n}\n"


def externo_duerme(rol: str, programas: Path, pidf: Path, extra: str = "") -> str:
    """Agente externo que guarda su pid en ``pidf`` y se queda dormido."""
    argv = f"{lit(PY)}, {lit(str(programas / 'duerme.py'))}, {lit(str(pidf))}"
    return f"[agentes.{rol}]\ndescripcion='d'\nexterno=[{argv}]\n{extra}"


def ordenar_toml(toml: str, perfiles: str) -> str:
    """Claves de nivel superior (permitir, denegar…) antes que cualquier tabla, como exige TOML."""
    lineas = toml.splitlines(keepends=True)
    corte = next((i for i, linea in enumerate(lineas) if linea.startswith("[")), len(lineas))
    return "".join(lineas[:corte]) + perfiles + "".join(lineas[corte:])


def preparar_estado(
    tmp_path: Path,
    toml: str,
    proveedores: dict,
    *,
    permisos: str = "automatico",
    respuestas: tuple[str, ...] = (),
    confirmar=None,
):
    ruta = tmp_path / "config.toml"
    ruta.write_text(f"permisos='{permisos}'\n" + ordenar_toml(toml, PERFILES + PERFIL_B), encoding="utf-8")
    config = cargar(ruta)
    raiz = tmp_path / "proy"
    raiz.mkdir(exist_ok=True)
    salida = io.StringIO()
    consola = Console(file=salida, width=200, color_system=None)
    estado = Estado(config, consola, fabrica=lambda perfil, *_: proveedores[perfil.nombre], raiz=raiz)
    sesion = Respuestas(*respuestas)
    estado.confirmar = confirmar or confirmador_de_consola(consola, estado.redactor, sesion, estado.preparar)
    estado.elegir_modelo("a:m")
    return estado, salida, sesion


def llamada(id_: str, nombre: str, **args) -> LlamadaHerramienta:
    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def delegar(id_: str, rol: str, brief: str, **extra) -> LlamadaHerramienta:
    return llamada(id_, "delegar", rol=rol, brief=brief, **extra)


def resultados_tool(proveedor, peticion: int = -1) -> list[str]:
    return [m.contenido for m in proveedor.peticiones[peticion][0] if m.rol == "tool"]


def texto(t: str) -> list:
    return [TextoDelta(t), Fin("stop")]


@pytest.fixture
def programas(tmp_path: Path) -> Path:
    """Scripts fuera del proyecto (tmp_path/bin): el proyecto es tmp_path/proy."""
    d = tmp_path / "bin"
    d.mkdir()
    (d / "args.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    (d / "recon.py").write_text(
        "import sys\nb = sys.stdin.read()\nprint('log interno', file=sys.stderr)\nprint('INFORME: ' + b.upper())\n",
        encoding="utf-8",
    )
    (d / "recon_arg.py").write_text("import json, sys\nprint('INFORME', json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    (d / "falla.py").write_text(
        "import sys\nprint('parcial')\nprint('se rompió el escáner', file=sys.stderr)\nsys.exit(3)\n",
        encoding="utf-8",
    )
    (d / "entorno.py").write_text(
        "import os\nv = [os.environ.get(n) for n in ('PZ_F55_KEY', 'MI_PROVEEDOR', 'RECON_API_KEY')]\n"
        "print('VARS', *v)\n",
        encoding="utf-8",
    )
    (d / "duerme.py").write_text(
        "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    return d


# --- 15-23. Herramientas CLI ------------------------------------------------------------------


async def test_herramienta_cli_esquema_y_argv(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[llamada("1", "escaneo", objetivo="10.0.0.1", n=20)], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml_cli("escaneo", str(programas / "args.py")), {"a": a})
    h = estado.registro.obtener("escaneo")
    assert h is not None and h.categoria == "ejecucion" and h.origen == "cli"
    props = h.parametros["properties"]
    assert props["objetivo"]["pattern"] == "^(?!-)(?:[A-Za-z0-9.:-]+)$"  # sin guion inicial (m1)
    assert props["n"]["minimum"] == 1 and props["n"]["maximum"] == 1000
    assert h.parametros["required"] == ["objetivo"]
    assert h.parametros["additionalProperties"] is False
    resultado = await turno(estado, "escanea")
    assert resultado is not None and resultado.ok
    salida = resultados_tool(a)[0]
    assert "Código de salida: 0." in salida
    assert '["--n", "20", "10.0.0.1"]' in salida


async def test_valor_fuera_del_patron_se_rechaza_sin_preguntar(tmp_path: Path, programas: Path) -> None:
    preguntas: list = []

    async def confirmar(*args):
        preguntas.append(args)
        return True, ""

    a = ProveedorSimulado([[llamada("1", "escaneo", objetivo="10.0.0.1; rm -rf /")], texto("ok")])
    estado, _, _ = preparar_estado(
        tmp_path,
        toml_cli("escaneo", str(programas / "args.py")),
        {"a": a},
        permisos="preguntar",
        confirmar=confirmar,
    )
    await turno(estado, "escanea")
    assert preguntas == []
    assert "objetivo" in resultados_tool(a)[0] and "Código de salida" not in resultados_tool(a)[0]


async def test_metacaracteres_llegan_literales_y_defecto(tmp_path: Path, programas: Path) -> None:
    parametros = params_simples("eco", 7)
    a = ProveedorSimulado([[llamada("1", "eco", objetivo="a; b $(c) 'd' \"e\" | f")], texto("ok")])
    estado, _, _ = preparar_estado(
        tmp_path, toml_cli("eco", str(programas / "args.py"), parametros=parametros), {"a": a}
    )
    await turno(estado, "eco")
    salida = resultados_tool(a)[0]
    assert json.dumps(["--n", "7", "a; b $(c) 'd' \"e\" | f"]) in salida


async def test_valor_con_guion_inicial_se_rechaza_salvo_guion(tmp_path: Path, programas: Path) -> None:
    sin = params_simples("eco")
    a = ProveedorSimulado([[llamada("1", "eco", objetivo="--output=/etc/x")], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml_cli("eco", str(programas / "args.py"), parametros=sin), {"a": a})
    await turno(estado, "eco")
    assert "objetivo" in resultados_tool(a)[0] and "Código de salida" not in resultados_tool(a)[0]

    con = params_simples("eco", guion=True)
    b = ProveedorSimulado([[llamada("1", "eco", objetivo="-v")], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml_cli("eco", str(programas / "args.py"), parametros=con), {"a": b})
    await turno(estado, "eco")
    assert '"-v"' in resultados_tool(b)[0]


async def test_guion_se_rechaza_sin_preguntar(tmp_path: Path, programas: Path) -> None:
    # m1: se rechaza en validar, antes de la política: no se pregunta por un comando que no se ejecutaría.
    a = ProveedorSimulado([[llamada("1", "eco", objetivo="--output=/etc/x")], texto("ok")])
    estado, _, sesion = preparar_estado(
        tmp_path,
        toml_cli("eco", str(programas / "args.py"), parametros=params_simples("eco")),
        {"a": a},
        permisos="preguntar",
    )
    await turno(estado, "eco")
    assert sesion.preguntas == []
    assert "argumentos inválidos" in resultados_tool(a)[0]


async def test_entero_float_se_normaliza(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[llamada("1", "escaneo", objetivo="h", n=5.0)], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml_cli("escaneo", str(programas / "args.py")), {"a": a})
    await turno(estado, "escanea")
    assert '["--n", "5", "h"]' in resultados_tool(a)[0]


async def test_preguntar_muestra_argv_y_t_permite_exactamente_ese(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado(
        [
            [llamada("1", "escaneo", objetivo="h1")],
            [llamada("2", "escaneo", objetivo="h1")],
            [llamada("3", "escaneo", objetivo="h2")],
            texto("ok"),
        ]
    )
    estado, salida, sesion = preparar_estado(
        tmp_path,
        toml_cli("escaneo", str(programas / "args.py")),
        {"a": a},
        permisos="preguntar",
        respuestas=("t", "n"),
    )
    await turno(estado, "escanea")
    assert len(sesion.preguntas) == 2  # la segunda llamada idéntica no pregunta
    assert "$ " in salida.getvalue() and "h1" in salida.getvalue()
    r = resultados_tool(a)
    assert "Código de salida: 0." in r[0] and "Código de salida: 0." in r[1]
    assert "Código de salida" not in r[2]


async def test_solo_lectura_no_ofrece_herramientas_cli(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([texto("ok")])
    estado, _, _ = preparar_estado(
        tmp_path, toml_cli("escaneo", str(programas / "args.py")), {"a": a}, permisos="solo_lectura"
    )
    await turno(estado, "x")
    assert "escaneo" not in {h["nombre"] for h in a.peticiones[0][1]}


@pytest.mark.parametrize("donde", ["usuario", "proyecto"])
async def test_denegar_por_nombre(tmp_path: Path, programas: Path, donde: str) -> None:
    a = ProveedorSimulado([[llamada("1", "escaneo", objetivo="h")], texto("ok")])
    toml = toml_cli("escaneo", str(programas / "args.py"))
    if donde == "usuario":
        toml = "denegar=['escaneo(*)']\n" + toml
    else:
        (tmp_path / "proy" / ".panzuda").mkdir(parents=True)
        (tmp_path / "proy" / ".panzuda" / "permisos.toml").write_text("denegar=['escaneo(*)']\n", encoding="utf-8")
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a})
    await turno(estado, "x")
    assert "Denegado" in resultados_tool(a)[0]


@POSIX  # en Windows la ruta del intérprete lleva '\\' y no es un comando simple
async def test_permitir_por_comando_y_categoria(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[llamada("1", "escaneo", objetivo="h")], texto("ok")])
    toml = f"permitir=['ejecucion({PY} *)']\n" + toml_cli("escaneo", str(programas / "args.py"))
    estado, _, sesion = preparar_estado(tmp_path, toml, {"a": a}, permisos="preguntar")
    await turno(estado, "x")
    assert sesion.preguntas == []
    assert "Código de salida: 0." in resultados_tool(a)[0]


def test_trabajador_recibe_la_herramienta_y_revisor_no(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = preparar_estado(tmp_path, toml_cli("escaneo", str(programas / "args.py")), {"a": None})
    nombres = {h.nombre for h in estado.delegador.registro_base.todas()}
    assert "escaneo" in nombres
    from panzuda.subagentes import roles

    tabla = roles(estado.config)
    assert "ejecucion" in tabla["trabajador"].categorias and "ejecucion" not in tabla["revisor"].categorias


async def test_entorno_sin_claves_y_con_entorno_pasar(
    tmp_path: Path, programas: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PZ_F55_KEY", "clave-de-panzuda-no")
    monkeypatch.setenv("MI_PROVEEDOR", "clave-del-perfil-b-no")
    monkeypatch.setenv("RECON_API_KEY", "clave-propia-del-agente-123456")
    parametros = params_simples("env")
    toml = toml_cli(
        "env", str(programas / "entorno.py"), extra="entorno_pasar=['RECON_API_KEY']\n", parametros=parametros
    )
    a = ProveedorSimulado([[llamada("1", "env", objetivo="x")], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a})
    await turno(estado, "x")
    salida = resultados_tool(a)[0]
    # Ni la del patrón por defecto ni la del perfil; la de entorno_pasar llega, pero redactada (m-G, m4).
    assert "VARS None None <REDACTADO>" in salida


async def test_tiempo_agotado_herramienta_cli(tmp_path: Path, programas: Path) -> None:
    parametros = params_simples("lento")
    toml = (
        "[herramientas_cli.lento]\ndescripcion='d'\ntimeout_s=1\n"
        + f"comando=[{lit(PY)}, {lit(str(programas / 'duerme.py'))}, '{{objetivo}}', '{{n}}']\n"
        + parametros
    )
    pidf = tmp_path / "pid.txt"
    a = ProveedorSimulado([[llamada("1", "lento", objetivo=str(pidf))], texto("ok")])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a})
    await turno(estado, "x")
    assert "Tiempo agotado" in resultados_tool(a)[0]


# --- 24-36. Agentes externos -----------------------------------------------------------------


async def test_agente_externo_stdin(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "revisa el host de pruebas")], texto("fin")])
    estado, _, _ = preparar_estado(tmp_path, toml_externo("recon", str(programas / "recon.py")), {"a": a})
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok
    informe = resultados_tool(a)[0]
    assert informe.startswith("[recon · externo] ")
    assert "INFORME: REVISA EL HOST DE PRUEBAS" in informe
    assert "log interno" not in informe


async def test_agente_externo_argumento_un_solo_elemento(tmp_path: Path, programas: Path) -> None:
    brief = "analiza a; b && c $(d)"
    a = ProveedorSimulado([[delegar("1", "recon", brief)], texto("fin")])
    estado, _, _ = preparar_estado(
        tmp_path, toml_externo("recon", str(programas / "recon_arg.py"), entrada="argumento"), {"a": a}
    )
    await turno(estado, "tarea")
    assert json.dumps(["--brief", brief]) in resultados_tool(a)[0]


async def test_brief_peligroso_no_activa_denegados_por_defecto(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "explica por qué rm -rf / es peligroso")], texto("fin")])
    estado, _, _ = preparar_estado(
        tmp_path, toml_externo("recon", str(programas / "recon_arg.py"), entrada="argumento"), {"a": a}
    )
    await turno(estado, "tarea")
    assert "rm -rf /" in resultados_tool(a)[0] and "Denegado" not in resultados_tool(a)[0]


async def test_agente_externo_que_falla(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "x")], texto("sigo")])
    estado, _, _ = preparar_estado(tmp_path, toml_externo("recon", str(programas / "falla.py")), {"a": a})
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok and resultado.texto == "sigo"
    error = resultados_tool(a)[0]
    assert "3" in error and "se rompió el escáner" in error


@pytest.mark.parametrize("entrada", ["stdin", "argumento"])
async def test_agente_externo_confirmacion_vista_y_t(tmp_path: Path, programas: Path, entrada: str) -> None:
    script_ = "recon.py" if entrada == "stdin" else "recon_arg.py"
    a = ProveedorSimulado(
        [[delegar("1", "recon", "brief uno")], [delegar("2", "recon", "brief dos distinto")], texto("fin")]
    )
    estado, salida, sesion = preparar_estado(
        tmp_path,
        toml_externo("recon", str(programas / script_), entrada=entrada),
        {"a": a},
        permisos="preguntar",
        respuestas=("t",),
    )
    await turno(estado, "tarea")
    assert len(sesion.preguntas) == 1  # 't' vale para el mismo agente con otro brief
    vista = salida.getvalue()
    assert "agente_externo" in vista and "$ " in vista and "brief uno" in vista
    assert "INFORME" in resultados_tool(a)[0] and "INFORME" in resultados_tool(a)[1]


async def test_agente_externo_denegado_por_el_usuario(tmp_path: Path, programas: Path) -> None:
    pidf = tmp_path / "pid.txt"
    a = ProveedorSimulado([[delegar("1", "recon", "x")], texto("fin")])
    toml = externo_duerme("recon", programas, pidf)
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a}, permisos="preguntar", respuestas=("n no quiero",))
    await turno(estado, "tarea")
    assert not pidf.exists()
    assert "no quiero" in resultados_tool(a)[0]


@pytest.mark.parametrize("entrada", ["stdin", "argumento"])
@pytest.mark.parametrize(
    ("regla", "esperado"),
    [
        ("denegar=['agente_externo(recon)']", "Denegado"),
        ("denegar=['delegar(recon)']", "Denegado"),
        ("permitir=['agente_externo(recon)']", "INFORME"),
    ],
)
async def test_reglas_de_agente_externo(
    tmp_path: Path, programas: Path, entrada: str, regla: str, esperado: str
) -> None:
    script_ = "recon.py" if entrada == "stdin" else "recon_arg.py"
    a = ProveedorSimulado([[delegar("1", "recon", "x")], texto("fin")])
    estado, _, sesion = preparar_estado(
        tmp_path,
        regla + "\n" + toml_externo("recon", str(programas / script_), entrada=entrada),
        {"a": a},
        permisos="preguntar",
    )
    await turno(estado, "tarea")
    assert sesion.preguntas == []
    assert esperado in resultados_tool(a)[0]


async def test_regresion_f5_lectura_bloquea_delegar(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "x")], texto("fin")])
    estado, _, _ = preparar_estado(
        tmp_path, "denegar=['lectura(*)']\n" + toml_externo("recon", str(programas / "recon.py")), {"a": a}
    )
    await turno(estado, "tarea")
    assert "Denegado" in resultados_tool(a)[0]


async def test_solo_lectura_deniega_agente_externo_en_el_delegador(tmp_path: Path, programas: Path) -> None:
    pidf = tmp_path / "pid.txt"
    toml = externo_duerme("recon", programas, pidf)
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": ProveedorSimulado([])}, permisos="solo_lectura")
    with pytest.raises(ErrorHerramienta):
        await estado.delegador.ejecutar({"rol": "recon", "brief": "x"}, estado.contexto())
    assert not pidf.exists()


@POSIX
async def test_ctrl_c_mata_el_agente_externo_y_repara(tmp_path: Path, programas: Path) -> None:
    pidf = tmp_path / "pid.txt"
    toml = externo_duerme("recon", programas, pidf)
    a = ProveedorSimulado([[delegar("1", "recon", "x")]])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a})
    tarea = asyncio.create_task(
        estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones())
    )
    for _ in range(200):
        await asyncio.sleep(0.02)
        if pidf.exists() and pidf.read_text():
            break
    pid = int(pidf.read_text())
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    await asyncio.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    tools = [m for m in estado.conversacion.historial if m.rol == "tool"]
    assert [m.id_llamada for m in tools] == ["1"]


async def test_externo_y_con_modelo_en_paralelo(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "uno"), delegar("2", "revisor", "dos")], texto("fin")])
    b = ProveedorSimulado([texto("revisión hecha")])
    toml = "[agentes.revisor]\nmodelo='b:m'\n" + toml_externo("recon", str(programas / "recon.py"))
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a, "b": b})
    await turno(estado, "tarea")
    r = resultados_tool(a)
    assert "INFORME: UNO" in r[0] and "revisión hecha" in r[1]


async def test_confirmaciones_serializadas_y_ctrl_c_cancela_hermano(tmp_path: Path, programas: Path) -> None:
    pidf = tmp_path / "pid.txt"
    motivos: list[str] = []

    async def confirmar(nombre, argumentos, motivo):
        motivos.append(motivo)
        for _ in range(5):
            await asyncio.sleep(0)
        raise asyncio.CancelledError

    toml = externo_duerme("recon", programas, pidf) + externo_duerme("otro", programas, pidf)
    a = ProveedorSimulado([[delegar("1", "recon", "uno"), delegar("2", "otro", "dos")]])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a}, permisos="preguntar", confirmar=confirmar)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "t", None, estado.opciones()), 10
        )
    assert len(motivos) == 1 and motivos[0].startswith("[")
    assert not pidf.exists()
    assert estado.delegador._cancelando is False


async def test_confirmaciones_de_agentes_externos_no_se_solapan(tmp_path: Path, programas: Path) -> None:
    activas = 0
    maximo = 0

    async def confirmar(nombre, argumentos, motivo):
        nonlocal activas, maximo
        activas += 1
        maximo = max(maximo, activas)
        for _ in range(10):
            await asyncio.sleep(0)
        activas -= 1
        return True, ""

    toml = toml_externo("recon", str(programas / "recon.py")) + toml_externo("otro", str(programas / "recon.py"))
    a = ProveedorSimulado([[delegar("1", "recon", "uno"), delegar("2", "otro", "dos")], texto("fin")])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a}, permisos="preguntar", confirmar=confirmar)
    await turno(estado, "tarea")
    assert maximo == 1
    r = resultados_tool(a)
    assert "INFORME: UNO" in r[0] and "INFORME: DOS" in r[1]


async def test_vista_previa_muestra_la_ruta_que_se_ejecuta(tmp_path: Path, programas: Path) -> None:
    # m2: durante la confirmación, Estado.preparar devuelve la herramienta ya preparada (misma ruta).
    vistas: list[str] = []
    estado_ref: list = []

    async def confirmar(nombre, argumentos, motivo):
        vista, _ = estado_ref[0].preparar(nombre, argumentos)
        vistas.append(vista)
        return True, ""

    a = ProveedorSimulado([[delegar("1", "recon", "hola")], texto("fin")])
    estado, _, _ = preparar_estado(
        tmp_path,
        toml_externo("recon", str(programas / "recon.py")),
        {"a": a},
        permisos="preguntar",
        confirmar=confirmar,
    )
    estado_ref.append(estado)
    preparada = []
    original = estado.delegador._construir_externa
    estado.delegador._construir_externa = lambda *args: preparada.append(args) or original(*args)
    await turno(estado, "tarea")
    assert len(preparada) == 1  # no se construye otra herramienta para la vista previa
    assert f"programa: {PY}" in vistas[0] and "brief (stdin): hola" in vistas[0]


async def test_tiempo_agotado_y_entorno_de_agente_externo(
    tmp_path: Path, programas: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PZ_F55_KEY", "de-panzuda")
    monkeypatch.setenv("MI_PROVEEDOR", "del-perfil-b")
    monkeypatch.setenv("RECON_API_KEY", "propia-del-agente-abcdef")
    pidf = tmp_path / "pid.txt"
    toml = toml_externo("env", str(programas / "entorno.py"), extra="entorno_pasar=['RECON_API_KEY']\n") + (
        externo_duerme("lento", programas, pidf, "timeout_s=1\n")
    )
    a = ProveedorSimulado([[delegar("1", "env", "x")], [delegar("2", "lento", "y")], texto("fin")])
    estado, _, _ = preparar_estado(tmp_path, toml, {"a": a})
    await turno(estado, "tarea")
    r = resultados_tool(a)
    assert "VARS None None <REDACTADO>" in r[0]
    assert "agotado" in r[1].lower()


async def test_modelo_con_rol_externo_es_error(tmp_path: Path, programas: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "recon", "x", modelo="a:m")], texto("fin")])
    estado, _, _ = preparar_estado(tmp_path, toml_externo("recon", str(programas / "recon.py")), {"a": a})
    await turno(estado, "tarea")
    assert "externo" in resultados_tool(a)[0] and "INFORME" not in resultados_tool(a)[0]


async def test_rol_externo_no_necesita_modelo_activo(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = preparar_estado(tmp_path, toml_externo("recon", str(programas / "recon.py")), {"a": None})
    estado.perfil = estado.modelo = None
    salida = await estado.delegador.ejecutar({"rol": "recon", "brief": "hola"}, estado.contexto())
    assert "INFORME: HOLA" in salida


async def test_brief_demasiado_largo_en_modo_argumento(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = preparar_estado(
        tmp_path, toml_externo("recon", str(programas / "recon_arg.py"), entrada="argumento"), {"a": None}
    )
    with pytest.raises(ErrorHerramienta, match="stdin"):
        await estado.delegador.ejecutar({"rol": "recon", "brief": "x" * 30_001}, estado.contexto())


# --- 37. Config --------------------------------------------------------------------------


def cargar_toml(tmp_path: Path, toml: str):
    ruta = tmp_path / "config.toml"
    ruta.write_text(ordenar_toml(toml, PERFILES), encoding="utf-8")
    return cargar(ruta)


def test_config_valida(tmp_path: Path) -> None:
    config = cargar_toml(
        tmp_path,
        toml_cli("escaneo", "/opt/x.py") + toml_externo("recon", "/opt/r.py"),
    )
    assert "escaneo" in config.herramientas_cli
    assert config.agentes["recon"]["externo"][1] == "/opt/r.py"


X = "[herramientas_cli.x]\ndescripcion='d'\n"
R = "[agentes.recon]\ndescripcion='d'\n"
H = "[herramientas_cli.x.parametros.h]\n"
_MALOS = [
    X + "comando=['nmap']\nsabor=1\n",
    "[herramientas_cli.leer_archivo]\ndescripcion='d'\ncomando=['nmap']\n",
    "[herramientas_cli.agente_externo]\ndescripcion='d'\ncomando=['nmap']\n",
    "[herramientas_cli.ejecucion]\ndescripcion='d'\ncomando=['nmap']\n",
    "[herramientas_cli.Mal]\ndescripcion='d'\ncomando=['nmap']\n",
    "[herramientas_cli.x]\ncomando=['nmap']\n",
    X + "comando=[]\n",
    X + "comando=['nmap', '{h}']\n",
    X + "comando=['nmap', '{h}']\n" + H + "descripcion='h'\n",
    X + "comando=['nmap']\n" + H + "patron='.+'\n",
    X + "comando=['{h}']\n" + H + "patron='.+'\n",
    X + "comando=['nmap', '{h}']\n" + H + "patron='('\n",
    X + "comando=['nmap', '{h}']\n" + H + "tipo='entero'\nminimo=5\ndefecto=1\n",
    X + "comando=['nmap', '{h}']\n" + H + "patron='[a-z]+'\ndefecto='-x'\n",
    X + "comando=['nmap', '{h}']\n" + H + "tipo='lista'\n",
    X + "comando=['nmap']\ntimeout_s=0\n",
    X + "comando=['nmap']\ntimeout_s=3601\n",
    X + "comando=['C:/a/x.bat']\n",
    X + "comando=['./x']\n",
    X + "comando=['nmap', '{0}']\n",
    X + "comando=['nmap']\nentorno_pasar=['OPENAI_API_KEY']\n",
    X + "comando=['nmap']\nentorno_pasar=['openai_api_key']\n",
    X + "comando=['nmap']\nentorno_pasar=['RECON_*']\n",
    R + "externo=['/opt/r']\nprompt='p'\n",
    R + "externo=['/opt/r']\nmodelo='a:m'\n",
    R + "externo=['/opt/r']\nmax_pasos=3\n",
    "[agentes.recon]\nexterno=['/opt/r']\n",
    "[agentes.revisor]\nexterno=['/opt/r']\n",
    R + "externo=['/opt/r']\nentrada='argumento'\n",
    R + "externo=['/opt/r', '{brief}', '{brief}']\nentrada='argumento'\n",
    R + "externo=['/opt/r', '{brief}']\n",
    R + "externo=['/opt/r', '{otro}']\nentrada='argumento'\n",
    R + "externo=['/opt/r']\nentrada='archivo'\n",
    R + "externo=['/opt/r']\ntimeout_s=0\n",
    R + "externo=[]\n",
]
# '/opt/r' es solo un marcador: se usa el intérprete real para que la ruta sea válida en cada plataforma.
MALOS = [m.replace("'/opt/r'", lit(PY)) for m in _MALOS]


@pytest.mark.parametrize("malo", MALOS)
def test_config_invalida(tmp_path: Path, malo: str) -> None:
    perfiles_con_clave = PERFILES.replace("modelos=['m']\n", "modelos=['m']\nclave_env='OPENAI_API_KEY'\n")
    ruta = tmp_path / "config.toml"
    ruta.write_text(perfiles_con_clave + malo, encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar(ruta)


def test_regla_sobre_herramienta_cli_se_admite(tmp_path: Path) -> None:
    config = cargar_toml(tmp_path, "denegar=['escaneo(*)']\n" + toml_cli("escaneo", "/opt/x.py"))
    assert config.denegar == ["escaneo(*)"]
    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, "denegar=['inexistente(*)']\n")


# --- 38. Comandos ------------------------------------------------------------------------


async def test_tools_y_agentes_muestran_cli_y_externo(tmp_path: Path, programas: Path) -> None:
    toml = toml_cli("escaneo", str(programas / "args.py")) + toml_externo("recon", str(programas / "recon.py"))
    estado, salida, _ = preparar_estado(tmp_path, toml, {"a": None})
    await comando(estado, "/tools")
    await comando(estado, "/agentes")
    texto_ = salida.getvalue()
    assert "escaneo" in texto_ and "(ejecucion, cli)" in texto_
    assert "recon" in texto_ and "externo" in texto_


# --- Decodificación de la salida (CI de Windows, PR #8) -----------------------------------------


def test_salida_no_utf8_usa_la_codificacion_local() -> None:
    # En Windows, un programa de Python escribe en un tubo con la codificación local (cp1252).
    from panzuda.herramientas.ejecucion import decodificar

    assert decodificar("se rompió el escáner".encode("cp1252"), "cp1252") == "se rompió el escáner"


def test_salida_utf8_no_cambia_y_los_bordes_cortados_no_activan_la_alternativa() -> None:
    from panzuda.herramientas.ejecucion import decodificar

    assert decodificar("rompió".encode(), "cp1252") == "rompió"
    # Cabeza y cola de una salida recortada pueden cortar un carácter por la mitad: sigue siendo UTF-8.
    cortado = "ñandú".encode()
    assert decodificar(cortado[1:], "cp1252") == "\ufffdandú"
    assert decodificar(cortado[:-1], "cp1252") == "ñand\ufffd"
    assert decodificar(b"a\xffb", "no-existe") == "a\ufffdb"  # sin alternativa válida, se reemplaza


def test_texto_cp1252_sin_bordes_cortados_no_se_toma_por_utf8() -> None:
    # Sin recorte no hay caracteres cortados: un 0xE9 final o un 0xA1 inicial no son UTF-8.
    from panzuda.herramientas.ejecucion import decodificar

    assert decodificar("café".encode("cp1252"), "cp1252") == "café"
    assert decodificar("¡Hola!".encode("cp1252"), "cp1252") == "¡Hola!"


def test_salida_utf8_con_un_byte_invalido_no_se_convierte_en_mojibake() -> None:
    from panzuda.herramientas.ejecucion import decodificar

    mezcla = "acción válida\n".encode() + b"\xff\n"
    assert decodificar(mezcla, "cp1252") == "acción válida\n\ufffd\n"


def test_salida_recortada_usa_la_codificacion_local(monkeypatch: pytest.MonkeyPatch) -> None:
    import locale

    from panzuda.herramientas import ejecucion

    monkeypatch.setattr(locale, "getpreferredencoding", lambda _=True: "cp1252")
    s = ejecucion._Salida()
    s.agregar("rompió\n".encode("cp1252"))
    assert s.texto() == "rompió\n"

    # Recorte: la cabeza termina a mitad de "ñ" y la cola empieza a mitad de "ü". Ambos siguen siendo UTF-8.
    s = ejecucion._Salida()
    s.agregar(b"a" * (ejecucion.CABEZA - 1) + "ñ".encode() + b"y" * 10 + "ü".encode() + b"x" * (ejecucion.COLA - 1))
    cabeza, aviso, cola = s.texto().split("\n")[0], s.omitidos, s.texto().split("\n")[-1]
    assert aviso > 0
    assert cabeza == "a" * (ejecucion.CABEZA - 1) + "\ufffd"
    assert cola == "\ufffd" + "x" * (ejecucion.COLA - 1)
