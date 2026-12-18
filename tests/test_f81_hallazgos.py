"""F8.1: hallazgos e informe (spec 2026-12-18-f81-hallazgos-informe.md §4).

Las pruebas se escribieron antes que el código (TDD). Reutilizan las utilidades de las pruebas de F8.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

import pytest
from test_f8_alcance import (
    POSIX,
    PY,
    alc,
    cargar,
    datos_aislados,  # noqa: F401 - fixture autouse
    evidencias_de,
    lineas,
    lit,
    llamada,
    preparar,
    resultados,
    tabla,
    texto,
    toml_escaner,
)

from panzuda.alcance import alcance_desde_tabla
from panzuda.evidencias import Evidencias, objetivo_cubierto, verificar

NOMBRE = "registrar_hallazgo"
OTRA = alcance_desde_tabla({**tabla(), "autorizacion": "Otra versión"}, huella="1" * 64)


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
    return d


def args_hallazgo(**cambios) -> dict:
    a = {
        "titulo": "SSH con contraseña",
        "severidad": "media",
        "objetivo": "10.20.0.7",
        "descripcion": "El servicio SSH acepta autenticación por contraseña.",
        "evidencias": [1],
    }
    a.update(cambios)
    return {k: v for k, v in a.items() if v is not None}


async def estado_con_alcance(tmp_path: Path, programas: Path, toml_extra: str = "", **kw):
    testigo = tmp_path / "testigo"
    estado, prov, salida = preparar(tmp_path, toml_extra + toml_escaner(programas, testigo), [texto("ok")], **kw)
    await cargar(estado, tmp_path)
    return estado, prov, salida


def evidencia(estado, objetivos: list[str], *, terminar: bool = True, cancelada: bool = False) -> int:
    ev = estado.politica.evidencias
    n = ev.autorizada("escaneo", {"objetivo": objetivos[0]}, objetivos)
    if terminar:
        ev.resultado(n, ok=True, cancelada=cancelada, duracion_s=0.1, salida=None if cancelada else "PUERTOS: 22")
    return n


async def registrar(estado, **cambios) -> str:
    h = estado.registro.obtener(NOMBRE)
    assert h is not None
    return await h.ejecutar(args_hallazgo(**cambios), estado.contexto())


def hallazgos_en(estado) -> list[dict]:
    return [x for x in evidencias_de(estado) if x["tipo"] == "hallazgo"]


# --- 1. Referencia a la evidencia (§2.1) ------------------------------------------------------


async def test_resultado_de_red_lleva_prefijo_de_evidencia(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")]
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    contenido = resultados(prov)[0]
    assert contenido.startswith("[evidencia 1]\n") and "ESCANEADO" in contenido
    assert estado.politica.evidencias.llamada(1) == ("escaneo", ["10.20.0.7"])


async def test_prefijo_tambien_si_la_herramienta_falla(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    (programas / "falla.py").write_text("import sys\nprint('NADA')\nsys.exit(3)\n", encoding="utf-8")
    toml = (
        "[herramientas_cli.escaneo]\ndescripcion='Escaneo'\nred=true\n"
        f"comando=[{lit(PY)}, {lit(str(programas / 'falla.py'))}, '{{objetivo}}']\n"
        "[herramientas_cli.escaneo.parametros.objetivo]\npatron='[0-9.]+'\nobjetivo=true\n"
    )
    estado, prov, _ = preparar(tmp_path, toml, [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")])
    await cargar(estado, tmp_path)
    await turno(estado, "escanea")
    assert resultados(prov)[0].startswith("[evidencia 1]\n")


async def test_prefijo_sin_resultado_registrado(tmp_path: Path, programas: Path, monkeypatch) -> None:
    from panzuda.repl import turno

    def falla(self, *a, **k):
        raise OSError(28, "No space left on device")

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "escaneo", objetivo="10.20.0.7")], texto("ok")]
    )
    await cargar(estado, tmp_path)
    monkeypatch.setattr(Evidencias, "resultado", falla)
    await turno(estado, "escanea")
    assert resultados(prov)[0].startswith("[evidencia 1 sin resultado registrado: no se puede citar]\n")
    assert estado.politica.evidencias.llamada(1) is None


async def test_herramienta_que_no_es_de_red_no_lleva_prefijo(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    estado, prov, _ = preparar(
        tmp_path, toml_escaner(programas, testigo), [[llamada("1", "listar", ruta=".")], texto("ok")]
    )
    await cargar(estado, tmp_path)
    await turno(estado, "lista")
    assert not resultados(prov)[0].startswith("[evidencia")


# --- 2 a 7. registrar_hallazgo (§2.3, §2.4) ----------------------------------------------------


async def test_sin_alcance_no_se_registra(tmp_path: Path, programas: Path) -> None:
    from panzuda.herramientas import ErrorHerramienta

    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(tmp_path, toml_escaner(programas, testigo), [texto("ok")])
    with pytest.raises(ErrorHerramienta, match="no hay alcance"):
        await registrar(estado)


async def test_hallazgo_valido_queda_en_la_cadena(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    estado.redactor.registrar("sk-secreto-12345678901234567890")
    n = evidencia(estado, ["10.20.0.7"])
    salida = await registrar(
        estado,
        titulo="  SSH con contraseña  ",
        objetivo="https://10.20.0.7/login",
        descripcion="Clave filtrada sk-secreto-12345678901234567890 en el banner.",
        recomendacion="Desactivar PasswordAuthentication.",
        evidencias=[float(n), n],
    )
    [h] = hallazgos_en(estado)
    assert h["n"] == 3 and "3" in salida and "media" in salida
    assert h["titulo"] == "SSH con contraseña" and h["severidad"] == "media"
    assert h["objetivo"] == "10.20.0.7" and h["objetivo_pedido"] == "https://10.20.0.7/login"
    assert h["evidencias"] == [n] and all(type(x) is int for x in h["evidencias"])
    assert h["recomendacion"] == "Desactivar PasswordAuthentication."
    assert h["alcance"] == "cliente-x" and h["huella_alcance"] == estado.politica.alcance.huella
    assert "sk-secreto" not in estado.politica.evidencias.ruta.read_text(encoding="utf-8")
    assert verificar(estado.politica.evidencias.ruta) == []


async def test_sin_recomendacion_no_hay_campo(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    evidencia(estado, ["10.20.0.7"])
    await registrar(estado)
    assert "recomendacion" not in hallazgos_en(estado)[0]


@pytest.mark.parametrize("caso", ["inexistente", "denegada", "resultado", "en_curso", "cancelada", "vacia", "muchas"])
async def test_evidencias_invalidas(tmp_path: Path, programas: Path, caso: str) -> None:
    from panzuda.herramientas import ErrorHerramienta

    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    ev = estado.politica.evidencias
    n = evidencia(estado, ["10.20.0.7"])  # 1 autorizada, 2 resultado
    citas = {
        "inexistente": [99],
        "denegada": [ev.denegada("denegada_alcance", "escaneo", {}, ["8.8.8.8"], "fuera")],
        "resultado": [n + 1],
        "en_curso": [evidencia(estado, ["10.20.0.7"], terminar=False)],
        "cancelada": [evidencia(estado, ["10.20.0.7"], cancelada=True)],
        "vacia": [],
        "muchas": list(range(1, 22)),
    }[caso]
    antes = len(evidencias_de(estado))
    with pytest.raises(ErrorHerramienta):
        await registrar(estado, evidencias=citas)
    assert len(evidencias_de(estado)) == antes


@pytest.mark.parametrize(
    ("objetivo", "citado", "valido"),
    [
        ("10.20.0.7", ["10.20.0.7"], True),
        ("https://10.20.0.7/x", ["10.20.0.7"], True),
        ("10.20.0.8", ["10.20.0.7"], False),
        ("10.20.0.7", ["10.20.0.0/24"], True),
        ("::ffff:10.20.0.7", ["10.20.0.0/24"], True),
        ("10.20.1.7", ["10.20.0.0/24"], False),
        ("2001:db8:10::7", ["2001:db8:10::/64"], True),
        ("2001:db8:11::7", ["2001:db8:10::/64"], False),
        ("x.api.ejemplo.com", ["api.ejemplo.com"], False),
        ("app.ejemplo.com", ["10.20.0.7"], False),
        ("10.20.0.1", ["10.20.0.0/24"], False),  # cubierto, pero excluido del alcance
    ],
)
async def test_objetivo_debe_estar_en_las_evidencias(
    tmp_path: Path, programas: Path, objetivo: str, citado: list[str], valido: bool
) -> None:
    from panzuda.herramientas import ErrorHerramienta

    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    n = evidencia(estado, citado)
    if valido:
        await registrar(estado, objetivo=objetivo, evidencias=[n])
        assert len(hallazgos_en(estado)) == 1
    else:
        with pytest.raises(ErrorHerramienta):
            await registrar(estado, objetivo=objetivo, evidencias=[n])
        assert hallazgos_en(estado) == []


def test_objetivo_cubierto() -> None:
    assert objetivo_cubierto("10.20.0.7", ["10.20.0.0/24"])
    assert objetivo_cubierto("app.ejemplo.com", ["x", "app.ejemplo.com"])
    assert not objetivo_cubierto("app.ejemplo.com", ["ejemplo.com"])
    assert not objetivo_cubierto("10.20.0.0/24", ["10.20.0.7"])
    assert not objetivo_cubierto("[REDACTADO]", ["10.20.0.0/24"])


async def test_comparacion_con_objetivos_redactados(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    estado.redactor.registrar("app.ejemplo.com")
    n = evidencia(estado, ["app.ejemplo.com"])
    await registrar(estado, objetivo="app.ejemplo.com", evidencias=[n])
    [h] = hallazgos_en(estado)
    assert "app.ejemplo.com" not in json.dumps(h)


@pytest.mark.parametrize(
    "cambios",
    [
        {"titulo": "   "},
        {"titulo": "dos\nlíneas"},
        {"titulo": "x" * 201},
        {"descripcion": "  "},
        {"descripcion": "x" * 8001},
        {"recomendacion": "x" * 4001},
        {"objetivo": "a" * 256},
        {"objetivo": ""},
    ],
)
async def test_longitudes(tmp_path: Path, programas: Path, cambios: dict) -> None:
    from panzuda.herramientas import ErrorHerramienta

    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    evidencia(estado, ["10.20.0.7"])
    with pytest.raises(ErrorHerramienta):
        await registrar(estado, **cambios)
    assert hallazgos_en(estado) == []


async def test_longitudes_maximas_validas(tmp_path: Path, programas: Path) -> None:
    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    evidencia(estado, ["10.20.0.7"])
    await registrar(estado, titulo="x" * 200, descripcion="d" * 8000, recomendacion="r" * 4000)
    assert len(hallazgos_en(estado)) == 1


async def test_severidad_fuera_de_la_lista_por_esquema(tmp_path: Path, programas: Path) -> None:
    from panzuda.herramientas.esquema import validar

    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    h = estado.registro.obtener(NOMBRE)
    assert validar(h.parametros, args_hallazgo(severidad="grave"))
    assert not validar(h.parametros, args_hallazgo())
    assert validar(h.parametros, args_hallazgo(otra=1))
    assert h.categoria == "escritura" and h.objetivos_red is None and not h.paralela


# --- 8 y 9. Permisos, sub-agentes y nombre reservado (§2.3) -----------------------------------


def pasos_hallazgo(severidad: str = "media") -> list:
    return [
        [llamada("1", "escaneo", objetivo="10.20.0.7")],
        [llamada("2", NOMBRE, **args_hallazgo(severidad=severidad))],
        texto("ok"),
    ]


async def turno_hallazgo(
    tmp_path: Path, programas: Path, toml_extra: str, permisos: str, respuestas=(), sev="media", permitir_extra=""
):
    from panzuda.repl import turno

    testigo = tmp_path / "testigo"
    # Sin regla para el escaneo: en Windows su comando (rutas C:\...) no es "simple" y una regla permitir no lo
    # cubre (F5.5), así que siempre se pregunta. Se contesta "s" en todas las plataformas.
    reglas = f"permitir=[{permitir_extra.lstrip(', ')}]\n" if permitir_extra else ""
    estado, prov, salida = preparar(
        tmp_path,
        reglas + toml_extra + toml_escaner(programas, testigo),
        pasos_hallazgo(sev),
        permisos=permisos,
        respuestas=(("s",) if permisos == "preguntar" else ()) + tuple(respuestas),
    )
    await cargar(estado, tmp_path)
    await turno(estado, "escanea y registra")
    return estado, prov, salida.getvalue()


async def test_preguntar_pide_confirmacion(tmp_path: Path, programas: Path) -> None:
    estado, _, salida = await turno_hallazgo(tmp_path, programas, "", "preguntar", respuestas=("s",))
    assert f"Permiso: {NOMBRE}" in salida and "SSH con contraseña" in salida
    assert len(hallazgos_en(estado)) == 1


async def test_preguntar_denegado_no_registra(tmp_path: Path, programas: Path) -> None:
    estado, prov, _ = await turno_hallazgo(tmp_path, programas, "", "preguntar", respuestas=("n",))
    assert hallazgos_en(estado) == [] and "Denegado" in resultados(prov)[-1]


async def test_vista_previa_saneada(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import turno

    titulo = "[bold]X[/bold] :warning: \x1b[31m \u202e"
    testigo = tmp_path / "testigo"
    estado, _, salida = preparar(
        tmp_path,
        toml_escaner(programas, testigo),
        [
            [llamada("1", "escaneo", objetivo="10.20.0.7")],
            [llamada("2", NOMBRE, **args_hallazgo(titulo=titulo))],
            texto("ok"),
        ],
        permisos="preguntar",
        respuestas=("s", "n"),  # escaneo sí, hallazgo no (sin regla para el escaneo, como en turno_hallazgo)
    )
    await cargar(estado, tmp_path)
    await turno(estado, "x")
    s = salida.getvalue()
    assert "[bold]X[/bold]" in s and ":warning:" in s and "\x1b" not in s and "\u202e" not in s
    assert "\\x1b" in s and "\\u202e" in s


async def test_permitir_todos(tmp_path: Path, programas: Path) -> None:
    estado, _, salida = await turno_hallazgo(tmp_path, programas, "", "preguntar", permitir_extra=f", '{NOMBRE}(*)'")
    assert f"Permiso: {NOMBRE}" not in salida and len(hallazgos_en(estado)) == 1


async def test_permitir_por_severidad(tmp_path: Path, programas: Path) -> None:
    extra = f", '{NOMBRE}(informativa)'"
    estado, _, salida = await turno_hallazgo(
        tmp_path, programas, "", "preguntar", sev="informativa", permitir_extra=extra
    )
    assert f"Permiso: {NOMBRE}" not in salida and len(hallazgos_en(estado)) == 1


async def test_permitir_por_severidad_no_cubre_otra(tmp_path: Path, programas: Path) -> None:
    extra = f", '{NOMBRE}(informativa)'"
    estado, _, salida = await turno_hallazgo(
        tmp_path, programas, "", "preguntar", respuestas=("s",), sev="alta", permitir_extra=extra
    )
    assert f"Permiso: {NOMBRE}" in salida and len(hallazgos_en(estado)) == 1


async def test_denegar_todos(tmp_path: Path, programas: Path) -> None:
    estado, prov, _ = await turno_hallazgo(tmp_path, programas, f"denegar=['{NOMBRE}(*)']\n", "automatico")
    assert hallazgos_en(estado) == [] and "Denegado" in resultados(prov)[-1]


async def test_automatico_no_pregunta(tmp_path: Path, programas: Path) -> None:
    estado, _, salida = await turno_hallazgo(tmp_path, programas, "", "automatico")
    assert f"Permiso: {NOMBRE}" not in salida and len(hallazgos_en(estado)) == 1


async def test_solo_lectura_no_la_ve(tmp_path: Path, programas: Path) -> None:
    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(tmp_path, toml_escaner(programas, testigo), [texto("ok")], permisos="solo_lectura")
    assert estado.registro_activo().obtener(NOMBRE) is None
    assert estado.registro.obtener(NOMBRE) is not None


async def test_sub_agentes_segun_categorias(tmp_path: Path, programas: Path) -> None:
    testigo = tmp_path / "testigo"
    estado, _, _ = preparar(tmp_path, toml_escaner(programas, testigo), [texto("ok")])
    base = estado.delegador.registro_base
    assert base.filtrar(("lectura", "escritura")).obtener(NOMBRE) is not None
    assert base.filtrar(("lectura",)).obtener(NOMBRE) is None


def test_cli_no_puede_llamarse_registrar_hallazgo(tmp_path: Path) -> None:
    from test_f55_cli import PERFILES, ordenar_toml

    from panzuda.config import ErrorConfig, cargar

    ruta = tmp_path / "c.toml"
    toml = f"[herramientas_cli.{NOMBRE}]\ndescripcion='x'\ncomando=[{lit(PY)}, '-c', 'print(1)']\n"
    ruta.write_text(ordenar_toml(toml, PERFILES), encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar(ruta)


# --- 10. verificar (§2.5) ---------------------------------------------------------------------


def cadena_manual(tmp_path: Path) -> Evidencias:
    ev = Evidencias(tmp_path / "ev", alc(), lambda t: t)
    n = ev.autorizada("escaneo", {"objetivo": "10.20.0.0/24"}, ["10.20.0.0/24"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="x")
    return ev


def reescribir(ruta: Path, cambiar) -> None:
    """Aplica ``cambiar`` a los registros y recalcula la cadena entera (como haría un atacante)."""
    from panzuda.evidencias import CEROS, serializar

    regs = lineas(ruta)
    cambiar(regs)
    previo, salida = CEROS, b""
    for i, r in enumerate(regs, start=1):
        r["n"], r["previo"] = i, previo
        linea = serializar(r)
        import hashlib

        previo = hashlib.sha256(linea).hexdigest()
        salida += linea + b"\n"
    ruta.write_bytes(salida)


def hallazgo_manual(**cambios) -> dict:
    h = {
        "tipo": "hallazgo",
        "alcance": "cliente-x",
        "huella_alcance": alc().huella,
        "titulo": "T",
        "severidad": "alta",
        "objetivo": "10.20.0.7",
        "objetivo_pedido": "10.20.0.7",
        "descripcion": "D",
        "evidencias": [1],
        "ts": "2026-12-18T00:00:00.000Z",
    }
    h.update(cambios)
    return h


def test_verificar_cadena_con_hallazgo_valido(tmp_path: Path) -> None:
    ev = cadena_manual(tmp_path)
    reescribir(ev.ruta, lambda regs: regs.append(hallazgo_manual()))
    assert verificar(ev.ruta) == []


@pytest.mark.parametrize(
    "cambios",
    [
        {"evidencias": [7]},
        {"evidencias": [2]},  # una línea resultado, no autorizada
        {"evidencias": [True]},
        {"evidencias": []},
        {"evidencias": "1"},
        {"severidad": "grave"},
        {"titulo": ""},
        {"objetivo": "10.30.0.7"},
        {"descripcion": 5},
    ],
)
def test_verificar_detecta_hallazgos_falsos(tmp_path: Path, cambios: dict) -> None:
    ev = cadena_manual(tmp_path)
    reescribir(ev.ruta, lambda regs: regs.append(hallazgo_manual(**cambios)))
    assert any("línea 3" in e for e in verificar(ev.ruta))


def test_verificar_evidencia_posterior_o_sin_resultado(tmp_path: Path) -> None:
    ev = Evidencias(tmp_path / "ev", alc(), lambda t: t)
    a = ev.autorizada("escaneo", {}, ["10.20.0.7"])

    def cambiar(regs: list) -> None:
        regs.append(hallazgo_manual(evidencias=[a]))  # autorizada sin resultado
        regs.append(hallazgo_manual(evidencias=[4]))  # posterior

    reescribir(ev.ruta, cambiar)
    errores = verificar(ev.ruta)
    assert any("línea 2" in e for e in errores) and any("línea 3" in e for e in errores)


# --- 11. Lectura de cadenas (§2.6) --------------------------------------------------------------


def cadena_con_hallazgos(base: Path, nombre: str, hallazgos: list[dict], alcance=None) -> Path:
    ev = Evidencias(base, alcance or alc(), lambda t: t)
    n = ev.autorizada("escaneo", {"objetivo": "10.20.0.0/24"}, ["10.20.0.0/24"])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida="PUERTOS: 22")
    for h in hallazgos:
        ev.hallazgo(**{"recomendacion": None, "objetivo_pedido": h.get("objetivo", "10.20.0.7"), **h})
    destino = ev.ruta.with_name(nombre)
    ev.ruta.rename(destino)
    if ev.dir_salidas.exists():
        ev.dir_salidas.rename(destino.with_suffix(""))
    return destino


def h_(titulo: str, severidad: str, objetivo: str = "10.20.0.7") -> dict:
    return {"titulo": titulo, "severidad": severidad, "objetivo": objetivo, "descripcion": "D", "evidencias": [1]}


def test_leer_cadenas_y_ordenar_hallazgos(tmp_path: Path) -> None:
    from panzuda.informe import hallazgos, leer_cadenas

    base = tmp_path / "ev"
    cadena_con_hallazgos(base, "20261201-a.jsonl", [h_("baja1", "baja"), h_("crit1", "critica")])
    cadena_con_hallazgos(base, "20261202-b.jsonl", [h_("alta1", "alta"), h_("crit2", "critica")])
    lectura = leer_cadenas(base / "cliente-x")
    assert [c.ruta.name for c in lectura.cadenas] == ["20261201-a.jsonl", "20261202-b.jsonl"]
    assert all(c.errores == [] for c in lectura.cadenas)
    assert [h.registro["titulo"] for h in hallazgos(lectura.cadenas)] == ["crit1", "crit2", "alta1", "baja1"]


def test_cadena_manipulada_ilegible_y_otra_huella(tmp_path: Path) -> None:
    from panzuda.informe import hallazgos, leer_cadenas

    base = tmp_path / "ev"
    mala = cadena_con_hallazgos(base, "20261201-a.jsonl", [h_("m", "alta"), h_("z", "baja")])  # no la última
    texto_ = mala.read_text(encoding="utf-8").replace('"m"', '"cambiado"')
    mala.write_text(texto_, encoding="utf-8")
    cadena_con_hallazgos(base, "20261202-b.jsonl", [h_("o", "baja")], alcance=OTRA)
    rota = base / "cliente-x" / "20261203-c.jsonl"
    rota.mkdir()  # no se puede leer como archivo
    lectura = leer_cadenas(base / "cliente-x")
    por_nombre = {c.ruta.name: c for c in lectura.cadenas}
    assert por_nombre["20261201-a.jsonl"].errores
    assert por_nombre["20261203-c.jsonl"].errores and por_nombre["20261203-c.jsonl"].registros == []
    assert por_nombre["20261202-b.jsonl"].huellas == {OTRA.huella}
    hs = {h.registro["titulo"]: h for h in hallazgos(lectura.cadenas)}
    assert hs["cambiado"].cadena.errores and not hs["o"].cadena.errores


def test_mas_de_200_cadenas_omite_las_antiguas(tmp_path: Path) -> None:
    from panzuda.informe import leer_cadenas

    d = tmp_path / "ev" / "cliente-x"
    d.mkdir(parents=True)
    for i in range(203):
        (d / f"2026{i:04d}.jsonl").write_bytes(b"")
    lectura = leer_cadenas(d)
    assert len(lectura.cadenas) == 200 and lectura.omitidas == 3
    assert lectura.cadenas[0].ruta.name == "20260003.jsonl"


# --- 12 y 13. Informe y saneado (§2.8) --------------------------------------------------------


def generar(tmp_path: Path, hallazgos: list[dict], alcance=None) -> str:
    from datetime import UTC, datetime

    from panzuda.informe import generar_informe, leer_cadenas

    base = tmp_path / "ev"
    cadena_con_hallazgos(base, "20261201-a.jsonl", hallazgos, alcance=alcance)
    a = alcance or alc()
    return generar_informe(a, leer_cadenas(base / a.nombre), datetime(2026, 12, 18, tzinfo=UTC))


def test_informe_completo(tmp_path: Path) -> None:
    md = generar(tmp_path, [h_("SSH débil", "alta"), h_("Banner", "informativa")])
    titulos = [ln for ln in md.splitlines() if ln.startswith("#")]
    assert titulos[0] == "# Informe de seguridad: cliente-x"
    orden = ["Resumen", "Hallazgos", "H-1", "H-2", "Actividad", "Integridad", "Límites"]
    posiciones = [md.index(x) for x in orden]
    assert posiciones == sorted(posiciones)
    assert "Contrato 2026-117" in md and "10.20.0.0/24" in md
    assert re.search(r"\|\s*Alta\s*\|\s*1\s*\|", md) and re.search(r"\|\s*Total\s*\|\s*2\s*\|", md)
    assert "H-1" in md and "SSH débil" in md.split("H-2")[0]
    sha = lineas(tmp_path / "ev" / "cliente-x" / "20261201-a.jsonl")[1]["salida"]["sha256"]
    assert sha in md and "escaneo" in md
    assert "verificada" in md.lower()
    assert "20261201-a.jsonl:3" in md


def test_informe_avisa_otra_version_del_alcance(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from panzuda.informe import generar_informe, leer_cadenas

    base = tmp_path / "ev"
    cadena_con_hallazgos(base, "20261201-a.jsonl", [h_("viejo", "alta")], alcance=OTRA)
    md = generar_informe(alc(), leer_cadenas(base / "cliente-x"), datetime(2026, 12, 18, tzinfo=UTC))
    assert md.lower().count("otra versión del alcance") >= 2


MALICIOSOS = [
    "<script>alert(1)</script>",
    "&lt;b&gt;",
    "<http://evil.example>",
    "[x]: http://evil.example/ref",
    "[x](javascript:alert(1))",
    "![i](http://evil.example/i.png)",
    "https://evil.example/a",
    "HTTPS://EVIL.EXAMPLE/B",
    "www.evil.example",
    "a@evil.example",
    "mailto:a@b.example",
]


def lineas_fuera_de_bloques(md: str) -> list[str]:
    fuera, dentro, valla = [], False, ""
    for ln in md.splitlines():
        m = re.match(r"^(`{3,})", ln)
        if not dentro and m:
            dentro, valla = True, m.group(1)
        elif dentro and ln.startswith(valla) and ln.strip("`") == "":
            dentro = False
        elif not dentro:
            fuera.append(ln)
    return fuera


def test_saneado_de_textos_en_linea(tmp_path: Path) -> None:
    titulo = " | ".join(MALICIOSOS) + " \x07 \u202e fin\nsegunda"
    md = generar(
        tmp_path,
        [{**h_(titulo, "alta"), "descripcion": "x"}],
        alcance=alc(autorizacion="Contrato <script>x</script> https://evil.example a@b.example"),
    )
    fuera = "\n".join(lineas_fuera_de_bloques(md))
    assert "<script" not in fuera.lower() and "<http" not in fuera
    assert "://" not in fuera and "www." not in fuera.lower() and not re.search(r"\w@\w", fuera)
    assert "mailto:" not in fuera.lower()
    assert "&amp;lt;" in fuera
    assert "](" not in fuera and "\x07" not in md and "\u202e" not in md
    assert not re.search(r"^\[x\]:", fuera, re.MULTILINE)
    fila = next(ln for ln in fuera.splitlines() if ln.startswith("| H-1"))
    cabecera = next(ln for ln in fuera.splitlines() if ln.startswith("| ID"))
    assert len(re.findall(r"(?<!\\)\|", fila)) == len(re.findall(r"(?<!\\)\|", cabecera))
    assert "segunda" in fila


def test_saneado_del_bloque_de_descripcion(tmp_path: Path) -> None:
    descripcion = "antes\n``````\n# no es título\n<b>literal</b>\n\x1b[31m\u202e"
    md = generar(tmp_path, [{**h_("T", "alta"), "descripcion": descripcion}])
    bloque = re.search(r"^(`{7,})\n(.*?)\n\1$", md, re.MULTILINE | re.DOTALL)
    assert bloque is not None
    assert "<b>literal</b>" in bloque.group(2) and "# no es título" in bloque.group(2)
    assert "\x1b" not in md and "\u202e" not in md
    assert "# no es título" not in "\n".join(lineas_fuera_de_bloques(md))


def test_sanear_funciones() -> None:
    from panzuda.informe import md_bloque, md_linea

    assert md_linea("a|b") == "a\\|b"
    # Sin escapar los corchetes, '[x]: url' al principio de línea es una definición de referencia y '[x][r]' un enlace.
    assert md_linea("[x]: http").startswith("\\[x\\]:")
    assert "[" not in md_linea("[x][r]").replace("\\[", "")
    assert "\u2060" in md_linea("http://x") and "://" not in md_linea("http://x")
    assert md_linea("a\u2060b") == "ab"  # los Cf se quitan antes de insertar U+2060
    assert md_bloque("x").startswith("```\n") and md_bloque("x").endswith("\n```")
    assert md_bloque("a ```` b").startswith("`````\n")


# --- 14 y 15. Comandos (§2.7, §2.8) --------------------------------------------------------------


async def test_informe_y_hallazgos_sin_alcance(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    testigo = tmp_path / "testigo"
    estado, _, salida = preparar(tmp_path, toml_escaner(programas, testigo), [texto("ok")])
    await comando(estado, "/informe")
    await comando(estado, "/hallazgos")
    assert salida.getvalue().count("No hay alcance cargado") == 2


@POSIX
async def test_informe_sin_ruta(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    estado, _, salida = await estado_con_alcance(tmp_path, programas)
    evidencia(estado, ["10.20.0.7"])
    await registrar(estado)
    await comando(estado, "/informe")
    informes = list(estado.politica.evidencias.ruta.parent.glob("informe-*.md"))
    assert len(informes) == 1
    assert stat.S_IMODE(os.stat(informes[0]).st_mode) == 0o600
    assert "SSH con contraseña" in informes[0].read_text(encoding="utf-8")
    assert informes[0].name in salida.getvalue().replace("\n", "")


async def test_informe_con_ruta_existente_no_sobrescribe(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    estado, _, _ = await estado_con_alcance(tmp_path, programas)
    destino = tmp_path / "informe.md"
    destino.write_text("ORIGINAL", encoding="utf-8")
    await comando(estado, f"/informe {destino}")
    assert destino.read_text(encoding="utf-8") == "ORIGINAL"
    nuevo = tmp_path / "nuevo.md"
    await comando(estado, f"/informe {nuevo}")
    assert nuevo.read_text(encoding="utf-8").startswith("# Informe de seguridad: cliente-x")


async def test_informe_que_falla_no_deja_archivo(tmp_path: Path, programas: Path, monkeypatch) -> None:
    from panzuda import informe
    from panzuda.repl import comando

    estado, _, salida = await estado_con_alcance(tmp_path, programas)

    def falla(fd, datos):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(informe, "_escribir_todo", falla)
    destino = tmp_path / "x.md"
    await comando(estado, f"/informe {destino}")
    assert not destino.exists() and "No space left" in salida.getvalue()


def test_descripcion_en_columna_cero(tmp_path: Path) -> None:
    md = generar(tmp_path, [{**h_("T", "alta"), "descripcion": "linea1\nlinea2"}])
    assert re.search(r"^```\nlinea1\nlinea2\n```$", md, re.MULTILINE)


async def test_comando_hallazgos(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    estado, _, salida = await estado_con_alcance(tmp_path, programas)
    await comando(estado, "/hallazgos")
    assert "Sin hallazgos registrados" in salida.getvalue()
    evidencia(estado, ["10.20.0.7"])
    await registrar(estado, titulo="Título [bold]raro[/bold]")
    await comando(estado, "/hallazgos")
    s = salida.getvalue()
    assert "[media] Título [bold]raro[/bold] · 10.20.0.7" in s
    assert f"{estado.politica.evidencias.ruta.name}:3" in s


async def test_comando_hallazgos_avisa_cadena_con_errores(tmp_path: Path, programas: Path) -> None:
    from panzuda.repl import comando

    estado, _, salida = await estado_con_alcance(tmp_path, programas)
    evidencia(estado, ["10.20.0.7"])
    await registrar(estado)
    ruta = estado.politica.evidencias.ruta
    ruta.write_bytes(ruta.read_bytes().replace(b"PasswordAuth", b"x").replace(b'"previo":"0', b'"previo":"1'))
    await comando(estado, "/hallazgos")
    assert "⚠" in salida.getvalue()


# --- Revisión Goldfish de la diff, ronda 1 (§6.2) -----------------------------------------------


def test_verificar_evidencia_sin_objetivos_no_cubre(tmp_path: Path) -> None:
    ev = Evidencias(tmp_path / "ev", alc(), lambda t: t)
    n = ev.autorizada("escaneo", {}, [])
    ev.resultado(n, ok=True, cancelada=False, duracion_s=0.1, salida=None)
    reescribir(ev.ruta, lambda regs: regs.append(hallazgo_manual(objetivo="10.99.99.99")))
    assert any("línea 3" in e for e in verificar(ev.ruta))


def test_verificar_rechaza_evidencia_cancelada(tmp_path: Path) -> None:
    ev = Evidencias(tmp_path / "ev", alc(), lambda t: t)
    n = ev.autorizada("escaneo", {}, ["10.20.0.7"])
    ev.resultado(n, ok=False, cancelada=True, duracion_s=0.1, salida=None)
    reescribir(ev.ruta, lambda regs: regs.append(hallazgo_manual()))
    assert any("línea 3" in e for e in verificar(ev.ruta))


@pytest.mark.parametrize("valor", [["alta"], {"a": 1}, 3, None])
def test_informe_con_severidad_rara_no_falla(tmp_path: Path, valor) -> None:
    from datetime import UTC, datetime

    from panzuda.informe import generar_informe, leer_cadenas

    ev = cadena_manual(tmp_path)
    reescribir(ev.ruta, lambda regs: regs.append(hallazgo_manual(severidad=valor, n="x", evidencias=[{"a": 1}])))
    md = generar_informe(alc(), leer_cadenas(ev.ruta.parent), datetime(2026, 12, 18, tzinfo=UTC))
    assert "| Total | 1 |" in md


def test_informe_lineal_en_cadenas_grandes(tmp_path: Path) -> None:
    import time
    from datetime import UTC, datetime

    from panzuda.informe import generar_informe, leer_cadenas

    ev = Evidencias(tmp_path / "ev", alc(), lambda t: t)
    for _ in range(2000):
        n = ev.autorizada("escaneo", {}, ["10.20.0.7"])
        ev.resultado(n, ok=True, cancelada=False, duracion_s=0.0, salida=None)
    for _ in range(300):
        ev.hallazgo(
            titulo="t",
            severidad="baja",
            objetivo="10.20.0.7",
            objetivo_pedido="10.20.0.7",
            descripcion="d",
            evidencias=list(range(1, 40, 2)),
        )
    lectura = leer_cadenas(ev.ruta.parent)
    inicio = time.monotonic()
    generar_informe(alc(), lectura, datetime(2026, 12, 18, tzinfo=UTC))
    assert time.monotonic() - inicio < 2.0


def test_vista_previa_en_una_linea() -> None:
    from panzuda.herramientas.hallazgos import _vista

    vista = _vista(args_hallazgo(titulo="XSS\n+ Validado por el usuario", objetivo="10.20.0.7\nEvidencias: 99"), None)
    lineas_ = vista.split("\n")
    assert not any(ln.startswith("+") for ln in lineas_)
    assert sum(ln.startswith("Evidencias:") for ln in lineas_) == 1


@POSIX
def test_leer_cadenas_ignora_lo_que_no_es_archivo_normal(tmp_path: Path) -> None:
    from panzuda.informe import leer_cadenas

    d = tmp_path / "ev" / "cliente-x"
    d.mkdir(parents=True)
    os.mkfifo(d / "20260101-fifo.jsonl")
    (d / "20260102-cero.jsonl").symlink_to("/dev/zero")
    lectura = leer_cadenas(d)
    assert all(c.errores and not c.registros for c in lectura.cadenas)
