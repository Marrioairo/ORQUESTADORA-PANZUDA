import asyncio
import os
import sys
from pathlib import Path

import pytest

from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta, lectura, registro_lectura
from panzuda.herramientas.esquema import validar
from panzuda.herramientas.rutas import Confinamiento, FueraDelDirectorio, coincide_ruta, es_sensible
from panzuda.permisos import Decision, Politica

posix = pytest.mark.skipif(sys.platform == "win32", reason="enlaces simbólicos sin privilegios solo en POSIX")


@pytest.fixture
def proyecto(tmp_path: Path) -> Path:
    raiz = tmp_path / "proyecto"
    (raiz / "src").mkdir(parents=True)
    (raiz / "src" / "app.py").write_text("def hola():\n    return 'hola'\n# TODO: algo\n", encoding="utf-8")
    (raiz / "README.md").write_text("\n".join(f"línea {i}" for i in range(1, 3001)), encoding="utf-8")
    (raiz / ".env").write_text("DEEPSEEK_API_KEY=sk-secreta\n", encoding="utf-8")
    (raiz / "imagen.bin").write_bytes(b"\x89PNG\x00\x00datos")
    (raiz / "node_modules" / "x").mkdir(parents=True)
    (raiz / "node_modules" / "x" / "i.js").write_text("TODO oculto", encoding="utf-8")
    (tmp_path / "fuera.txt").write_text("secreto de fuera TODO", encoding="utf-8")
    return raiz


def ctx(raiz: Path) -> Contexto:
    return Contexto(Confinamiento(raiz))


# --- confinamiento -------------------------------------------------------------------


@pytest.mark.parametrize("ruta", ["../fuera.txt", "src/../../fuera.txt", "/etc/passwd"])
def test_escapes_denegados(proyecto: Path, ruta: str) -> None:
    with pytest.raises(FueraDelDirectorio):
        Confinamiento(proyecto).resolver(ruta)


def test_ruta_absoluta_dentro_permitida(proyecto: Path) -> None:
    c = Confinamiento(proyecto)
    assert c.resolver(str(proyecto / "src" / "app.py")) == (proyecto / "src" / "app.py").resolve()
    assert c.relativa(c.resolver("src/./app.py")) == "src/app.py"


@posix
def test_enlace_simbolico_hacia_fuera_denegado(proyecto: Path) -> None:
    os.symlink(proyecto.parent / "fuera.txt", proyecto / "atajo.txt")
    with pytest.raises(FueraDelDirectorio):
        Confinamiento(proyecto).resolver("atajo.txt")


@pytest.mark.parametrize("ruta", ["\\\\servidor\\c$\\x", "//servidor/x", "x.pem::$DATA", "src/a:b"])
def test_formas_windows_denegadas(proyecto: Path, ruta: str) -> None:
    with pytest.raises(FueraDelDirectorio):
        Confinamiento(proyecto, windows=True).resolver(ruta)


def test_caracter_nulo_denegado(proyecto: Path) -> None:
    with pytest.raises(FueraDelDirectorio):
        Confinamiento(proyecto).resolver("a\x00b")


# --- patrones de ruta y archivos sensibles ---------------------------------------------


@pytest.mark.parametrize(
    ("patron", "ruta", "windows", "esperado"),
    [
        ("**/.env*", ".env", False, True),
        ("**/.env*", "a/b/.env.local", False, True),
        ("**/.env*", "src/app.py", False, False),
        ("**/.env*", ".ENV", False, False),  # Linux distingue mayúsculas
        ("**/.env*", ".ENV", True, True),  # Windows no
        (".git/**", ".GIT/config", True, True),
        (".git/**", ".git/config", False, True),
        ("**/*.key", "id.key.", True, True),  # Windows ignora puntos finales
        ("src/*.py", "src/app.py", False, True),
        ("src/*.py", "src/sub/app.py", False, False),
    ],
)
def test_coincide_ruta(patron: str, ruta: str, windows: bool, esperado: bool) -> None:
    assert coincide_ruta(patron, ruta, windows) is esperado


def test_sub_punto_punto_env_se_compara_resuelto(proyecto: Path) -> None:
    c = Confinamiento(proyecto)
    assert es_sensible(c.relativa(c.resolver("src/../.env")))


@pytest.mark.parametrize("ruta", [".env", "sub/.env.local", "certs/server.pem", "id_rsa", "aws_credentials.json"])
def test_es_sensible(ruta: str) -> None:
    assert es_sensible(ruta)


# --- validador de esquemas -----------------------------------------------------------


def test_validar_esquema() -> None:
    esquema = lectura.LEER_ARCHIVO.parametros
    assert validar(esquema, {"ruta": "a"}) == []
    assert validar(esquema, {}) == ["argumentos: falta 'ruta'"]
    assert validar(esquema, {"ruta": 3})[0].startswith("argumentos.ruta: se esperaba string")
    assert validar(esquema, {"ruta": "a", "desde": 0}) == ["argumentos.desde: debe ser >= 1"]
    assert validar(esquema, {"ruta": "a", "desde": True})  # bool no es integer
    assert validar(esquema, {"ruta": "a", "otra": 1}) == ["argumentos: propiedad desconocida 'otra'"]
    assert validar({"type": "string", "enum": ["a"]}, "b") == ["argumentos: debe ser uno de ['a']"]
    assert validar({"type": "array", "items": {"type": "integer"}}, [1, "x"])


# --- leer_archivo --------------------------------------------------------------------


async def test_leer_con_rango(proyecto: Path) -> None:
    salida = await lectura.LEER_ARCHIVO.ejecutar({"ruta": "README.md", "desde": 10, "hasta": 12}, ctx(proyecto))
    assert salida.splitlines() == [
        "README.md (líneas 10-12 de 3000). Hay más: pide desde=13.",
        "10\tlínea 10",
        "11\tlínea 11",
        "12\tlínea 12",
    ]


async def test_leer_sin_rango_limita_a_2000(proyecto: Path) -> None:
    salida = await lectura.LEER_ARCHIVO.ejecutar({"ruta": "README.md"}, ctx(proyecto))
    assert "líneas 1-2000 de 3000" in salida and salida.rstrip().endswith("2000\tlínea 2000")


@pytest.mark.parametrize(
    ("args", "fragmento"),
    [
        ({"ruta": "imagen.bin"}, "binario"),
        ({"ruta": "no.txt"}, "No existe"),
        ({"ruta": "src"}, "No existe el archivo"),
        ({"ruta": "README.md", "desde": 5000}, "fuera de rango"),
        ({"ruta": "README.md", "desde": 5, "hasta": 2}, "mayor o igual"),
        ({"ruta": "../fuera.txt"}, "Denegado"),
    ],
)
async def test_leer_errores(proyecto: Path, args: dict, fragmento: str) -> None:
    with pytest.raises(ErrorHerramienta, match=fragmento):
        await lectura.LEER_ARCHIVO.ejecutar(args, ctx(proyecto))


# --- listar --------------------------------------------------------------------------


async def test_listar_nivel_y_recursivo(proyecto: Path) -> None:
    nivel = (await lectura.LISTAR.ejecutar({}, ctx(proyecto))).splitlines()
    assert "src/" in nivel and "README.md" in nivel and "node_modules/" not in nivel
    recursivo = (await lectura.LISTAR.ejecutar({"patron": "**/*.py"}, ctx(proyecto))).splitlines()
    assert recursivo == ["src/app.py"]


async def test_listar_rechaza_patron_que_sale(proyecto: Path) -> None:
    with pytest.raises(ErrorHerramienta):
        await lectura.LISTAR.ejecutar({"patron": "../*"}, ctx(proyecto))


@posix
async def test_listar_no_muestra_nada_de_fuera_por_enlaces(proyecto: Path) -> None:
    os.symlink(proyecto.parent, proyecto / "salida")
    salida = await lectura.LISTAR.ejecutar({"patron": "**/*.txt"}, ctx(proyecto))
    assert "fuera.txt" not in salida


async def test_listar_trunca(proyecto: Path) -> None:
    for i in range(lectura.MAX_ENTRADAS_LISTAR + 5):
        (proyecto / "src" / f"f{i}.txt").write_text("x", encoding="utf-8")
    salida = await lectura.LISTAR.ejecutar({"ruta": "src"}, ctx(proyecto))
    assert "más de 500 entradas" in salida


# --- buscar --------------------------------------------------------------------------


@pytest.fixture(params=["rg", "python"])
def motor(request, monkeypatch) -> str:
    if request.param == "python":
        monkeypatch.setattr(lectura.shutil, "which", lambda _n: None)
    elif lectura.shutil.which("rg") is None:
        pytest.skip("rg no está instalado")
    return request.param


async def test_buscar_encuentra_y_excluye(proyecto: Path, motor: str) -> None:
    salida = await lectura.BUSCAR.ejecutar({"regex": "TODO"}, ctx(proyecto))
    assert "src/app.py:3:# TODO: algo" in salida
    assert "node_modules" not in salida and "fuera" not in salida


async def test_buscar_excluye_secretos(proyecto: Path, motor: str) -> None:
    salida = await lectura.BUSCAR.ejecutar({"regex": "sk-secreta"}, ctx(proyecto))
    assert "sk-secreta" not in salida


async def test_buscar_con_glob(proyecto: Path, motor: str) -> None:
    assert "(sin coincidencias)" == await lectura.BUSCAR.ejecutar({"regex": "hola", "glob": "*.md"}, ctx(proyecto))
    assert "app.py" in await lectura.BUSCAR.ejecutar({"regex": "hola", "glob": "*.py"}, ctx(proyecto))


async def test_buscar_no_interpreta_opciones(proyecto: Path, motor: str, tmp_path: Path) -> None:
    marca = tmp_path / "ejecutado"
    # Si regex o ruta se tomaran como opciones de rg, --pre ejecutaría un programa por archivo.
    args = {"regex": f"--pre=touch {marca.as_posix()}"}  # sin barras invertidas: regex válida también en Windows
    await lectura.BUSCAR.ejecutar(args, ctx(proyecto))
    with pytest.raises(ErrorHerramienta):
        await lectura.BUSCAR.ejecutar({"regex": "x", "ruta": "--pre=touch"}, ctx(proyecto))
    assert not marca.exists()


async def test_buscar_regex_invalida(proyecto: Path, motor: str) -> None:
    with pytest.raises(ErrorHerramienta):
        await lectura.BUSCAR.ejecutar({"regex": "("}, ctx(proyecto))


async def test_buscar_fuera_denegado(proyecto: Path, motor: str) -> None:
    with pytest.raises(ErrorHerramienta, match="Denegado"):
        await lectura.BUSCAR.ejecutar({"regex": "x", "ruta": ".."}, ctx(proyecto))


# --- política de permisos ------------------------------------------------------------


@pytest.mark.parametrize("modo", ["solo_lectura", "preguntar", "automatico"])
@pytest.mark.parametrize("ruta", [".env", "sub/.env", "src/../.env"])
def test_leer_secretos_pregunta_en_todos_los_modos(proyecto: Path, modo: str, ruta: str) -> None:
    politica = Politica(modo, Confinamiento(proyecto))
    decision, motivo = politica.evaluar(lectura.LEER_ARCHIVO, {"ruta": ruta})
    assert decision is Decision.PREGUNTAR and "secretos" in motivo


def test_buscar_en_archivo_sensible_pregunta(proyecto: Path) -> None:
    politica = Politica("automatico", Confinamiento(proyecto))
    assert politica.evaluar(lectura.BUSCAR, {"regex": "x", "ruta": ".env"})[0] is Decision.PREGUNTAR
    assert politica.evaluar(lectura.BUSCAR, {"regex": "x"})[0] is Decision.PERMITIR


def test_solo_lectura_deniega_escritura(proyecto: Path) -> None:
    async def nada(_a, _c):
        return ""

    escribir = Herramienta("escribir_archivo", "", {"type": "object"}, "escritura", nada)
    ejecutar = Herramienta("ejecutar_comando", "", {"type": "object"}, "ejecucion", nada)
    politica = Politica("solo_lectura", Confinamiento(proyecto))
    assert politica.evaluar(escribir, {})[0] is Decision.DENEGAR
    assert politica.evaluar(ejecutar, {})[0] is Decision.DENEGAR
    assert politica.evaluar(lectura.LEER_ARCHIVO, {"ruta": "README.md"})[0] is Decision.PERMITIR


def test_registro_lectura() -> None:
    assert [h.nombre for h in registro_lectura().todas()] == ["leer_archivo", "listar", "buscar"]
    assert all(h.categoria == "lectura" for h in registro_lectura().todas())


def test_registro_rechaza_duplicados() -> None:
    r = registro_lectura()
    with pytest.raises(ValueError):
        r.agregar(lectura.LISTAR)


async def test_buscar_se_cancela(proyecto: Path, motor: str) -> None:
    tarea = asyncio.ensure_future(lectura.BUSCAR.ejecutar({"regex": "x"}, ctx(proyecto)))
    await asyncio.sleep(0)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea


# --- correcciones de la revisión Goldfish de F2 ----------------------------------------


@pytest.mark.parametrize("glob", ["*", "**", ".env", "!x", "*.env*", "**/.env"])
async def test_buscar_con_glob_del_modelo_no_expone_secretos(proyecto: Path, motor: str, glob: str) -> None:
    (proyecto / "sub").mkdir()
    (proyecto / "sub" / ".env.local").write_text("TOKEN=sk-secreta-sub\n", encoding="utf-8")
    salida = await lectura.BUSCAR.ejecutar({"regex": "sk-secreta", "glob": glob}, ctx(proyecto))
    assert "sk-secreta" not in salida


async def test_buscar_filtra_secretos_con_mayusculas_estilo_windows(proyecto: Path, motor: str, monkeypatch) -> None:
    (proyecto / ".ENV").write_text("CLAVE=sk-mayusculas\n", encoding="utf-8")
    (proyecto / "ID_RSA").write_text("sk-mayusculas privada\n", encoding="utf-8")
    monkeypatch.setattr(lectura, "es_sensible", lambda rel: es_sensible(rel, windows=True))
    salida = await lectura.BUSCAR.ejecutar({"regex": "sk-mayusculas", "glob": "*"}, ctx(proyecto))
    assert "sk-mayusculas" not in salida


async def test_listar_patron_invalido_es_error_de_herramienta(proyecto: Path, monkeypatch) -> None:
    def explota(self, patron):
        raise ValueError("Invalid pattern: '**' can only be an entire path component")

    monkeypatch.setattr(Path, "glob", explota)
    with pytest.raises(ErrorHerramienta, match="Patrón inválido"):
        await lectura.LISTAR.ejecutar({"patron": "**.py"}, ctx(proyecto))


async def test_leer_archivo_vacio(proyecto: Path) -> None:
    (proyecto / "vacio.txt").write_text("", encoding="utf-8")
    assert await lectura.LEER_ARCHIVO.ejecutar({"ruta": "vacio.txt"}, ctx(proyecto)) == "vacio.txt está vacío."


async def test_leer_acepta_entero_como_float(proyecto: Path) -> None:
    assert validar(lectura.LEER_ARCHIVO.parametros, {"ruta": "README.md", "desde": 2.0, "hasta": 3.0}) == []
    assert validar(lectura.LEER_ARCHIVO.parametros, {"ruta": "README.md", "desde": 2.5})
    salida = await lectura.LEER_ARCHIVO.ejecutar({"ruta": "README.md", "desde": 2.0, "hasta": 3.0}, ctx(proyecto))
    assert "2\tlínea 2" in salida


async def test_buscar_limita_coincidencias(proyecto: Path, motor: str) -> None:
    (proyecto / "muchas.txt").write_text("aguja\n" * 1000, encoding="utf-8")
    salida = await lectura.BUSCAR.ejecutar({"regex": "aguja"}, ctx(proyecto))
    assert salida.count("aguja") == lectura.MAX_COINCIDENCIAS and "más de 200" in salida


async def test_buscar_en_secreto_autorizado_lo_dice(proyecto: Path, motor: str) -> None:
    salida = await lectura.BUSCAR.ejecutar({"regex": "sk", "ruta": ".env"}, ctx(proyecto))
    assert "excluido" in salida and "sk-secreta" not in salida
