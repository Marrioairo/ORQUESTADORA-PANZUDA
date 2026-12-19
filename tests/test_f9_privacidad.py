"""F9: modo privado por proyecto (spec docs/designs/2026-12-19-f9-modo-privado.md §3)."""

from __future__ import annotations

import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from panzuda import cli, sesiones
from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.mensajes import ErrorProveedor, Fin, LlamadaHerramienta, TextoDelta
from panzuda.privacidad import (
    NIVELES,
    ErrorPrivacidad,
    Privacidad,
    cargar_nivel_proyecto,
    clase_perfil,
    clase_url,
    permite,
)
from panzuda.proveedores import ErrorListado, crear_proveedor
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, comando, turno
from panzuda.seguridad import Redactor

PY = sys.executable


# --- utilidades -------------------------------------------------------------------------------


def sse(*trozos: object) -> bytes:
    return ("".join(f"data: {json.dumps(t)}\n\n" for t in trozos) + "data: [DONE]\n\n").encode()


RESPUESTA_OK = sse({"choices": [{"delta": {"content": "hola local"}, "finish_reason": "stop"}]})


class Transporte:
    """MockTransport que cuenta las peticiones y responde un chat en streaming (o /models)."""

    def __init__(self) -> None:
        self.peticiones: list[httpx.Request] = []
        self.mock = httpx.MockTransport(self._manejar)

    def _manejar(self, peticion: httpx.Request) -> httpx.Response:
        self.peticiones.append(peticion)
        if peticion.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        if peticion.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "m"}]})
        if peticion.url.path.endswith("/api/chat"):
            linea = {"message": {"content": "hola local"}, "done": True, "done_reason": "stop"}
            return httpx.Response(200, content=(json.dumps(linea) + "\n").encode())
        return httpx.Response(200, content=RESPUESTA_OK, headers={"content-type": "text/event-stream"})


def perfil_nube(**kw) -> Perfil:
    datos = {"base_url": "https://api.nube.example/v1", "clave_env": "PZ_F9_NO_EXISTE", "modelos": ["m"]}
    datos.update(kw)
    return Perfil("nube", "openai", **datos)


def perfil_local(**kw) -> Perfil:
    datos = {"base_url": "http://127.0.0.1:9/v1", "modelos": ["m"]}
    datos.update(kw)
    return Perfil("loc", "openai", **datos)


def config_con(tmp_path: Path, *perfiles: Perfil, nivel: str = "abierta", **kw) -> Config:
    config = Config(ruta=tmp_path / "config.toml", perfiles={p.nombre: p for p in perfiles}, **kw)
    config.privacidad = Privacidad(nivel, "config.toml")
    return config


async def recoger(flujo) -> list:
    return [e async for e in flujo]


def errores(eventos: list) -> list[ErrorProveedor]:
    return [e for e in eventos if isinstance(e, ErrorProveedor)]


def escribir(ruta: Path, texto: str) -> Path:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(texto, encoding="utf-8")
    return ruta


def toml_config(tmp_path: Path, texto: str) -> Config:
    return cargar(escribir(tmp_path / "config.toml", texto))


PERFILES_TOML = (
    "[proveedores.nube]\ntipo='openai'\nbase_url='https://api.nube.example/v1'\nmodelos=['m']\n"
    "[proveedores.loc]\ntipo='openai'\nbase_url='http://127.0.0.1:9/v1'\nmodelos=['m']\n"
)


def estado_real(tmp_path: Path, config: Config, transportes: dict[str, Transporte], **kw) -> tuple[Estado, io.StringIO]:
    """Estado con proveedores reales (crear_proveedor) y un transporte por perfil: pasa por el punto de control."""
    raiz = kw.pop("raiz", tmp_path / "proy")
    raiz.mkdir(parents=True, exist_ok=True)
    salida = io.StringIO()

    def fabrica(perfil, config_, redactor, url=None, *_):
        return crear_proveedor(perfil, config_, redactor, url, transportes[perfil.nombre].mock)

    estado = Estado(config, Console(file=salida, width=200, color_system=None), fabrica=fabrica, raiz=raiz, **kw)
    return estado, salida


# --- 1. clase_url -------------------------------------------------------------------------------

LOCALES = [
    "http://127.0.0.1:11434",
    "http://127.5.5.5/v1",
    "http://[::1]:8080",
    "http://[::ffff:127.0.0.1]/",
    "http://localhost:1234/v1",
    "http://LOCALHOST./v1",
    "http://10.0.0.1/",
    "http://172.16.0.1/",
    "http://172.31.255.255/",
    "https://192.168.1.10/v1",
    "http://169.254.1.1/",
    "http://[fc00::1]/",
    "http://[fe80::1]/",
    "http://[fe80::1%25eth0]/",
    "http://[FE80::1]/",
    "http://[::FFFF:7f00:1]/",
]
NUBES = [
    "http://172.32.0.1/",
    "http://8.8.8.8/",
    "http://100.64.0.1/",
    "http://0.0.0.0/",
    "https://api.deepseek.com/v1",
    "https://x.trycloudflare.com/v1",
    "http://localhost.evil.com/",
    "http://127.0.0.1.nip.io/",
    "http://[::ffff:8.8.8.8]/",
    "http://2130706433/",
    "http://0x7f.1/",
    "http://127.1/",
    "http://127.0.0.1@evil.com/",
    "http://127。0。0。1/",
    "http://[::127.0.0.1]/",
    "http://mipc.lan/",
]


@pytest.mark.parametrize("url", LOCALES)
def test_clase_url_local(url: str) -> None:
    assert clase_url(url) == "local"


@pytest.mark.parametrize("url", NUBES)
def test_clase_url_nube(url: str) -> None:
    assert clase_url(url) == "nube"


def test_clase_url_invalida_es_nube() -> None:
    assert clase_url("no es una url") == "nube"
    assert clase_url("http://[::1/") == "nube"


# --- 2. clase_perfil ------------------------------------------------------------------------------


def test_clase_perfil() -> None:
    nube, local = "https://x.trycloudflare.com/v1", "http://127.0.0.1:11434"
    assert clase_perfil(perfil_nube(ubicacion="propia"), nube) == "propia"
    assert clase_perfil(perfil_nube(ubicacion="propia"), local) == "local"
    assert clase_perfil(perfil_local(ubicacion="nube"), local) == "nube"
    assert clase_perfil(perfil_local(), local) == "local"
    assert clase_perfil(perfil_nube(), nube) == "nube"


# --- 3. carga de la configuración ------------------------------------------------------------------


def test_privacidad_en_config(tmp_path: Path) -> None:
    config = toml_config(tmp_path, "privacidad='propia'\n" + PERFILES_TOML)
    assert config.privacidad.suelo == "propia" and config.privacidad.nivel == "propia"
    assert toml_config(tmp_path, PERFILES_TOML).privacidad.nivel == "abierta"


@pytest.mark.parametrize(
    "texto",
    [
        "privacidad='secreta'\n" + PERFILES_TOML,
        "privacidad=1\n" + PERFILES_TOML,
        PERFILES_TOML + "ubicacion='local'\n",
        PERFILES_TOML + "ubicacion='casa'\n",
        PERFILES_TOML + "ubicacion=3\n",
    ],
)
def test_config_privacidad_invalida(tmp_path: Path, texto: str) -> None:
    with pytest.raises(ErrorConfig):
        toml_config(tmp_path, texto)


def test_ubicacion_valida_en_perfil(tmp_path: Path) -> None:
    config = toml_config(tmp_path, PERFILES_TOML + "ubicacion='propia'\n")
    assert config.perfiles["loc"].ubicacion == "propia"
    assert config.perfiles["nube"].ubicacion is None


def toml_externo(extra: str = "") -> str:
    return f"[agentes.recon]\ndescripcion='d'\nexterno=['{PY}', 'x.py']\n{extra}"


def toml_mcp(extra: str = "") -> str:
    return f"[mcp.x]\ncomando=['{PY}', 'x.py']\n{extra}"


def test_ubicacion_de_externo_y_mcp(tmp_path: Path) -> None:
    config = toml_config(tmp_path, PERFILES_TOML + toml_externo() + toml_mcp())
    assert config.agentes["recon"]["ubicacion"] == "nube"
    assert config.mcp["x"].ubicacion == "nube"
    config = toml_config(
        tmp_path, PERFILES_TOML + toml_externo("ubicacion='local'\n") + toml_mcp("ubicacion='propia'\n")
    )
    assert config.agentes["recon"]["ubicacion"] == "local"
    assert config.mcp["x"].ubicacion == "propia"


@pytest.mark.parametrize("bloque", [toml_externo("ubicacion='casa'\n"), toml_mcp("ubicacion='casa'\n")])
def test_ubicacion_invalida_en_externo_o_mcp(tmp_path: Path, bloque: str) -> None:
    with pytest.raises(ErrorConfig):
        toml_config(tmp_path, PERFILES_TOML + bloque)


# --- 4. permite ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nivel", "clase", "esperado"),
    [
        ("abierta", "local", True),
        ("abierta", "propia", True),
        ("abierta", "nube", True),
        ("propia", "local", True),
        ("propia", "propia", True),
        ("propia", "nube", False),
        ("local", "local", True),
        ("local", "propia", False),
        ("local", "nube", False),
    ],
)
def test_permite(nivel: str, clase: str, esperado: bool) -> None:
    assert permite(nivel, clase) is esperado


def test_niveles_en_orden() -> None:
    assert NIVELES == ("abierta", "propia", "local")


# --- 5. precedencia ---------------------------------------------------------------------------------


def test_origen_del_nivel_se_atribuye_a_quien_lo_fijo() -> None:
    p = Privacidad("abierta", "config.toml")
    assert p.origen_nivel == "config.toml"
    p.iniciar("local")
    assert p.origen_nivel == "--privacidad"
    assert "(--privacidad)" in p.mensaje_bloqueo("el perfil 'x'", "nube")
    p.fijar("propia")
    assert p.origen_nivel == "/privacidad"
    p.combinar_base("local", "proy/.panzuda/privacidad.toml")
    assert p.origen_nivel == "proy/.panzuda/privacidad.toml"
    p.subir_suelo("local", "sesión abc")  # no sube nada: el origen no cambia
    assert p.origen_nivel == "proy/.panzuda/privacidad.toml"
    q = Privacidad("propia", "config.toml")
    q.iniciar("propia")  # igual al suelo: sigue siendo de la configuración
    assert q.origen_nivel == "config.toml"
    q.subir_suelo("local", "sesión abc")
    assert q.origen_nivel == "sesión abc"


def test_aviso_de_arranque_atribuye_el_nivel_a_la_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(
        'modelo_por_defecto = "loc:m"\n[proveedores.loc]\ntipo = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\nmodelos = ["m"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    cli.main(["--config", str(ruta), "--privacidad", "local", "-p", "hola", "--sin-sesion"])
    salida = " ".join(capsys.readouterr().err.split())
    assert "Modo privado: local (por --privacidad)" in salida


def test_precedencia_y_fijar() -> None:
    p = Privacidad("propia", "config.toml")
    assert p.iniciar("abierta") is not None  # --privacidad por debajo del suelo: aviso
    assert p.nivel == "propia"
    assert p.iniciar("local") is None and p.nivel == "local"
    assert p.fijar("propia") is not None  # bajar hasta el suelo avisa
    assert p.nivel == "propia"
    with pytest.raises(ErrorPrivacidad, match="config.toml"):
        p.fijar("abierta")
    assert p.nivel == "propia"
    assert p.fijar("local") is None and p.nivel_max == "local"
    with pytest.raises(ErrorPrivacidad):
        p.fijar("secreta")


def test_subir_suelo_y_restablecer() -> None:
    p = Privacidad("abierta", "config.toml")
    assert p.subir_suelo("local", "sesión abc") is True
    assert (p.suelo, p.nivel, p.origen) == ("local", "local", "sesión abc")
    assert p.subir_suelo("propia", "otra") is False and p.suelo == "local"
    with pytest.raises(ErrorPrivacidad, match="sesión abc"):
        p.fijar("abierta")
    p.restablecer()
    assert p.suelo == "abierta" and p.nivel == "local"  # el nivel no cambia
    assert p.fijar("abierta") is not None


# --- 6. archivo del proyecto -------------------------------------------------------------------------


def test_proyecto_sin_archivo(tmp_path: Path) -> None:
    assert cargar_nivel_proyecto(tmp_path) is None
    (tmp_path / ".panzuda").mkdir()
    assert cargar_nivel_proyecto(tmp_path) is None


def test_proyecto_valido(tmp_path: Path) -> None:
    escribir(tmp_path / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    assert cargar_nivel_proyecto(tmp_path) == "local"


@pytest.mark.parametrize(
    "texto", ["nivel = 'local'\notra = 1\n", "nivel = 'secreta'\n", "nivel = [\n", "", "nivel=2\n"]
)
def test_proyecto_invalido_falla_cerrado(tmp_path: Path, texto: str) -> None:
    escribir(tmp_path / ".panzuda" / "privacidad.toml", texto)
    with pytest.raises(ErrorConfig, match="privacidad.toml"):
        cargar_nivel_proyecto(tmp_path)


def test_proyecto_directorio_en_lugar_de_archivo(tmp_path: Path) -> None:
    (tmp_path / ".panzuda" / "privacidad.toml").mkdir(parents=True)
    with pytest.raises(ErrorConfig):
        cargar_nivel_proyecto(tmp_path)


def test_panzuda_como_archivo_es_error(tmp_path: Path) -> None:
    escribir(tmp_path / ".panzuda", "x")
    with pytest.raises(ErrorConfig):
        cargar_nivel_proyecto(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="los enlaces simbólicos piden privilegios en Windows")
def test_proyecto_enlace_simbolico_es_error(tmp_path: Path) -> None:
    destino = escribir(tmp_path / "fuera.toml", "nivel = 'abierta'\n")
    (tmp_path / ".panzuda").mkdir()
    (tmp_path / ".panzuda" / "privacidad.toml").symlink_to(destino)
    with pytest.raises(ErrorConfig):
        cargar_nivel_proyecto(tmp_path)
    (tmp_path / ".panzuda" / "privacidad.toml").unlink()
    (tmp_path / ".panzuda" / "privacidad.toml").symlink_to(tmp_path / "no_existe.toml")
    with pytest.raises(ErrorConfig):
        cargar_nivel_proyecto(tmp_path)


def test_estado_combina_config_y_proyecto(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    escribir(raiz / ".panzuda" / "privacidad.toml", "nivel = 'propia'\n")
    estado, _ = estado_real(tmp_path, config_con(tmp_path, perfil_local()), {}, raiz=raiz)
    assert estado.config.privacidad.suelo == "propia" and "privacidad.toml" in estado.config.privacidad.origen
    # Un archivo con nivel menor que la config deja la config.
    estado, _ = estado_real(tmp_path, config_con(tmp_path, perfil_local(), nivel="local"), {}, raiz=raiz)
    assert estado.config.privacidad.suelo == "local"


def test_estado_con_proyecto_invalido_no_arranca(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    escribir(raiz / ".panzuda" / "privacidad.toml", "nivel = 'x'\n")
    with pytest.raises(ErrorConfig):
        estado_real(tmp_path, config_con(tmp_path, perfil_local()), {}, raiz=raiz)


def test_cli_proyecto_invalido_codigo_2_sin_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proy = tmp_path / "proy"
    escribir(proy / ".panzuda" / "privacidad.toml", "nivel = [\n")
    monkeypatch.chdir(proy)
    assert cli.main(["--config", str(tmp_path / "no_existe.toml"), "-p", "hola", "--sin-sesion"]) == 2


# --- 7-9. punto de control de los proveedores ------------------------------------------------------


async def test_openai_bloqueado_sin_red_ni_clave(tmp_path: Path) -> None:
    t = Transporte()
    config = config_con(tmp_path, perfil_nube(), nivel="local")
    p = crear_proveedor(config.perfiles["nube"], config, Redactor(), None, t.mock)
    eventos = await recoger(p.chat([], [], "m"))
    assert [e.tipo for e in errores(eventos)] == ["privacidad"]  # no 'autenticacion': la clave no se leyó
    assert "nube" in errores(eventos)[0].mensaje and "api.nube.example" not in errores(eventos)[0].mensaje
    with pytest.raises(ErrorListado) as info:
        await p.listar_modelos()
    assert info.value.error.tipo == "privacidad"
    assert t.peticiones == []


async def test_openai_local_permitido(tmp_path: Path) -> None:
    t = Transporte()
    config = config_con(tmp_path, perfil_local(), nivel="local")
    p = crear_proveedor(config.perfiles["loc"], config, Redactor(), None, t.mock)
    eventos = await recoger(p.chat([], [], "m"))
    assert not errores(eventos) and len(t.peticiones) == 1


async def test_ollama_bloqueado_y_permitido(tmp_path: Path) -> None:
    t = Transporte()
    nube = Perfil("nube", "ollama", base_url="https://ollama.nube.example")
    local = Perfil("loc", "ollama", base_url="http://127.0.0.1:11434")
    config = config_con(tmp_path, nube, local, nivel="local")
    p = crear_proveedor(nube, config, Redactor(), None, t.mock)
    assert [e.tipo for e in errores(await recoger(p.chat([], [], "m")))] == ["privacidad"]
    with pytest.raises(ErrorListado):
        await p.listar_modelos()
    assert t.peticiones == []
    p = crear_proveedor(local, config, Redactor(), None, t.mock)
    assert not errores(await recoger(p.chat([], [], "m")))
    assert len(t.peticiones) == 1


def anthropic_perfil(url: str | None = None) -> Perfil:
    return Perfil("claude", "anthropic", base_url=url, clave_env="PZ_F9_ANT", modelos=["claude-opus-5-5"])


async def test_anthropic_bloqueado_sin_construir_el_cliente(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    def prohibido(*_a, **_k):
        raise AssertionError("no debe construirse el cliente")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", prohibido)
    config = config_con(tmp_path, anthropic_perfil(), nivel="local")
    p = crear_proveedor(config.perfiles["claude"], config, Redactor())
    assert [e.tipo for e in errores(await recoger(p.chat([], [], "claude-opus-5-5")))] == ["privacidad"]
    with pytest.raises(ErrorListado) as info:
        await p.listar_modelos()
    assert info.value.error.tipo == "privacidad"


class _Servidor:
    """Servidor HTTP en loopback que cuenta las peticiones y responde con una función."""

    def __init__(self, responder) -> None:
        self.peticiones: list[str] = []
        servidor = self

        class Manejador(BaseHTTPRequestHandler):
            def _todo(self) -> None:
                largo = int(self.headers.get("content-length") or 0)
                self.rfile.read(largo)
                servidor.peticiones.append(self.path)
                estado, cabeceras, cuerpo = responder(self.path)
                self.send_response(estado)
                for k, v in cabeceras.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

            do_GET = do_POST = _todo

            def log_message(self, *_a) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def cerrar(self) -> None:
        self.http.shutdown()
        self.http.server_close()


async def test_anthropic_no_sigue_redirecciones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_ANT", "sk-prueba")
    destino = _Servidor(lambda _p: (200, {"content-type": "application/json"}, b"{}"))
    origen = _Servidor(lambda p: (307, {"location": destino.url + p}, b""))
    try:
        config = config_con(tmp_path, anthropic_perfil(origen.url), nivel="local")
        config.perfiles["claude"].reintentos = 0
        p = crear_proveedor(config.perfiles["claude"], config, Redactor())
        eventos = await recoger(p.chat([], [], "claude-opus-5-5"))
        assert errores(eventos)
        assert len(origen.peticiones) == 1 and destino.peticiones == []
    finally:
        origen.cerrar()
        destino.cerrar()


@pytest.mark.parametrize(("nivel", "trust", "telemetria"), [("local", False, False), ("abierta", True, None)])
async def test_anthropic_http_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nivel, trust, telemetria) -> None:
    import anthropic

    monkeypatch.setenv("PZ_F9_ANT", "sk-prueba")
    capturado: dict = {}
    original = anthropic.AsyncAnthropic

    def espia(*a, **k):
        capturado.update(k)
        return original(*a, **k)

    monkeypatch.setattr(anthropic, "AsyncAnthropic", espia)
    config = config_con(tmp_path, anthropic_perfil("http://127.0.0.1:9"), nivel=nivel)
    p = crear_proveedor(config.perfiles["claude"], config, Redactor())
    sdk = p._cliente_sdk()
    cliente = capturado["http_client"]
    assert cliente.follow_redirects is False and cliente.trust_env is trust
    assert capturado.get("open_telemetry") is telemetria
    await sdk.close()


async def test_anthropic_fallo_inesperado_al_construir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    monkeypatch.setenv("PZ_F9_ANT", "sk-prueba")

    def falla(*_a, **_k):
        raise FileNotFoundError(2, "No such file", "/nope/x.pem")

    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient", falla)
    config = config_con(tmp_path, anthropic_perfil("http://127.0.0.1:9"))
    p = crear_proveedor(config.perfiles["claude"], config, Redactor())
    eventos = await recoger(p.chat([], [], "claude-opus-5-5"))
    assert [e.tipo for e in errores(eventos)] == ["configuracion"]
    with pytest.raises(ErrorListado) as info:
        await p.listar_modelos()
    assert info.value.error.tipo == "configuracion"


# --- 10-11. URL y nivel en caliente -------------------------------------------------------------------


async def test_url_en_caliente(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t = Transporte()
    kaggle = Perfil("kaggle", "openai", base_url_env="PZ_F9_URL", ubicacion="propia", modelos=["m"])
    config = config_con(tmp_path, kaggle, nivel="propia")
    p = crear_proveedor(kaggle, config, Redactor(), None, t.mock)
    monkeypatch.setenv("PZ_F9_URL", "https://abc.trycloudflare.com/v1")
    assert not errores(await recoger(p.chat([], [], "m")))
    config.privacidad.fijar("local")
    assert [e.tipo for e in errores(await recoger(p.chat([], [], "m")))] == ["privacidad"]
    monkeypatch.setenv("PZ_F9_URL", "http://127.0.0.1:11434/v1")
    assert not errores(await recoger(p.chat([], [], "m")))
    assert len(t.peticiones) == 2
    # /proveedor url (url_sobrescrita) se evalúa igual.
    p2 = crear_proveedor(kaggle, config, Redactor(), "https://otra.trycloudflare.com/v1", t.mock)
    assert [e.tipo for e in errores(await recoger(p2.chat([], [], "m")))] == ["privacidad"]
    assert len(t.peticiones) == 2


async def test_subir_el_nivel_bloquea_la_siguiente_peticion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_NO_EXISTE", "sk-prueba")
    t = Transporte()
    config = config_con(tmp_path, perfil_nube())
    p = crear_proveedor(config.perfiles["nube"], config, Redactor(), None, t.mock)
    assert not errores(await recoger(p.chat([], [], "m")))
    config.privacidad.fijar("local")
    assert [e.tipo for e in errores(await recoger(p.chat([], [], "m")))] == ["privacidad"]
    assert len(t.peticiones) == 1


# --- 12-15. respaldo, -p, sub-agentes, compactar --------------------------------------------------------


async def test_respaldo_salta_al_local_sin_tocar_la_nube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_NO_EXISTE", "sk-prueba")
    tn, tl = Transporte(), Transporte()
    config = config_con(tmp_path, perfil_nube(), perfil_local(), nivel="local", respaldo=["*"])
    estado, salida = estado_real(tmp_path, config, {"nube": tn, "loc": tl})
    estado.elegir_modelo("nube:m")
    resultado = await turno(estado, "hola")
    assert resultado is not None and resultado.ok
    assert tn.peticiones == [] and len(tl.peticiones) == 1
    assert estado.etiqueta == "loc:m"


async def test_respaldo_solo_nube_bloqueo_total_sin_espera(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_NO_EXISTE", "sk-prueba")
    tn = Transporte()
    otra = perfil_nube()
    otra.nombre = "nube2"
    config = config_con(tmp_path, perfil_nube(), otra, nivel="local", respaldo=["*"])
    estado, salida = estado_real(tmp_path, config, {"nube": tn, "nube2": tn})

    async def no_dormir(_s: float) -> None:
        raise AssertionError("no debe esperar")

    estado.dormir = no_dormir
    estado.elegir_modelo("nube:m")
    resultado = await turno(estado, "hola")
    assert resultado is not None and resultado.error is not None and resultado.error.tipo == "privacidad"
    assert tn.peticiones == []


async def test_respaldo_modos_distintos_sugiere_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tn, tl = Transporte(), Transporte()
    config = config_con(tmp_path, perfil_nube(), perfil_local(herramientas="json"), nivel="local", respaldo=["*"])
    estado, salida = estado_real(tmp_path, config, {"nube": tn, "loc": tl})
    estado.elegir_modelo("nube:m")
    resultado = await turno(estado, "hola")
    assert resultado is not None and resultado.error is not None and resultado.error.tipo == "privacidad"
    assert "/model" in resultado.error.mensaje
    assert tn.peticiones == [] and tl.peticiones == []


def test_p_bloqueo_total_codigo_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ruta = escribir(tmp_path / "config.toml", "modelo_por_defecto='nube:m'\n" + PERFILES_TOML)
    proy = tmp_path / "proy"
    proy.mkdir()
    monkeypatch.chdir(proy)
    peticiones: list = []
    original = httpx.AsyncClient.send

    async def espia(self, peticion, *a, **k):
        peticiones.append(str(peticion.url))
        return await original(self, peticion, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "send", espia)
    codigo = cli.main(["--config", str(ruta), "-p", "hola", "--sin-sesion", "--privacidad", "local"])
    assert codigo == 2
    assert not [u for u in peticiones if "nube" in u]


def test_p_privacidad_invalida(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--privacidad", "secreta", "-p", "x"])


async def test_subagente_con_modelo_de_la_nube_bloqueado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_NO_EXISTE", "sk-prueba")
    tn = Transporte()
    principal = ProveedorSimulado(
        [
            [LlamadaHerramienta("1", "delegar", json.dumps({"rol": "trabajador", "brief": "b", "modelo": "nube:m"}))],
            [TextoDelta("fin"), Fin("stop")],
        ]
    )
    config = config_con(tmp_path, perfil_nube(), perfil_local(), nivel="local", delegar_modelos=["nube:m"])
    raiz = tmp_path / "proy"
    raiz.mkdir()

    def fabrica(perfil, config_, redactor, url=None, *_):
        if perfil.nombre == "loc":
            return principal
        return crear_proveedor(perfil, config_, redactor, url, tn.mock)

    estado = Estado(config, Console(file=io.StringIO(), width=200), fabrica=fabrica, raiz=raiz)
    estado.elegir_modelo("loc:m")
    resultado = await turno(estado, "tarea")
    assert resultado is not None
    informe = [m.contenido for m in principal.peticiones[-1][0] if m.rol == "tool"][0]
    assert "privado" in informe or "privacidad" in informe
    assert tn.peticiones == []


async def test_compactar_con_modelo_de_la_nube_bloqueado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda.mensajes import Mensaje

    monkeypatch.setenv("PZ_F9_NO_EXISTE", "sk-prueba")
    tn = Transporte()
    config = config_con(tmp_path, perfil_nube(), nivel="local")
    estado, salida = estado_real(tmp_path, config, {"nube": tn})
    estado.elegir_modelo("nube:m")
    estado.conversacion.historial = [Mensaje("user", f"pregunta {i}") for i in range(6)]
    await comando(estado, "/compactar 1")
    assert tn.peticiones == []
    assert "privado" in salida.getvalue().lower()


# --- 16, 22. agentes externos ----------------------------------------------------------------------


def preparar_externo(tmp_path: Path, ubicacion: str | None, nivel: str, respuestas=("s",)):
    from test_f55_cli import preparar_estado
    from test_f55_cli import toml_externo as toml_ext

    script = escribir(tmp_path / "bin" / "recon.py", "import sys\nprint('INFORME ' + sys.stdin.read())\n")
    extra = f"ubicacion='{ubicacion}'\n" if ubicacion else ""
    principal = ProveedorSimulado(
        [
            [LlamadaHerramienta("1", "delegar", json.dumps({"rol": "recon", "brief": "b"}))],
            [TextoDelta("fin"), Fin("stop")],
        ]
    )
    estado, salida, sesion = preparar_estado(
        tmp_path,
        toml_ext("recon", str(script), extra=extra),
        {"a": principal},
        permisos="preguntar",
        respuestas=respuestas,
    )
    estado.config.privacidad.fijar(nivel)
    return estado, principal


def informe_de(principal: ProveedorSimulado) -> str:
    return [m.contenido for m in principal.peticiones[-1][0] if m.rol == "tool"][0]


async def test_externo_de_la_nube_bloqueado_sin_lanzar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.subagentes as sub

    lanzados: list = []
    original = sub.Delegador._lanzar_externo

    async def espia(self, *a, **k):
        lanzados.append(a)
        return await original(self, *a, **k)

    monkeypatch.setattr(sub.Delegador, "_lanzar_externo", espia)
    estado, principal = preparar_externo(tmp_path, None, "local", respuestas=())
    await turno(estado, "tarea")
    assert "bloqueado" in informe_de(principal) and "INFORME" not in informe_de(principal)
    assert lanzados == []


async def test_externo_local_se_ejecuta(tmp_path: Path) -> None:
    estado, principal = preparar_externo(tmp_path, "local", "local")
    await turno(estado, "tarea")
    assert "INFORME" in informe_de(principal)


async def test_externo_nivel_sube_durante_la_confirmacion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.subagentes as sub

    estado, principal = preparar_externo(tmp_path, "propia", "propia")
    confirmar = estado.confirmar

    async def sube_y_confirma(*a, **k):
        estado.config.privacidad.fijar("local")
        return await confirmar(*a, **k)

    estado.confirmar = sube_y_confirma
    lanzados: list = []
    original = sub.Delegador._lanzar_externo

    async def espia(self, *a, **k):
        lanzados.append(a)
        return await original(self, *a, **k)

    monkeypatch.setattr(sub.Delegador, "_lanzar_externo", espia)
    await turno(estado, "tarea")
    assert lanzados == [] and "bloqueado" in informe_de(principal)


# --- 17, 23. MCP -------------------------------------------------------------------------------------


def estado_mcp(tmp_path: Path, ubicacion: str | None, nivel: str, registro: Path | None = None):
    from test_f55_cli import preparar_estado

    falso = str(Path(__file__).parent / "programas" / "mcp_falso.py")
    argv = f"'{PY}', '{falso}', 'normal'" + (f", '{registro}'" if registro else "")
    extra = f"ubicacion='{ubicacion}'\n" if ubicacion else ""
    toml = f"[mcp.x]\ncomando=[{argv}]\n{extra}"
    estado, salida, _ = preparar_estado(tmp_path, toml, {"a": ProveedorSimulado([[TextoDelta("ok"), Fin("stop")]])})
    estado.config.privacidad.fijar(nivel)
    return estado, salida


async def test_mcp_de_la_nube_no_se_inicia(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.repl as repl

    creados: list = []
    original = repl.ClienteMcp

    def espia(*a, **k):
        creados.append(a)
        return original(*a, **k)

    monkeypatch.setattr(repl, "ClienteMcp", espia)
    estado, salida = estado_mcp(tmp_path, None, "local")
    try:
        avisos = await estado.conectar_mcp()
        assert creados == [] and estado.registro.obtener("x__eco") is None
        assert any("privado" in a for a in avisos)
        await comando(estado, "/mcp conectar x")
        assert creados == [] and estado.registro.obtener("x__eco") is None
    finally:
        await estado.cerrar_mcp()


async def test_mcp_local_se_inicia(tmp_path: Path) -> None:
    estado, _ = estado_mcp(tmp_path, "local", "local")
    try:
        await estado.conectar_mcp()
        assert estado.registro.obtener("x__eco") is not None
    finally:
        await estado.cerrar_mcp()


async def test_mcp_llamada_bloqueada_tras_subir_el_nivel(tmp_path: Path) -> None:
    from panzuda.herramientas import Contexto

    registro = tmp_path / "registro.jsonl"
    estado, _ = estado_mcp(tmp_path, "propia", "propia", registro)
    try:
        await estado.conectar_mcp()
        h = estado.delegador.registro_base.obtener("x__eco")  # la de los sub-agentes
        assert h is not None
        estado.config.privacidad.fijar("local")  # sin aplicar_nivel: el servidor sigue vivo
        antes = len(registro.read_text(encoding="utf-8").splitlines()) if registro.exists() else 0
        with pytest.raises(Exception, match="privado"):
            await h.ejecutar({"texto": "secreto"}, Contexto(estado.confinamiento))
        despues = len(registro.read_text(encoding="utf-8").splitlines()) if registro.exists() else 0
        assert despues == antes
    finally:
        await estado.cerrar_mcp()


async def test_subir_el_nivel_cierra_los_mcp(tmp_path: Path) -> None:
    estado, salida = estado_mcp(tmp_path, "propia", "propia")
    try:
        await estado.conectar_mcp()
        cliente = estado.servidores_mcp["x"].cliente
        await comando(estado, "/privacidad local")
        assert estado.config.privacidad.nivel == "local"
        assert "x" not in estado.servidores_mcp and estado.registro.obtener("x__eco") is None
        assert cliente is not None and cliente.estado != "conectado"
    finally:
        await estado.cerrar_mcp()


# --- 18-20. REPL, /model y trust_env ------------------------------------------------------------------


async def test_cmd_privacidad(tmp_path: Path) -> None:
    config = config_con(tmp_path, perfil_nube(), perfil_local(), nivel="propia")
    estado, salida = estado_real(tmp_path, config, {})
    await comando(estado, "/privacidad")
    texto = salida.getvalue()
    assert "propia" in texto and "nube" in texto and "loc" in texto and "bloqueado" in texto
    await comando(estado, "/privacidad local")
    assert config.privacidad.nivel == "local"
    await comando(estado, "/privacidad propia")
    assert config.privacidad.nivel == "propia" and "se enviará" in salida.getvalue()
    await comando(estado, "/privacidad abierta")
    assert config.privacidad.nivel == "propia" and "config.toml" in salida.getvalue()
    await comando(estado, "/privacidad secreta")
    assert "abierta" in salida.getvalue().splitlines()[-1]


async def test_cmd_privacidad_no_muestra_la_url_completa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_F9_URL", "https://abc.trycloudflare.com/v1/secreto")
    kaggle = Perfil("kaggle", "openai", base_url_env="PZ_F9_URL", ubicacion="propia", modelos=["m"])
    estado, salida = estado_real(tmp_path, config_con(tmp_path, kaggle), {})
    await comando(estado, "/privacidad")
    assert "abc.trycloudflare.com" in salida.getvalue() and "secreto" not in salida.getvalue()


async def test_model_marca_los_bloqueados(tmp_path: Path) -> None:
    config = config_con(tmp_path, perfil_nube(), perfil_local(), nivel="local")
    estado, salida = estado_real(tmp_path, config, {})
    await comando(estado, "/model")
    lineas = salida.getvalue().splitlines()
    assert any("nube" in li and "bloqueado por privacidad" in li for li in lineas)
    assert not any("loc" in li and "bloqueado" in li for li in lineas)


def test_aviso_al_arrancar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    ruta = escribir(tmp_path / "config.toml", "privacidad='local'\nmodelo_por_defecto='nube:m'\n" + PERFILES_TOML)
    proy = tmp_path / "proy"
    proy.mkdir()
    monkeypatch.chdir(proy)
    cli.main(["--config", str(ruta), "-p", "hola", "--sin-sesion"])
    assert "Modo privado: local" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("nivel", "perfil", "trust"),
    [
        ("local", perfil_local(), False),
        ("propia", perfil_local(), False),
        ("abierta", perfil_local(), True),
        ("propia", Perfil("k", "openai", base_url="https://k.trycloudflare.com/v1", ubicacion="propia"), True),
    ],
)
def test_trust_env(tmp_path: Path, nivel: str, perfil: Perfil, trust: bool) -> None:
    config = config_con(tmp_path, perfil, nivel=nivel)
    p = crear_proveedor(perfil, config, Redactor())
    url, _ = p._preparar()
    assert p._cliente(url).trust_env is trust


# --- 21. reanudar sesiones ----------------------------------------------------------------------------


def estado_sesion(tmp_path: Path, raiz: Path, dir_ses: Path, proveedor=None, nivel: str = "abierta"):
    raiz.mkdir(parents=True, exist_ok=True)
    proveedor = proveedor or ProveedorSimulado([[TextoDelta("ok"), Fin("stop")]] * 5)
    config = config_con(tmp_path, perfil_local(), nivel=nivel, permisos="solo_lectura")
    estado = Estado(
        config,
        Console(file=io.StringIO(), width=200),
        fabrica=lambda *_: proveedor,
        raiz=raiz,
        guardar_sesion=True,
        dir_sesiones=dir_ses,
    )
    estado.elegir_modelo("loc:m")
    return estado


def eventos_de(ruta: Path) -> list[dict]:
    return [json.loads(li) for li in ruta.read_text(encoding="utf-8").splitlines() if li.strip()]


async def test_sesion_de_a_reanudada_en_b_sigue_local(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "datos del cliente")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    tipos = [e["tipo"] for e in eventos_de(ruta)]
    assert tipos[:2] == ["inicio", "privacidad"]
    assert eventos_de(ruta)[1]["suelo"] == "local"
    eb = estado_sesion(tmp_path, b, dir_ses)
    eb.reanudar(sesiones.leer(ruta))
    assert eb.config.privacidad.nivel == "local" and eb.config.privacidad.suelo == "local"
    eb.cerrar_sesion()


async def test_reanudar_desde_otra_raiz_con_proyecto(tmp_path: Path) -> None:
    """La sesión de A no guardó suelo (antigua) pero A tiene privacidad.toml: se lee el de la raíz."""
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'propia'\n")
    eb = estado_sesion(tmp_path, b, dir_ses)
    eb.reanudar(sesiones.leer(ruta))
    assert eb.config.privacidad.suelo == "propia"
    eb.cerrar_sesion()


async def test_b_a_b_conserva_el_suelo(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    eb = estado_sesion(tmp_path, b, dir_ses)
    await turno(eb, "hola desde B")
    ruta = eb.sesion.ruta
    eb.cerrar_sesion()
    ea = estado_sesion(tmp_path, a, dir_ses)
    ea.reanudar(sesiones.leer(ruta))
    await turno(ea, "datos de A")
    ea.cerrar_sesion()
    eb2 = estado_sesion(tmp_path, b, dir_ses)
    eb2.reanudar(sesiones.leer(ruta))
    assert eb2.config.privacidad.suelo == "local"
    eb2.cerrar_sesion()


async def test_suelo_repetido_en_mensajes_si_se_pierde_el_evento(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a = tmp_path / "A"
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "datos")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    lineas = [li for li in ruta.read_text(encoding="utf-8").splitlines() if '"privacidad"' not in li]
    ruta.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    assert any(e.get("suelo") == "local" for e in eventos_de(ruta) if e["tipo"] == "mensajes")
    assert sesiones.leer(ruta).suelo == "local"


@pytest.mark.parametrize(
    "evento",
    [
        {"tipo": "privacidad", "suelo": "secreta", "nivel": "abierta"},
        {"tipo": "privacidad", "nivel": "abierta"},
        {"tipo": "privacidad", "suelo": 3, "nivel": "abierta"},
    ],
)
def test_evento_privacidad_invalido_cuenta_como_local(tmp_path: Path, evento: dict) -> None:
    ruta = tmp_path / "abc.jsonl"
    inicio = {"v": sesiones.VERSION_FORMATO, "t": "x", "tipo": "inicio", "raiz": str(tmp_path), "modelo": None}
    lineas = [inicio, {"v": sesiones.VERSION_FORMATO, "t": "x", **evento}]
    ruta.write_text("".join(json.dumps(li) + "\n" for li in lineas), encoding="utf-8")
    assert sesiones.leer(ruta).suelo == "local"


def test_sesion_sin_evento_cuenta_como_abierta(tmp_path: Path) -> None:
    ruta = tmp_path / "abc.jsonl"
    inicio = {"v": sesiones.VERSION_FORMATO, "t": "x", "tipo": "inicio", "raiz": str(tmp_path), "modelo": None}
    ruta.write_text(json.dumps(inicio) + "\n", encoding="utf-8")
    datos = sesiones.leer(ruta)
    assert datos.suelo == "abierta" and datos.nivel_max == "abierta"


def test_crear_sin_pasos_no_escribe_nada(tmp_path: Path) -> None:
    s = sesiones.Sesion.crear(tmp_path, None, lambda x: x, tmp_path / "ses", suelo="local", nivel="local")
    try:
        assert not s.ruta.exists()
    finally:
        s.cerrar()


def test_fallo_al_escribir_el_evento_en_continuar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = sesiones.Sesion.crear(tmp_path, None, lambda x: x, tmp_path / "ses")
    from panzuda.mensajes import Mensaje

    s.guardar_historial([Mensaje("user", "hola")])
    s.cerrar()
    datos = sesiones.leer(s.ruta)

    def falla(self, evento):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sesiones.Sesion, "_escribir", falla)
    with pytest.raises(sesiones.ErrorSesion):
        sesiones.Sesion.continuar(datos, lambda x: x, suelo="local", nivel="local")
    monkeypatch.undo()
    otra, _ = sesiones.Sesion.continuar(datos, lambda x: x)  # el bloqueo se soltó
    otra.cerrar()


async def test_raiz_malformada_en_la_sesion_da_error_de_sesion(tmp_path: Path) -> None:
    import dataclasses

    dir_ses = tmp_path / "ses"
    ea = estado_sesion(tmp_path, tmp_path / "A", dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    datos = dataclasses.replace(sesiones.leer(ruta), raiz="C:\\mal\x00raiz")
    eb = estado_sesion(tmp_path, tmp_path / "B", dir_ses)
    with pytest.raises(sesiones.ErrorSesion, match="privacidad"):
        eb.reanudar(datos)
    eb.cerrar_sesion()


async def test_proyecto_invalido_en_la_raiz_de_la_sesion_impide_reanudar(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = [\n")
    eb = estado_sesion(tmp_path, b, dir_ses)
    await turno(eb, "sesión actual de B")
    actual = eb.sesion
    with pytest.raises(sesiones.ErrorSesion, match="privacidad"):
        eb.reanudar(sesiones.leer(ruta))
    assert eb.sesion is actual  # la sesión actual sigue intacta
    eb.cerrar_sesion()


async def test_resume_cli_con_proyecto_invalido_codigo_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = [\n")
    b.mkdir()
    monkeypatch.chdir(b)
    monkeypatch.setattr(sesiones, "dir_sesiones", lambda: dir_ses)
    config = escribir(tmp_path / "config.toml", PERFILES_TOML)
    assert cli.main(["--config", str(config), "--resume", ruta.stem, "-p", "x"]) == 2


async def test_aviso_de_nivel_max_al_reanudar(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a = tmp_path / "A"
    ea = estado_sesion(tmp_path, a, dir_ses)
    await comando(ea, "/privacidad local")
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    assert sesiones.leer(ruta).nivel_max == "local"
    eb = estado_sesion(tmp_path, a, dir_ses)
    avisos = eb.reanudar(sesiones.leer(ruta))
    assert eb.config.privacidad.nivel == "abierta"
    assert any("/privacidad local" in av for av in avisos)
    eb.cerrar_sesion()


async def test_sesion_nueva_restablece_el_suelo(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a, b = tmp_path / "A", tmp_path / "B"
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    eb = estado_sesion(tmp_path, b, dir_ses)
    await comando(eb, f"/sesion reanudar {ruta.stem}")
    assert eb.config.privacidad.suelo == "local"
    await comando(eb, "/sesion nueva")
    assert eb.config.privacidad.suelo == "abierta" and eb.config.privacidad.nivel == "local"
    eb.cerrar_sesion()


async def test_sesion_reanudar_cierra_los_mcp_no_permitidos(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    a = tmp_path / "A"
    escribir(a / ".panzuda" / "privacidad.toml", "nivel = 'local'\n")
    ea = estado_sesion(tmp_path, a, dir_ses)
    await turno(ea, "hola")
    ruta = ea.sesion.ruta
    ea.cerrar_sesion()
    estado, salida = estado_mcp(tmp_path, "propia", "abierta")
    estado.guardar_sesion, estado.dir_sesiones = True, dir_ses
    try:
        await estado.conectar_mcp()
        assert "x" in estado.servidores_mcp
        await comando(estado, f"/sesion reanudar {ruta.stem}")
        assert estado.config.privacidad.nivel == "local"
        assert "x" not in estado.servidores_mcp
    finally:
        await estado.cerrar_mcp()
        estado.cerrar_sesion()


def test_no_hay_otros_clientes_http() -> None:
    """Todo el HTTP a modelos vive en proveedores/ (spec §5)."""
    raiz = Path(__file__).parent.parent / "src" / "panzuda"
    usos = []
    for archivo in raiz.rglob("*.py"):
        texto = archivo.read_text(encoding="utf-8")
        for patron in ("AsyncClient(", "AsyncAnthropic(", "urllib.request", "http.client"):
            if patron in texto:
                usos.append((archivo.relative_to(raiz).as_posix(), patron))
    assert sorted(usos) == [("proveedores/anthropic.py", "AsyncAnthropic("), ("proveedores/base.py", "AsyncClient(")]


# --- defensas que las bibliotecas actuales no ejercitan (simuladas) ------------------------------


class _UrlFalsa:
    def __init__(self, host: str) -> None:
        self.host = host


@pytest.mark.parametrize(
    ("conecta", "url", "esperado"),
    [
        ("127.0.0.1", "http://evil.com/", "nube"),  # httpx conectaría a una IP local que urlsplit no ve
        ("localhost", "http://evil.com/", "nube"),  # nombres distintos
        ("10.0.0.1", "http://127.0.0.1/", "nube"),  # IP distintas
        ("LOCALHOST", "http://localhost/", "local"),  # mayúsculas
        ("fe80::1%25eth0", "http://[fe80::1%eth0]/", "local"),  # la zona se ignora
    ],
)
def test_clase_url_compara_el_host_de_httpx(monkeypatch: pytest.MonkeyPatch, conecta: str, url: str, esperado) -> None:
    import panzuda.privacidad as priv

    monkeypatch.setattr(priv.httpx, "URL", lambda _u: _UrlFalsa(conecta))
    assert clase_url(url) == esperado


def test_panzuda_archivo_tambien_si_lstat_dice_que_no_existe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """En Windows, lstat('.panzuda/privacidad.toml') con .panzuda archivo da FileNotFoundError."""
    import panzuda.privacidad as priv

    escribir(tmp_path / ".panzuda", "x")
    original = priv.os.lstat

    def lstat(ruta, *a, **k):
        if Path(ruta).name == "privacidad.toml":
            raise FileNotFoundError(2, "no existe", str(ruta))
        return original(ruta, *a, **k)

    monkeypatch.setattr(priv.os, "lstat", lstat)
    with pytest.raises(ErrorConfig):
        cargar_nivel_proyecto(tmp_path)


def test_continuar_combina_con_lo_releido(tmp_path: Path) -> None:
    from panzuda.mensajes import Mensaje

    s = sesiones.Sesion.crear(tmp_path, None, lambda x: x, tmp_path / "ses", suelo="local", nivel="local")
    s.guardar_historial([Mensaje("user", "hola")])
    s.cerrar()
    datos = sesiones.leer(s.ruta)
    datos.suelo = "abierta"  # como si se hubiera leído antes de que otro proceso lo subiera
    otra, releidos = sesiones.Sesion.continuar(datos, lambda x: x, suelo="abierta", nivel="abierta")
    try:
        assert otra.suelo == "local" and releidos.suelo == "local"
    finally:
        otra.cerrar()
