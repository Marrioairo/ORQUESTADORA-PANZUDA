"""F5.6: cliente MCP por stdio (spec F5.6 §4).

Las pruebas se escribieron antes que el código (TDD). El servidor es ``tests/programas/mcp_falso.py``,
lanzado con el intérprete por ruta absoluta (``sys.executable``), fuera de la raíz confinada.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from panzuda.herramientas import Contexto, ErrorHerramienta
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mcp import ClienteMcp, DeclaracionMcp

PY = sys.executable
FALSO = str(Path(__file__).parent / "programas" / "mcp_falso.py")


def ctx(raiz: Path, **kw) -> Contexto:
    return Contexto(Confinamiento(raiz), **kw)


@pytest.fixture
def proy(tmp_path: Path) -> Path:
    d = tmp_path / "proy"
    d.mkdir()
    return d


def decl(modo: str = "normal", registro: Path | None = None, **kw) -> DeclaracionMcp:
    comando = [PY, FALSO, modo] + ([str(registro)] if registro else [])
    return DeclaracionMcp(nombre=kw.pop("nombre", "x"), comando=comando, **kw)


def recibidos(registro: Path) -> list[dict]:
    if not registro.exists():
        return []
    return [json.loads(linea) for linea in registro.read_text(encoding="utf-8").splitlines() if linea.strip()]


def vivo(pid: int) -> bool:
    if sys.platform == "win32":
        import subprocess

        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # Un zombi (ya muerto, sin recoger) cuenta como muerto.
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


async def esperar_muerte(pid: int, s: float = 10) -> bool:
    fin = time.monotonic() + s
    while time.monotonic() < fin:
        if not vivo(pid):
            return True
        await asyncio.sleep(0.05)
    return False


# --- Handshake y lista ----------------------------------------------------------------------


async def test_handshake_y_lista_paginada(proy: Path, tmp_path: Path) -> None:
    reg = tmp_path / "reg.jsonl"
    c = ClienteMcp(decl("normal", reg))
    try:
        remotas = await c.iniciar(ctx(proy))
        assert [h["name"] for h in remotas] == ["eco", "suma", "duerme", "entorno", "cwd"]
        assert c.estado == "conectado"
        metodos = [m.get("method") for m in recibidos(reg)]
        assert metodos[0] == "initialize"
        assert metodos[1] == "notifications/initialized"
        assert metodos[2:] == ["tools/list"] * 5
        init = recibidos(reg)[0]
        assert init["jsonrpc"] == "2.0"
        assert init["params"]["protocolVersion"] == "2025-06-18"
        assert init["params"]["capabilities"] == {}
        assert init["params"]["clientInfo"]["name"] == "panzuda"
        assert "id" not in recibidos(reg)[1]
    finally:
        await c.cerrar()


async def test_version_desconocida_se_rechaza_y_mata_el_proceso(proy: Path) -> None:
    c = ClienteMcp(decl("version_mala"))
    with pytest.raises(ErrorHerramienta, match="1999-01-01"):
        await c.iniciar(ctx(proy))
    assert c.pid is not None and await esperar_muerte(c.pid)


async def test_arranque_que_no_responde_agota_el_tiempo(proy: Path) -> None:
    c = ClienteMcp(decl("sin_respuesta_init", arranque_s=1))
    t0 = time.monotonic()
    with pytest.raises(ErrorHerramienta, match="tiempo"):
        await c.iniciar(ctx(proy))
    assert time.monotonic() - t0 < 8
    assert c.pid is not None and await esperar_muerte(c.pid)


async def test_arranque_cancelado_mata_el_proceso(proy: Path) -> None:
    c = ClienteMcp(decl("sin_respuesta_init"))
    tarea = asyncio.ensure_future(c.iniciar(ctx(proy)))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if c.pid is not None:
            break
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert c.pid is not None and await esperar_muerte(c.pid)


async def test_error_en_la_lista_mata_el_proceso(proy: Path) -> None:
    c = ClienteMcp(decl("error_lista"))
    with pytest.raises(ErrorHerramienta, match="lista rota"):
        await c.iniciar(ctx(proy))
    assert c.pid is not None and await esperar_muerte(c.pid)


async def test_sin_capacidad_de_herramientas(proy: Path) -> None:
    c = ClienteMcp(decl("sin_tools"))
    try:
        assert await c.iniciar(ctx(proy)) == []
        assert any("herramientas" in a for a in c.avisos)
    finally:
        await c.cerrar()


async def test_cursor_repetido_corta_con_aviso(proy: Path) -> None:
    c = ClienteMcp(decl("cursor_repetido"))
    try:
        remotas = await c.iniciar(ctx(proy))
        assert [h["name"] for h in remotas] == ["eco", "eco"]  # se queda con lo leído; el duplicado se omite después
        assert any("cursor" in a for a in c.avisos)
    finally:
        await c.cerrar()


async def test_mas_de_100_herramientas_se_cortan(proy: Path) -> None:
    c = ClienteMcp(decl("muchas"))
    try:
        remotas = await c.iniciar(ctx(proy))
        assert len(remotas) == 100
        assert any("100" in a for a in c.avisos)
    finally:
        await c.cerrar()


async def test_argumento_fijo_dentro_del_proyecto_se_rechaza(proy: Path) -> None:
    dentro = proy / "servidor.py"
    dentro.write_text(Path(FALSO).read_text(encoding="utf-8"), encoding="utf-8")
    c = ClienteMcp(DeclaracionMcp(nombre="x", comando=[PY, str(dentro), "normal"]))
    with pytest.raises(ErrorHerramienta, match="proyecto"):
        await c.iniciar(ctx(proy))
    assert c.pid is None  # ni siquiera se lanza


# --- Llamadas ------------------------------------------------------------------------------


async def test_llamada_y_resultado(proy: Path) -> None:
    c = ClienteMcp(decl())
    try:
        await c.iniciar(ctx(proy))
        r = await c.llamar("suma", {"a": 2, "b": 3})
        assert r["content"][0]["text"] == "5"
    finally:
        await c.cerrar()


async def test_llamadas_concurrentes_casadas_por_id(proy: Path) -> None:
    # "inverso": el servidor retiene la primera llamada a eco y la responde después de la siguiente.
    c = ClienteMcp(decl("inverso"))
    try:
        await c.iniciar(ctx(proy))
        eco = asyncio.ensure_future(c.llamar("eco", {"texto": "uno"}))
        await asyncio.sleep(0.2)
        suma = asyncio.ensure_future(c.llamar("suma", {"a": 1, "b": 1}))
        r_eco, r_suma = await asyncio.gather(eco, suma)
        assert r_eco["content"][0]["text"] == "eco: uno"
        assert r_suma["content"][0]["text"] == "2"
    finally:
        await c.cerrar()


async def test_respuesta_en_lote(proy: Path) -> None:
    c = ClienteMcp(decl("lote"))
    try:
        await c.iniciar(ctx(proy))
        r = await c.llamar("eco", {"texto": "hola"}, timeout_s=10)
        assert r["content"][0]["text"] == "eco: hola"
    finally:
        await c.cerrar()


async def test_error_rpc_es_error_de_herramienta(proy: Path) -> None:
    c = ClienteMcp(decl("error_rpc"))
    try:
        await c.iniciar(ctx(proy))
        with pytest.raises(ErrorHerramienta, match="-32602.*argumentos malos"):
            await c.llamar("eco", {"texto": "a"})
    finally:
        await c.cerrar()


async def test_ping_respondido_y_sampling_rechazado(proy: Path, tmp_path: Path) -> None:
    reg = tmp_path / "reg.jsonl"
    c = ClienteMcp(decl("pide_sampling", reg))
    try:
        await c.iniciar(ctx(proy))
        await c.llamar("suma", {"a": 1, "b": 2})
        respuestas = {m["id"]: m for m in recibidos(reg) if "method" not in m}
        assert respuestas["p1"]["result"] == {}
        assert respuestas["s1"]["error"]["code"] == -32601
    finally:
        await c.cerrar()


async def test_lineas_no_json_se_ignoran_y_se_anotan(proy: Path) -> None:
    c = ClienteMcp(decl("no_json_en_stdout"))
    try:
        await c.iniciar(ctx(proy))
        assert (await c.llamar("suma", {"a": 1, "b": 1}))["content"][0]["text"] == "2"
        assert "esto no es JSON" in c.errores
    finally:
        await c.cerrar()


async def test_id_nulo_se_anota(proy: Path) -> None:
    c = ClienteMcp(decl("id_nulo"))
    try:
        await c.iniciar(ctx(proy))
        assert "parse error" in c.errores
    finally:
        await c.cerrar()


async def test_linea_mayor_que_el_limite_tumba_el_servidor(proy: Path) -> None:
    c = ClienteMcp(decl("linea_enorme"), limite_linea=100_000)
    with pytest.raises(ErrorHerramienta, match="(?i)l[ií]nea|cerr|ca[ií]d"):
        await c.iniciar(ctx(proy))
    assert c.pid is not None and await esperar_muerte(c.pid)


async def test_servidor_que_muere_en_la_llamada(proy: Path) -> None:
    c = ClienteMcp(decl("cae_en_llamada"))
    try:
        await c.iniciar(ctx(proy))
        with pytest.raises(ErrorHerramienta, match="me caigo"):
            await c.llamar("eco", {"texto": "a"}, timeout_s=10)
        assert c.estado.startswith("caido")
        with pytest.raises(ErrorHerramienta):
            await c.llamar("eco", {"texto": "b"}, timeout_s=10)  # falla de inmediato
    finally:
        await c.cerrar()


async def test_timeout_envia_cancelacion_y_el_servidor_sigue(proy: Path, tmp_path: Path) -> None:
    reg = tmp_path / "reg.jsonl"
    c = ClienteMcp(decl("lento", reg))
    try:
        await c.iniciar(ctx(proy))
        with pytest.raises(ErrorHerramienta, match="tiempo"):
            await c.llamar("duerme", {"s": 30}, timeout_s=1)
        r = await c.llamar("suma", {"a": 4, "b": 4})
        assert r["content"][0]["text"] == "8"
        llamada = next(m for m in recibidos(reg) if m.get("method") == "tools/call")
        canceladas = [m for m in recibidos(reg) if m.get("method") == "notifications/cancelled"]
        assert canceladas and canceladas[0]["params"]["requestId"] == llamada["id"]
        assert not c._pendientes  # noqa: SLF001 - el futuro se retira siempre
    finally:
        await c.cerrar()


async def test_cancelacion_envia_notificacion_y_propaga(proy: Path, tmp_path: Path) -> None:
    reg = tmp_path / "reg.jsonl"
    c = ClienteMcp(decl("lento", reg))
    try:
        await c.iniciar(ctx(proy))
        tarea = asyncio.ensure_future(c.llamar("duerme", {"s": 30}))
        await asyncio.sleep(0.3)
        tarea.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarea
        await c.llamar("suma", {"a": 0, "b": 0})  # sincroniza: el servidor ya leyó la notificación
        assert any(m.get("method") == "notifications/cancelled" for m in recibidos(reg))
        assert not c._pendientes  # noqa: SLF001
    finally:
        await c.cerrar()


async def test_argumentos_con_surrogate_suelto_no_rompen(proy: Path) -> None:
    c = ClienteMcp(decl())
    try:
        await c.iniciar(ctx(proy))
        r = await c.llamar("eco", {"texto": "a\ud800b ñ"})
        assert r["content"][0]["text"].startswith("eco: a")
    finally:
        await c.cerrar()


async def test_argumentos_de_mas_de_1_mib_se_rechazan(proy: Path) -> None:
    c = ClienteMcp(decl())
    try:
        await c.iniciar(ctx(proy))
        with pytest.raises(ErrorHerramienta, match="MiB"):
            await c.llamar("eco", {"texto": "x" * (1024 * 1024 + 10)})
    finally:
        await c.cerrar()


async def test_stderr_abundante_no_bloquea_y_se_guarda_la_cola(proy: Path) -> None:
    c = ClienteMcp(decl("stderr_ruidoso"))
    try:
        await c.iniciar(ctx(proy))
        await c.llamar("suma", {"a": 1, "b": 1})
        assert "ULTIMA_LINEA_STDERR" in c.errores
        assert len(c.errores) <= 4096
    finally:
        await c.cerrar()


# --- Cierre y entorno -------------------------------------------------------------------


async def test_cierre_termina_el_proceso_y_es_idempotente(proy: Path) -> None:
    c = ClienteMcp(decl())
    await c.iniciar(ctx(proy))
    pid = c.pid
    assert pid is not None and vivo(pid)
    await c.cerrar()
    await c.cerrar()
    assert await esperar_muerte(pid)


async def test_servidor_que_ignora_el_cierre_se_mata(proy: Path) -> None:
    c = ClienteMcp(decl("ignora_cierre"))
    await c.iniciar(ctx(proy))
    pid = c.pid
    assert pid is not None
    t0 = time.monotonic()
    await c.cerrar()
    assert time.monotonic() - t0 < 8
    assert await esperar_muerte(pid)


async def test_entorno_filtrado_y_entorno_pasar(proy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F56_TOKEN", "secreto1")
    monkeypatch.setenv("BURP_API_KEY", "secreto2")
    monkeypatch.setenv("PZ_F56_NORMAL", "visible")
    c = ClienteMcp(decl(entorno_pasar=("BURP_API_KEY",)))
    try:
        await c.iniciar(ctx(proy))
        r = await c.llamar("entorno", {"nombres": ["PZ_F56_TOKEN", "BURP_API_KEY", "PZ_F56_NORMAL"]})
        assert json.loads(r["content"][0]["text"]) == {
            "PZ_F56_TOKEN": None,
            "BURP_API_KEY": "secreto2",
            "PZ_F56_NORMAL": "visible",
        }
    finally:
        await c.cerrar()


async def test_programa_inexistente_da_error_claro(proy: Path) -> None:
    c = ClienteMcp(DeclaracionMcp(nombre="x", comando=["no_existe_panzuda_mcp"]))
    with pytest.raises(ErrorHerramienta, match="no_existe_panzuda_mcp"):
        await c.iniciar(ctx(proy))
    assert c.estado.startswith("caido")


async def test_cwd_fuera_del_proyecto(proy: Path) -> None:
    c = ClienteMcp(decl())
    try:
        await c.iniciar(ctx(proy))
        cwd = Path((await c.llamar("cwd", {}))["content"][0]["text"]).resolve()
        assert cwd == Path(PY).resolve().parent or cwd == Path(PY).parent.resolve()
        assert not cwd.is_relative_to(proy.resolve())
    finally:
        await c.cerrar()


async def test_cwd_con_directorio(proy: Path, tmp_path: Path) -> None:
    d = tmp_path / "trabajo"
    d.mkdir()
    c = ClienteMcp(decl(directorio=str(d)))
    try:
        await c.iniciar(ctx(proy))
        assert Path((await c.llamar("cwd", {}))["content"][0]["text"]).resolve() == d.resolve()
    finally:
        await c.cerrar()


async def test_directorio_dentro_del_proyecto_se_rechaza(proy: Path) -> None:
    c = ClienteMcp(decl(directorio=str(proy)))
    with pytest.raises(ErrorHerramienta, match="proyecto"):
        await c.iniciar(ctx(proy))
    assert c.pid is None


SIMBOLICOS = pytest.mark.skipif(sys.platform == "win32", reason="enlaces simbólicos sin privilegios")


@SIMBOLICOS
def test_programa_enlazado_desde_el_proyecto_se_salta_en_el_path(proy: Path, tmp_path: Path) -> None:
    # Un venv del proyecto activado: proy/.venv/bin/python -> intérprete de fuera.
    from panzuda.herramientas.cli import resolver_programa

    bin_proy = proy / ".venv" / "bin"
    bin_proy.mkdir(parents=True)
    (bin_proy / "pyfalso").symlink_to(Path(PY).resolve())
    fuera = tmp_path / "fuera"
    fuera.mkdir()
    (fuera / "pyfalso").symlink_to(Path(PY).resolve())
    r = resolver_programa("pyfalso", path=f"{bin_proy}:{fuera}", raiz=proy, windows=False)
    assert r == str(fuera / "pyfalso")
    with pytest.raises(ErrorHerramienta, match="dentro"):
        resolver_programa("pyfalso", path=str(bin_proy), raiz=proy, windows=False)


@SIMBOLICOS
def test_programa_absoluto_enlazado_desde_el_proyecto_se_rechaza(proy: Path) -> None:
    from panzuda.herramientas.cli import resolver_programa

    (proy / "py").symlink_to(Path(PY).resolve())
    with pytest.raises(ErrorHerramienta, match="dentro"):
        resolver_programa(str(proy / "py"), path="", raiz=proy, windows=False)


@SIMBOLICOS
async def test_directorio_enlazado_hacia_el_proyecto_se_rechaza(proy: Path, tmp_path: Path) -> None:
    enlace = tmp_path / "enlace"
    enlace.symlink_to(proy)
    c = ClienteMcp(decl(directorio=str(enlace)))
    with pytest.raises(ErrorHerramienta, match="proyecto"):
        await c.iniciar(ctx(proy))
    assert c.pid is None


async def test_opcion_con_ruta_del_proyecto_se_rechaza(proy: Path) -> None:
    c = ClienteMcp(DeclaracionMcp(nombre="x", comando=[PY, FALSO, "normal", f"--config={proy / 'no_existe.toml'}"]))
    with pytest.raises(ErrorHerramienta, match="proyecto"):
        await c.iniciar(ctx(proy))
    assert c.pid is None


# --- Herramientas (§2.3) ------------------------------------------------------------------


def remota(nombre: str, **kw) -> dict:
    return {"name": nombre, "inputSchema": kw.pop("inputSchema", {"type": "object"}), **kw}


def test_herramientas_nombre_descripcion_y_esquema() -> None:
    from panzuda.mcp import herramientas_mcp

    d = decl()
    remotas = [
        remota("eco", description="Hola\x1b[31m rojo\x07\nlinea", inputSchema={"type": "object", "properties": {}}),
        remota("con espacio"),
        remota("a.b"),
        remota("t" * 70),
        remota("esquema_malo", inputSchema={"type": "string"}),
        remota("grande", inputSchema={"type": "object", "description": "z" * 20_000}),
        remota(
            "anidada",
            inputSchema={
                "type": "object",
                "properties": {"q": {"type": "string", "description": "ojo\x1b[2Jaqui\x07"}},
            },
        ),
        remota("larga", description="d" * 5000),
        remota("choca"),
    ]
    hs, avisos = herramientas_mcp(d, ClienteMcp(d), remotas, {"x__choca"})
    por_nombre = {h.nombre: h for h in hs}
    assert set(por_nombre) == {"x__eco", "x__esquema_malo", "x__anidada", "x__larga"}
    eco = por_nombre["x__eco"]
    assert eco.descripcion.startswith("[MCP x] ")
    assert "\x1b" not in eco.descripcion and "\x07" not in eco.descripcion and "\n" in eco.descripcion
    assert eco.origen == "mcp" and eco.grupo == "x" and eco.categoria == "ejecucion"
    assert eco.objetivo({}) == "eco"
    assert por_nombre["x__esquema_malo"].parametros == {"type": "object", "properties": {}}
    assert por_nombre["x__anidada"].parametros["properties"]["q"]["description"] == "ojo[2Jaqui"
    assert len(por_nombre["x__larga"].descripcion) <= len("[MCP x] ") + 1024
    texto_avisos = "\n".join(avisos)
    for omitida in ("con espacio", "a.b", "t" * 10, "grande", "choca", "esquema_malo"):
        assert omitida in texto_avisos


def test_incluir_excluir_y_lectura() -> None:
    from panzuda.mcp import herramientas_mcp

    d = decl(incluir=("get_*", "set_*", "eco"), excluir=("set_*",), lectura=frozenset({"get_historial"}))
    remotas = [remota(n) for n in ("get_historial", "get_otro", "set_config", "eco", "suma")]
    hs, _ = herramientas_mcp(d, ClienteMcp(d), remotas, set())
    categorias = {h.nombre: h.categoria for h in hs}
    assert categorias == {"x__get_historial": "lectura", "x__get_otro": "ejecucion", "x__eco": "ejecucion"}


def test_texto_del_resultado() -> None:
    from panzuda.mcp import texto_resultado

    r = texto_resultado(
        {
            "content": [
                {"type": "text", "text": "uno"},
                {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
                {"type": "resource", "resource": {"uri": "file:///a.txt", "text": "texto del recurso"}},
                {"type": "resource", "resource": {"uri": "file:///b.bin", "blob": "AAAA"}},
                {"type": "resource_link", "uri": "file:///c.txt", "name": "c"},
                {"type": "raro"},
            ]
        }
    )
    assert r.split("\n") == [
        "uno",
        "[imagen omitida: image/png]",
        "[audio omitido: audio/wav]",
        "texto del recurso",
        "[recurso: file:///b.bin]",
        "[enlace a recurso: file:///c.txt]",
        "[contenido raro omitido]",
    ]
    assert texto_resultado({"content": [], "structuredContent": {"total": 3}}) == '{"total": 3}'
    with pytest.raises(ErrorHerramienta, match="Error de la herramienta MCP: fallo"):
        texto_resultado({"content": [{"type": "text", "text": "fallo"}], "isError": True})


def test_resultado_largo_se_recorta_por_caracteres() -> None:
    from panzuda.herramientas.ejecucion import CABEZA, COLA
    from panzuda.mcp import texto_resultado

    texto_ = "ñ" * (CABEZA + COLA + 500)
    r = texto_resultado({"content": [{"type": "text", "text": texto_}]})
    assert "omitidos 500 caracteres" in r
    assert r.startswith("ñ" * CABEZA) and r.endswith("ñ" * COLA)


def test_registro_quitar_grupo() -> None:
    from panzuda.herramientas import Registro, registro_completo
    from panzuda.mcp import herramientas_mcp

    d = decl()
    hs, _ = herramientas_mcp(d, ClienteMcp(d), [remota("eco"), remota("suma")], set())
    registro = registro_completo()
    antes = {h.nombre for h in registro.todas()}
    for h in hs:
        registro.agregar(h)
    registro.quitar_grupo("x")
    assert {h.nombre for h in registro.todas()} == antes
    assert isinstance(registro, Registro)


# --- Configuración (§2.1) ------------------------------------------------------------------


def cargar_toml(tmp_path: Path, texto_: str):
    from test_f55_cli import PERFILES, ordenar_toml

    from panzuda.config import cargar

    ruta = tmp_path / "config.toml"
    ruta.write_text(ordenar_toml(texto_, PERFILES), encoding="utf-8")
    return cargar(ruta)


def lit(ruta: str) -> str:
    return "'" + ruta + "'"


def toml_mcp(nombre: str = "x", modo: str = "normal", extra: str = "") -> str:
    return f"[mcp.{nombre}]\ncomando=[{lit(PY)}, {lit(FALSO)}, '{modo}']\n{extra}"


def test_config_mcp_valida(tmp_path: Path) -> None:
    config = cargar_toml(
        tmp_path,
        "permitir=['x(eco)']\ndenegar=['x(set_*)']\n"
        + toml_mcp(
            extra="timeout_s=30\narranque_s=5\nauto=false\nentorno_pasar=['BURP_KEY']\nlectura=['eco']\n"
            "incluir=['*']\nexcluir=['set_*']\n"
        ),
    )
    d = config.mcp["x"]
    assert d.timeout_s == 30 and d.arranque_s == 5 and d.auto is False
    assert d.entorno_pasar == ("BURP_KEY",) and d.lectura == frozenset({"eco"}) and d.excluir == ("set_*",)


@pytest.mark.parametrize(
    "texto_",
    [
        "[mcp.con_guion]\ncomando=['python']\n",
        "[mcp.lectura]\ncomando=['python']\n",
        "[mcp.Mayus]\ncomando=['python']\n",
        "[mcp.x]\ncomando=[]\n",
        "[mcp.x]\ncomando=['x.bat']\n",
        "[mcp.x]\ncomando=['bin/x']\n",
        "[mcp.x]\ncomando=['python', '{a}']\n",
        "[mcp.x]\ncomando=['python']\ntimeout_s=0\n",
        "[mcp.x]\ncomando=['python']\narranque_s=121\n",
        "[mcp.x]\ncomando=['python']\nauto='si'\n",
        "[mcp.x]\ncomando=['python']\notra=1\n",
        "[mcp.x]\ncomando=['python']\nlectura='eco'\n",
        "[mcp.x]\ncomando=['python']\nincluir=[1]\n",
        "[mcp.x]\ncomando=['python']\nexcluir='a'\n",
        "[mcp.x]\ncomando=['python']\ndirectorio='relativo'\n",
        "[mcp.x]\ncomando=['python']\nentorno_pasar=['MI_PROVEEDOR']\n",
        "mcp=1\n",
    ],
)
def test_config_mcp_invalida(tmp_path: Path, texto_: str) -> None:
    from test_f55_cli import PERFIL_B

    from panzuda.config import ErrorConfig

    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, texto_ + PERFIL_B)


def test_servidor_con_nombre_de_herramienta_cli(tmp_path: Path) -> None:
    from panzuda.config import ErrorConfig

    cli = f"[herramientas_cli.x]\ndescripcion='d'\ncomando=[{lit(PY)}]\n"
    with pytest.raises(ErrorConfig, match="mcp.x"):
        cargar_toml(tmp_path, cli + toml_mcp())


def test_regla_con_servidor_desconocido(tmp_path: Path) -> None:
    from panzuda.config import ErrorConfig

    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, "denegar=['y(*)']\n" + toml_mcp())
    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, "denegar=['x__eco(*)']\n" + toml_mcp())


# --- REPL, permisos y -p (§2.4, §2.5) ----------------------------------------------------------


def estado_mcp(tmp_path: Path, toml: str, proveedor, **kw):
    from test_f55_cli import preparar_estado

    return preparar_estado(tmp_path, toml, {"a": proveedor}, **kw)


def resultados(proveedor, peticion: int = -1) -> list[str]:
    return [m.contenido for m in proveedor.peticiones[peticion][0] if m.rol == "tool"]


def llamada(id_: str, nombre: str, **args):
    from panzuda.mensajes import LlamadaHerramienta

    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def texto(t: str) -> list:
    from panzuda.mensajes import Fin, TextoDelta

    return [TextoDelta(t), Fin("stop")]


def simulado(*pasos):
    from panzuda.proveedores.simulado import ProveedorSimulado

    return ProveedorSimulado(list(pasos))


async def test_conectar_registra_en_principal_y_subagentes(tmp_path: Path) -> None:
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(), simulado(texto("ok")))
    try:
        await estado.conectar_mcp()
        for registro in (estado.registro, estado.delegador.registro_base):
            assert registro.obtener("x__eco") is not None and registro.obtener("x__suma") is not None
    finally:
        await estado.cerrar_mcp()


async def test_turno_con_herramienta_mcp_pregunta_y_devuelve(tmp_path: Path) -> None:
    a = simulado([llamada("1", "x__suma", a=2, b=40)], texto("ok"))
    estado, salida, sesion = estado_mcp(tmp_path, toml_mcp(), a, permisos="preguntar", respuestas=("s",))
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        await turno(estado, "suma")
        assert len(sesion.preguntas) == 1
        assert "MCP x" in salida.getvalue() and "suma" in salida.getvalue()
        assert resultados(a) == ["42"]
    finally:
        await estado.cerrar_mcp()


async def test_t_permite_exactamente_esa_llamada(tmp_path: Path) -> None:
    a = simulado(
        [llamada("1", "x__suma", a=1, b=2)],
        [llamada("2", "x__suma", b=2, a=1)],
        [llamada("3", "x__suma", a=1, b=3)],
        texto("ok"),
    )
    estado, salida, sesion = estado_mcp(tmp_path, toml_mcp(), a, permisos="preguntar", respuestas=("t", "n"))
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        await turno(estado, "suma")
        assert len(sesion.preguntas) == 2  # mismos argumentos (en otro orden): no vuelve a preguntar
        assert "s/N/t" in sesion.preguntas[0]
        assert "estos argumentos" in salida.getvalue()
        r = resultados(a)
        assert r[0] == "3" and r[1] == "3" and r[2] != "4"
    finally:
        await estado.cerrar_mcp()


async def test_lectura_no_pregunta_y_no_ofrece_t(tmp_path: Path) -> None:
    a = simulado([llamada("1", "x__eco", texto="hola")], texto("ok"))
    estado, _, sesion = estado_mcp(tmp_path, toml_mcp(extra="lectura=['eco']\n"), a, permisos="preguntar")
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        _, recordar = estado.preparar("x__eco", {"texto": "hola"})
        assert recordar is None
        _, recordar = estado.preparar("x__suma", {"a": 1, "b": 1})
        assert recordar is not None
        await turno(estado, "eco")
        assert sesion.preguntas == [] and resultados(a) == ["eco: hola"]
    finally:
        await estado.cerrar_mcp()


async def test_permitir_por_servidor_y_nombre_remoto(tmp_path: Path) -> None:
    a = simulado([llamada("1", "x__eco", texto="a")], [llamada("2", "x__suma", a=1, b=1)], texto("ok"))
    estado, _, sesion = estado_mcp(
        tmp_path, "permitir=['x(eco)']\n" + toml_mcp(), a, permisos="preguntar", respuestas=("n",)
    )
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        await turno(estado, "x")
        assert len(sesion.preguntas) == 1  # solo suma
        assert resultados(a)[0] == "eco: a"
    finally:
        await estado.cerrar_mcp()


async def test_denegar_del_proyecto_gana_sobre_automatico(tmp_path: Path) -> None:
    a = simulado([llamada("1", "x__eco", texto="a")], texto("ok"))
    (tmp_path / "proy" / ".panzuda").mkdir(parents=True)
    (tmp_path / "proy" / ".panzuda" / "permisos.toml").write_text("denegar=['x(*)']\n", encoding="utf-8")
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(), a, permisos="automatico")
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        await turno(estado, "x")
        assert "Denegado" in resultados(a)[0]
    finally:
        await estado.cerrar_mcp()


async def test_solo_lectura_ofrece_solo_las_de_lectura(tmp_path: Path) -> None:
    a = simulado(texto("ok"))
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(extra="lectura=['eco']\n"), a, permisos="solo_lectura")
    from panzuda.repl import turno

    try:
        await estado.conectar_mcp()
        await turno(estado, "x")
        nombres = {h["nombre"] for h in a.peticiones[0][1]}
        assert "x__eco" in nombres and "x__suma" not in nombres
    finally:
        await estado.cerrar_mcp()


async def test_tools_y_mcp_muestran_estado_y_stderr_redactado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F56_PASADA", "valor-muy-secreto-123")
    toml = toml_mcp(modo="stderr_secreto", extra="entorno_pasar=['PZ_F56_PASADA']\n")
    estado, salida, _ = estado_mcp(tmp_path, toml, simulado(texto("ok")))
    from panzuda.repl import comando

    try:
        await estado.conectar_mcp()
        await asyncio.sleep(0.3)  # que llegue el stderr
        await comando(estado, "/tools")
        await comando(estado, "/mcp")
        out = salida.getvalue()
        assert "x__eco" in out and "(ejecucion, mcp)" in out
        assert "conectado" in out and "clave en uso" in out
        assert "valor-muy-secreto-123" not in out
    finally:
        await estado.cerrar_mcp()


async def test_mcp_conectar_reconecta_sin_duplicar(tmp_path: Path) -> None:
    estado, salida, _ = estado_mcp(tmp_path, toml_mcp(), simulado(texto("ok")))
    from panzuda.repl import comando

    try:
        await estado.conectar_mcp()
        pid = estado.servidores_mcp["x"].cliente.pid
        await comando(estado, "/mcp conectar x")
        assert await esperar_muerte(pid)
        assert estado.servidores_mcp["x"].cliente.pid != pid
        for registro in (estado.registro, estado.delegador.registro_base):
            assert [h.nombre for h in registro.todas()].count("x__eco") == 1
    finally:
        await estado.cerrar_mcp()


async def test_auto_false_no_arranca_hasta_conectar(tmp_path: Path) -> None:
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(extra="auto=false\n"), simulado(texto("ok")))
    from panzuda.repl import comando

    try:
        await estado.conectar_mcp()
        assert estado.registro.obtener("x__eco") is None
        await comando(estado, "/mcp conectar x")
        assert estado.registro.obtener("x__eco") is not None
    finally:
        await estado.cerrar_mcp()


async def test_servidor_roto_avisa_y_el_otro_funciona(tmp_path: Path) -> None:
    toml = toml_mcp("x") + toml_mcp("roto", "version_mala")
    estado, _, _ = estado_mcp(tmp_path, toml, simulado(texto("ok")))
    try:
        avisos = await estado.conectar_mcp()
        assert estado.registro.obtener("x__eco") is not None
        assert any("roto" in a and "1999-01-01" in a for a in avisos)
        assert estado.servidores_mcp["roto"].cliente.estado.startswith("caido")
    finally:
        await estado.cerrar_mcp()


async def test_mas_de_128_herramientas_avisa(tmp_path: Path) -> None:
    toml = toml_mcp("x", "muchas") + toml_mcp("y", "muchas")
    estado, _, _ = estado_mcp(tmp_path, toml, simulado(texto("ok")))
    try:
        avisos = await estado.conectar_mcp()
        assert any("128" in a for a in avisos)
    finally:
        await estado.cerrar_mcp()


async def test_conectar_cancelado_no_deja_procesos(tmp_path: Path) -> None:
    toml = toml_mcp("x") + toml_mcp("lento", "sin_respuesta_init")
    estado, _, _ = estado_mcp(tmp_path, toml, simulado(texto("ok")))
    tarea = asyncio.ensure_future(estado.conectar_mcp())
    for _ in range(200):
        await asyncio.sleep(0.05)
        if estado.registro.obtener("x__eco") is not None and estado.servidores_mcp["lento"].cliente.pid:
            break
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    pids = [s.cliente.pid for s in estado.servidores_mcp.values() if s.cliente and s.cliente.pid]
    assert len(pids) == 2
    await estado.cerrar_mcp()
    for pid in pids:
        assert await esperar_muerte(pid)


async def test_raiz_igual_a_home_no_conecta_sola(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "proy"))
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(), simulado(texto("ok")))
    try:
        avisos = await estado.conectar_mcp()
        assert estado.registro.obtener("x__eco") is None
        assert any("/mcp conectar" in a for a in avisos)
    finally:
        await estado.cerrar_mcp()


async def test_redactor_registra_entorno_pasar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F56_PASADA", "otro-secreto-456")
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(extra="entorno_pasar=['PZ_F56_PASADA']\n"), simulado(texto("ok")))
    assert "otro-secreto-456" not in estado.redactor("x otro-secreto-456 y")


async def test_no_interactivo_conecta_ve_lectura_y_cierra(tmp_path: Path) -> None:
    import io

    from panzuda.no_interactivo import ejecutar

    a = simulado([llamada("1", "x__eco", texto="hola")], texto("hecho"))
    estado, _, _ = estado_mcp(tmp_path, toml_mcp(extra="lectura=['eco']\n"), a, permisos="solo_lectura")
    salida = io.StringIO()
    codigo = await ejecutar(estado, "usa eco", salida)
    assert codigo == 0 and salida.getvalue().strip() == "hecho"
    assert "x__eco" in {h["nombre"] for h in a.peticiones[0][1]}
    assert resultados(a) == ["eco: hola"]
    pid = estado.servidores_mcp["x"].cliente.pid
    assert pid is not None and await esperar_muerte(pid)


# --- Revisión Goldfish de la diff (§6.3) ------------------------------------------------------


async def test_linea_que_rompe_el_parser_tumba_el_servidor_sin_esperar(proy: Path) -> None:
    # "[" * 200000 hace que json.loads lance RecursionError (no ValueError): el lector no debe morir callado.
    c = ClienteMcp(decl("linea_recursiva"))
    try:
        await c.iniciar(ctx(proy))
        t0 = time.monotonic()
        with pytest.raises(ErrorHerramienta):
            await c.llamar("eco", {"texto": "a"}, timeout_s=30)
        assert time.monotonic() - t0 < 10
        assert c.estado.startswith("caido")
    finally:
        await c.cerrar()


def test_esquema_demasiado_profundo_se_omite() -> None:
    from panzuda.mcp import herramientas_mcp

    profundo: dict = {"type": "string"}
    for _ in range(400):
        profundo = {"type": "object", "properties": {"p": profundo}}
    d = decl()
    hs, avisos = herramientas_mcp(d, ClienteMcp(d), [remota("honda", inputSchema=profundo), remota("eco")], set())
    assert [h.nombre for h in hs] == ["x__eco"]
    assert any("honda" in a and "profund" in a for a in avisos)


async def test_fallo_inesperado_al_registrar_no_tumba_a_los_demas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import panzuda.repl as repl_mod

    original = repl_mod.herramientas_mcp

    def fallar_en_roto(decl_, *a, **kw):
        if decl_.nombre == "roto":
            raise RecursionError("simulado")
        return original(decl_, *a, **kw)

    monkeypatch.setattr(repl_mod, "herramientas_mcp", fallar_en_roto)
    estado, _, _ = estado_mcp(tmp_path, toml_mcp("x") + toml_mcp("roto"), simulado(texto("ok")))
    try:
        avisos = await estado.conectar_mcp()
        assert estado.registro.obtener("x__eco") is not None
        assert any("roto" in a for a in avisos)
        pid = estado.servidores_mcp["roto"].cliente.pid
        assert pid is not None and await esperar_muerte(pid)  # el que falló se cierra
    finally:
        await estado.cerrar_mcp()


async def test_path_sin_directorios_del_proyecto(proy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    venv = proy / ".venv" / "bin"
    venv.mkdir(parents=True)
    sep = os.pathsep
    monkeypatch.setenv("PATH", f"{venv}{sep}relativo{sep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("VIRTUAL_ENV", str(proy / ".venv"))
    monkeypatch.setenv("PYTHONPATH", str(proy))
    monkeypatch.setenv("NODE_PATH", str(proy / "node_modules"))
    c = ClienteMcp(decl())
    try:
        await c.iniciar(ctx(proy))
        nombres = ["PATH", "VIRTUAL_ENV", "PYTHONPATH", "NODE_PATH"]
        r = json.loads((await c.llamar("entorno", {"nombres": nombres}))["content"][0]["text"])
        entradas = r["PATH"].split(sep)
        assert str(venv) not in entradas and "relativo" not in entradas
        assert entradas  # el resto del PATH se conserva
        assert r["VIRTUAL_ENV"] is None and r["PYTHONPATH"] is None and r["NODE_PATH"] is None
    finally:
        await c.cerrar()


async def test_timeout_cubre_el_envio(proy: Path) -> None:
    c = ClienteMcp(decl("no_lee_tras_lista"))
    try:
        await c.iniciar(ctx(proy))
        t0 = time.monotonic()
        with pytest.raises(ErrorHerramienta, match="tiempo"):
            await c.llamar("eco", {"texto": "x" * 900_000}, timeout_s=1)
        assert time.monotonic() - t0 < 6
    finally:
        await c.cerrar()


@pytest.mark.skipif(sys.platform == "win32", reason="grupo de procesos POSIX")
async def test_cierre_cancelado_mata_tambien_a_los_hijos(proy: Path, tmp_path: Path) -> None:
    reg = tmp_path / "reg.jsonl"
    c = ClienteMcp(decl("con_hijo", reg))
    await c.iniciar(ctx(proy))
    hijo = int(Path(str(reg) + ".hijo").read_text(encoding="utf-8"))
    assert vivo(hijo)
    tarea = asyncio.ensure_future(c.cerrar())
    await asyncio.sleep(0.5)  # en plena gracia de cierre
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert await esperar_muerte(hijo)


async def test_el_estado_conserva_el_motivo(proy: Path) -> None:
    c = ClienteMcp(decl("version_mala"))
    with pytest.raises(ErrorHerramienta):
        await c.iniciar(ctx(proy))
    assert c.estado.startswith("caido") and "1999-01-01" in c.estado
    ok = ClienteMcp(decl())
    await ok.iniciar(ctx(proy))
    await ok.cerrar()
    assert ok.estado == "cerrado"


async def test_avisos_se_conservan_si_se_cancela(tmp_path: Path) -> None:
    toml = toml_mcp("roto", "version_mala") + toml_mcp("lento", "sin_respuesta_init")
    estado, _, _ = estado_mcp(tmp_path, toml, simulado(texto("ok")))
    tarea = asyncio.ensure_future(estado.conectar_mcp())
    for _ in range(200):
        await asyncio.sleep(0.05)
        if any("roto" in a for a in estado.avisos_mcp):
            break
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    try:
        assert any("roto" in a and "1999-01-01" in a for a in estado.avisos_mcp)
    finally:
        await estado.cerrar_mcp()


def test_controles_invisibles_se_quitan() -> None:
    from panzuda.mcp import herramientas_mcp

    d = decl()
    hs, _ = herramientas_mcp(d, ClienteMcp(d), [remota("eco", description="a\u202eb\u200bc\ufeffd")], set())
    assert hs[0].descripcion == "[MCP x] abcd"


async def test_caida_durante_el_arranque_no_queda_como_conectado(proy: Path) -> None:
    # Goldfish de la diff (ronda 2): la línea rota llega pegada a la respuesta de tools/list.
    c = ClienteMcp(decl("lista_y_basura"))
    with pytest.raises(ErrorHerramienta, match="RecursionError"):
        await c.iniciar(ctx(proy))
    assert c.estado.startswith("caido")
    assert c.pid is not None and await esperar_muerte(c.pid)
