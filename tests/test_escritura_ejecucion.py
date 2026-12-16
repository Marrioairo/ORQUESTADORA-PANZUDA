"""Herramientas editar, escribir_archivo y ejecutar_comando (spec §5, §9.2 F3)."""

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from panzuda.herramientas import Contexto, ErrorHerramienta
from panzuda.herramientas.ejecucion import EJECUTAR_COMANDO, argumentos_shell, entorno_filtrado
from panzuda.herramientas.escritura import EDITAR, ESCRIBIR_ARCHIVO
from panzuda.herramientas.rutas import Confinamiento

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="comando de bash")


def ctx(raiz: Path, **kw) -> Contexto:
    return Contexto(Confinamiento(raiz), **kw)


# --- editar ---------------------------------------------------------------------------


async def test_editar_coincidencia_unica(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text("def f():\n    return 1\n", encoding="utf-8")
    salida = await EDITAR.ejecutar({"ruta": "m.py", "antiguo": "return 1", "nuevo": "return 2"}, ctx(tmp_path))
    assert f.read_text(encoding="utf-8") == "def f():\n    return 2\n"
    assert "Editado m.py (+1 −1 líneas)" in salida
    assert "-    return 1" in salida and "+    return 2" in salida and "--- a/m.py" in salida


async def test_editar_cero_coincidencias(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ErrorHerramienta, match="no aparece"):
        await EDITAR.ejecutar({"ruta": "m.py", "antiguo": "y = 1", "nuevo": "y = 2"}, ctx(tmp_path))


async def test_editar_varias_coincidencias(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text("x = 1\nx = 1\n", encoding="utf-8")
    with pytest.raises(ErrorHerramienta, match="aparece 2 veces"):
        await EDITAR.ejecutar({"ruta": "m.py", "antiguo": "x = 1", "nuevo": "x = 2"}, ctx(tmp_path))
    assert f.read_text(encoding="utf-8") == "x = 1\nx = 1\n"  # sin cambios


async def test_editar_archivo_inexistente_y_vacio(tmp_path: Path) -> None:
    with pytest.raises(ErrorHerramienta, match="no existe"):
        await EDITAR.ejecutar({"ruta": "no.py", "antiguo": "a", "nuevo": "b"}, ctx(tmp_path))
    (tmp_path / "m.py").write_text("a", encoding="utf-8")
    with pytest.raises(ErrorHerramienta, match="vacío"):
        await EDITAR.ejecutar({"ruta": "m.py", "antiguo": "", "nuevo": "b"}, ctx(tmp_path))


async def test_editar_conserva_crlf_y_bom(tmp_path: Path) -> None:
    f = tmp_path / "w.txt"
    f.write_bytes(b"\xef\xbb\xbfuno\r\ndos\r\n")
    await EDITAR.ejecutar({"ruta": "w.txt", "antiguo": "uno\ndos", "nuevo": "uno\nDOS"}, ctx(tmp_path))
    assert f.read_bytes() == b"\xef\xbb\xbfuno\r\nDOS\r\n"


async def test_editar_rechaza_binario_y_fuera(tmp_path: Path) -> None:
    (tmp_path / "b.bin").write_bytes(b"a\x00b")
    with pytest.raises(ErrorHerramienta, match="binario"):
        await EDITAR.ejecutar({"ruta": "b.bin", "antiguo": "a", "nuevo": "c"}, ctx(tmp_path))
    with pytest.raises(ErrorHerramienta, match="Denegado"):
        await EDITAR.ejecutar({"ruta": "../x", "antiguo": "a", "nuevo": "c"}, ctx(tmp_path))


@pytest.mark.skipif(sys.platform == "win32", reason="enlaces simbólicos requieren privilegios en Windows")
async def test_escribir_por_enlace_simbolico_fuera_se_deniega(tmp_path: Path) -> None:
    fuera = tmp_path / "fuera"
    fuera.mkdir()
    proy = tmp_path / "proy"
    proy.mkdir()
    (proy / "enlace").symlink_to(fuera)
    with pytest.raises(ErrorHerramienta, match="Denegado"):
        await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "enlace/x.txt", "contenido": "x"}, ctx(proy))
    assert not (fuera / "x.txt").exists()


def test_vista_previa_editar_muestra_diff(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("a = 1\n", encoding="utf-8")
    vista = EDITAR.vista_previa({"ruta": "m.py", "antiguo": "a = 1", "nuevo": "a = 2"}, ctx(tmp_path))
    assert "-a = 1" in vista and "+a = 2" in vista
    # La vista previa no modifica el archivo.
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == "a = 1\n"
    error = EDITAR.vista_previa({"ruta": "m.py", "antiguo": "zz", "nuevo": "a"}, ctx(tmp_path))
    assert "no se puede mostrar" in error


# --- escribir_archivo -----------------------------------------------------------------


async def test_escribir_archivo_nuevo_y_existente(tmp_path: Path) -> None:
    c = ctx(tmp_path)
    vista = ESCRIBIR_ARCHIVO.vista_previa({"ruta": "d/n.txt", "contenido": "hola\n"}, c)
    assert "archivo nuevo" in vista and "hola" in vista
    salida = await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "d/n.txt", "contenido": "hola\n"}, c)
    assert salida.startswith("Creado d/n.txt (1 líneas)")
    assert (tmp_path / "d" / "n.txt").read_text(encoding="utf-8") == "hola\n"
    vista = ESCRIBIR_ARCHIVO.vista_previa({"ruta": "d/n.txt", "contenido": "adiós\n"}, c)
    assert "-hola" in vista and "+adiós" in vista
    salida = await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "d/n.txt", "contenido": "adiós\n"}, c)
    assert "Sobrescrito d/n.txt" in salida


@POSIX
async def test_escribir_conserva_permisos(tmp_path: Path) -> None:
    f = tmp_path / "s.sh"
    f.write_text("echo 1\n", encoding="utf-8")
    f.chmod(0o755)
    await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "s.sh", "contenido": "echo 2\n"}, ctx(tmp_path))
    assert f.stat().st_mode & 0o777 == 0o755
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


async def test_escribir_en_directorio_falla(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    with pytest.raises(ErrorHerramienta, match="directorio"):
        await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "d", "contenido": "x"}, ctx(tmp_path))


# --- ejecutar_comando -----------------------------------------------------------------


def test_entorno_filtrado() -> None:
    base = {
        "PATH": "/bin",
        "DEEPSEEK_API_KEY": "s1",
        "PANZUDA_URL_KAGGLE": "u",
        "OTRA_API_KEY": "s2",
        "github_token": "s3",
        "MI_SECRET_X": "s4",
        "DB_PASSWORD": "s5",
        "HOME": "/h",
    }
    filtrado = entorno_filtrado(base, {"deepseek_api_key", "PANZUDA_URL_KAGGLE"}, ("*_KEY", "*_TOKEN", "*SECRET*"))
    assert set(filtrado) == {"PATH", "DB_PASSWORD", "HOME"}


def test_argumentos_shell() -> None:
    win = argumentos_shell("dir", windows=True)
    assert win[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert "[Console]::OutputEncoding=[Text.Encoding]::UTF8" in win[4] and "; dir\n" in win[4]
    # Goldfish F3 n.º 11: se propaga $LASTEXITCODE en vez del 0/1 de -Command.
    assert win[4].endswith("{ exit $LASTEXITCODE } else { exit 1 } }")
    assert argumentos_shell("ls", windows=False)[1:] == ["-c", "ls"]


async def test_ejecutar_devuelve_codigo_y_salida(tmp_path: Path) -> None:
    comando = f'"{sys.executable}" -c "import sys; print(\'hola\'); sys.exit(3)"'
    if sys.platform == "win32":
        comando = "& " + comando
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": comando}, ctx(tmp_path))
    assert salida.startswith("Código de salida: 3.") and "hola" in salida


@POSIX
async def test_ejecutar_en_el_directorio_de_trabajo(tmp_path: Path) -> None:
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "pwd"}, ctx(tmp_path))
    assert str(tmp_path.resolve()) in salida


@POSIX
async def test_subproceso_no_recibe_claves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PZ_TEST_KEY", "secreto-de-perfil")
    monkeypatch.setenv("PZ_URL_PUENTE", "https://puente.example")
    monkeypatch.setenv("OTRA_API_KEY", "secreto-sin-perfil")
    monkeypatch.setenv("VARIABLE_NORMAL", "visible")
    c = ctx(tmp_path, entorno_nombres=frozenset({"PZ_TEST_KEY", "PZ_URL_PUENTE"}))
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "env"}, c)
    assert "VARIABLE_NORMAL=visible" in salida
    for secreto in ("secreto-de-perfil", "puente.example", "secreto-sin-perfil"):
        assert secreto not in salida


@POSIX
async def test_entorno_excluir_de_config_se_suma(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MI_INTERNO", "oculto")
    monkeypatch.setenv("OTRA_API_KEY", "secreto")
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "env"}, ctx(tmp_path, entorno_patrones=("MI_*",)))
    assert "oculto" not in salida and "secreto" not in salida


@POSIX
async def test_stdin_cerrado_no_cuelga(tmp_path: Path) -> None:
    inicio = time.monotonic()
    salida = await EJECUTAR_COMANDO.ejecutar(
        {"comando": "read -r linea; echo leido=$?", "timeout_s": 20}, ctx(tmp_path)
    )
    assert "leido=1" in salida and time.monotonic() - inicio < 10


@POSIX
async def test_timeout_mata_el_arbol(tmp_path: Path) -> None:
    marca = tmp_path / "marca"
    comando = f"(sleep 3; touch {marca}) & sleep 30"
    inicio = time.monotonic()
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": comando, "timeout_s": 1}, ctx(tmp_path))
    assert "Tiempo agotado tras 1 s" in salida and time.monotonic() - inicio < 10
    await asyncio.sleep(3.5)
    assert not marca.exists()  # el nieto también murió


@POSIX
async def test_cancelar_mata_el_proceso(tmp_path: Path) -> None:
    marca = tmp_path / "marca"
    tarea = asyncio.ensure_future(EJECUTAR_COMANDO.ejecutar({"comando": f"sleep 2; touch {marca}"}, ctx(tmp_path)))
    await asyncio.sleep(0.5)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    await asyncio.sleep(2.5)
    assert not marca.exists()


@POSIX
async def test_proceso_en_segundo_plano_no_bloquea(tmp_path: Path) -> None:
    inicio = time.monotonic()
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": "sleep 30 & echo listo", "timeout_s": 60}, ctx(tmp_path))
    assert "listo" in salida and time.monotonic() - inicio < 10


async def test_salida_larga_conserva_principio_y_final(tmp_path: Path) -> None:
    codigo = "print('INICIO'); print('x' * 100000); print('FINAL')"
    comando = f'"{sys.executable}" -c "{codigo}"'
    if sys.platform == "win32":
        comando = "& " + comando
    salida = await EJECUTAR_COMANDO.ejecutar({"comando": comando}, ctx(tmp_path))
    assert "INICIO" in salida and "FINAL" in salida and "omitidos" in salida
    assert len(salida) < 20_000


def test_comando_vacio_y_vista_previa(tmp_path: Path) -> None:
    assert EJECUTAR_COMANDO.vista_previa({"comando": "ls"}, ctx(tmp_path)) == "$ ls"
    with pytest.raises(ErrorHerramienta):
        asyncio.run(EJECUTAR_COMANDO.ejecutar({"comando": "  "}, ctx(tmp_path)))


def test_os_environ_no_se_modifica() -> None:
    antes = dict(os.environ)
    entorno_filtrado(os.environ, {"PATH"}, ("*",))
    assert dict(os.environ) == antes


# --- Correcciones de la revisión Goldfish de F3 ---------------------------------------


def test_entorno_por_defecto_excluye_secretos_habituales() -> None:
    from panzuda.herramientas.ejecucion import ENTORNO_EXCLUIR_DEFECTO

    base = {k: "x" for k in ("PGPASSWORD", "MYKEY", "DATABASE_URL", "PASSWD", "GH_TOKEN", "AWS_KEY_ID", "PATH")}
    assert set(entorno_filtrado(base, set(), ENTORNO_EXCLUIR_DEFECTO)) == {"PATH"}


@POSIX
async def test_archivo_nuevo_con_permisos_normales(tmp_path: Path) -> None:
    from panzuda.herramientas.escritura import _UMASK

    await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "nuevo.sh", "contenido": "x\n"}, ctx(tmp_path))
    assert (tmp_path / "nuevo.sh").stat().st_mode & 0o777 == 0o666 & ~_UMASK


async def test_bom_no_se_duplica(tmp_path: Path) -> None:
    f = tmp_path / "b.txt"
    f.write_bytes(b"\xef\xbb\xbfhola\r\n")
    await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "b.txt", "contenido": "\ufeffhola\nmundo\n"}, ctx(tmp_path))
    assert f.read_bytes() == b"\xef\xbb\xbfhola\r\nmundo\r\n"
    await EDITAR.ejecutar({"ruta": "b.txt", "antiguo": "\ufeffhola", "nuevo": "\ufeffadiós"}, ctx(tmp_path))
    assert f.read_bytes() == "\ufeffadiós\r\nmundo\r\n".encode()
    await ESCRIBIR_ARCHIVO.ejecutar({"ruta": "n.txt", "contenido": "\ufeffnuevo"}, ctx(tmp_path))
    assert (tmp_path / "n.txt").read_bytes() == b"\xef\xbb\xbfnuevo"


def test_entorno_excluye_mas_secretos_pero_no_ssh_auth_sock() -> None:
    from panzuda.herramientas.ejecucion import ENTORNO_EXCLUIR_DEFECTO

    nombres = ("CI_JOB_JWT", "NPM_CONFIG__AUTH", "DOCKER_AUTH_CONFIG", "PGPASS", "MONGODB_URI", "REDIS_URL", "COOKIE")
    base = {k: "x" for k in (*nombres, "SSH_AUTH_SOCK", "PATH", "HOME")}
    assert set(entorno_filtrado(base, set(), ENTORNO_EXCLUIR_DEFECTO)) == {"SSH_AUTH_SOCK", "PATH", "HOME"}
