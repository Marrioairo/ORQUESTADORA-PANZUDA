"""F8: alcance obligatorio y registro de evidencias (spec F8 §4).

Las pruebas se escribieron antes que el código (TDD). Los programas de red son scripts de Python
lanzados con ``sys.executable``: nunca se abre una conexión de red real.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from panzuda.alcance import (
    MAX_OBJETIVOS,
    Alcance,
    ErrorAlcance,
    NoReconocible,
    RegistroHuellas,
    alcance_desde_tabla,
    analizar,
    cargar_alcance,
    extraer_estricto,
    extraer_libre,
    menciona_programa_red,
    parece_objetivo,
    patron_admite_objetivo,
)
from panzuda.evidencias import Evidencias, verificar

PY = sys.executable
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="permisos POSIX")
FALSO_MCP = str(Path(__file__).parent / "programas" / "mcp_falso.py")

AHORA = datetime.now(UTC)


def tabla(**cambios) -> dict:
    t = {
        "nombre": "cliente-x",
        "autorizacion": "Contrato 2026-117",
        "inicio": AHORA - timedelta(days=1),
        "fin": AHORA + timedelta(days=30),
        "incluir": ["10.20.0.0/24", "app.ejemplo.com", "*.api.ejemplo.com", "2001:db8:10::/64"],
        "excluir": ["10.20.0.1", "pagos.api.ejemplo.com"],
    }
    t.update(cambios)
    return {k: v for k, v in t.items() if v is not None}


def alc(**cambios) -> Alcance:
    return alcance_desde_tabla(tabla(**cambios))


def toml_alcance(**cambios) -> str:
    t = tabla(**cambios)
    lineas = []
    for k, v in t.items():
        if isinstance(v, datetime):
            lineas.append(f"{k} = {v.isoformat()}")
        else:
            lineas.append(f"{k} = {json.dumps(v, ensure_ascii=False)}")
    return "\n".join(lineas) + "\n"


@pytest.fixture(autouse=True)
def datos_aislados(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """dir_datos() fuera del proyecto y aislado por prueba."""
    d = tmp_path / "datos"
    monkeypatch.setenv("XDG_DATA_HOME", str(d))
    monkeypatch.setenv("LOCALAPPDATA", str(d))
    return d / "panzuda"


# --- 1. Carga del alcance (§2.1) --------------------------------------------------------------


def test_alcance_valido() -> None:
    a = alc()
    assert a.nombre == "cliente-x" and a.autorizacion == "Contrato 2026-117"
    assert a.comprobar("10.20.0.7") is None


@pytest.mark.parametrize(
    "cambios",
    [
        {"otra": 1},
        {"inicio": datetime(2026, 12, 18, 9, 0)},  # sin zona
        {"fin": AHORA - timedelta(days=2)},  # fin <= inicio
        {"fin": AHORA + timedelta(days=95)},  # más de 90 días
        {"incluir": []},
        {"incluir": ["10.0.0.0/8"]},
        {"incluir": ["64:ff9b::/96"]},
        {"incluir": ["2002::/16"]},
        {"incluir": ["*.com"]},
        {"incluir": ["10.20.0.5/24"]},  # bits de host
        {"incluir": ["intranet"]},  # una sola etiqueta
        {"incluir": ["host.10"]},  # última etiqueta numérica
        {"incluir": ["10.0.0.1-50"]},
        {"autorizacion": ""},
        {"autorizacion": "x" * 2001},
        {"nombre": "Con Espacios"},
        {"autorizacion": None},
        {"excluir": "10.0.0.1"},
    ],
)
def test_alcance_invalido(cambios: dict) -> None:
    with pytest.raises(ErrorAlcance):
        alc(**cambios)


def test_excluir_mapeada_excluye_la_ipv4() -> None:
    a = alc(excluir=["::ffff:10.20.0.9"])
    assert a.comprobar("10.20.0.9") is not None


def test_ip_suelta_en_incluir_equivale_a_32() -> None:
    a = alc(incluir=["10.30.0.5"], excluir=[])
    assert a.comprobar("10.30.0.5") is None
    assert a.comprobar("10.30.0.5/32") is None
    assert a.comprobar("10.30.0.4") is not None


def proyecto(tmp_path: Path) -> Path:
    raiz = tmp_path / "proy"
    raiz.mkdir(exist_ok=True)
    return raiz


def escribir_alcance(directorio: Path, nombre: str = "alcance.toml", **cambios) -> Path:
    directorio.mkdir(parents=True, exist_ok=True)
    ruta = directorio / nombre
    ruta.write_text(toml_alcance(**cambios), encoding="utf-8")
    return ruta


def test_cargar_desde_archivo_y_huella(tmp_path: Path) -> None:
    ruta = escribir_alcance(tmp_path / "fuera")
    a = cargar_alcance(ruta, proyecto(tmp_path))
    import hashlib

    assert a.huella == hashlib.sha256(ruta.read_bytes()).hexdigest()
    assert a.ruta == ruta.resolve()


def test_archivo_dentro_del_proyecto_se_rechaza(tmp_path: Path) -> None:
    raiz = proyecto(tmp_path)
    ruta = escribir_alcance(raiz)
    with pytest.raises(ErrorAlcance, match="fuera del proyecto"):
        cargar_alcance(ruta, raiz)


def test_symlink_fuera_que_apunta_dentro_se_rechaza(tmp_path: Path) -> None:
    raiz = proyecto(tmp_path)
    real = escribir_alcance(raiz)
    enlace = tmp_path / "enlace.toml"
    try:
        enlace.symlink_to(real)
    except OSError:
        pytest.skip("sin permiso para crear enlaces simbólicos")
    with pytest.raises(ErrorAlcance, match="fuera del proyecto"):
        cargar_alcance(enlace, raiz)


def test_hardlink_se_rechaza(tmp_path: Path) -> None:
    ruta = escribir_alcance(tmp_path / "fuera")
    try:
        os.link(ruta, tmp_path / "otro.toml")
    except OSError:
        pytest.skip("sin enlaces duros")
    with pytest.raises(ErrorAlcance, match="enlace"):
        cargar_alcance(ruta, proyecto(tmp_path))


def test_archivo_enorme_se_rechaza(tmp_path: Path) -> None:
    d = tmp_path / "fuera"
    d.mkdir()
    ruta = d / "a.toml"
    ruta.write_text(toml_alcance() + "#" + "x" * 300_000 + "\n", encoding="utf-8")
    with pytest.raises(ErrorAlcance, match="256"):
        cargar_alcance(ruta, proyecto(tmp_path))


def test_raiz_que_contiene_dir_datos_impide_la_carga(tmp_path: Path, datos_aislados: Path) -> None:
    ruta = escribir_alcance(tmp_path / "fuera")
    with pytest.raises(ErrorAlcance, match="carpeta de datos"):
        cargar_alcance(ruta, tmp_path)  # tmp_path contiene tmp_path/datos/panzuda


def test_registro_de_huellas(tmp_path: Path, datos_aislados: Path) -> None:
    ruta = escribir_alcance(tmp_path / "fuera")
    raiz = proyecto(tmp_path)
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    a = cargar_alcance(ruta, raiz)
    assert reg.estado(a) == "primera"
    reg.aceptar(a)
    assert reg.estado(cargar_alcance(ruta, raiz)) == "igual"
    ruta.write_text(toml_alcance(incluir=["10.20.0.0/16"]), encoding="utf-8")
    assert reg.estado(cargar_alcance(ruta, raiz)) == "cambiada"
    ruta.write_text(toml_alcance(nombre="otro-nombre"), encoding="utf-8")
    assert reg.estado(cargar_alcance(ruta, raiz)) == "cambiada"


# --- 2. analizar y comprobar (§2.3) -------------------------------------------------------------


@pytest.mark.parametrize(
    "objetivo",
    [
        "10.20.0.7",
        "10.20.0.128/25",
        "10.20.0.130/25",  # strict=False: la red 10.20.0.128/25
        "app.ejemplo.com",
        "APP.Ejemplo.COM.",
        "a.api.ejemplo.com",
        "x.y.api.ejemplo.com",
        "https://app.ejemplo.com:8443/login",
        "HTTP://app.ejemplo.com",
        "//app.ejemplo.com/x",
        "http://usuario:clave@app.ejemplo.com/",
        "app.ejemplo.com:443",
        "[2001:db8:10::5]:443",
        "2001:db8:10::5",
        "::ffff:10.20.0.7",
        "  10.20.0.7  ",
    ],
)
def test_dentro(objetivo: str) -> None:
    assert alc().comprobar(objetivo) is None


@pytest.mark.parametrize(
    "objetivo",
    [
        "10.20.1.7",
        "10.20.0.1",  # excluida
        "10.20.0.0/23",  # más ancha
        "10.20.0.0/30",  # se solapa con la exclusión 10.20.0.1
        "10.20.0.0/25",
        "10.20.0.5/24",
        "2001:db8:10::/48",  # IPv6 más ancha que la incluida
        "api.ejemplo.com",  # el comodín no cubre el dominio raíz
        "pagos.api.ejemplo.com",
        "otro.ejemplo.com",
        "ejemplo.com",
        "http://app.ejemplo.com@fuera.com/",
        "http://fuera.com\\@app.ejemplo.com/",
        "http://a@b@app.ejemplo.com/",
        "http://app.ejemplo.com%2f@x/",
        "http://[::1",
        "http:///sin-host",
        "10.0.0.1-50",
        "010.020.0.5",
        "0x0a.1",
        "10.1",
        "8.8.2056",
        "0.5",
        "*.api.ejemplo.com",
        "app.ejemplo.\u212aom",  # signo Kelvin: no ASCII
        "fe80::1%eth0",
        "64:ff9b::808:808",
        "localhost",
        "",
        "app ejemplo.com",
    ],
)
def test_fuera(objetivo: str) -> None:
    assert alc().comprobar(objetivo) is not None


def test_nombre_fuera_aunque_su_ip_este_dentro() -> None:
    a = alc(incluir=["10.20.0.0/24"], excluir=[])
    assert a.comprobar("servidor.ejemplo.com") is not None


def test_userinfo_no_aparece_en_la_forma_normalizada() -> None:
    o = analizar("http://usuario:clave@app.ejemplo.com/")
    assert o.tipo == "nombre" and str(o.valor) == "app.ejemplo.com"


def test_dominios_hexadecimales_siguen_siendo_nombres() -> None:
    assert analizar("3d.cafe").tipo == "nombre"
    assert analizar("123.de").tipo == "nombre"


def test_no_reconocible_lanza() -> None:
    with pytest.raises(NoReconocible):
        analizar("10.0.0.1-50")


# --- 3. Ventana (§2.3) ----------------------------------------------------------------------


def test_ventana() -> None:
    a = alc(inicio=AHORA, fin=AHORA + timedelta(hours=1))
    assert a.motivo_ventana(AHORA - timedelta(seconds=1)) is not None
    assert a.motivo_ventana(AHORA) is None
    assert a.motivo_ventana(AHORA + timedelta(minutes=59)) is None
    assert a.motivo_ventana(AHORA + timedelta(hours=1)) is not None


# --- 4. Extracción (§2.4) -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "esperado"),
    [
        ("http://fuera.com/x", ["http://fuera.com/x"]),
        ("8.8.8.8", ["8.8.8.8"]),
        ("10.0.0.0/8", ["10.0.0.0/8"]),
        ("2001:db8::/32", ["2001:db8::/32"]),
        ("--url=http://fuera.com", ["http://fuera.com"]),
        ("-t=8.8.8.8", ["8.8.8.8"]),
        ("/usr/share/listas/comun.txt", []),
        ("100", []),
        ("--top-ports", []),
        ("salida.txt", []),
    ],
)
def test_extraer_estricto(token: str, esperado: list[str]) -> None:
    assert extraer_estricto(token) == esperado


@pytest.mark.parametrize("token", ["010.020.0.5", "0x0a.1", "10.1", "10.20-30.0.5", "--x=8.8.2056"])
def test_extraer_estricto_forma_no_canonica(token: str) -> None:
    with pytest.raises(NoReconocible):
        extraer_estricto(token)


def test_extraer_libre() -> None:
    t = (
        "GET http://fuera.com/x HTTP/1.1 v3.11 a las 12:30 en std::string con salida.txt, "
        "8.8.8.8. luego 2001:db8::1. y ::ffff:1.2.3.4 y 10.1.0.0/16"
    )
    r = extraer_libre(t)
    assert "http://fuera.com/x" in r and "8.8.8.8" in r and "2001:db8::1" in r
    assert "::ffff:1.2.3.4" in r and "10.1.0.0/16" in r
    assert not any(x in ("1.1", "3.11", "12:30", "d::", "salida.txt") for x in r)


def test_extraer_libre_ipv4_invalida_se_deniega() -> None:
    with pytest.raises(NoReconocible):
        extraer_libre("ataca 300.1.1.1 ya")


def test_limite_de_objetivos() -> None:
    assert MAX_OBJETIVOS == 100


# --- Programas de red (§2.5) y sondas (§2.2) ----------------------------------------------------


@pytest.mark.parametrize(
    "comando",
    [
        "nmap -sV 10.0.0.1",
        "sudo nmap 10.0.0.1",
        "/usr/bin/nmap x",
        "NMAP.EXE x",
        'bash -c "nuclei -u x"',
        "python3 sqlmap.py -u x",
        "apt install nmap",
        "echo hola; ffuf -u x",
    ],
)
def test_menciona_programa_red(comando: str) -> None:
    assert menciona_programa_red(comando) is not None


@pytest.mark.parametrize("comando", ["cat nmap.txt", "ls notas-nmap", "echo mi_nmap", "git status", "curl x"])
def test_no_menciona_programa_red(comando: str) -> None:
    assert menciona_programa_red(comando) is None


@pytest.mark.parametrize(
    "patron", ["[A-Za-z0-9.:/-]+", "[a-z]{1,20}", ".+", "[a-z0-9-]+\\.[a-z]+", "[a-z0-9:]+", "[0-9.]+"]
)
def test_patron_admite_objetivo(patron: str) -> None:
    assert patron_admite_objetivo(patron)


@pytest.mark.parametrize("patron", ["syn|connect", "[0-9,-]{1,50}", "[0-9]{1,10}", "T[0-5]", "[a-z]{1,3}"])
def test_patron_cerrado(patron: str) -> None:
    assert not patron_admite_objetivo(patron)


@pytest.mark.parametrize(
    "valor",
    [
        "google.com",
        "x.corp.internal",
        "localhost",
        "a.localhost",
        "0x08080808",
        "134744072",
        "8.8.8.8",
        "http://x",
        "x@fuera.com",
        "fuera.com,otro.com",
        "fuera.com:1:2",
        "--x=fuera.com",
        "0.5",
    ],
)
def test_parece_objetivo(valor: str) -> None:
    assert parece_objetivo(valor)


@pytest.mark.parametrize("valor", ["syn", "80,443", "1-1000", "/ruta/lista.txt", "T4", "100"])
def test_no_parece_objetivo(valor: str) -> None:
    assert not parece_objetivo(valor)


# --- 9. Evidencias (§2.7) ---------------------------------------------------------------------


def nueva_evidencia(tmp_path: Path, redactar=lambda t: t) -> Evidencias:
    return Evidencias(tmp_path / "ev", alc(), redactar)


def lineas(ruta: Path) -> list[dict]:
    return [json.loads(x) for x in ruta.read_bytes().split(b"\n") if x]


def test_evidencias_cadena_y_verificar(tmp_path: Path) -> None:
    ev = nueva_evidencia(tmp_path)
    n = ev.autorizada("nmap_rapido", {"objetivo": "10.20.0.7"}, ["10.20.0.7"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=1.5, salida="PUERTOS: 22")
    ev.denegada("denegada_alcance", "nmap_rapido", {"objetivo": "8.8.8.8"}, ["8.8.8.8"], "fuera")
    ls = lineas(ev.ruta)
    assert [x["n"] for x in ls] == [1, 2, 3]
    assert [x["tipo"] for x in ls] == ["autorizada", "resultado", "denegada_alcance"]
    assert ls[0]["previo"] == "0" * 64 and ls[1]["de"] == 1
    assert ls[0]["huella_alcance"] == alc().huella and ls[0]["alcance"] == "cliente-x"
    salida = ev.ruta.with_suffix("") / ls[1]["salida"]["archivo"]
    assert salida.read_text(encoding="utf-8") == "PUERTOS: 22"
    assert verificar(ev.ruta) == []
    assert ev.comprobar() == []
    crudo = ev.ruta.read_bytes()
    assert b"\r\n" not in crudo and crudo.endswith(b"\n")


def editar_linea(ruta: Path, indice: int, fn) -> None:
    partes = ruta.read_bytes().split(b"\n")
    d = json.loads(partes[indice])
    fn(d)
    partes[indice] = json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ruta.write_bytes(b"\n".join(partes))


def tres_lineas(tmp_path: Path) -> Evidencias:
    ev = nueva_evidencia(tmp_path)
    n = ev.autorizada("h", {"objetivo": "10.20.0.7"}, ["10.20.0.7"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="uno")
    ev.denegada("denegada_alcance", "h", {"objetivo": "8.8.8.8"}, ["8.8.8.8"], "fuera")
    return ev


def test_verificar_detecta_edicion(tmp_path: Path) -> None:
    ev = tres_lineas(tmp_path)
    editar_linea(ev.ruta, 0, lambda d: d.update(objetivos=["10.20.0.8"]))
    assert verificar(ev.ruta)


def test_verificar_detecta_borrado_intermedio(tmp_path: Path) -> None:
    ev = tres_lineas(tmp_path)
    partes = ev.ruta.read_bytes().split(b"\n")
    del partes[1]
    ev.ruta.write_bytes(b"\n".join(partes))
    assert verificar(ev.ruta)


def test_verificar_detecta_salida_modificada(tmp_path: Path) -> None:
    ev = tres_lineas(tmp_path)
    archivo = ev.ruta.with_suffix("") / lineas(ev.ruta)[1]["salida"]["archivo"]
    archivo.write_text("otra", encoding="utf-8")
    assert verificar(ev.ruta)


def test_verificar_detecta_de_duplicado(tmp_path: Path) -> None:
    ev = nueva_evidencia(tmp_path)
    n = ev.autorizada("h", {}, ["10.20.0.7"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="a")
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="b")
    assert verificar(ev.ruta)


def test_ancla_detecta_truncado_del_final(tmp_path: Path) -> None:
    ev = tres_lineas(tmp_path)
    partes = ev.ruta.read_bytes().split(b"\n")
    ev.ruta.write_bytes(b"\n".join(partes[:2]) + b"\n")
    assert verificar(ev.ruta) == []  # la cadena que queda es válida…
    assert ev.comprobar()  # …pero el ancla en memoria lo detecta


def test_autorizada_sin_resultado_se_marca(tmp_path: Path) -> None:
    ev = nueva_evidencia(tmp_path)
    ev.autorizada("h", {}, ["10.20.0.7"])
    assert any("sin resultado" in e for e in ev.comprobar())


def test_redaccion_texto_a_texto(tmp_path: Path) -> None:
    secreto = 'sk-"ñandú"\\x'

    def redactar(t: str) -> str:
        return t.replace(secreto, "<REDACTADO>")

    ev = nueva_evidencia(tmp_path, redactar)
    n = ev.autorizada("h", {"cabeceras": {"Authorization": secreto}}, ["10.20.0.7"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida=f"eco {secreto}")
    crudo = ev.ruta.read_bytes().decode("utf-8")
    assert secreto not in crudo and json.dumps(secreto)[1:-1] not in crudo
    salida = ev.ruta.with_suffix("") / lineas(ev.ruta)[1]["salida"]["archivo"]
    assert secreto not in salida.read_text(encoding="utf-8")


def test_argumentos_recortados(tmp_path: Path) -> None:
    ev = nueva_evidencia(tmp_path)
    ev.autorizada("h", {"cuerpo": "x" * 20_000}, ["10.20.0.7"])
    d = lineas(ev.ruta)[0]
    assert "argumentos" not in d and len(d["argumentos_recortados"]) <= 16 * 1024


@POSIX
def test_permisos_posix(tmp_path: Path) -> None:
    ev = tres_lineas(tmp_path)
    assert (ev.ruta.stat().st_mode & 0o777) == 0o600
    assert (ev.ruta.parent.stat().st_mode & 0o777) == 0o700


def test_dos_evidencias_crean_archivos_distintos(tmp_path: Path) -> None:
    a, b = nueva_evidencia(tmp_path), nueva_evidencia(tmp_path)
    a.autorizada("h", {}, ["10.20.0.7"])
    b.autorizada("h", {}, ["10.20.0.7"])
    assert a.ruta != b.ruta and a.ruta.exists() and b.ruta.exists()


def test_evidencia_que_no_se_puede_escribir_lanza_oserror(tmp_path: Path) -> None:
    bloqueo = tmp_path / "ev"
    bloqueo.write_text("no soy un directorio", encoding="utf-8")
    ev = Evidencias(bloqueo, alc(), lambda t: t)
    with pytest.raises(OSError):
        ev.autorizada("h", {}, ["10.20.0.7"])


# --- 5. Configuración (§2.2, §2.5, §2.8) ---------------------------------------------------------


def lit(ruta: str) -> str:
    return "'" + ruta + "'"


def cli_red(
    nombre: str = "escaneo",
    programa: str = "",
    *,
    red: bool = True,
    comando: str | None = None,
    params: str | None = None,
    extra: str = "",
) -> str:
    comando = comando or f"[{lit(PY)}, {lit(programa or 'prog.py')}, '--n', '{{n}}', '{{objetivo}}']"
    params = (
        params
        if params is not None
        else (
            f"[herramientas_cli.{nombre}.parametros.objetivo]\npatron='[A-Za-z0-9.:/-]+'\n"
            + ("objetivo=true\n" if red else "")
            + f"[herramientas_cli.{nombre}.parametros.n]\ntipo='entero'\nminimo=1\nmaximo=1000\ndefecto=10\n"
        )
    )
    return (
        f"[herramientas_cli.{nombre}]\ndescripcion='Escaneo'\ncomando={comando}\n"
        + ("red=true\n" if red else "")
        + extra
        + params
    )


def cargar_toml(tmp_path: Path, texto_: str):
    from test_f56_mcp import cargar_toml as base

    return base(tmp_path, texto_)


def test_config_cli_de_red_valida(tmp_path: Path) -> None:
    config = cargar_toml(tmp_path, cli_red())
    d = config.herramientas_cli["escaneo"]
    assert d.red and d.parametros["objetivo"].objetivo


@pytest.mark.parametrize(
    "texto_",
    [
        # programa de red sin red = true
        cli_red(
            red=False,
            comando="['nmap', '{objetivo}']",
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='syn'\n",
        ),
        cli_red(red=False, comando="['sudo', 'nmap', '-sS']", params=""),
        cli_red(red=False, comando=f"[{lit(PY)}, '/opt/sqlmap/sqlmap.py']", params=""),
        # objetivo sin red
        cli_red(
            red=False,
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='[a-z]+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\nmaximo=10\ndefecto=1\n",
        ),
        # red sin parámetros objetivo
        cli_red(
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='syn'\n"
            "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\nmaximo=10\ndefecto=1\n"
        ),
        # parámetro no objetivo con patrón abierto (sondas)
        cli_red(
            comando=f"[{lit(PY)}, 'p.py', '{{modo}}', '{{objetivo}}']",
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.modo]\npatron='[a-z]{1,20}'\n",
        ),
        cli_red(
            comando=f"[{lit(PY)}, 'p.py', '{{modo}}', '{{objetivo}}']",
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.modo]\npatron='[0-9.]+'\n",
        ),
        # entero sin máximo o con máximo >= 2^24
        cli_red(
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\ndefecto=1\n"
        ),
        cli_red(
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\nmaximo=16777216\ndefecto=1\n"
        ),
        # objetivo en un entero
        cli_red(
            params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"
            "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\nmaximo=10\ndefecto=1\nobjetivo=true\n"
        ),
        # exentos inválidos
        cli_red(extra="exentos=['no-esta']\n"),
        cli_red(extra=f"exentos=[{lit(PY)}]\n"),
        cli_red(red=False, comando=f"[{lit(PY)}, 'p.py']", params="", extra="exentos=['p.py']\n"),
    ],
)
def test_config_cli_de_red_invalida(tmp_path: Path, texto_: str) -> None:
    from panzuda.config import ErrorConfig

    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, texto_)


def test_cli_sin_red_con_patron_ancho_sigue_cargando(tmp_path: Path) -> None:
    texto_ = (
        f"[herramientas_cli.leer]\ndescripcion='d'\ncomando=[{lit(PY)}, 'p.py', '{{ruta}}']\n"
        "[herramientas_cli.leer.parametros.ruta]\npatron='[A-Za-z0-9._/-]+'\n"
    )
    assert not cargar_toml(tmp_path, texto_).herramientas_cli["leer"].red


def test_rol_externo_de_red_es_error(tmp_path: Path) -> None:
    from panzuda.config import ErrorConfig

    with pytest.raises(ErrorConfig, match="red"):
        cargar_toml(tmp_path, "[agentes.esc]\ndescripcion='d'\nexterno=['nuclei', '-silent']\n")


def toml_mcp(extra: str = "") -> str:
    return f"[mcp.x]\ncomando=[{lit(PY)}, {lit(FALSO_MCP)}, 'normal']\n{extra}"


def test_config_mcp_red(tmp_path: Path) -> None:
    d = cargar_toml(tmp_path, toml_mcp("red=['eco']\nobjetivos=['url']\n")).mcp["x"]
    assert d.red == ("eco",) and d.objetivos == frozenset({"url"}) and d.red_declarada
    d = cargar_toml(tmp_path, toml_mcp("red=[]\n")).mcp["x"]
    assert d.red == () and d.red_declarada
    d = cargar_toml(tmp_path, toml_mcp()).mcp["x"]
    assert d.red == () and not d.red_declarada


@pytest.mark.parametrize("extra", ["red=['eco']\n", "objetivos=['url']\n", "red=true\n", "red=['eco']\nobjetivos=[]\n"])
def test_config_mcp_red_invalida(tmp_path: Path, extra: str) -> None:
    from panzuda.config import ErrorConfig

    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, toml_mcp(extra))


def test_alcance_en_config_relativo_al_config(tmp_path: Path) -> None:
    config = cargar_toml(tmp_path, "alcance='alcances/a.toml'\n")
    assert config.alcance == (tmp_path / "alcances" / "a.toml")


# --- 6 y 7. Política y conversación (§2.6) ------------------------------------------------------


@pytest.fixture
def programas(tmp_path: Path) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    (d / "escaner.py").write_text(
        "import json, sys, pathlib\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))\n"
        "print('ESCANEADO', *sys.argv[2:])\n",
        encoding="utf-8",
    )
    (d / "lento.py").write_text(
        "import sys, time, pathlib\npathlib.Path(sys.argv[1]).write_text('x')\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    return d


def toml_escaner(programas: Path, testigo: Path, *, comando_extra: str = "'{objetivo}'", params: str = "") -> str:
    return (
        "[herramientas_cli.escaneo]\ndescripcion='Escaneo'\nred=true\n"
        f"comando=[{lit(PY)}, {lit(str(programas / 'escaner.py'))}, {lit(str(testigo))}, {comando_extra}]\n"
        + (params or "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[A-Za-z0-9.:/\\[\\]-]+'\nobjetivo=true\n")
    )


def preparar(tmp_path: Path, toml: str, pasos: list, *, permisos: str = "automatico", **kw):
    from test_f55_cli import preparar_estado

    from panzuda.proveedores.simulado import ProveedorSimulado

    proveedor = ProveedorSimulado(pasos)
    estado, salida, sesion = preparar_estado(tmp_path, toml, {"a": proveedor}, permisos=permisos, **kw)
    estado.preguntar = sesion.prompt_async
    return estado, proveedor, salida


def llamada(id_: str, nombre: str, **args):
    from panzuda.mensajes import LlamadaHerramienta

    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def texto(t: str) -> list:
    from panzuda.mensajes import Fin, TextoDelta

    return [TextoDelta(t), Fin("stop")]


def resultados(proveedor, peticion: int = -1) -> list[str]:
    return [m.contenido for m in proveedor.peticiones[peticion][0] if m.rol == "tool"]


async def cargar(estado, tmp_path: Path, **cambios) -> Path:
    from panzuda.repl import comando

    ruta = escribir_alcance(tmp_path / "alcances", **cambios)
    await comando(estado, f"/alcance cargar {ruta}")
    assert estado.politica.alcance is not None
    return ruta


def evidencias_de(estado) -> list[dict]:
    ev = estado.politica.evidencias
    return lineas(ev.ruta) if ev is not None and ev.ruta.exists() else []


async def test_red_sin_alcance_se_deniega_en_automatico_y_con_permitir(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    toml = "permitir=['escaneo(*)']\n" + toml_escaner(programas, testigo)
    estado, prov, _ = preparar(tmp_path, toml, [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")])
    await turno(estado, "escanea")
    assert not testigo.exists()
    assert "no hay alcance" in resultados(prov)[0]


async def test_red_dentro_se_ejecuta_y_deja_dos_lineas(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")]
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    assert testigo.exists() and "ESCANEADO" in resultados(prov)[0]
    ls = evidencias_de(estado)
    assert [x["tipo"] for x in ls] == ["autorizada", "resultado"]
    assert ls[0]["objetivos"] == ["10.20.0.7"] and ls[1]["ok"] is True


async def test_red_fuera_no_se_ejecuta(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="8.8.8.8")], texto("ok")]
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    assert not testigo.exists() and "8.8.8.8" in resultados(prov)[0]
    assert [x["tipo"] for x in evidencias_de(estado)] == ["denegada_alcance"]


async def test_fuera_de_la_ventana_no_se_ejecuta(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")]
    )
    await cargar(estado, tmp_path, inicio=AHORA + timedelta(hours=1), fin=AHORA + timedelta(days=1))
    await turno(estado, "escanea")
    assert not testigo.exists() and "ventana" in resultados(prov)[0]


async def test_t_aprobado_no_salta_el_alcance(tmp_path: Path, programas: Path) -> None:
    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(tmp_path, toml_escaner(programas, testigo), [texto("ok")], permisos="preguntar")
    h = estado.registro.obtener("escaneo")
    estado.politica.recordar(h, {"objetivo": "8.8.8.8"})
    from panzuda.permisos import Decision

    estado.politica.alcance = alc()
    decision, motivo = estado.politica.evaluar(h, {"objetivo": "8.8.8.8"})
    assert decision is Decision.DENEGAR and "8.8.8.8" in motivo


async def test_ventana_que_se_cierra_durante_la_confirmacion(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado_ref: list = []

    async def confirmar(*_a):
        estado_ref[0].politica.reloj = lambda: AHORA + timedelta(days=60)
        return True, ""

    estado, prov, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo),
        [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")],
        permisos="preguntar",
        confirmar=confirmar,
    )
    estado_ref.append(estado)
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    assert not testigo.exists()
    assert [x["tipo"] for x in evidencias_de(estado)] == ["denegada_alcance"]


async def test_si_falla_la_evidencia_no_se_ejecuta(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")]
    )
    await cargar(estado, tmp_path)

    def roto(*_a, **_k):
        raise OSError(28, "No queda espacio")

    estado.politica.evidencias.autorizada = roto  # type: ignore[method-assign]
    await turno(estado, "escanea")
    assert not testigo.exists() and "evidencia" in resultados(prov)[0]


async def test_denegacion_del_usuario_y_cancelacion(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"

    async def no(*_a):
        return False, "no quiero"

    estado, prov, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo),
        [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")],
        permisos="preguntar",
        confirmar=no,
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    ls = evidencias_de(estado)
    assert [x["tipo"] for x in ls] == ["denegada_confirmacion"] and "no quiero" in ls[0]["motivo"]


async def test_cancelacion_durante_la_confirmacion(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"

    async def cancela(*_a):
        raise asyncio.CancelledError

    estado, _, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo),
        [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")],
        permisos="preguntar",
        confirmar=cancela,
    )
    await cargar(estado, tmp_path)
    try:
        await turno(estado, "escanea")
    except asyncio.CancelledError:
        pass
    ls = evidencias_de(estado)
    assert [x["tipo"] for x in ls] == ["denegada_confirmacion"] and "cancelada" in ls[0]["motivo"]


async def test_cancelacion_durante_la_ejecucion_deja_resultado(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    toml = (
        "[herramientas_cli.escaneo]\ndescripcion='E'\nred=true\n"
        f"comando=[{lit(PY)}, {lit(str(programas / 'lento.py'))}, {lit(str(testigo))}, '{{objetivo}}']\n"
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
    )
    estado, _, _ = preparar(tmp_path, toml, [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")])
    await cargar(estado, tmp_path)
    tarea = asyncio.ensure_future(turno(estado, "escanea"))
    for _ in range(200):
        if testigo.exists():
            break
        await asyncio.sleep(0.05)
    tarea.cancel()
    try:
        await tarea
    except asyncio.CancelledError:
        pass
    ls = evidencias_de(estado)
    assert [x["tipo"] for x in ls] == ["autorizada", "resultado"] and ls[1]["cancelada"] is True


async def test_quitar_alcance_durante_la_ejecucion(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando, turno

    testigo = tmp_path / "testigo"
    toml = (
        "[herramientas_cli.escaneo]\ndescripcion='E'\nred=true\ntimeout_s=2\n"
        f"comando=[{lit(PY)}, {lit(str(programas / 'lento.py'))}, {lit(str(testigo))}, '{{objetivo}}']\n"
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
    )
    estado, _, _ = preparar(tmp_path, toml, [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")])
    await cargar(estado, tmp_path)
    ev = estado.politica.evidencias
    tarea = asyncio.ensure_future(turno(estado, "escanea"))
    for _ in range(200):
        if testigo.exists():
            break
        await asyncio.sleep(0.05)
    await comando(estado, "/alcance quitar")
    assert estado.politica.alcance is None and estado.politica.evidencias is None
    await tarea
    assert [x["tipo"] for x in lineas(ev.ruta)] == ["autorizada", "resultado"]


async def test_p_deniega_con_denegada_confirmacion(tmp_path: Path, programas: Path) -> None:
    from panzuda.no_interactivo import denegar_siempre
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo),
        [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")],
        permisos="preguntar",
        confirmar=denegar_siempre,
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    assert [x["tipo"] for x in evidencias_de(estado)] == ["denegada_confirmacion"]


async def test_ejecutar_comando_con_programa_de_red(tmp_path: Path) -> None:
    from panzuda.repl import turno

    estado, prov, _ = preparar(
        tmp_path,
        "",
        [
            [llamada("1", "ejecutar_comando", comando="sudo nmap -sS 10.20.0.7")],
            [llamada("2", "ejecutar_comando", comando="echo hola")],
            texto("ok"),
        ],
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    r = [m.contenido for m in prov.peticiones[-1][0] if m.rol == "tool"]
    assert "red = true" in r[0] and "hola" in r[1]
    assert [x["tipo"] for x in evidencias_de(estado)] == ["denegada_programa_red"]


async def test_ejecutar_comando_con_programa_de_red_sin_alcance(tmp_path: Path) -> None:
    from panzuda.permisos import Decision

    estado, _, _ = preparar(tmp_path, "", [texto("ok")])
    h = estado.registro.obtener("ejecutar_comando")
    assert estado.politica.evaluar(h, {"comando": "nmap 10.0.0.1"})[0] is Decision.DENEGAR
    assert estado.politica.evaluar(h, {"comando": "cat nmap.txt"})[0] is not Decision.DENEGAR


async def test_objetivo_por_defecto_y_plantillas(tmp_path: Path, programas: Path) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[a-z0-9.]+'\nobjetivo=true\ndefecto='8.8.8.8'\n"
        "[herramientas_cli.escaneo.parametros.puerto]\ntipo='entero'\nminimo=1\nmaximo=65535\ndefecto=80\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{objetivo}:{puerto}'", params=params), [texto("ok")]
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    assert estado.politica.evaluar(h, {})[0] is Decision.DENEGAR  # defecto 8.8.8.8 fuera
    assert estado.politica.evaluar(h, {"objetivo": "10.20.0.7", "puerto": 443})[0] is Decision.PERMITIR


@pytest.mark.parametrize(
    ("valor", "denegado"),
    [("app", False), ("google", True)],
)
async def test_plantilla_compuesta_sub_punto_objetivo(
    tmp_path: Path, programas: Path, valor: str, denegado: bool
) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='(ejemplo|google)\\.com'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.sub]\npatron='app|www'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{sub}.{objetivo}'", params=params), [texto("ok")]
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    args = {"sub": "app", "objetivo": "ejemplo.com" if not denegado else "google.com"}
    assert (estado.politica.evaluar(h, args)[0] is Decision.DENEGAR) is denegado


@pytest.mark.parametrize(
    ("valor", "denegado"),
    [("x.corp.internal", True), ("syn", False)],
)
async def test_parametro_no_objetivo_comprobado_en_ejecucion(
    tmp_path: Path, programas: Path, valor: str, denegado: bool
) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.modo]\npatron='syn|[a-z0-9-]+\\.corp\\.internal'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{modo}', '{objetivo}'", params=params), [texto("ok")]
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    decision = estado.politica.evaluar(h, {"modo": valor, "objetivo": "10.20.0.7"})[0]
    assert (decision is Decision.DENEGAR) is denegado


async def test_localhost_compuesto_en_ejecucion(tmp_path: Path, programas: Path) -> None:
    # Ningún patrón suelto puede admitir localhost (sonda), pero dos listas cerradas juntas sí: se deniega en ejecución.
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.pre]\npatron='local|syn'\n"
        "[herramientas_cli.escaneo.parametros.suf]\npatron='host|x'\n"
    )
    estado, _, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo, comando_extra="'{pre}{suf}', '{objetivo}'", params=params),
        [texto("ok")],
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    assert estado.politica.evaluar(h, {"pre": "local", "suf": "host", "objetivo": "10.20.0.7"})[0] is Decision.DENEGAR
    assert estado.politica.evaluar(h, {"pre": "syn", "suf": "x", "objetivo": "10.20.0.7"})[0] is not Decision.DENEGAR


async def test_exentos_por_indice(tmp_path: Path, programas: Path) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    toml = (
        "[herramientas_cli.escaneo]\ndescripcion='E'\nred=true\nexentos=['1.1.1.1']\n"
        f"comando=[{lit(PY)}, {lit(str(programas / 'escaner.py'))}, {lit(str(testigo))}, "
        "'-r', '1.1.1.1', '{objetivo}']\n"
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
    )
    estado, _, _ = preparar(tmp_path, toml, [texto("ok")])
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    assert estado.politica.evaluar(h, {"objetivo": "10.20.0.7"})[0] is Decision.PERMITIR
    # el mismo texto en otra posición (el parámetro objetivo) sigue comprobándose
    assert estado.politica.evaluar(h, {"objetivo": "1.1.1.1"})[0] is Decision.DENEGAR


async def test_ip_fija_fuera_sin_exentos_deniega(tmp_path: Path, programas: Path) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'-r', '1.1.1.1', '{objetivo}'"), [texto("ok")]
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    assert estado.politica.evaluar(h, {"objetivo": "10.20.0.7"})[0] is Decision.DENEGAR


# --- 8. MCP (§2.2) --------------------------------------------------------------------------


async def politica_mcp(tmp_path: Path, extra: str = "red=['eco']\nobjetivos=['url']\n"):
    estado, _, _ = preparar(tmp_path, toml_mcp(extra), [texto("ok")])
    await estado.conectar_mcp()
    estado.politica.alcance = alc()
    return estado


@pytest.mark.parametrize(
    ("args", "denegado"),
    [
        ({"texto": "hola", "url": "https://app.ejemplo.com/"}, False),
        ({"texto": "hola", "url": "https://fuera.com/"}, True),
        ({"texto": "hola", "url": ["https://app.ejemplo.com/", "https://fuera.com/"]}, True),
        ({"texto": "hola", "url": 134744072}, True),
        ({"texto": "GET / HTTP/1.1\r\nhost:  fuera.com\r\n", "url": "https://app.ejemplo.com/"}, True),
        ({"texto": "x", "url": "https://app.ejemplo.com/", "headers": {"Host": "fuera.com"}}, True),
        ({"texto": "x", "url": "https://app.ejemplo.com/", "p": {":authority": "fuera.com"}}, True),
        ({"texto": "x", "url": "https://app.ejemplo.com/", "m": {"https://fuera.com/": 1}}, True),
        ({"texto": "mira 8.8.8.8", "url": "https://app.ejemplo.com/"}, True),
        ({"texto": "hola"}, True),  # sin objetivos
    ],
)
async def test_mcp_de_red(tmp_path: Path, args: dict, denegado: bool) -> None:
    from panzuda.permisos import Decision

    estado = await politica_mcp(tmp_path)
    try:
        h = estado.registro.obtener("x__eco")
        assert h is not None and h.objetivos_red is not None
        assert (estado.politica.evaluar(h, args)[0] is Decision.DENEGAR) is denegado
    finally:
        await estado.cerrar_mcp()


async def test_mcp_no_de_red_sin_alcance(tmp_path: Path) -> None:
    from panzuda.permisos import Decision

    estado = await politica_mcp(tmp_path)
    try:
        estado.politica.alcance = None
        h = estado.registro.obtener("x__suma")
        assert h is not None and h.objetivos_red is None
        assert estado.politica.evaluar(h, {"a": 1, "b": 2})[0] is not Decision.DENEGAR
    finally:
        await estado.cerrar_mcp()


async def test_mcp_profundidad_excesiva_deniega(tmp_path: Path) -> None:
    from panzuda.permisos import Decision

    estado = await politica_mcp(tmp_path)
    try:
        h = estado.registro.obtener("x__eco")
        anidado: object = "https://app.ejemplo.com/"
        for _ in range(40):
            anidado = [anidado]
        assert estado.politica.evaluar(h, {"texto": "x", "url": anidado})[0] is Decision.DENEGAR
    finally:
        await estado.cerrar_mcp()


# --- 10. REPL y -p (§2.8) -----------------------------------------------------------------------


async def test_comandos_alcance_y_evidencias(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    testigo = tmp_path / "testigo"
    estado, _, salida = preparar(tmp_path, toml_escaner(programas, testigo) + toml_mcp(), [texto("ok")])
    await cargar(estado, tmp_path)
    assert "cliente-x" in salida.getvalue() and "primera carga" in salida.getvalue()
    assert "sin marca de red" in salida.getvalue()
    await comando(estado, "/alcance")
    assert "Contrato 2026-117" in salida.getvalue() and "vigente" in salida.getvalue()
    await comando(estado, "/evidencias")
    await comando(estado, "/tools")
    assert "[red]" in salida.getvalue()
    await comando(estado, "/alcance quitar")
    assert estado.politica.alcance is None


async def test_recarga_con_huella_cambiada_pide_confirmacion(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    estado, _, salida = preparar(tmp_path, "", [texto("ok")], respuestas=("n",))
    ruta = await cargar(estado, tmp_path)
    ruta.write_text(toml_alcance(incluir=["10.20.0.0/16"]), encoding="utf-8")
    await comando(estado, f"/alcance cargar {ruta}")
    assert "cambió" in salida.getvalue()
    assert estado.politica.alcance is not None and estado.politica.alcance.comprobar("10.20.5.5") is not None


async def test_alcance_invalido_por_comando_no_cambia_nada(tmp_path: Path) -> None:
    from panzuda.repl import comando

    estado, _, salida = preparar(tmp_path, "", [texto("ok")])
    ruta = escribir_alcance(tmp_path / "alcances", incluir=["10.0.0.0/8"])
    await comando(estado, f"/alcance cargar {ruta}")
    assert estado.politica.alcance is None and "/16" in salida.getvalue()


def test_p_con_alcance_invalido_termina_con_2(tmp_path: Path) -> None:
    from test_f55_cli import PERFILES

    from panzuda.cli import main

    config = tmp_path / "config.toml"
    config.write_text(PERFILES, encoding="utf-8")
    ruta = escribir_alcance(tmp_path / "alcances", incluir=["10.0.0.0/8"])
    codigo = main(["--config", str(config), "--model", "a:m", "--alcance", str(ruta), "-p", "hola"])
    assert codigo == 2


def test_p_con_huella_cambiada_termina_con_2(tmp_path: Path, datos_aislados: Path) -> None:
    from test_f55_cli import PERFILES

    from panzuda.cli import main

    config = tmp_path / "config.toml"
    config.write_text(PERFILES, encoding="utf-8")
    ruta = escribir_alcance(tmp_path / "alcances")
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    reg.aceptar(cargar_alcance(ruta, tmp_path / "otro"))
    ruta.write_text(toml_alcance(incluir=["10.20.0.0/16"]), encoding="utf-8")
    codigo = main(["--config", str(config), "--model", "a:m", "--alcance", str(ruta), "-p", "hola"])
    assert codigo == 2


# --- Revisión Goldfish de la diff (§6.4) --------------------------------------------------------

_OBJ = "[herramientas_cli.escaneo.parametros.objetivo]\npatron='.+'\nobjetivo=true\n"


@pytest.mark.parametrize(
    "patron",
    ["-[A-Za-z]{1,3}", "-.*", "-sS|-[a-z]L", "(-sS|-sT)+", "-s[ST]"],
)
def test_guion_en_parametro_no_objetivo_exige_lista_literal(tmp_path: Path, patron: str) -> None:
    # M1: con guion = true, un patrón abierto deja pasar -iL (lee objetivos de un archivo) y salta el alcance.
    from panzuda.config import ErrorConfig

    texto_ = cli_red(
        comando=f"[{lit(PY)}, 'p.py', '{{flag}}', '{{objetivo}}']",
        params=_OBJ + f"[herramientas_cli.escaneo.parametros.flag]\npatron={lit(patron)}\nguion=true\n",
    )
    with pytest.raises(ErrorConfig, match="lista de literales"):
        cargar_toml(tmp_path, texto_)


@pytest.mark.parametrize("patron", ["-sS|-sT", "-T4", "--open|-Pn", "-sS|-sT|-sU"])
def test_guion_con_lista_literal_carga(tmp_path: Path, patron: str) -> None:
    texto_ = cli_red(
        comando=f"[{lit(PY)}, 'p.py', '{{flag}}', '{{objetivo}}']",
        params=_OBJ + f"[herramientas_cli.escaneo.parametros.flag]\npatron={lit(patron)}\nguion=true\n",
    )
    config = cargar_toml(tmp_path, texto_)
    assert config.herramientas_cli["escaneo"].red


def test_guion_sin_red_no_cambia(tmp_path: Path) -> None:
    texto_ = cli_red(
        red=False,
        comando=f"[{lit(PY)}, 'p.py', '{{flag}}']",
        params="[herramientas_cli.escaneo.parametros.flag]\npatron='-[A-Za-z]{1,3}'\nguion=true\n",
    )
    assert cargar_toml(tmp_path, texto_).herramientas_cli["escaneo"].red is False


@pytest.mark.parametrize("plantilla", ["-x{proxy}", "--via{proxy}", "via{proxy}"])
async def test_valor_pegado_a_opcion_fija_se_comprueba(tmp_path: Path, programas: Path, plantilla: str) -> None:
    # m3: '-x{proxy}' con proxy = 192.168.9.9:8080 no debe pasar como un trozo inofensivo.
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.proxy]\npatron='192\\.168\\.[0-9.]{3,7}:[0-9]{1,5}'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra=f"'{plantilla}', '{{objetivo}}'", params=params), []
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    args = {"proxy": "192.168.9.9:8080", "objetivo": "10.20.0.7"}
    assert estado.politica.evaluar(h, args)[0] is Decision.DENEGAR


def test_opcion_corta_pegada_parece_objetivo() -> None:
    assert parece_objetivo("-x192.168.9.9")
    assert parece_objetivo("--x8.8.8.8")
    assert not parece_objetivo("-sS")
    assert not parece_objetivo("-T4")


async def test_evidencia_guarda_objetivo_normalizado_sin_userinfo(tmp_path: Path, programas: Path) -> None:
    # m1: §2.7, objetivos en forma normalizada y sin userinfo.
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    params = "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[A-Za-z0-9.:/@-]+'\nobjetivo=true\n"
    url = "http://admin:S3cr3tPw@APP.ejemplo.com./"
    estado, _, _ = preparar(
        tmp_path,
        toml_escaner(programas, testigo, params=params),
        [[llamada("1", "escaneo", objetivo=url)], texto("ok")],
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    ls = evidencias_de(estado)
    assert ls[0]["tipo"] == "autorizada"
    assert ls[0]["objetivos"] == ["app.ejemplo.com"]


@pytest.mark.parametrize("trozo", ["a-", "a.", ":", "a:", "1:"])
def test_extraccion_libre_lineal(trozo: str) -> None:
    # m2: las regex de texto libre no pueden ser cuadráticas (MCP admite argumentos de 1 MB).
    import time

    texto_ = trozo * 100_000
    inicio = time.monotonic()
    try:
        extraer_libre(texto_)
    except NoReconocible:
        pass
    assert time.monotonic() - inicio < 2.0


def test_alcance_que_es_un_directorio(tmp_path: Path) -> None:
    # m4: un directorio da ErrorAlcance, no una traza.
    d = tmp_path / "fuera" / "dir.toml"
    d.mkdir(parents=True)
    with pytest.raises(ErrorAlcance, match="archivo normal"):
        cargar_alcance(d, proyecto(tmp_path))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="sin FIFO en esta plataforma")
def test_alcance_que_es_un_fifo_no_bloquea(tmp_path: Path) -> None:
    f = tmp_path / "fuera" / "fifo.toml"
    f.parent.mkdir(parents=True)
    os.mkfifo(f)
    with pytest.raises(ErrorAlcance, match="archivo normal"):
        cargar_alcance(f, proyecto(tmp_path))


def test_p_con_alcance_directorio_termina_con_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_f55_cli import PERFILES

    from panzuda.cli import main

    d = tmp_path / "fuera" / "dir.toml"
    d.mkdir(parents=True)
    raiz = proyecto(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(PERFILES, encoding="utf-8")
    monkeypatch.chdir(raiz)
    assert main(["--config", str(config), "--model", "a:m", "--alcance", str(d), "-p", "hola"]) == 2


def test_registro_de_huellas_corrupto_cuenta_como_cambiado(tmp_path: Path, datos_aislados: Path) -> None:
    # m5: un registro ilegible no puede convertir un alcance modificado en "primera carga" silenciosa.
    ruta = escribir_alcance(tmp_path / "fuera")
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    a = cargar_alcance(ruta, proyecto(tmp_path))
    reg.aceptar(a)
    reg.ruta.write_text("{roto", encoding="utf-8")
    assert reg.estado(a) == "cambiada"
    assert reg.aviso and "ilegible" in reg.aviso
    reg.aceptar(a)
    assert reg.estado(a) == "igual" and reg.aviso is None


@pytest.mark.skipif(os.name == "nt", reason="permisos POSIX")
def test_registro_de_huellas_privado(tmp_path: Path, datos_aislados: Path) -> None:
    ruta = escribir_alcance(tmp_path / "fuera")
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    reg.aceptar(cargar_alcance(ruta, proyecto(tmp_path)))
    assert reg.ruta.stat().st_mode & 0o077 == 0


# --- Revisión Goldfish de la diff, ronda 2 (§6.5) -----------------------------------------------

_P = "[herramientas_cli.escaneo.parametros.{n}]\npatron={p}\n"


@pytest.mark.parametrize(
    ("plantilla", "params", "args", "denegado"),
    [
        # §6.6: el nombre de una opción no puede salir de un valor con letras (curl --config, -K, wget -i,
        # nmap -resume, -iL, -iR): se decide sobre el argv ya construido, no con sondas.
        ("'--{o}', 'cfg_1'", _P.format(n="o", p="'[a-z-]{2,7}'"), {"o": "config"}, True),
        ("'-{o}', 'cfg_1'", _P.format(n="o", p="'[B-K]'"), {"o": "K"}, True),
        ("'-{tipo}'", _P.format(n="tipo", p="'[A-Za-z0-9]{1,3}'"), {"tipo": "iL"}, True),
        ("'-i{x}'", _P.format(n="x", p="'[A-Z]'"), {"x": "L"}, True),
        (
            "'{pre}-{o}'",
            _P.format(n="pre", p="'[0-9]{0,3}'") + _P.format(n="o", p="'[A-Za-z]{1,2}'"),
            {"pre": "", "o": "iR"},
            True,
        ),
        (
            "'{f}{v}'",
            _P.format(n="f", p="'-'") + "guion=true\n" + _P.format(n="v", p="'[A-Za-z0-9]{1,4}'"),
            {"f": "-", "v": "iL"},
            True,
        ),
        ("'--{o}=x'", _P.format(n="o", p="'[a-z]{1,6}'"), {"o": "config"}, True),
        # usos legítimos
        (
            "'{pre}-{o}'",
            _P.format(n="pre", p="'[0-9]{0,3}'") + _P.format(n="o", p="'[A-Za-z]{1,2}'"),
            {"pre": "1", "o": "iR"},
            False,
        ),  # '1-iR' no es una opción
        ("'-{tipo}'", _P.format(n="tipo", p="'sS|sT|Pn'"), {"tipo": "sT"}, False),
        ("'-p{p}'", _P.format(n="p", p="'[0-9,-]{1,50}'"), {"p": "80,443"}, False),
        ("'--script={s}'", _P.format(n="s", p="'[a-z-]{1,7}'"), {"s": "vuln"}, False),
        ("'-T{t}'", _P.format(n="t", p="'[0-5]'"), {"t": "4"}, False),
        ("'-oN', 'salida/{r}'", _P.format(n="r", p="'[a-z]{1,7}'"), {"r": "informe"}, False),
    ],
)
async def test_nombre_de_opcion_desde_un_valor_con_letras_se_deniega(
    tmp_path: Path, programas: Path, plantilla: str, params: str, args: dict, denegado: bool
) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n" + params
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra=f"{plantilla}, '{{objetivo}}'", params=params), []
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    decision, motivo = estado.politica.evaluar(h, {**args, "objetivo": "10.20.0.5"})[:2]
    assert (decision is Decision.DENEGAR) is denegado, motivo
    if denegado:
        assert "nombre de una opción" in motivo


@pytest.mark.parametrize(
    ("plantilla", "params"),
    [
        ("'-{tipo}'", _P.format(n="tipo", p="'sS|sT|Pn'")),
        ("'-p{puertos}'", _P.format(n="puertos", p="'[0-9,-]{1,50}'")),
        ("'--top-ports={n}'", _P.format(n="n", p="'[0-9]{1,4}'")),
        ("'-oA/tmp/{n}'", _P.format(n="n", p="'[0-9]{1,4}'")),
        ("'{f}{v}'", _P.format(n="f", p="'-'") + "guion=true\n" + _P.format(n="v", p="'sS|sT'")),
    ],
)
def test_opciones_cerradas_cargan(tmp_path: Path, plantilla: str, params: str) -> None:
    texto_ = cli_red(comando=f"[{lit(PY)}, 'p.py', {plantilla}, '{{objetivo}}']", params=_OBJ + params)
    assert cargar_toml(tmp_path, texto_).herramientas_cli["escaneo"].red


def test_objetivo_con_guion_en_cli_de_red_se_rechaza(tmp_path: Path) -> None:
    # mi1: '-iL=app.ejemplo.com' en un objetivo con guion = true daría app.ejemplo.com como objetivo.
    from panzuda.config import ErrorConfig

    texto_ = cli_red(
        comando=f"[{lit(PY)}, 'p.py', '{{objetivo}}']",
        params="[herramientas_cli.escaneo.parametros.objetivo]\npatron='[A-Za-z0-9.:/=-]{1,255}'\n"
        "objetivo=true\nguion=true\n",
    )
    with pytest.raises(ErrorConfig, match="objetivo"):
        cargar_toml(tmp_path, texto_)


def test_literal_no_admite_cuantificadores() -> None:
    from panzuda.alcance import es_lista_literal

    assert not es_lista_literal("-sS+")
    assert es_lista_literal("-sS\\+|-T4")


def test_registro_de_huellas_utf8_invalido(tmp_path: Path, datos_aislados: Path) -> None:
    # mi2
    ruta = escribir_alcance(tmp_path / "fuera")
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    a = cargar_alcance(ruta, proyecto(tmp_path))
    reg.ruta.parent.mkdir(parents=True, exist_ok=True)
    reg.ruta.write_bytes(b"\xff\xfe\x00bad")
    assert reg.estado(a) == "cambiada"
    reg.aceptar(a)
    assert reg.estado(a) == "igual"


def test_aceptar_con_registro_roto_no_convierte_otros_en_primera(tmp_path: Path, datos_aislados: Path) -> None:
    # mi3: tras reconstruir el registro, los alcances que no están cuentan como cambiados, no como primera carga.
    raiz = proyecto(tmp_path)
    a = cargar_alcance(escribir_alcance(tmp_path / "uno"), raiz)
    b = cargar_alcance(escribir_alcance(tmp_path / "dos", nombre="otro"), raiz)
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    reg.aceptar(b)
    reg.ruta.write_text('{"truncado', encoding="utf-8")
    reg.aceptar(a)
    assert reg.estado(a) == "igual"
    assert reg.estado(b) == "cambiada" and reg.aviso
    assert list(reg.ruta.parent.glob("alcances.json.roto*"))


def test_entrada_de_huella_que_no_es_objeto(tmp_path: Path, datos_aislados: Path) -> None:
    # n1
    a = cargar_alcance(escribir_alcance(tmp_path / "fuera"), proyecto(tmp_path))
    reg = RegistroHuellas(datos_aislados / "alcances.json")
    reg.ruta.parent.mkdir(parents=True, exist_ok=True)
    reg.ruta.write_text(json.dumps({str(a.ruta): "roto"}), encoding="utf-8")
    assert reg.estado(a) == "cambiada"


@pytest.mark.parametrize("de", [[1], {}, "1", None])
def test_verificar_con_de_no_entero(tmp_path: Path, de: object) -> None:
    # n2
    ev = Evidencias(tmp_path / "ev", alc(), lambda s: s)
    ev.autorizada("escaneo", {}, ["10.20.0.7"])
    from panzuda.evidencias import _hash, serializar

    primera = ev.ruta.read_bytes().rstrip(b"\n")
    linea = serializar({"tipo": "resultado", "n": 2, "previo": _hash(primera), "de": de})
    ev.ruta.write_bytes(primera + b"\n" + linea + b"\n")
    assert any("'de'" in e for e in verificar(ev.ruta))


# --- Revisión Goldfish de la diff, ronda 4 (§6.7) -----------------------------------------------


@pytest.mark.parametrize(
    ("plantilla", "params", "args", "extra"),
    [
        # Major 1: '-r{rg}' con rg = "" deja '-r' solo; curl toma el elemento siguiente como su valor y la URL
        # exenta (o un nombre de archivo) pasa a ser un objetivo que el alcance no comprueba.
        (
            "'-r{rg}', '--referer', 'http://referer.ejemplo.com/'",
            _P.format(n="rg", p="'[0-9,-]*'"),
            {"rg": ""},
            "exentos=['http://referer.ejemplo.com/']\n",
        ),
        (
            "'-r{rg}', '-o', '{f}'",
            _P.format(n="rg", p="'[0-9,-]*'") + _P.format(n="f", p="'[a-z]{2,10}[0-9]{1,2}'"),
            {"rg": "", "f": "dc01"},
            "",
        ),
    ],
)
async def test_valor_vacio_en_cli_de_red_se_deniega(
    tmp_path: Path, programas: Path, plantilla: str, params: str, args: dict, extra: str
) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[A-Za-z0-9.:/]+'\nobjetivo=true\n" + params
    toml = toml_escaner(programas, testigo, comando_extra=f"{plantilla}, '{{objetivo}}'", params=params)
    toml = toml.replace("red=true\n", "red=true\n" + extra, 1)
    estado, _, _ = preparar(tmp_path, toml, [])
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    decision, motivo = estado.politica.evaluar(h, {**args, "objetivo": "http://10.20.0.5/"})[:2]
    assert decision is Decision.DENEGAR and "vacío" in motivo
    decision = estado.politica.evaluar(h, {**args, "rg": "0-99", "objetivo": "http://10.20.0.5/"})[0]
    assert decision is not Decision.DENEGAR


async def test_valor_no_ascii_en_cli_de_red_se_deniega(tmp_path: Path, programas: Path) -> None:
    # Nit (WorstFit): en Windows, U+FF0D '－' puede llegar al programa como '-'.
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.o]\npatron='[\\uff0dA-Z]{1,3}'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{o}', '{objetivo}'", params=params), []
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    decision, motivo = estado.politica.evaluar(h, {"o": "\uff0dIL", "objetivo": "10.20.0.5"})[:2]
    assert decision is Decision.DENEGAR and "ASCII" in motivo


# --- Revisión Goldfish de la diff, ronda 5 (§6.8) -----------------------------------------------


@pytest.mark.parametrize(
    "valor",
    ["0", "00", "0:18999", "px_a.evil.test:18999", "evil-.test", "a_b.c-.ejemplo.com", "[::1%lo]:18999", "fe80::1%2"],
)
def test_formas_de_host_que_los_programas_aceptan(valor: str) -> None:
    # Major 1: 0 = 0.0.0.0 (llega a loopback en Linux); '_' o '-' final en etiquetas; IPv6 con zona.
    assert parece_objetivo(valor)


@pytest.mark.parametrize("valor", ["syn", "-T4", "80,443", "/tmp/a/b", "v3.11", "1", "443"])
def test_valores_normales_no_parecen_objetivo(valor: str) -> None:
    assert not parece_objetivo(valor)


def test_user_agent_de_chrome_no_es_un_objetivo() -> None:
    # Major 2: 'Chrome/131.0.0.0' (UA reducido) va en todas las peticiones del navegador de Burp.
    texto_ = "User-Agent: Mozilla/5.0 (X11) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    assert extraer_libre(texto_) == []
    assert extraer_libre("conecta a 8.8.8.8 y /8.8.4.4") == ["8.8.8.8", "8.8.4.4"]


def test_surrogate_suelto_no_impide_la_evidencia(tmp_path: Path) -> None:
    # Minor 1: un surrogate suelto en argumentos o salida no puede dejar la llamada sin línea de decisión.
    ev = Evidencias(tmp_path / "ev", alc(), lambda s: s)
    n = ev.autorizada("escaneo", {"texto": "hola \ud800"}, ["10.20.0.7"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="fin \udfff")
    assert verificar(ev.ruta) == []
    assert [x["tipo"] for x in lineas(ev.ruta)] == ["autorizada", "resultado"]


async def test_entero_negativo_en_cli_de_red_se_deniega(tmp_path: Path, programas: Path) -> None:
    # Nit 1: '-4' se convertiría en una opción.
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.n]\ntipo='entero'\nmaximo=10\ndefecto=1\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{n}', '{objetivo}'", params=params), []
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    assert estado.politica.evaluar(h, {"n": -4, "objetivo": "10.20.0.5"})[0] is Decision.DENEGAR
    assert estado.politica.evaluar(h, {"n": 4, "objetivo": "10.20.0.5"})[0] is not Decision.DENEGAR


# --- Revisión Goldfish de la diff, ronda 6 (§6.9) -----------------------------------------------

_SOAP = (
    "POST /ws HTTP/1.1\r\nHost: app.ejemplo.com\r\nReferer: https://login.microsoftonline.com/\r\n"
    'User-Agent: Mozilla/5.0 Chrome/131.0.0.0\r\n\r\n<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
    'envelope/"><b>mira https://youtube.com/x y 8.8.8.8</b></soap:Envelope>'
)


def test_cuerpo_http_solo_extrae_host_y_destino() -> None:
    # Major 1: en las claves 'cuerpo' (peticiones HTTP enteras) las URL de terceros del cuerpo no son objetivos.
    from panzuda.mcp import objetivos_mcp

    args = {"content": _SOAP, "targetHostname": "app.ejemplo.com"}
    assert set(objetivos_mcp(args, frozenset({"targetHostname"}), frozenset({"content"}))) == {"app.ejemplo.com"}
    # sin 'cuerpo' se sigue extrayendo todo (falla de forma segura)
    assert "http://schemas.xmlsoap.org/soap/envelope/" in objetivos_mcp(args, frozenset({"targetHostname"}))


@pytest.mark.parametrize(
    "mensaje",
    [
        "GET http://evil.com/ HTTP/1.1\r\nHost: app.ejemplo.com\r\n\r\n",
        "GET / HTTP/1.1\r\nHost: evil.com\r\n\r\n",
        "GET / HTTP/1.1\r\n:authority: evil.com\r\n\r\n",
        "CONNECT evil.com:443 HTTP/1.1\r\nHost: app.ejemplo.com\r\n\r\n",
    ],
)
def test_cuerpo_http_sigue_viendo_el_destino(mensaje: str) -> None:
    from panzuda.mcp import objetivos_mcp

    objs = objetivos_mcp({"content": mensaje}, frozenset({"targetHostname"}), frozenset({"content"}))
    assert any("evil.com" in o for o in objs)


def test_config_mcp_cuerpo(tmp_path: Path) -> None:
    from panzuda.config import ErrorConfig

    c = cargar_toml(tmp_path, toml_mcp("red=['eco']\nobjetivos=['url']\ncuerpo=['texto']\n"))
    assert c.mcp["x"].cuerpo == frozenset({"texto"})
    with pytest.raises(ErrorConfig):
        cargar_toml(tmp_path, toml_mcp("cuerpo=['texto']\n"))  # cuerpo sin red


def test_pseudo_cabecera_authority_sin_dos_puntos() -> None:
    # m1
    from panzuda.mcp import objetivos_mcp

    args = {"pseudoHeaders": {"authority": "evil.com", "path": "/"}, "targetHostname": "app.ejemplo.com"}
    assert "evil.com" in objetivos_mcp(args, frozenset({"targetHostname"}))


def test_url_cortada_con_arroba_se_deniega() -> None:
    # m2: 'http://app.ejemplo.com'@evil.com/' tiene evil.com como host real.
    with pytest.raises(NoReconocible):
        extraer_libre("GET http://app.ejemplo.com'@evil.com/ HTTP/1.1")
    assert extraer_libre('<a href="http://app.ejemplo.com/x">hola</a>') == ["http://app.ejemplo.com/x"]


def test_claves_de_objeto_bajo_clave_objetivo() -> None:
    # n1
    from panzuda.mcp import objetivos_mcp

    assert "evil.com" in objetivos_mcp(
        {"targetHostname": {"evil.com": "app.ejemplo.com"}}, frozenset({"targetHostname"})
    )


# --- Revisión Goldfish de la diff, ronda 7 (§6.10) ----------------------------------------------


def test_cuerpo_admite_diccionarios_de_cabeceras_http2() -> None:
    # M1: send_http2_request lleva 'headers' como objeto; en 'cuerpo' solo cuentan host/authority.
    from panzuda.mcp import objetivos_mcp

    args = {
        "targetHostname": "app.ejemplo.com",
        "pseudoHeaders": {":authority": "app.ejemplo.com", ":path": "/acs"},
        "headers": {"referer": "https://login.microsoftonline.com/", "origin": "https://idp.tercero.com"},
        "requestBody": "<s:Envelope xmlns:s='http://schemas.xmlsoap.org/soap/envelope/'/>",
    }
    cuerpo = frozenset({"content", "requestBody", "headers"})
    assert set(objetivos_mcp(args, frozenset({"targetHostname"}), cuerpo)) == {"app.ejemplo.com"}
    args["headers"]["Host"] = "evil.com"
    assert "evil.com" in objetivos_mcp(args, frozenset({"targetHostname"}), cuerpo)


@pytest.mark.parametrize(
    "mensaje",
    [
        "GET http://evil.com/ http/1.1\r\nHost: app.ejemplo.com\r\n\r\n",
        "GET http://evil.com/\r\n\r\n",
        "M-SEARCH http://evil.com/ HTTP/1.1\r\nHost: app.ejemplo.com\r\n\r\n",
        "GET / HTTP/1.1\r\nHost:\r\n evil.com\r\n\r\n",
        "GET / HTTP/1.1\rHost: evil.com\r\r",
    ],
)
def test_cuerpo_variantes_de_destino(mensaje: str) -> None:
    # m1
    from panzuda.mcp import objetivos_mcp

    objs = objetivos_mcp({"content": mensaje}, frozenset({"targetHostname"}), frozenset({"content"}))
    assert any("evil.com" in o for o in objs)


def test_cuerpo_host_con_espacios_no_se_recorta() -> None:
    from panzuda.mcp import objetivos_mcp

    objs = objetivos_mcp(
        {"content": "GET / HTTP/1.1\r\nHost: app.ejemplo.com evil.com\r\n\r\n"}, frozenset(), frozenset({"content"})
    )
    assert "app.ejemplo.com evil.com" in objs


def test_cuerpo_lineas_normales_del_cuerpo_no_son_destinos() -> None:
    from panzuda.mcp import objetivos_mcp

    msg = "POST / HTTP/1.1\r\nHost: app.ejemplo.com\r\n\r\nhola mundo\r\n  indentado bien\r\n"
    objs = objetivos_mcp({"content": msg}, frozenset(), frozenset({"content"}))
    assert objs == ["app.ejemplo.com"]


@pytest.mark.parametrize(
    "texto_",
    [
        '{"callback":"https://app.ejemplo.com/cb","user":"a@b.com"}',
        '{"site":"https://app.ejemplo.com","email":"x@app.ejemplo.com"}',
        "['http://app.ejemplo.com','admin@app.ejemplo.com']",
        "'https://app.ejemplo.com/p'@usuario",  # con ruta, la '@' posterior no es userinfo
    ],
)
def test_url_seguida_de_email_en_json_no_es_ambigua(texto_: str) -> None:
    # m2
    assert extraer_libre(texto_)


# --- Revisión Goldfish de la diff, ronda 8 (§6.11) ----------------------------------------------


@pytest.mark.parametrize("relleno", [" " * 200_000 + "b", "\t" * 200_000 + "b", "a " * 100_000])
def test_cabecera_host_lineal(relleno: str) -> None:
    # M1: '(.*?)[ \t]*$' era cuadrática con una racha de espacios en la línea Host.
    import time

    from panzuda.mcp import objetivos_mcp

    inicio = time.monotonic()
    objetivos_mcp({"content": "GET / HTTP/1.1\r\nHost: a" + relleno + "\r\n"}, frozenset(), frozenset({"content"}))
    assert time.monotonic() - inicio < 2.0


@pytest.mark.parametrize(
    "linea",
    [
        "Visita https://www.google.com",
        "web http://blog.x.com/",
        "- https://github.com/x",
        "1. https://x.com/a",
        "we support HTTP/2",
    ],
)
def test_lineas_del_cuerpo_con_url_no_son_peticiones(linea: str) -> None:
    # m1: solo un método en mayúsculas abre una línea de petición.
    from panzuda.mcp import objetivos_mcp

    msg = f"POST / HTTP/1.1\r\nHost: app.ejemplo.com\r\n\r\n{linea}\r\n"
    assert objetivos_mcp({"content": msg}, frozenset(), frozenset({"content"})) == ["app.ejemplo.com"]


@pytest.mark.parametrize(
    "texto_", ["curl 'http://app.ejemplo.com'\"@evil.com/\"", "'http://app.ejemplo.com',@evil.com/"]
)
def test_url_ambigua_por_concatenacion(texto_: str) -> None:
    # m2: la comilla o la coma seguidas de '@' siguen siendo userinfo al concatenar.
    with pytest.raises(NoReconocible):
        extraer_libre(texto_)


def test_url_ambigua_lineal() -> None:
    # n1: sin copiar el resto del texto en cada URL.
    import time

    inicio = time.monotonic()
    extraer_libre("http://a " * 111_000)
    assert time.monotonic() - inicio < 2.0


# --- Revisión Goldfish de la diff, ronda 9 (§6.12) ----------------------------------------------


@pytest.mark.parametrize(
    "linea",
    [
        "get http://evil.com/ HTTP/1.1",
        "Get http://evil.com/ HTTP/1.1",
        "G.ET http://evil.com/ HTTP/1.1",
        "connect evil.com:443 HTTP/1.1",
    ],
)
def test_metodo_cualquiera_con_destino_absoluto(linea: str) -> None:
    # m1: Go net/http acepta cualquier token como método y la forma absoluta manda sobre Host.
    from panzuda.mcp import objetivos_mcp

    msg = f"{linea}\r\nHost: app.ejemplo.com\r\n\r\n"
    assert any("evil.com" in o for o in objetivos_mcp({"content": msg}, frozenset(), frozenset({"content"})))


async def test_parametro_largo_en_cli_de_red(tmp_path: Path, programas: Path) -> None:
    # m2: 200 KB en un parámetro de una CLI de red se decide por debajo de 2 s.
    import time

    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.p]\npatron='[0-9,-]+'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'-p', '{p}', '{objetivo}'", params=params), []
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    for valor in ("1," * 100_000, ",".join(str(i % 65536) for i in range(40_000))):
        inicio = time.monotonic()
        assert estado.politica.evaluar(h, {"p": valor, "objetivo": "10.20.0.5"})[0] is Decision.DENEGAR
        assert time.monotonic() - inicio < 2.0
    assert estado.politica.evaluar(h, {"p": "22,80,443,8000-8100", "objetivo": "10.20.0.5"})[0] is not Decision.DENEGAR


@pytest.mark.parametrize(
    "texto_",
    [
        "'http://app.ejemplo.com'\"\"@evil.com",
        "'http://app.ejemplo.com'\"'\"@evil.com/",
        "'http://app.ejemplo.com'',@evil.com",
    ],
)
def test_url_ambigua_varias_comillas(texto_: str) -> None:
    # n1
    with pytest.raises(NoReconocible):
        extraer_libre(texto_)


def test_decimal_enorme_parece_objetivo_sin_error() -> None:
    # n3: más de 4300 dígitos no puede lanzar ValueError de int().
    assert parece_objetivo("9" * 5000)


@pytest.mark.parametrize(
    ("texto_", "esperado"), [("16777215", False), ("00000001", False), ("16777216", True), ("123456789", True)]
)
def test_borde_del_decimal_grande(texto_: str, esperado: bool) -> None:
    assert parece_objetivo(texto_) is esperado
