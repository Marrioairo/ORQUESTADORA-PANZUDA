"""Política de permisos de F3 (spec §6.2, §9.2 F3)."""

from pathlib import Path

import pytest

from panzuda.herramientas import registro_completo
from panzuda.herramientas.rutas import Confinamiento, coincide_ruta
from panzuda.permisos import (
    Decision,
    Politica,
    Reglas,
    cargar_reglas_proyecto,
    comando_denegado,
    es_comando_simple,
    parsear_regla,
    parsear_reglas,
    usa_comando_codificado,
)

REG = registro_completo()
CMD = REG.obtener("ejecutar_comando")
EDITAR = REG.obtener("editar")
ESCRIBIR = REG.obtener("escribir_archivo")
LEER = REG.obtener("leer_archivo")


def politica(raiz: Path, modo: str = "preguntar", permitir=(), denegar=(), windows: bool = False) -> Politica:
    reglas = Reglas(parsear_reglas(list(permitir)), parsear_reglas(list(denegar)))
    return Politica(modo, Confinamiento(raiz, windows=windows), reglas, windows=windows)


def cmd(p: Politica, comando: str) -> Decision:
    return p.evaluar(CMD, {"comando": comando})[0]


# --- Reglas y orden -------------------------------------------------------------------


def test_parsear_regla() -> None:
    r = parsear_regla("ejecutar_comando(git status*)")
    assert (r.sujeto, r.patron) == ("ejecutar_comando", "git status*")
    for mala in ("git status", "ejecutar_comando()", "(x)", "a b(x)"):
        with pytest.raises(ValueError):
            parsear_regla(mala)


def test_permitir_aplica_a_comando_simple(tmp_path: Path) -> None:
    p = politica(tmp_path, permitir=["ejecutar_comando(git status*)", "ejecucion(pytest*)"])
    assert cmd(p, "git status") is Decision.PERMITIR
    assert cmd(p, "git status --short") is Decision.PERMITIR
    assert cmd(p, "pytest -q tests/test_x.py") is Decision.PERMITIR
    assert cmd(p, "git diff") is Decision.PREGUNTAR


def test_denegar_gana_sobre_permitir(tmp_path: Path) -> None:
    p = politica(tmp_path, "automatico", permitir=["ejecucion(git *)"], denegar=["ejecucion(git push*)"])
    decision, motivo = p.evaluar(CMD, {"comando": "git push origin main"})
    assert decision is Decision.DENEGAR and "git push*" in motivo
    assert cmd(p, "git log") is Decision.PERMITIR


def test_denegar_sin_distinguir_mayusculas(tmp_path: Path) -> None:
    p = politica(tmp_path, "automatico", denegar=["ejecutar_comando(*Remove-Item*-Recurse*)"])
    assert cmd(p, "remove-item  x  -recurse") is Decision.DENEGAR


@pytest.mark.parametrize(
    "comando",
    [
        "git status; rm x",
        "git status && rm x",
        "git status & calc",
        "git status | sh",
        "git status\nrm x",
        "git status $(rm x)",
        "git status ${HOME}",
        "git status <(rm x)",
        "git status `rm x`",
        "git status > salida",
        'git status "x"',
        "git status 'sin cerrar",
        "git status -EncodedCommand ZQBjAGgAbwA=",
    ],
)
def test_encadenamiento_obliga_a_preguntar(tmp_path: Path, comando: str) -> None:
    p = politica(tmp_path, permitir=["ejecutar_comando(git status*)"])
    assert cmd(p, comando) is Decision.PREGUNTAR


def test_comillas_simples_balanceadas_se_permiten(tmp_path: Path) -> None:
    p = politica(tmp_path, permitir=["ejecutar_comando(git log*)"])
    assert cmd(p, "git log --format='%h'") is Decision.PREGUNTAR  # % fuera de la lista blanca
    assert cmd(p, "git log --grep='arreglo x'") is Decision.PERMITIR
    assert es_comando_simple("a 'b c' d") and not es_comando_simple("a 'b")


@pytest.mark.parametrize("arg", ["-e", "-ec", "-en", "-enc", "-EncodedCommand", "/EncodedCommand", "-EC", "/enc:x"])
def test_encodedcommand_siempre_pregunta(tmp_path: Path, arg: str) -> None:
    assert usa_comando_codificado(f"powershell {arg} ZQBjAGgAbwA=")
    # Incluso en automatico y con una regla permitir que coincida.
    p = politica(tmp_path, "automatico", permitir=["ejecutar_comando(powershell*)"])
    assert cmd(p, f"powershell {arg} ZQBjAGgAbwA=") is Decision.PREGUNTAR


def test_no_es_comando_codificado() -> None:
    assert not usa_comando_codificado("git status --short")
    assert not usa_comando_codificado("python -m pytest -x")


@pytest.mark.parametrize(
    "comando",
    [
        "rm -rf /",
        "rm -rf / --no-preserve-root",
        "sudo rm -rf /*",
        "rm -fr ~",
        "rm -r -f ~/",
        "rm --recursive $HOME",
        "cd x && rm -rf /home/usuario",
        "Remove-Item -Recurse -Force C:\\",
        "Remove-Item $env:USERPROFILE -Recurse",
        "rd /s /q c:\\",
        "mkfs.ext4 /dev/sda1",
        "Format-Volume -DriveLetter D",
        "format d: /q",
        "dd if=/dev/zero of=/dev/sda",
        "git push --force origin main",
        "git push -f",
        "git push origin +main",
        "git push --force-with-lease",
    ],
)
def test_lista_de_denegados_por_defecto(tmp_path: Path, comando: str) -> None:
    assert comando_denegado(comando), comando
    assert cmd(politica(tmp_path, "automatico"), comando) is Decision.DENEGAR


@pytest.mark.parametrize(
    "comando", ["rm -rf build/", "rm -rf ./dist", "git push origin main", "Remove-Item -Recurse .\\build", "ls /"]
)
def test_comandos_normales_no_se_deniegan(comando: str) -> None:
    assert comando_denegado(comando) is None


# --- Escritura y rutas ----------------------------------------------------------------


@pytest.mark.parametrize("ruta", [".git/config", "sub/.env", ".env", ".env.local", "a/.git/hooks/pre-commit"])
def test_escritura_denegada_por_defecto(tmp_path: Path, ruta: str) -> None:
    p = politica(tmp_path, "automatico", permitir=["escritura(**)"])
    assert p.evaluar(ESCRIBIR, {"ruta": ruta, "contenido": "x"})[0] is Decision.DENEGAR
    assert p.evaluar(EDITAR, {"ruta": ruta, "antiguo": "a", "nuevo": "b"})[0] is Decision.DENEGAR


def test_escritura_en_panzuda_denegada(tmp_path: Path) -> None:
    p = politica(tmp_path, "automatico")
    assert p.evaluar(ESCRIBIR, {"ruta": ".panzuda/permisos.toml", "contenido": ""})[0] is Decision.DENEGAR


@pytest.mark.parametrize("ruta", [".ENV", ".GIT/config", "Sub/.Env.local"])
def test_windows_mayusculas_en_reglas(tmp_path: Path, ruta: str) -> None:
    p = politica(tmp_path, "automatico", windows=True)
    assert p.evaluar(ESCRIBIR, {"ruta": ruta, "contenido": "x"})[0] is Decision.DENEGAR


def test_escritura_fuera_del_directorio_se_deniega(tmp_path: Path) -> None:
    p = politica(tmp_path / "proy", "automatico")
    (tmp_path / "proy").mkdir()
    decision, motivo = p.evaluar(ESCRIBIR, {"ruta": "../fuera.txt", "contenido": "x"})
    assert decision is Decision.DENEGAR and "fuera" in motivo


def test_modos_para_escritura(tmp_path: Path) -> None:
    args = {"ruta": "a.txt", "contenido": "x"}
    assert politica(tmp_path, "solo_lectura").evaluar(ESCRIBIR, args)[0] is Decision.DENEGAR
    assert politica(tmp_path, "preguntar").evaluar(ESCRIBIR, args)[0] is Decision.PREGUNTAR
    assert politica(tmp_path, "automatico").evaluar(ESCRIBIR, args)[0] is Decision.PERMITIR


def test_solo_lectura_gana_a_permitir(tmp_path: Path) -> None:
    p = politica(tmp_path, "solo_lectura", permitir=["ejecucion(pytest*)", "escritura(**)"])
    assert cmd(p, "pytest") is Decision.DENEGAR
    assert p.evaluar(ESCRIBIR, {"ruta": "a.txt", "contenido": ""})[0] is Decision.DENEGAR


def test_permitir_por_ruta(tmp_path: Path) -> None:
    p = politica(tmp_path, permitir=["escritura(src/**)"])
    assert p.evaluar(ESCRIBIR, {"ruta": "src/a.py", "contenido": ""})[0] is Decision.PERMITIR
    assert p.evaluar(ESCRIBIR, {"ruta": "otro/a.py", "contenido": ""})[0] is Decision.PREGUNTAR


def test_escribir_sensible_no_se_autopermite(tmp_path: Path) -> None:
    p = politica(tmp_path, permitir=["escritura(**)"])
    assert p.evaluar(ESCRIBIR, {"ruta": "certs/x.pem", "contenido": ""})[0] is Decision.PREGUNTAR


def test_leer_sensible_sigue_preguntando_en_automatico(tmp_path: Path) -> None:
    p = politica(tmp_path, "automatico", permitir=["lectura(**)"])
    assert p.evaluar(LEER, {"ruta": "sub/.env"})[0] is Decision.PREGUNTAR


def test_coincide_ruta_casos_de_la_spec(tmp_path: Path) -> None:
    assert coincide_ruta("**/.env*", ".env", windows=False)
    assert coincide_ruta("**/.env*", "a/b/.env.local", windows=False)
    (tmp_path / "sub").mkdir()
    conf = Confinamiento(tmp_path, windows=False)
    assert coincide_ruta("**/.env*", conf.relativa(conf.resolver("sub/../.env")), windows=False)
    assert coincide_ruta("**/.env*", ".ENV", windows=True)
    assert coincide_ruta("**/.git/**", ".GIT/config", windows=True)
    assert not coincide_ruta("**/.git/**", ".GIT/config", windows=False)


# --- Sesión ('t') ---------------------------------------------------------------------


def test_permiso_de_sesion_exacto(tmp_path: Path) -> None:
    p = politica(tmp_path)
    assert p.recordar(CMD, {"comando": "pytest -q"})
    assert cmd(p, "pytest -q") is Decision.PERMITIR
    assert cmd(p, "pytest -q -x") is Decision.PREGUNTAR  # sin comodines
    assert cmd(p, "pytest -q; rm x") is Decision.PREGUNTAR
    assert p.recordar(ESCRIBIR, {"ruta": "a.txt", "contenido": ""})
    # Otra herramienta sobre la misma ruta vuelve a preguntar.
    assert p.evaluar(EDITAR, {"ruta": "a.txt", "antiguo": "a", "nuevo": "b"})[0] is Decision.PREGUNTAR
    assert p.evaluar(ESCRIBIR, {"ruta": "./a.txt", "contenido": "y"})[0] is Decision.PERMITIR


def test_permiso_de_sesion_no_para_sensibles_ni_codificados(tmp_path: Path) -> None:
    p = politica(tmp_path)
    assert not p.recordar(ESCRIBIR, {"ruta": "x.key", "contenido": ""})
    assert not p.recordar(CMD, {"comando": "powershell -enc AAAA"})
    assert not p.recordar(LEER, {"ruta": "README.md"})


def test_denegar_gana_sobre_sesion(tmp_path: Path) -> None:
    p = politica(tmp_path, denegar=["ejecucion(*curl*)"])
    p.recordar(CMD, {"comando": "curl x"})
    assert cmd(p, "curl x") is Decision.DENEGAR


# --- Reglas del proyecto --------------------------------------------------------------


def test_reglas_del_proyecto_solo_restringen(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").mkdir()
    (tmp_path / ".panzuda" / "permisos.toml").write_text(
        'permitir = ["ejecucion(*)", "escritura(**)"]\ndenegar = ["ejecucion(make*)"]\n', encoding="utf-8"
    )
    denegar, avisos = cargar_reglas_proyecto(tmp_path)
    assert [r.texto for r in denegar] == ["ejecucion(make*)"]
    assert any("permitir" in a and "ignora" in a for a in avisos)
    p = Politica("preguntar", Confinamiento(tmp_path, windows=False), Reglas([], denegar), windows=False)
    assert cmd(p, "ls") is Decision.PREGUNTAR  # el permitir del proyecto no amplía
    assert cmd(p, "make all") is Decision.DENEGAR


def test_reglas_del_proyecto_invalidas_se_ignoran_con_aviso(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").mkdir()
    (tmp_path / ".panzuda" / "permisos.toml").write_text("denegar = [1]\n", encoding="utf-8")
    denegar, avisos = cargar_reglas_proyecto(tmp_path)
    assert denegar == [] and avisos


# --- Correcciones de la revisión Goldfish de F3 ---------------------------------------


@pytest.mark.parametrize("ruta", [".GIT/config", ".Git/hooks/pre-commit", ".ENV", ".Panzuda/permisos.toml"])
def test_denegar_rutas_sin_mayusculas_tambien_en_linux(tmp_path: Path, ruta: str) -> None:
    # Sistemas de archivos sin distinción de mayúsculas (WSL /mnt/c, exFAT…) también en Linux.
    p = politica(tmp_path, "automatico", permitir=["escritura(**)"], windows=False)
    assert p.evaluar(ESCRIBIR, {"ruta": ruta, "contenido": "x"})[0] is Decision.DENEGAR


@pytest.mark.parametrize("ruta", ["id_rsa", "secrets.toml", "x.pem", "a/b.key"])
def test_escritura_sensible_pregunta_incluso_en_automatico(tmp_path: Path, ruta: str) -> None:
    p = politica(tmp_path, "automatico", permitir=["escritura(**)"])
    decision, motivo = p.evaluar(ESCRIBIR, {"ruta": ruta, "contenido": ""})
    assert decision is Decision.PREGUNTAR and "sensible" in motivo


def test_lista_blanca_rechaza_salto_de_linea_final(tmp_path: Path) -> None:
    assert not es_comando_simple("pytest -q\n")
    p = politica(tmp_path, permitir=["ejecucion(pytest*)"])
    assert cmd(p, "pytest -q\n") is Decision.PREGUNTAR


def test_regla_con_sujeto_desconocido_se_rechaza() -> None:
    with pytest.raises(ValueError, match="no es una herramienta"):
        parsear_regla("ejecutar(pytest*)")
    assert parsear_regla("editar(src/**)").sujeto == "editar"


# --- Segunda ronda Goldfish ------------------------------------------------------------


def test_regla_invalida_del_proyecto_no_anula_las_demas(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").mkdir()
    (tmp_path / ".panzuda" / "permisos.toml").write_text(
        'denegar = ["ejecucion(*curl*)", "Bash(rm*)", "escritura(src/**)", 3]\n', encoding="utf-8"
    )
    denegar, avisos = cargar_reglas_proyecto(tmp_path)
    assert [r.texto for r in denegar] == ["ejecucion(*curl*)", "escritura(src/**)"]
    assert len(avisos) == 2 and any("Bash" in a for a in avisos)


@pytest.mark.parametrize("ruta", ["ID_RSA", "x.PEM", "Secrets.toml", "my_Credentials.json", "sub/.ENV"])
def test_sensibles_sin_mayusculas_tambien_en_linux(tmp_path: Path, ruta: str) -> None:
    p = politica(tmp_path, "automatico", permitir=["escritura(**)"], windows=False)
    assert p.evaluar(LEER, {"ruta": ruta})[0] is Decision.PREGUNTAR
    # .env* además tiene la escritura denegada por defecto (denegar gana).
    esperado = Decision.DENEGAR if ruta.lower().endswith(".env") else Decision.PREGUNTAR
    assert p.evaluar(ESCRIBIR, {"ruta": ruta, "contenido": ""})[0] is esperado
