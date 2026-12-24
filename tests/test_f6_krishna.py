"""F6.1: los ejemplos de Krishna cargan, preguntan y ejecutan sin cambiar código de panzuda."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from panzuda.config import cargar
from panzuda.herramientas import Contexto, ErrorHerramienta
from panzuda.herramientas.cli import herramienta_cli
from panzuda.herramientas.rutas import Confinamiento
from panzuda.permisos import Decision, Politica, Reglas, cargar_reglas_proyecto

EJEMPLOS = Path(__file__).parent.parent / "ejemplos"
NOMBRES = {"krishna_auditoria", "krishna_escudo", "krishna_boveda", "krishna_mision"}
ID = "KS-MISSION-0123456789AB"


def declaraciones(tmp_path: Path, sistema: str, krishna: Path | None = None) -> dict:
    texto = (EJEMPLOS / f"krishna-{sistema}.toml").read_text(encoding="utf-8")
    # El intérprete se sustituye siempre: una ruta de Windows no es absoluta en Linux, ni al revés.
    python = Path(os.environ.get("KRISHNA_PYTHON") or sys.executable).as_posix()
    texto = texto.replace("C:/Python314/python.exe", python).replace("/usr/bin/python3", python)
    if krishna:
        texto = texto.replace("/usr/share/negrita/krishna.py", krishna.as_posix())
    ruta = tmp_path / "config.toml"
    ruta.write_text(
        '[proveedores.local]\ntipo = "ollama"\nbase_url = "http://127.0.0.1:11434"\n' + texto, encoding="utf-8"
    )
    return cargar(ruta).herramientas_cli


@pytest.mark.parametrize("sistema", ["windows", "linux"])
def test_ejemplo_declara_las_cuatro_consultas(tmp_path: Path, sistema: str) -> None:
    decl = declaraciones(tmp_path, sistema)
    assert set(decl) == NOMBRES
    assert decl["krishna_mision"].construir_argv({"id": ID})[-2:] == ["mision", ID]
    with pytest.raises(ErrorHerramienta):
        decl["krishna_mision"].construir_argv({"id": "--help"})


@pytest.mark.parametrize(
    ("modo", "esperada"),
    [("preguntar", Decision.PREGUNTAR), ("automatico", Decision.PERMITIR), ("solo_lectura", Decision.DENEGAR)],
)
def test_permisos_segun_el_modo(tmp_path: Path, modo: str, esperada: Decision) -> None:
    politica = Politica(modo, Confinamiento(tmp_path))
    for decl in declaraciones(tmp_path, "linux").values():
        args = {"id": ID} if decl.parametros else {}
        assert politica.evaluar(herramienta_cli(decl), args)[0] is esperada


def test_un_proyecto_puede_denegarlas(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").mkdir()
    reglas = json.dumps([f"{n}(*)" for n in sorted(NOMBRES)])
    (tmp_path / ".panzuda" / "permisos.toml").write_text(f"denegar = {reglas}\n", encoding="utf-8")
    decl = declaraciones(tmp_path, "linux")
    denegar, avisos = cargar_reglas_proyecto(tmp_path, frozenset(decl))
    politica = Politica("automatico", Confinamiento(tmp_path), Reglas(denegar=denegar))
    assert not avisos
    assert politica.evaluar(herramienta_cli(decl["krishna_escudo"]), {})[0] is Decision.DENEGAR


async def test_ejecuta_y_devuelve_el_json(tmp_path: Path) -> None:
    """Con KRISHNA_PY y KRISHNA_PYTHON usa el Krishna real; si no, uno de prueba."""
    real = os.environ.get("KRISHNA_PY")
    falso = tmp_path / "krishna.py"
    falso.write_text("import json, sys\nprint(json.dumps({'tipo': sys.argv[2]}))\n", encoding="utf-8")
    decl = declaraciones(tmp_path, "linux", Path(real) if real else falso)
    proyecto = tmp_path / "proyecto"
    proyecto.mkdir()
    for nombre in ("auditoria", "escudo", "boveda"):
        salida = await herramienta_cli(decl[f"krishna_{nombre}"]).ejecutar({}, Contexto(Confinamiento(proyecto)))
        inicio = salida.index("{")
        assert json.JSONDecoder().raw_decode(salida[inicio:])[0]["tipo"] == nombre
