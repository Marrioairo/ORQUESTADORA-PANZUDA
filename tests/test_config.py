import os
import sys
from pathlib import Path

import pytest

from panzuda.config import ErrorConfig, Perfil, cargar, comprobar_envio_clave, separar_modelo

VALIDA = """
modelo_por_defecto = "deepseek:deepseek-chat"

[proveedores.deepseek]
tipo = "openai"
base_url = "https://api.deepseek.com/v1"
clave_env = "DEEPSEEK_API_KEY"
reenviar_razonamiento = "siempre"
modelos = ["deepseek-chat", "deepseek-reasoner"]

[proveedores.kaggle]
tipo = "openai"
base_url_env = "PANZUDA_URL_KAGGLE"
clave_env = "KAGGLE_API_KEY"
herramientas = "json"

[proveedores.bonsai]
tipo = "openai"
base_url = "http://127.0.0.1:8080/v1"
arranque = ["llama-server", "-m", "b.gguf", "--host", "127.0.0.1"]
"""


def escribir(tmp_path: Path, texto: str) -> Path:
    ruta = tmp_path / "config.toml"
    ruta.write_text(texto, encoding="utf-8")
    return ruta


def test_carga_valida(tmp_path: Path) -> None:
    c = cargar(escribir(tmp_path, VALIDA))
    assert set(c.perfiles) == {"deepseek", "kaggle", "bonsai"}
    assert c.modelo_por_defecto == "deepseek:deepseek-chat"
    assert c.perfiles["kaggle"].herramientas == "json"
    assert c.permisos == "preguntar"
    assert c.avisos == []


def test_sin_archivo_da_aviso_y_ningun_perfil(tmp_path: Path) -> None:
    c = cargar(tmp_path / "no_existe.toml")
    assert c.perfiles == {}
    assert c.modelo_por_defecto is None
    assert "No existe" in c.avisos[0]


@pytest.mark.parametrize(
    ("texto", "fragmento"),
    [
        ("esto no es toml = = ", "no es TOML"),
        ("[proveedores.x]\ntipo='rara'\nbase_url='https://a'", "tipo"),
        ("[proveedores.x]\ntipo='openai'", "base_url"),
        ("[proveedores.x]\ntipo='openai'\nbase_url='ftp://a'", "URL inválida"),
        ("[proveedores.x]\ntipo='openai'\nbase_url='https://a'\nherramientas='magia'", "herramientas"),
        ("[proveedores.x]\ntipo='openai'\nbase_url='https://a'\nclave='sk-123'", "claves desconocidas"),
        ("[proveedores.x]\ntipo='openai'\nbase_url='https://a'\nreenviar_razonamiento='a'", "reenviar"),
        ("permisos='todo'", "permisos"),
        ("otra=1", "claves desconocidas"),
        (
            "[proveedores.x]\ntipo='openai'\nbase_url='http://127.0.0.1:8080'\n"
            "arranque=['llama-server','--host','0.0.0.0']",
            "loopback",
        ),
        (
            "[proveedores.x]\ntipo='openai'\nbase_url='http://127.0.0.1:8080'\n"
            "arranque=['llama-server','--host=192.168.1.2']",
            "loopback",
        ),
        ("[proveedores.x]\ntipo='openai'\nbase_url='https://a.com'\narranque=['llama-server']", "loopback"),
    ],
)
def test_configuraciones_invalidas(tmp_path: Path, texto: str, fragmento: str) -> None:
    with pytest.raises(ErrorConfig, match=fragmento):
        cargar(escribir(tmp_path, texto))


def test_modelo_por_defecto_inexistente_es_aviso_no_error(tmp_path: Path) -> None:
    c = cargar(escribir(tmp_path, VALIDA.replace("deepseek:deepseek-chat", "nadie:x")))
    assert c.modelo_por_defecto is None
    assert any("modelo_por_defecto" in a for a in c.avisos)


def test_separar_modelo_con_dos_puntos(config_basica) -> None:
    assert separar_modelo("local:qwen2.5-coder:7b", config_basica.perfiles) == ("local", "qwen2.5-coder:7b")
    with pytest.raises(ErrorConfig):
        separar_modelo("deepseek", config_basica.perfiles)
    with pytest.raises(ErrorConfig):
        separar_modelo("otro:x", config_basica.perfiles)


def test_resolver_url_prioridades() -> None:
    p = Perfil("kaggle", "openai", base_url_env="PZ_URL")
    with pytest.raises(ErrorConfig, match="/proveedor url kaggle"):
        p.resolver_url(entorno={})
    assert p.resolver_url(entorno={"PZ_URL": "https://a.trycloudflare.com/v1/"}) == "https://a.trycloudflare.com/v1"
    assert (
        p.resolver_url("https://b.trycloudflare.com/v1", {"PZ_URL": "https://a.x"}) == "https://b.trycloudflare.com/v1"
    )


def test_clave_vacia_es_error(config_basica) -> None:
    perfil = config_basica.perfiles["deepseek"]
    with pytest.raises(ErrorConfig, match="PZ_TEST_KEY"):
        config_basica.clave(perfil, entorno={"PZ_TEST_KEY": "  "})
    assert config_basica.clave(perfil, entorno={"PZ_TEST_KEY": "sk-1234567"}) == "sk-1234567"
    assert config_basica.clave(config_basica.perfiles["local"], entorno={}) is None


def _dir_usuario(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    d = tmp_path / "xdg" / "panzuda"
    d.mkdir(parents=True)
    return d


def test_clave_desde_secrets_del_usuario(tmp_path: Path, monkeypatch) -> None:
    secretos = _dir_usuario(tmp_path, monkeypatch) / "secrets.toml"
    secretos.write_text('DEEPSEEK_API_KEY = "sk-de-archivo"\n', encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(secretos, 0o600)
    c = cargar(escribir(tmp_path, VALIDA))
    assert c.clave(c.perfiles["deepseek"], entorno={}) == "sk-de-archivo"


def test_no_lee_secrets_junto_a_un_config_arbitrario(tmp_path: Path, monkeypatch) -> None:
    _dir_usuario(tmp_path, monkeypatch)  # sin secrets.toml del usuario
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "secrets.toml").write_text('DEEPSEEK_API_KEY = "sk-del-repo"\n', encoding="utf-8")
    c = cargar(escribir(repo, VALIDA))
    assert c.secretos == {}


@pytest.mark.skipif(sys.platform == "win32", reason="permisos POSIX")
def test_secrets_con_permisos_laxos_se_rechaza(tmp_path: Path, monkeypatch) -> None:
    secretos = _dir_usuario(tmp_path, monkeypatch) / "secrets.toml"
    secretos.write_text('X = "y"\n', encoding="utf-8")
    os.chmod(secretos, 0o644)
    with pytest.raises(ErrorConfig, match="chmod 600"):
        cargar(escribir(tmp_path, VALIDA))


def test_d7_clave_por_http_lan_se_rechaza() -> None:
    p = Perfil("lan", "ollama", base_url="http://192.168.100.16:11434", clave_env="X")
    with pytest.raises(ErrorConfig, match="HTTPS"):
        comprobar_envio_clave(p, p.base_url, tiene_clave=True)
    comprobar_envio_clave(p, p.base_url, tiene_clave=False)  # LAN sin clave: permitido
    comprobar_envio_clave(p, "http://127.0.0.1:11434", tiene_clave=True)  # loopback: permitido
