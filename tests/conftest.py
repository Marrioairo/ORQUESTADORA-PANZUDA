from __future__ import annotations

from pathlib import Path

import pytest

from panzuda.config import Config, Perfil


@pytest.fixture
def config_basica(tmp_path: Path) -> Config:
    perfiles = {
        "deepseek": Perfil(
            "deepseek",
            "openai",
            base_url="https://api.deepseek.com/v1",
            clave_env="PZ_TEST_KEY",
            reenviar_razonamiento="siempre",
            modelos=["deepseek-chat"],
        ),
        "local": Perfil("local", "ollama", base_url="http://127.0.0.1:11434", modelos=["qwen2.5-coder:7b"]),
    }
    return Config(ruta=tmp_path / "config.toml", perfiles=perfiles)
