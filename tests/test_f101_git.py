"""F10.1: integración con git (spec docs/designs/2026-12-19-f101-git.md).

Las pruebas usan repositorios temporales y el git del sistema. La config global de git se aísla con
un HOME temporal fuera de la raíz; los marcadores demuestran que nada del modelo se ejecuta.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_f10_cambios_pruebas import cmd_python
from test_f55_cli import llamada, preparar_estado, texto

from panzuda.cambios import RegistroCambios
from panzuda.git import (
    ErrorGit,
    EstadoGit,
    abrir_repo,
    clave_peligrosa,
    validar_mensaje,
)
from panzuda.herramientas import Contexto, registro_completo
from panzuda.herramientas.cli import path_seguro
from panzuda.herramientas.git import GIT_DIFF, GIT_ESTADO, GIT_LOG
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import ErrorProveedor, Fin
from panzuda.permisos import Decision, Politica, Reglas
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import comando, turno

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="git no está instalado")
POSIX = sys.platform != "win32"
solo_posix = pytest.mark.skipif(not POSIX, reason="ejecutables y enlaces de prueba solo en POSIX")


# --- utilidades ---------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def entorno_aislado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """HOME, datos y config de git de prueba, fuera del proyecto (tmp_path/proy)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GNUPGHOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "datos"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "datos"))
    for nombre in list(os.environ):
        if nombre.upper().startswith("GIT_"):
            monkeypatch.delenv(nombre, raising=False)
    return home


def g(cwd: Path, *args: str, entrada: bytes | None = None) -> str:
    r = subprocess.run([GIT or "git", *args], cwd=cwd, input=entrada, capture_output=True, check=True)
    return r.stdout.decode("utf-8", errors="replace")


def crear_repo(raiz: Path, *, commit: bool = True) -> Path:
    raiz.mkdir(parents=True, exist_ok=True)
    g(raiz, "init", "-q", "-b", "main")
    g(raiz, "config", "user.name", "Prueba")
    g(raiz, "config", "user.email", "prueba@example.invalid")
    g(raiz, "config", "commit.gpgsign", "false")
    if commit:
        (raiz / "base.txt").write_text("base\n", encoding="utf-8")
        g(raiz, "add", "base.txt")
        g(raiz, "commit", "-q", "-m", "inicial")
    return raiz


def ctx_git(raiz: Path, cambios: RegistroCambios | None = None) -> Contexto:
    return Contexto(Confinamiento(raiz), cambios=cambios, git=EstadoGit())


async def preparado(raiz: Path, cambios: RegistroCambios | None = None) -> Contexto:
    ctx = ctx_git(raiz, cambios)
    assert ctx.git is not None
    await ctx.git.preparar(ctx)
    return ctx


def marcador_script(dir_: Path, nombre: str, marcador: Path) -> Path:
    """Ejecutable POSIX que crea ``marcador`` y no hace nada más."""
    dir_.mkdir(parents=True, exist_ok=True)
    s = dir_ / nombre
    s.write_text(f"#!/bin/sh\ntouch '{marcador}'\ncat\n", encoding="utf-8")
    s.chmod(0o755)
    return s


def config_global(home: Path, texto_: str) -> None:
    (home / ".gitconfig").write_text(texto_, encoding="utf-8")


def ultimo_commit(raiz: Path) -> tuple[str, list[str]]:
    asunto = g(raiz, "log", "-1", "--format=%s").strip()
    archivos = g(raiz, "show", "--name-only", "--format=", "HEAD").split()
    return asunto, archivos


def numero_commits(raiz: Path) -> int:
    return int(g(raiz, "rev-list", "--count", "HEAD").strip())


def estado_repo(tmp_path: Path, guion: list, *, permisos: str = "automatico", respuestas: tuple[str, ...] = ()):
    """Estado del REPL con la raíz tmp_path/proy ya convertida en repositorio ANTES de crearlo."""
    crear_repo(tmp_path / "proy")
    prov = ProveedorSimulado(guion)
    estado, salida, sesion = preparar_estado(tmp_path, "", {"a": prov}, permisos=permisos, respuestas=respuestas)
    estado.preguntar = sesion.prompt_async
    return estado, salida, sesion, prov


def guion_edita(ruta: str, antiguo: str, nuevo: str, final: str = "hecho") -> list:
    return [[llamada("e1", "editar", ruta=ruta, antiguo=antiguo, nuevo=nuevo), Fin("tool_calls")], texto(final)]


def guion_escribe(ruta: str, contenido: str, final: str = "hecho") -> list:
    return [[llamada("w1", "escribir_archivo", ruta=ruta, contenido=contenido), Fin("tool_calls")], texto(final)]


# --- 1. invocación segura -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "clave",
    [
        "core.fsmonitor",
        "filter.x.clean",
        "filter.x.process",
        "include.path",
        "includeIf.gitdir:/x.path",
        "diff.x.textconv",
        "diff.x.command",
        "merge.x.driver",
        "core.worktree",
        "core.sshCommand",
        "credential.helper",
        "gpg.program",
        "pager.status",
        "core.hooksPath",
        "sequence.editor",
        "core.alternateRefsCommand",
        "uploadpack.packObjectsHook",
    ],
)
def test_claves_peligrosas(clave: str) -> None:
    assert clave_peligrosa(clave)


@pytest.mark.parametrize(
    "clave", ["user.name", "user.email", "commit.gpgsign", "alias.x", "core.autocrlf", "init.defaultbranch"]
)
def test_claves_inofensivas(clave: str) -> None:
    assert not clave_peligrosa(clave)


@pytest.mark.parametrize(
    ("clave", "valor"),
    [
        ("core.fsmonitor", "SECRETO-fsmonitor"),
        ("filter.x.clean", "SECRETO-clean"),
        ("include.path", "SECRETO-inc"),
        ("diff.x.textconv", "SECRETO-tc"),
        ("core.worktree", "/SECRETO"),
        ("core.sshCommand", "SECRETO-ssh"),
    ],
)
async def test_config_local_peligrosa_se_rechaza_sin_mostrar_valor(tmp_path: Path, clave: str, valor: str) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    g(raiz, "config", clave, valor)
    with pytest.raises(ErrorGit) as e:
        await abrir_repo(ctx)
    assert clave.lower() in str(e.value).lower() and "SECRETO" not in str(e.value)


async def test_config_local_inofensiva_se_acepta(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    g(raiz, "config", "alias.x", "!echo hola")
    ctx = await preparado(raiz)
    repo = await abrir_repo(ctx)
    assert repo.raiz == raiz.resolve()


@solo_posix
async def test_fsmonitor_anulado_aunque_falle_la_comprobacion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.git as modulo

    raiz = crear_repo(tmp_path / "proy")
    marca = tmp_path / "MARCA_fsmonitor"
    script = marcador_script(tmp_path / "fuera", "fsm", marca)
    ctx = await preparado(raiz)
    g(raiz, "config", "core.fsmonitor", str(script))
    monkeypatch.setattr(modulo, "clave_peligrosa", lambda _c: False)
    await GIT_ESTADO.ejecutar({}, ctx)
    assert not marca.exists()


async def test_hook_post_commit_no_se_ejecuta(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("nuevo.txt", "hola\n"))
    raiz = estado.confinamiento.raiz
    marca = tmp_path / "MARCA_hook"
    hook = raiz / ".git" / "hooks" / "post-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marca.as_posix()}'\n", encoding="utf-8")
    hook.chmod(0o755)
    await turno(estado, "crea nuevo.txt")
    await comando(estado, "/commit feat: añade nuevo")
    assert ultimo_commit(raiz) == ("feat: añade nuevo", ["nuevo.txt"]), salida.getvalue()
    assert not marca.exists()


@solo_posix
async def test_git_dentro_de_la_raiz_no_se_usa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = crear_repo(tmp_path / "proy")
    marca = tmp_path / "MARCA_git"
    marcador_script(raiz / "bin", "git", marca)
    monkeypatch.setenv("PATH", f"{raiz / 'bin'}:{os.environ['PATH']}")
    ctx = await preparado(raiz)
    salida = await GIT_ESTADO.ejecutar({}, ctx)
    assert "main" in salida and not marca.exists()


async def test_sin_repositorio(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="repositorio git"):
        await GIT_ESTADO.ejecutar({}, ctx)


def test_path_seguro(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    (raiz / "bin").mkdir(parents=True)
    fuera = tmp_path / "fuera"
    fuera.mkdir()
    sep = ";" if not POSIX else ":"
    valor = sep.join(["", "relativo", str(raiz / "bin"), str(fuera)])
    assert path_seguro(valor, raiz, windows=not POSIX) == str(fuera)


# --- B1: submódulos --------------------------------------------------------------------------------


@solo_posix
async def test_submodulo_con_filtro_no_ejecuta_nada(tmp_path: Path) -> None:
    sub_origen = crear_repo(tmp_path / "subrepo")
    raiz = crear_repo(tmp_path / "proy")
    g(raiz, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origen), "sm")
    g(raiz, "commit", "-q", "-m", "submódulo")
    marca = tmp_path / "MARCA_sub"
    script = marcador_script(tmp_path / "fuera", "filtro", marca)
    g(raiz / "sm", "config", "filter.x.clean", str(script))
    (raiz / "sm" / ".gitattributes").write_text("* filter=x\n", encoding="utf-8")
    (raiz / "sm" / "base.txt").write_text("cambiado\n", encoding="utf-8")
    ctx = await preparado(raiz)
    await GIT_ESTADO.ejecutar({}, ctx)
    await GIT_DIFF.ejecutar({}, ctx)
    (raiz / "x.txt").write_text("x\n", encoding="utf-8")
    repo = await abrir_repo(ctx)
    await repo.commit(["x.txt"], "feat: x")  # el commit funciona con el submódulo sucio (M-N1)
    assert ultimo_commit(raiz) == ("feat: x", ["x.txt"])
    assert not marca.exists()


# --- B2: redirección del repositorio ---------------------------------------------------------------


def borrar_arbol(ruta: Path) -> None:
    """rmtree que también borra los objetos de git, de solo lectura en Windows."""

    def quitar_solo_lectura(funcion, camino, _exc):  # noqa: ANN001
        os.chmod(camino, stat.S_IWRITE)
        funcion(camino)

    if sys.version_info >= (3, 12):
        shutil.rmtree(ruta, onexc=quitar_solo_lectura)
    else:
        shutil.rmtree(ruta, onerror=quitar_solo_lectura)


async def test_gitdir_a_repo_externo_se_rechaza(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    externo = crear_repo(tmp_path / "externo")
    borrar_arbol(raiz / ".git")
    (raiz / ".git").write_text(f"gitdir: {externo / '.git'}\n", encoding="utf-8")
    with pytest.raises(ErrorGit, match="cambió de ubicación"):
        await GIT_LOG.ejecutar({}, ctx)


async def test_repo_creado_a_mitad_de_sesion_no_lo_usa_el_modelo_pero_se_adopta(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    ctx = await preparado(raiz)
    crear_repo(raiz)
    with pytest.raises(ErrorGit, match="al arrancar"):
        await GIT_ESTADO.ejecutar({}, ctx)
    repo = await abrir_repo(ctx, adoptar=True)
    assert repo.raiz == raiz.resolve()
    assert "main" in await GIT_ESTADO.ejecutar({}, ctx)


async def test_gitdir_no_se_adopta(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    raiz.mkdir()
    ctx = await preparado(raiz)
    externo = crear_repo(tmp_path / "externo")
    (raiz / ".git").write_text(f"gitdir: {externo / '.git'}\n", encoding="utf-8")
    with pytest.raises(ErrorGit):
        await abrir_repo(ctx, adoptar=True)


async def test_alternates_nuevo_se_rechaza(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    otro = crear_repo(tmp_path / "otro")
    (raiz / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (raiz / ".git" / "objects" / "info" / "alternates").write_text(str(otro / ".git" / "objects") + "\n")
    with pytest.raises(ErrorGit, match="cambió de ubicación"):
        await abrir_repo(ctx)


# --- BN1/MN3: programas y bibliotecas en la raíz -----------------------------------------------------


@solo_posix
async def test_git_lfs_plantado_en_la_raiz_no_se_ejecuta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entorno_aislado: Path
) -> None:
    raiz = crear_repo(tmp_path / "proy")
    (raiz / "a.txt").write_text("uno\n", encoding="utf-8")
    g(raiz, "add", "a.txt")
    g(raiz, "commit", "-q", "-m", "a")
    marca = tmp_path / "MARCA_lfs"
    marcador_script(raiz / "bin", "git-lfs", marca)
    monkeypatch.setenv("PATH", f"{raiz / 'bin'}:{os.environ['PATH']}")
    config_global(
        entorno_aislado, '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\tprocess = git-lfs filter-process\n'
    )
    (raiz / ".gitattributes").write_text("*.txt filter=lfs\n", encoding="utf-8")
    (raiz / "a.txt").write_text("dos\n", encoding="utf-8")
    ctx = await preparado(raiz)
    await GIT_ESTADO.ejecutar({}, ctx)
    await GIT_DIFF.ejecutar({}, ctx)
    assert not marca.exists()


@solo_posix
async def test_ld_library_path_vacio_no_carga_de_la_raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = crear_repo(tmp_path / "proy")
    for nombre in ("libpcre2-8.so.0", "libz.so.1", "libc.so.6"):
        (raiz / nombre).write_bytes(b"")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/no-existe:")
    ctx = await preparado(raiz)
    assert "main" in await GIT_ESTADO.ejecutar({}, ctx)


async def test_git_dir_en_el_entorno_no_tiene_efecto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = crear_repo(tmp_path / "proy")
    otro = crear_repo(tmp_path / "otro")
    (otro / "o.txt").write_text("o", encoding="utf-8")
    g(otro, "add", "o.txt")
    g(otro, "commit", "-q", "-m", "COMMIT-DEL-OTRO")
    ctx = await preparado(raiz)
    monkeypatch.setenv("GIT_DIR", str(otro / ".git"))
    salida = await GIT_LOG.ejecutar({}, ctx)
    assert "inicial" in salida and "COMMIT-DEL-OTRO" not in salida


# --- BN2: configuración del usuario escribible ---------------------------------------------------------


async def test_home_dentro_de_la_raiz_se_rechaza(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = crear_repo(tmp_path / "proy")
    home = raiz / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    ctx = await preparado(tmp_path / "proy")
    # La raíz contiene la carpeta personal si la carpeta personal está dentro: se usa la raíz como home.
    monkeypatch.setenv("HOME", str(raiz))
    monkeypatch.setenv("USERPROFILE", str(raiz))
    with pytest.raises(ErrorGit, match="carpeta personal"):
        await abrir_repo(ctx)


async def test_include_global_hacia_la_raiz_se_rechaza(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    (raiz / "inc.cfg").write_text("[user]\n\tname = otro\n", encoding="utf-8")
    config_global(entorno_aislado, f"[include]\n\tpath = {(raiz / 'inc.cfg').as_posix()}\n")
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="dentro del proyecto"):
        await abrir_repo(ctx)


# --- MA1/MA2: nunca se firma ---------------------------------------------------------------------------


@solo_posix
async def test_commit_nunca_lanza_gpg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entorno_aislado: Path) -> None:
    marca_dentro, marca_fuera = tmp_path / "MARCA_gpg_dentro", tmp_path / "MARCA_gpg_fuera"
    gpg_fuera = marcador_script(tmp_path / "fuera", "gpg-falso", marca_fuera)
    config_global(
        entorno_aislado,
        f"[commit]\n\tgpgsign = true\n[user]\n\tsigningkey = CLAVE\n[gpg]\n\tprogram = {gpg_fuera}\n"
        "[log]\n\tshowSignature = true\n",
    )
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "x\n"))
    raiz = estado.confinamiento.raiz
    g(raiz, "config", "--unset", "commit.gpgsign")  # que mande la config global (firma activada)
    marcador_script(raiz / "bin", "gpg", marca_dentro)
    monkeypatch.setenv("PATH", f"{raiz / 'bin'}:{os.environ['PATH']}")
    await turno(estado, "crea n.txt")
    await comando(estado, "/commit feat: n")
    assert ultimo_commit(raiz)[0] == "feat: n", salida.getvalue()
    assert "gpgsig" not in g(raiz, "cat-file", "-p", "HEAD")
    await GIT_LOG.ejecutar({}, estado.contexto())
    assert not marca_dentro.exists() and not marca_fuera.exists()


# --- MJ1: filtros -------------------------------------------------------------------------------------


async def test_filtro_global_con_codigo_en_la_raiz_no_se_ejecuta(tmp_path: Path, entorno_aislado: Path) -> None:
    marca = tmp_path / "MARCA_nbstripout"
    py = Path(sys.executable).as_posix()
    raiz = crear_repo(tmp_path / "proy")
    (raiz / "cuaderno.ipynb").write_text("{}\n", encoding="utf-8")
    (raiz / ".gitattributes").write_text("*.ipynb filter=nbstripout\n", encoding="utf-8")
    g(raiz, "add", ".")
    g(raiz, "commit", "-q", "-m", "cuaderno")  # ya con seguimiento: status/diff/add aplicarían clean
    config_global(entorno_aislado, f'[filter "nbstripout"]\n\tclean = "{py}" -m nbstripout\n\trequired = true\n')
    (raiz / "nbstripout.py").write_text(f"open({str(marca)!r}, 'w').close()\n", encoding="utf-8")
    prov = ProveedorSimulado(guion_edita("cuaderno.ipynb", "{}", '{"a": 1}'))
    estado, salida, _s = preparar_estado(tmp_path, "", {"a": prov})
    ctx = estado.contexto()
    await turno(estado, "cambia el cuaderno")
    await GIT_ESTADO.ejecutar({}, ctx)
    await GIT_DIFF.ejecutar({}, ctx)
    await GIT_LOG.ejecutar({}, ctx)
    antes = numero_commits(raiz)
    await comando(estado, "/commit feat: cuaderno")
    assert numero_commits(raiz) == antes
    assert "filtro git" in salida.getvalue() and "nbstripout" in salida.getvalue()
    assert not marca.exists()


async def test_nota_de_filtros(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    config_global(entorno_aislado, '[filter "may"]\n\tclean = tr a-z A-Z\n')
    ctx = await preparado(raiz)
    assert "filtros git configurados" in await GIT_ESTADO.ejecutar({}, ctx)


async def test_nombre_de_filtro_no_utf8_se_rechaza(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    (entorno_aislado / ".gitconfig").write_bytes(b'[filter "caf\xe9"]\n\tclean = cat\n')
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="UTF-8"):
        await abrir_repo(ctx)


# --- 2-4. herramientas del modelo ----------------------------------------------------------------------


async def test_git_estado_limpio_y_con_cambios(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    salida = await GIT_ESTADO.ejecutar({}, ctx)
    assert "main" in salida and "Sin cambios." in salida
    (raiz / "base.txt").write_text("otro\n", encoding="utf-8")
    (raiz / "dir nuevo").mkdir()
    (raiz / "dir nuevo" / "café.py").write_text("x\n", encoding="utf-8")
    salida = await GIT_ESTADO.ejecutar({}, ctx)
    assert " M base.txt" in salida and "?? dir nuevo/café.py" in salida


async def test_git_estado_renombrado_y_borrado(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    (raiz / "b.txt").write_text("bbb\n", encoding="utf-8")
    g(raiz, "add", "b.txt")
    g(raiz, "commit", "-q", "-m", "b")
    g(raiz, "mv", "base.txt", "movido.txt")
    (raiz / "b.txt").unlink()
    ctx = await preparado(raiz)
    salida = await GIT_ESTADO.ejecutar({}, ctx)
    assert "R  base.txt -> movido.txt" in salida and " D b.txt" in salida


async def test_raiz_en_subdirectorio(tmp_path: Path) -> None:
    repo = crear_repo(tmp_path / "repo")
    raiz = repo / "sub"
    raiz.mkdir()
    (raiz / "dentro.txt").write_text("d\n", encoding="utf-8")
    (repo / "fuera.txt").write_text("f\n", encoding="utf-8")
    g(repo, "add", ".")
    g(repo, "commit", "-q", "-m", "COMMIT-FUERA", "--", "fuera.txt")
    g(repo, "commit", "-q", "-m", "COMMIT-DENTRO", "--", "sub/dentro.txt")
    (raiz / "dentro.txt").write_text("d2\n", encoding="utf-8")
    (repo / "fuera.txt").write_text("f2\n", encoding="utf-8")
    ctx = await preparado(raiz)
    estado_ = await GIT_ESTADO.ejecutar({}, ctx)
    assert " M dentro.txt" in estado_ and "fuera.txt" not in estado_
    diff = await GIT_DIFF.ejecutar({}, ctx)
    assert "dentro.txt" in diff and "fuera.txt" not in diff
    log = await GIT_LOG.ejecutar({}, ctx)
    assert "COMMIT-DENTRO" in log and "COMMIT-FUERA" not in log


async def test_git_diff_archivo_preparado_y_sensible(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    (raiz / ".env").write_text("CLAVE=uno\n", encoding="utf-8")
    g(raiz, "add", ".env")
    g(raiz, "commit", "-q", "-m", "env")
    (raiz / ".env").write_text("CLAVE=SECRETO-NUEVO\n", encoding="utf-8")
    (raiz / "base.txt").write_text("cambio visible\n", encoding="utf-8")
    ctx = await preparado(raiz)
    salida = await GIT_DIFF.ejecutar({}, ctx)
    assert "cambio visible" in salida and "SECRETO-NUEVO" not in salida
    assert "Omitidos por sensibles: .env" in salida
    solo = await GIT_DIFF.ejecutar({"ruta": "base.txt"}, ctx)
    assert "cambio visible" in solo
    g(raiz, "add", "base.txt")
    assert "cambio visible" in await GIT_DIFF.ejecutar({"preparado": True}, ctx)
    assert "cambio visible" not in await GIT_DIFF.ejecutar({"ruta": "base.txt"}, ctx)


async def test_git_diff_fuera_de_la_raiz_denegado(tmp_path: Path) -> None:
    from panzuda.herramientas import ErrorHerramienta

    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    with pytest.raises(ErrorHerramienta, match="Denegado"):
        await GIT_DIFF.ejecutar({"ruta": "../home"}, ctx)


async def test_git_diff_no_usa_textconv(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    marca = tmp_path / "MARCA_tc"
    py = Path(sys.executable).as_posix()
    script = tmp_path / "tc.py"
    script.write_text(f"open({str(marca)!r}, 'w').close()\n", encoding="utf-8")
    config_global(entorno_aislado, f'[diff "x"]\n\ttextconv = "{py}" "{script.as_posix()}"\n')
    (raiz / ".gitattributes").write_text("*.txt diff=x\n", encoding="utf-8")
    (raiz / "base.txt").write_text("otro\n", encoding="utf-8")
    ctx = await preparado(raiz)
    assert "otro" in await GIT_DIFF.ejecutar({}, ctx)
    assert not marca.exists()


async def test_git_log_n_y_limites(tmp_path: Path) -> None:
    from panzuda.herramientas import ErrorHerramienta

    raiz = crear_repo(tmp_path / "proy")
    for i in range(3):
        (raiz / f"c{i}.txt").write_text(str(i), encoding="utf-8")
        g(raiz, "add", f"c{i}.txt")
        g(raiz, "commit", "-q", "-m", f"c{i}")
    ctx = await preparado(raiz)
    salida = await GIT_LOG.ejecutar({"n": 2}, ctx)
    # Los asuntos, no subcadenas: un hash corto como ac0e8a6 contiene «c0» (auditoría A13).
    lineas = salida.splitlines()
    assert [ln.rsplit(": ", 1)[1] for ln in lineas] == ["c2", "c1"] and all("Prueba" in ln for ln in lineas)
    for n in (0, 51):
        with pytest.raises(ErrorHerramienta):
            await GIT_LOG.ejecutar({"n": n}, ctx)


async def test_git_log_sin_commits(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy", commit=False)
    ctx = await preparado(raiz)
    assert "Sin commits" in await GIT_LOG.ejecutar({}, ctx)


def test_registro_y_politica() -> None:
    reg = registro_completo()
    for nombre in ("git_estado", "git_diff", "git_log"):
        h = reg.obtener(nombre)
        assert h is not None and h.categoria == "lectura" and not h.paralela
    conf = Confinamiento(Path.cwd())
    politica = Politica("preguntar", conf, Reglas([], []))
    assert politica.evaluar(GIT_ESTADO, {})[0] is Decision.PERMITIR
    assert politica.evaluar(GIT_DIFF, {"ruta": "base.txt"})[0] is Decision.PERMITIR


# --- 5-6. pendientes y /commit -------------------------------------------------------------------------


def test_validar_mensaje() -> None:
    assert validar_mensaje("  feat: algo  ") == "feat: algo"
    for malo in ("", "   ", "a\nb", "x" * 201, "feat:\x1b[31m rojo", "feat:\u202e"):
        with pytest.raises(ValueError):
            validar_mensaje(malo)


async def test_commit_solo_pendientes_de_panzuda_y_no_lo_preparado(tmp_path: Path) -> None:
    guion = guion_escribe("dir/nuevo.py", "x = 1\n")
    estado, salida, _s, _prov = estado_repo(tmp_path, guion)
    raiz = estado.confinamiento.raiz
    (raiz / "usuario.txt").write_text("del usuario\n", encoding="utf-8")
    g(raiz, "add", "usuario.txt")  # preparado por el usuario de antes
    (raiz / "suelto.txt").write_text("sin seguimiento\n", encoding="utf-8")
    await turno(estado, "crea nuevo.py")
    await comando(estado, "/commit feat: nuevo módulo")
    assert ultimo_commit(raiz) == ("feat: nuevo módulo", ["dir/nuevo.py"]), salida.getvalue()
    assert "A  usuario.txt" in g(raiz, "status", "--porcelain")
    assert "Commit" in salida.getvalue() and "main" in salida.getvalue()


async def test_commit_nada_pendiente(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, [])
    await comando(estado, "/commit feat: nada")
    assert "No hay cambios de panzuda pendientes" in salida.getvalue()


async def test_commit_archivo_devuelto_a_su_estado_no_esta_pendiente(tmp_path: Path) -> None:
    guion = guion_edita("base.txt", "base", "otra") + guion_edita("base.txt", "otra", "base")
    estado, salida, _s, _prov = estado_repo(tmp_path, guion)
    await turno(estado, "cambia")
    await turno(estado, "vuelve")
    await comando(estado, "/commit feat: nada")
    assert "No hay cambios de panzuda pendientes" in salida.getvalue()


async def test_commit_omite_sensibles(tmp_path: Path) -> None:
    guion = [
        [
            llamada("w1", "escribir_archivo", ruta="clave.pem", contenido="X=1\n"),
            llamada("w2", "escribir_archivo", ruta="ok.txt", contenido="ok\n"),
            Fin("tool_calls"),
        ],
        texto("hecho"),
    ]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, permisos="preguntar", respuestas=("s", "s"))
    await turno(estado, "crea")
    await comando(estado, "/commit feat: ok")
    raiz = estado.confinamiento.raiz
    assert ultimo_commit(raiz) == ("feat: ok", ["ok.txt"])
    assert "se omite clave.pem" in salida.getvalue().lower()


async def test_commit_borrado(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("b.txt", "b\n") + guion_escribe("c.txt", "c\n"))
    raiz = estado.confinamiento.raiz
    await turno(estado, "crea b")
    await comando(estado, "/commit feat: b")
    await comando(estado, "/deshacer")  # borra b.txt (era nuevo)
    assert not (raiz / "b.txt").exists()
    await comando(estado, "/commit revert: quita b")
    assert ultimo_commit(raiz) == ("revert: quita b", ["b.txt"]), salida.getvalue()


async def test_commit_mensaje_invalido(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    await turno(estado, "crea")
    antes = numero_commits(estado.confinamiento.raiz)
    await comando(estado, "/commit feat:\x1b[31m")
    assert numero_commits(estado.confinamiento.raiz) == antes
    assert "mensaje" in salida.getvalue().lower()


async def test_commit_propuesto_por_el_modelo_aceptado(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "valor SECRETO-ABC\n") + [texto("`feat(n): añade n`")]
    estado, salida, sesion, prov = estado_repo(tmp_path, guion, respuestas=("s",))
    estado.redactor.registrar("SECRETO-ABC")
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    raiz = estado.confinamiento.raiz
    assert ultimo_commit(raiz) == ("feat(n): añade n", ["n.txt"]), salida.getvalue()
    peticion, herramientas = prov.peticiones[-1][0], prov.peticiones[-1][1]
    assert herramientas == []
    enviado = "\n".join(m.contenido for m in peticion)
    assert "n.txt" in enviado and "SECRETO-ABC" not in enviado
    assert "Conventional Commits" in peticion[0].contenido
    assert any("Confirmar" in p for p in sesion.preguntas)


async def test_commit_propuesto_editado(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "n\n") + [texto("feat: propuesta")]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("e", "fix: editado"))
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    assert ultimo_commit(estado.confinamiento.raiz)[0] == "fix: editado", salida.getvalue()


async def test_commit_propuesto_cancelado(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "n\n") + [texto("feat: propuesta")]
    estado, _salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("n",))
    raiz = estado.confinamiento.raiz
    antes = numero_commits(raiz)
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    assert numero_commits(raiz) == antes


async def test_commit_propuesta_vacia(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "n\n") + [texto("   ")]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion)
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    assert "no propuso un mensaje válido" in salida.getvalue()


async def test_commit_propuesta_error_del_proveedor(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "n\n") + [[ErrorProveedor("red", "caído")]]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion)
    raiz = estado.confinamiento.raiz
    antes = numero_commits(raiz)
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    assert numero_commits(raiz) == antes and "caído" in salida.getvalue()


async def test_commit_sin_commits_previos(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy", commit=False)
    guion = guion_escribe("n.txt", "n\n") + [texto("feat: primero")]
    prov = ProveedorSimulado(guion)
    estado, salida, sesion = preparar_estado(tmp_path, "", {"a": prov}, respuestas=("s",))
    estado.preguntar = sesion.prompt_async
    await turno(estado, "crea n")
    await comando(estado, "/commit")
    assert ultimo_commit(raiz) == ("feat: primero", ["n.txt"]), salida.getvalue()


async def test_commit_en_solo_lectura(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, [], permisos="solo_lectura")
    for cmd in ("/commit feat: x", "/rama nueva", "/git auto on"):
        await comando(estado, cmd)
    assert salida.getvalue().count("solo lectura") == 3


async def test_commit_con_merge_en_curso(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    raiz = estado.confinamiento.raiz
    await turno(estado, "crea n")
    (raiz / ".git" / "MERGE_HEAD").write_text(g(raiz, "rev-parse", "HEAD"), encoding="utf-8")
    antes = numero_commits(raiz)
    await comando(estado, "/commit feat: n")
    assert numero_commits(raiz) == antes and "operación de git en curso (MERGE_HEAD" in salida.getvalue()


async def test_commit_avisa_de_cambios_externos(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    raiz = estado.confinamiento.raiz
    await turno(estado, "crea n")
    (raiz / "n.txt").write_text("n editado a mano\n", encoding="utf-8")
    await comando(estado, "/commit feat: n")
    assert "cambios hechos fuera de panzuda" in salida.getvalue()
    assert ultimo_commit(raiz)[1] == ["n.txt"]


# --- 7. auto ------------------------------------------------------------------------------------------


async def test_auto_commit_tras_turno_y_no_sin_cambios(tmp_path: Path) -> None:
    guion = guion_escribe("n.txt", "n\n") + [texto("solo hablo")]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, "/git auto on")  # en main: pregunta; «n» se queda en main
    await turno(estado, "crea el archivo n\nsegunda línea")
    assert ultimo_commit(raiz) == ("panzuda: crea el archivo n", ["n.txt"]), salida.getvalue()
    antes = numero_commits(raiz)
    await turno(estado, "charla")
    assert numero_commits(raiz) == antes


async def test_auto_en_main_crea_rama(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, [], respuestas=("",))
    await comando(estado, "/git auto on")
    rama = g(estado.confinamiento.raiz, "symbolic-ref", "--short", "HEAD").strip()
    assert rama.startswith("panzuda/") and estado.git_auto, salida.getvalue()


async def test_auto_con_bucle_de_pruebas_incluye_todas_las_rondas(tmp_path: Path) -> None:
    contador = tmp_path / "t.n"
    script = tmp_path / "t.py"
    script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(contador)!r})\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("b.txt", "b\n") + [texto("no sé")]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("n",))
    raiz = estado.confinamiento.raiz
    cmd = cmd_python(script)
    await comando(estado, f"/pruebas comando {cmd}")
    await comando(estado, "/pruebas auto")
    await comando(estado, "/git auto on")
    await turno(estado, "arregla")
    asunto, archivos = ultimo_commit(raiz)
    assert asunto == "panzuda: arregla" and sorted(archivos) == ["a.txt", "b.txt"], salida.getvalue()


async def test_auto_no_hace_commit_si_el_turno_falla(tmp_path: Path) -> None:
    guion = [[llamada("w1", "escribir_archivo", ruta="n.txt", contenido="n\n"), Fin("tool_calls")]]
    guion += [[ErrorProveedor("red", "caído")]]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, "/git auto on")
    antes = numero_commits(raiz)
    await turno(estado, "crea")
    assert numero_commits(raiz) == antes and "auto-commit omitido" in salida.getvalue()


async def test_auto_error_lo_desactiva(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"), respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, "/git auto on")
    g(raiz, "config", "core.fsmonitor", "x")  # el modelo la cambia: abrir_repo falla
    await turno(estado, "crea")
    assert not estado.git_auto and "auto-commit desactivado" in salida.getvalue()


async def test_auto_deshacer_hace_commit(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_edita("base.txt", "base", "otra"), respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, "/git auto on")
    await turno(estado, "cambia base")
    await comando(estado, "/deshacer")
    asunto, archivos = ultimo_commit(raiz)
    assert asunto == "panzuda: deshacer 1 archivo(s)" and archivos == ["base.txt"], salida.getvalue()
    assert (raiz / "base.txt").read_text(encoding="utf-8") == "base\n"


async def test_auto_head_separado_se_rechaza(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, [])
    g(estado.confinamiento.raiz, "checkout", "-q", "--detach")
    await comando(estado, "/git auto on")
    assert not estado.git_auto and "/rama" in salida.getvalue()


# --- 8. /rama y /git -------------------------------------------------------------------------------


async def test_rama_valida_e_invalidas(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, [])
    raiz = estado.confinamiento.raiz
    await comando(estado, "/rama tarea/uno")
    assert g(raiz, "symbolic-ref", "--short", "HEAD").strip() == "tarea/uno"
    for mala in ("-x", "a..b", "con espacio", "@{-1}"):
        await comando(estado, f"/rama {mala}")
        assert g(raiz, "symbolic-ref", "--short", "HEAD").strip() == "tarea/uno"
    await comando(estado, "/rama main")
    assert "main" in salida.getvalue() and g(raiz, "symbolic-ref", "--short", "HEAD").strip() == "tarea/uno"


async def test_git_muestra_estado(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    await turno(estado, "crea")
    await comando(estado, "/git")
    texto_ = salida.getvalue()
    assert "main" in texto_ and "n.txt" in texto_ and "auto" in texto_.lower()


async def test_git_adopta_repo_creado_a_mitad(tmp_path: Path) -> None:
    prov = ProveedorSimulado([])
    estado, salida, _s = preparar_estado(tmp_path, "", {"a": prov})
    await turno(estado, "hola")  # instantánea: sin repositorio
    crear_repo(estado.confinamiento.raiz)
    await comando(estado, "/git")
    assert "main" in salida.getvalue()


# --- RegistroCambios: rutas por turno --------------------------------------------------------------------


def test_registro_rutas_por_turno() -> None:
    r = RegistroCambios(normcase=str.lower)
    n1 = r.siguiente_numero()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"1"), b"2")
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("b.py", None), b"b")
    r.confirmar(r.antes_de_escribir("A.py", b"2"), b"3")  # misma clave que a.py
    assert r.rutas_desde(n1) == ["a.py", "b.py"]
    assert r.rutas_desde(n1 + 1) == ["b.py", "A.py"] or r.rutas_desde(n1 + 1) == ["b.py", "a.py"]
    n3 = r.siguiente_numero()
    r.nuevo_turno()
    assert r.rutas_desde(n3) == []
    assert r.rutas_sesion() == ["a.py", "b.py"]
    r.vaciar()
    assert r.rutas_sesion() == [] and r.siguiente_numero() > n3


def test_registro_rutas_desde_sobrevive_al_recorte() -> None:
    r = RegistroCambios(max_turnos=2)
    n1 = r.siguiente_numero()
    for i in range(5):
        r.nuevo_turno()
        r.confirmar(r.antes_de_escribir(f"f{i}.py", None), b"x")
    assert r.rutas_desde(n1) == [f"f{i}.py" for i in range(5)]


async def test_solo_lectura_no_ofrece_git_y_el_modo_normal_si(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("ok"), texto("ok")], permisos="solo_lectura")
    await turno(estado, "hola")
    nombres = {h["nombre"] for h in prov.peticiones[-1][1]}
    assert not nombres & {"git_estado", "git_diff", "git_log"}
    await comando(estado, "/permisos preguntar")
    await turno(estado, "hola")
    assert {"git_estado", "git_diff", "git_log"} <= {h["nombre"] for h in prov.peticiones[-1][1]}


async def test_commit_con_index_lock(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    raiz = estado.confinamiento.raiz
    await turno(estado, "crea n")
    (raiz / ".git" / "index.lock").write_bytes(b"")
    antes = numero_commits(raiz)
    await comando(estado, "/commit feat: n")
    assert numero_commits(raiz) == antes and "index.lock (otra operación" in salida.getvalue()


async def test_dir_sin_hooks_dentro_de_la_raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raiz = crear_repo(tmp_path / "proy")
    monkeypatch.setenv("XDG_DATA_HOME", str(raiz / "datos"))
    monkeypatch.setenv("LOCALAPPDATA", str(raiz / "datos"))
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="sin hooks"):
        await abrir_repo(ctx)


async def test_dir_sin_hooks_no_vacio(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    (tmp_path / "datos" / "panzuda" / "git-sin-hooks" / "post-commit").write_text("x", encoding="utf-8")
    with pytest.raises(ErrorGit, match="sin hooks"):
        await abrir_repo(ctx)


async def test_renombrado_desde_fuera_de_la_raiz(tmp_path: Path) -> None:
    repo = crear_repo(tmp_path / "repo")
    raiz = repo / "sub"
    raiz.mkdir()
    g(repo, "mv", "base.txt", "sub/movido.txt")
    ctx = await preparado(raiz)
    salida = await GIT_ESTADO.ejecutar({}, ctx)
    assert "A  movido.txt" in salida and "base.txt" not in salida  # el pathspec «.» no deja ver el origen


def test_validar_rama() -> None:
    from panzuda.git import validar_rama

    validar_rama("tarea/uno")
    for mala in ("", "-x", "@{-1}", "a@{u}", "con espacio", "a\x1bb"):
        with pytest.raises(ErrorGit):
            validar_rama(mala)


def test_entorno_y_opciones_de_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.git as modulo

    raiz = tmp_path / "proy"
    (raiz / "bin").mkdir(parents=True)
    sep = ":" if POSIX else ";"
    monkeypatch.setenv("PATH", sep.join([str(raiz / "bin"), str(tmp_path)]))
    monkeypatch.setenv("GIT_DIR", "x")
    monkeypatch.setenv("LD_PRELOAD", "x.so")
    entorno = modulo._entorno(Contexto(Confinamiento(raiz)))
    assert entorno["PATH"] == str(tmp_path)
    assert "GIT_DIR" not in entorno and "LD_PRELOAD" not in entorno and entorno["GIT_TERMINAL_PROMPT"] == "0"
    opciones = modulo._opciones_fijas(tmp_path / "hooks")
    pares = set(opciones[1::2])
    for requerida in (
        "core.fsmonitor=false",
        "diff.ignoreSubmodules=all",
        "commit.gpgSign=false",
        "tag.gpgSign=false",
        "log.showSignature=false",
        "gc.auto=0",
        "maintenance.auto=false",
        "protocol.allow=never",
        "diff.external=",
    ):
        assert requerida in pares
    assert {o.split("=")[0] for o in pares} >= {"gpg.program", "gpg.ssh.program", "gpg.x509.program", "core.hooksPath"}


async def test_auto_no_hace_commit_si_una_ronda_falla(tmp_path: Path) -> None:
    script, _contador = _script_falla(tmp_path)
    guion = guion_escribe("a.txt", "a\n") + [[ErrorProveedor("red", "caído")]]
    estado, salida, _s, _prov = estado_repo(tmp_path, guion, respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await comando(estado, "/git auto on")
    antes = numero_commits(raiz)
    await turno(estado, "arregla")
    assert numero_commits(raiz) == antes and "auto-commit omitido" in salida.getvalue()


async def test_auto_no_hace_commit_si_se_cancelan_las_pruebas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import panzuda.repl as repl

    script, _contador = _script_falla(tmp_path)

    async def cancelado(_estado, _recortar=None):  # type: ignore[no-untyped-def]
        return None, True

    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"), respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await comando(estado, "/git auto on")
    monkeypatch.setattr(repl, "_correr_pruebas", cancelado)
    antes = numero_commits(raiz)
    await turno(estado, "arregla")
    assert numero_commits(raiz) == antes and "auto-commit omitido" in salida.getvalue()


def _script_falla(dir_: Path) -> tuple[Path, Path]:
    contador = dir_ / "t.n"
    script = dir_ / "t.py"
    script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(contador)!r})\n"
        "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    return script, contador


async def test_ctrl_c_en_la_fase_de_commit_no_la_interrumpe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import panzuda.repl as repl

    async def cancela_por_fuera(aw):  # type: ignore[no-untyped-def]
        tarea = asyncio.ensure_future(aw)
        await asyncio.sleep(0)
        tarea.cancel()
        try:
            await tarea
        except asyncio.CancelledError:
            pass
        return None, True

    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("n.txt", "n\n"))
    raiz = estado.confinamiento.raiz
    await turno(estado, "crea n")
    monkeypatch.setattr(repl, "ejecutar_cancelable", cancela_por_fuera)
    await comando(estado, "/commit feat: n")
    assert ultimo_commit(raiz) == ("feat: n", ["n.txt"]), salida.getvalue()
    assert "El commit termina antes de cancelar" in salida.getvalue()


@pytest.mark.parametrize(
    ("resultado", "cancelado", "esperado"),
    [
        (None, False, True),  # sin comando o solo_lectura
        (None, True, False),  # Ctrl+C
        ("denegado", False, True),
        ("sin_codigo", False, True),  # tiempo agotado
        ("pasa", False, True),
        ("falla", False, True),  # siguen fallando tras 0 rondas
    ],
)
async def test_bucle_pruebas_valores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resultado: str | None, cancelado: bool, esperado: bool
) -> None:
    import panzuda.repl as repl
    from panzuda.conversacion import ResultadoEjecucion

    tabla = {
        "denegado": ResultadoEjecucion(False, None, "Denegado"),
        "sin_codigo": ResultadoEjecucion(True, None, "agotado"),
        "pasa": ResultadoEjecucion(True, 0, "ok"),
        "falla": ResultadoEjecucion(True, 1, "mal"),
    }

    async def falso(_estado, _recortar=None):  # type: ignore[no-untyped-def]
        return (tabla[resultado] if resultado else None), cancelado

    estado, _salida, _s, _prov = estado_repo(tmp_path, [])
    monkeypatch.setattr(repl, "_correr_pruebas", falso)
    estado.pruebas_auto = 0
    assert await repl.bucle_pruebas(estado) is esperado


async def test_commit_de_archivo_con_filtro_lfs_se_niega(tmp_path: Path, entorno_aislado: Path) -> None:
    config_global(entorno_aislado, '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\trequired = true\n')
    estado, salida, _s, _prov = estado_repo(tmp_path, guion_escribe("datos.txt", "x\n"))
    raiz = estado.confinamiento.raiz
    (raiz / ".gitattributes").write_text("*.txt filter=lfs\n", encoding="utf-8")
    await turno(estado, "crea datos")
    antes = numero_commits(raiz)
    await comando(estado, "/commit feat: datos")
    assert numero_commits(raiz) == antes and "usa el filtro git «lfs»" in salida.getvalue()


async def test_nombre_de_filtro_con_igual_se_rechaza(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    config_global(entorno_aislado, '[filter "x=y"]\n\tclean = cat\n')
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="nombre de filtro"):
        await abrir_repo(ctx)


async def test_demasiados_filtros_se_rechaza(tmp_path: Path, entorno_aislado: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    config_global(entorno_aislado, "".join(f'[filter "f{i}"]\n\tclean = cat\n' for i in range(65)))
    ctx = await preparado(raiz)
    with pytest.raises(ErrorGit, match="más de 64 filtros"):
        await abrir_repo(ctx)


async def test_config_worktree_peligrosa_se_rechaza(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    ctx = await preparado(raiz)
    g(raiz, "config", "extensions.worktreeConfig", "true")
    g(raiz, "config", "--worktree", "core.fsmonitor", "SECRETO")
    with pytest.raises(ErrorGit) as e:
        await abrir_repo(ctx)
    assert "core.fsmonitor" in str(e.value) and "SECRETO" not in str(e.value)


async def test_git_diff_muchos_archivos_con_sensible(tmp_path: Path) -> None:
    raiz = crear_repo(tmp_path / "proy")
    for i in range(120):
        (raiz / f"f{i:03}.txt").write_text("a\n", encoding="utf-8")
    (raiz / "clave.pem").write_text("a\n", encoding="utf-8")
    g(raiz, "add", ".")
    g(raiz, "commit", "-q", "-m", "muchos")
    for i in range(120):
        (raiz / f"f{i:03}.txt").write_text(f"CAMBIO-{i}\n", encoding="utf-8")
    (raiz / "clave.pem").write_text("SECRETO\n", encoding="utf-8")
    ctx = await preparado(raiz)
    salida = await GIT_DIFF.ejecutar({}, ctx)
    assert "CAMBIO-0" in salida and "CAMBIO-119" in salida and "SECRETO" not in salida


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="sin FIFO en esta plataforma")
async def test_propuesta_no_lee_fifo(tmp_path: Path) -> None:
    import asyncio

    from panzuda import comandos_git

    estado, _salida, _s, _prov = estado_repo(tmp_path, [])
    raiz = estado.confinamiento.raiz
    os.mkfifo(raiz / "tubo")
    (raiz / "n.txt").write_text("hola\n", encoding="utf-8")
    repo = await abrir_repo(estado.contexto(), adoptar=True)
    texto_diff = await asyncio.wait_for(
        comandos_git._diff_para_modelo(estado, repo, ["n.txt", "tubo"], {"n.txt", "tubo"}), timeout=5
    )
    assert "Archivo nuevo n.txt" in texto_diff and "Archivo nuevo tubo" not in texto_diff
