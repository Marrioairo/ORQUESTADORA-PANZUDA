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
        "10.20.0.0/25",
        "10.20.0.5/24",  # strict=False: la red 10.20.0.0/24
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
    "patron", ["[A-Za-z0-9.:/-]+", "[a-z]{1,20}", "[0-9]{1,10}", ".+", "[a-z0-9-]+\\.[a-z]+", "[a-z0-9:]+"]
)
def test_patron_admite_objetivo(patron: str) -> None:
    assert patron_admite_objetivo(patron)


@pytest.mark.parametrize("patron", ["syn|connect", "[0-9,-]{1,50}", "T[0-5]", "[a-z]{1,3}"])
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
            "[herramientas_cli.escaneo.parametros.modo]\npatron='[0-9]{1,10}'\n",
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
    toml = "permitir=['escaneo']\n" + toml_escaner(programas, testigo)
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
    [("x.corp.internal", True), ("localhost", True), ("syn", False)],
)
async def test_parametro_no_objetivo_comprobado_en_ejecucion(
    tmp_path: Path, programas: Path, valor: str, denegado: bool
) -> None:
    from panzuda.permisos import Decision

    testigo = tmp_path / "testigo"
    params = (
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
        "[herramientas_cli.escaneo.parametros.modo]\npatron='syn|localhost|[a-z0-9-]+\\.corp\\.internal'\n"
    )
    estado, _, _ = preparar(
        tmp_path, toml_escaner(programas, testigo, comando_extra="'{modo}', '{objetivo}'", params=params), [texto("ok")]
    )
    estado.politica.alcance = alc()
    h = estado.registro.obtener("escaneo")
    decision = estado.politica.evaluar(h, {"modo": valor, "objetivo": "10.20.0.7"})[0]
    assert (decision is Decision.DENEGAR) is denegado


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
