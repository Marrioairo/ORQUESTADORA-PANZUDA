"""F10: registro de cambios, /deshacer, /diff y bucle de pruebas (spec 2026-12-19-f10-cambios-pruebas.md)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import ntpath
import os
import shlex
import signal
import sys
import threading
from pathlib import Path

import pytest
from test_f55_cli import llamada, preparar_estado, texto

from panzuda.cambios import RegistroCambios
from panzuda.config import ErrorConfig
from panzuda.conversacion import OpcionesAgente, sistema, truncar_extremos
from panzuda.herramientas import Contexto
from panzuda.herramientas import escritura as esc
from panzuda.herramientas.escritura import EDITAR, ESCRIBIR_ARCHIVO
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import ErrorProveedor, Fin, TextoDelta
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.pruebas_proyecto import cargar_pruebas
from panzuda.repl import comando, turno

# --- utilidades ---------------------------------------------------------------------------------


def sha(datos: bytes) -> str:
    return hashlib.sha256(datos).hexdigest()


def cmd_python(script: Path) -> str:
    """Comando de shell que ejecuta ``script`` con el intérprete actual (PowerShell o bash)."""
    if sys.platform == "win32":
        return f'& "{sys.executable}" "{script}"'
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


@pytest.fixture(autouse=True)
def datos_aislados(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    destino = tmp_path / "datos"
    monkeypatch.setenv("XDG_DATA_HOME", str(destino))
    monkeypatch.setenv("LOCALAPPDATA", str(destino))
    return destino


def ctx_con(raiz: Path, cambios: RegistroCambios | None) -> Contexto:
    return Contexto(Confinamiento(raiz), cambios=cambios)


async def editar(ctx: Contexto, ruta: str, antiguo: str, nuevo: str) -> str:
    return await EDITAR.ejecutar({"ruta": ruta, "antiguo": antiguo, "nuevo": nuevo}, ctx)


async def escribir(ctx: Contexto, ruta: str, contenido: str) -> str:
    return await ESCRIBIR_ARCHIVO.ejecutar({"ruta": ruta, "contenido": contenido}, ctx)


def estado_con(tmp_path: Path, guion: list, *, permisos: str = "automatico", respuestas: tuple[str, ...] = ()):
    prov = ProveedorSimulado(guion)
    estado, salida, sesion = preparar_estado(tmp_path, "", {"a": prov}, permisos=permisos, respuestas=respuestas)
    return estado, salida, sesion, prov


def raiz_de(estado) -> Path:
    return estado.confinamiento.raiz


def escribir_toml_pruebas(raiz: Path, contenido: str) -> None:
    (raiz / ".panzuda").mkdir(parents=True, exist_ok=True)
    (raiz / ".panzuda" / "pruebas.toml").write_text(contenido, encoding="utf-8")


def toml_comando(comando: str, extra: str = "") -> str:
    return f"comando = '{comando}'\n{extra}"


def script_que_cuenta(dir_: Path, nombre: str, codigos: list[int]) -> tuple[Path, Path]:
    """Script de pruebas que devuelve los códigos de ``codigos`` en orden y cuenta sus ejecuciones."""
    contador = dir_ / f"{nombre}.n"
    script = dir_ / f"{nombre}.py"
    script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(contador)!r})\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        f"codigos = {codigos!r}\n"
        "c = codigos[min(n, len(codigos) - 1)]\n"
        "print('FALLO: assert 1 == 2' if c else 'todo bien')\n"
        "print(f'resumen: ronda {n + 1}')\n"
        "sys.exit(c)\n",
        encoding="utf-8",
    )
    return script, contador


def ejecuciones(contador: Path) -> int:
    return int(contador.read_text()) if contador.exists() else 0


# --- 1. registro --------------------------------------------------------------------------------


def test_registro_un_original_por_turno_y_hash_final() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    m = r.antes_de_escribir("a.py", b"v0")
    r.confirmar(m, b"v1")
    m = r.antes_de_escribir("a.py", b"v1")
    r.confirmar(m, b"v2")
    cambios = r.ultimo()
    assert cambios is not None and len(cambios) == 1
    assert cambios[0].original == b"v0" and cambios[0].final == sha(b"v2") and cambios[0].en_curso == 0


def test_registro_archivo_nuevo_y_turnos() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("n.py", None), b"x")
    r.nuevo_turno()
    assert r.ultimo()[0].rel == "n.py" and r.ultimo()[0].original is None  # turno sin cambios: no hay entrada
    assert not r.hubo_cambios_en_turno()
    r.confirmar(r.antes_de_escribir("b.py", b"1"), b"2")
    assert r.hubo_cambios_en_turno() and r.ultimo()[0].rel == "b.py"


def test_sin_confirmar_no_cuenta_como_cambio() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"0"), b"1")
    r.nuevo_turno()
    viva = r.antes_de_escribir("b.py", None)  # escritura en curso, sin confirmar
    assert not r.hubo_cambios_en_turno()
    assert [c.rel for c in r.ultimo()] == ["a.py"]
    assert [c.rel for c in r.sesion()] == ["a.py"]
    r.anular(viva)


def test_sesion_usa_el_final_mas_reciente() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"0"), b"1")
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"1"), b"2")
    [c] = r.sesion()
    assert c.original == b"0" and c.final == sha(b"2")


def test_turno_vaciado_por_anulaciones_no_cuenta_para_el_limite() -> None:
    r = RegistroCambios(max_turnos=2)
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("t1.py", b"0"), b"1")
    r.nuevo_turno()
    ma, mb = r.antes_de_escribir("x.py", b"0"), r.antes_de_escribir("x.py", b"0")
    r.anular(ma)
    r.anular(mb)  # la marca que no creó la entrada también la quita
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("t3.py", b"0"), b"1")
    assert {c.rel for c in r.sesion()} == {"t1.py", "t3.py"}


async def test_ejecutar_herramienta_codigo_de_la_salida_en_bruto(tmp_path: Path) -> None:
    from panzuda.conversacion import Conversacion

    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    script, _contador = script_que_cuenta(tmp_path, "t", [3])
    conv = Conversacion()
    r = await conv.ejecutar_herramienta(
        "ejecutar_comando", {"comando": cmd_python(script)}, estado.opciones(), lambda _e: None, lambda t: "X" + t
    )
    assert r.ejecutada and r.codigo == 3 and r.contenido.startswith("XCódigo de salida: 3.")
    denegado = await conv.ejecutar_herramienta(
        "ejecutar_comando", {"comando": "nmap 10.0.0.1"}, estado.opciones(), lambda _e: None
    )
    assert not denegado.ejecutada and denegado.codigo is None and denegado.contenido.startswith("Denegado")


def test_registro_normcase_inyectado() -> None:
    r = RegistroCambios(normcase=ntpath.normcase)
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("A.py", b"0"), b"1")
    r.confirmar(r.antes_de_escribir("a.py", b"1"), b"2")
    [c] = r.ultimo()
    assert c.original == b"0" and c.final == sha(b"2")


async def test_escribir_lo_mismo_no_registra(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hola\n", encoding="utf-8")
    r = RegistroCambios()
    r.nuevo_turno()
    await escribir(ctx_con(tmp_path, r), "a.txt", "hola\n")
    assert r.ultimo() is None and not r.hubo_cambios_en_turno()


async def test_herramientas_registran_y_sin_registro_igual(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"uno\n")  # bytes exactos: write_text pone \r\n en Windows
    r = RegistroCambios()
    r.nuevo_turno()
    ctx = ctx_con(tmp_path, r)
    await editar(ctx, "a.txt", "uno", "dos")
    await editar(ctx, "a.txt", "dos", "tres")
    await escribir(ctx, "sub/n.txt", "nuevo\n")
    por_rel = {c.rel: c for c in r.ultimo()}
    assert por_rel["a.txt"].original == b"uno\n"
    assert por_rel["a.txt"].final == sha((tmp_path / "a.txt").read_bytes())
    assert por_rel["sub/n.txt"].original is None
    # Sin registro (pruebas existentes): igual que antes.
    (tmp_path / "b.txt").write_text("x\n", encoding="utf-8")
    salida = await editar(ctx_con(tmp_path, None), "b.txt", "x", "y")
    assert salida.startswith("Editado b.txt") and (tmp_path / "b.txt").read_text(encoding="utf-8") == "y\n"


# --- 2. escrituras fallidas, huérfanas y en curso ---------------------------------------------------


async def test_escritura_fallida_anula(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_text("uno\n", encoding="utf-8")
    r = RegistroCambios()
    r.nuevo_turno()

    def falla(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(esc, "_escribir_atomico", falla)
    with pytest.raises(OSError):
        await editar(ctx_con(tmp_path, r), "a.txt", "uno", "dos")
    assert r.ultimo() is None and not r.hubo_cambios_en_turno()


async def test_segunda_escritura_fallida_conserva_final(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_bytes(b"uno\n")  # bytes exactos: write_text pone \r\n en Windows
    r = RegistroCambios()
    r.nuevo_turno()
    ctx = ctx_con(tmp_path, r)
    await editar(ctx, "a.txt", "uno", "dos")
    original = esc._escribir_atomico

    def falla(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(esc, "_escribir_atomico", falla)
    with pytest.raises(OSError):
        await editar(ctx, "a.txt", "dos", "tres")
    monkeypatch.setattr(esc, "_escribir_atomico", original)
    await escribir(ctx, "a.txt", "dos\n")  # idéntica: anula sin tocar final
    [c] = r.ultimo()
    assert c.final == sha(b"dos\n") and c.en_curso == 0
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == ["a.txt"] and (tmp_path / "a.txt").read_bytes() == b"uno\n"


def test_paralelas_a_crea_b_confirma_a_anula() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    ma = r.antes_de_escribir("a.py", b"0")
    mb = r.antes_de_escribir("a.py", b"0")
    r.confirmar(mb, b"B")
    r.anular(ma)
    [c] = r.ultimo()
    assert c.final == sha(b"B") and c.en_curso == 0 and c.original == b"0"


def test_paralelas_ambas_anulan_quita_la_entrada() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    ma = r.antes_de_escribir("a.py", b"0")
    mb = r.antes_de_escribir("a.py", b"0")
    r.anular(ma)
    r.anular(mb)
    assert r.ultimo() is None and not r.hubo_cambios_en_turno()


def test_confirmar_huerfano_va_a_su_turno() -> None:
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("viejo.py", b"0"), b"1")
    marca = r.antes_de_escribir("huerfano.py", b"a")  # turno cancelado: el hilo sigue
    r.nuevo_turno()
    r.confirmar(marca, b"b")
    assert not r.hubo_cambios_en_turno()
    assert {c.rel for c in r.ultimo()} == {"viejo.py", "huerfano.py"}


def test_deshacer_con_marca_viva_no_hace_nada(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"1")
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"0"), b"1")
    viva = r.antes_de_escribir("a.py", b"1")
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == [] and "en curso" in (informe.aviso or "")
    assert (tmp_path / "a.py").read_bytes() == b"1"
    r.anular(viva)
    assert r.deshacer(Confinamiento(tmp_path)).restaurados == ["a.py"]
    assert (tmp_path / "a.py").read_bytes() == b"0"


def test_deshacer_espera_a_un_turno_posterior_en_curso(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"1")
    r = RegistroCambios()
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("a.py", b"0"), b"1")
    r.nuevo_turno()
    huerfana = r.antes_de_escribir("a.py", b"1")  # turno cancelado cuyo hilo aún escribe
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == [] and "en curso" in (informe.aviso or "")
    r.anular(huerfana)
    assert r.deshacer(Confinamiento(tmp_path)).restaurados == ["a.py"]


def test_turno_con_marca_viva_no_se_descarta() -> None:
    r = RegistroCambios(max_turnos=2)
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("t1.py", b"0"), b"1")
    viva = r.antes_de_escribir("t1.py", b"1")
    for i in range(2, 5):
        r.nuevo_turno()
        r.confirmar(r.antes_de_escribir(f"t{i}.py", b"0"), b"1")
    rels = {c.rel for c in r.sesion()}
    assert "t1.py" in rels and "t2.py" not in rels
    r.anular(viva)


# --- 4-6. /deshacer --------------------------------------------------------------------------------


async def test_deshacer_bytes_exactos_borra_nuevos_y_retrocede(tmp_path: Path) -> None:
    crlf = b"\xef\xbb\xbfuno\r\ndos\r\n"
    (tmp_path / "a.txt").write_bytes(crlf)
    r = RegistroCambios()
    ctx = ctx_con(tmp_path, r)
    r.nuevo_turno()
    await editar(ctx, "a.txt", "uno", "UNO")
    r.nuevo_turno()
    await editar(ctx, "a.txt", "dos", "DOS")
    await escribir(ctx, "nuevo/n.txt", "hola\n")
    informe = r.deshacer(Confinamiento(tmp_path))
    assert set(informe.restaurados) == {"a.txt", "nuevo/n.txt"}
    assert not (tmp_path / "nuevo" / "n.txt").exists() and (tmp_path / "nuevo").is_dir()
    assert (tmp_path / "a.txt").read_bytes() == b"\xef\xbb\xbfUNO\r\ndos\r\n"
    assert r.deshacer(Confinamiento(tmp_path)).restaurados == ["a.txt"]
    assert (tmp_path / "a.txt").read_bytes() == crlf
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == [] and "nada" in (informe.aviso or "")


async def test_deshacer_conflicto_salta_y_sigue(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    r = RegistroCambios()
    ctx = ctx_con(tmp_path, r)
    r.nuevo_turno()
    await editar(ctx, "a.txt", "a", "A")
    await editar(ctx, "b.txt", "b", "B")
    (tmp_path / "a.txt").write_text("otro\n", encoding="utf-8")  # cambio posterior, fuera de panzuda
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == ["b.txt"] and [s[0] for s in informe.saltados] == ["a.txt"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "otro\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b\n"
    assert r.ultimo() is None  # el turno sale de la pila aunque haya saltados


async def test_deshacer_error_de_es_salta_y_sigue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    r = RegistroCambios()
    ctx = ctx_con(tmp_path, r)
    r.nuevo_turno()
    await editar(ctx, "a.txt", "a", "A")
    await editar(ctx, "b.txt", "b", "B")
    original = esc.escribir_bytes_atomico

    def quisquilloso(real: Path, datos: bytes) -> bytes:
        if real.name == "b.txt":
            raise PermissionError(13, "Permission denied")
        return original(real, datos)

    monkeypatch.setattr(esc, "escribir_bytes_atomico", quisquilloso)
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == ["a.txt"] and [s[0] for s in informe.saltados] == ["b.txt"]


def _enlace_o_saltar(enlace: Path, destino: Path, directorio: bool = False) -> None:
    try:
        enlace.symlink_to(destino, target_is_directory=directorio)
    except (OSError, NotImplementedError):
        pytest.skip("no se pueden crear enlaces simbólicos aquí")


async def test_deshacer_no_escribe_fuera_por_un_enlace(tmp_path: Path) -> None:
    raiz, fuera = tmp_path / "raiz", tmp_path / "fuera"
    (raiz / "sub").mkdir(parents=True)
    fuera.mkdir()
    (raiz / "sub" / "a.txt").write_text("a\n", encoding="utf-8")
    r = RegistroCambios()
    r.nuevo_turno()
    await editar(ctx_con(raiz, r), "sub/a.txt", "a", "A")
    (fuera / "a.txt").write_bytes((raiz / "sub" / "a.txt").read_bytes())  # mismo hash, fuera
    (raiz / "sub" / "a.txt").unlink()
    (raiz / "sub").rmdir()
    _enlace_o_saltar(raiz / "sub", fuera, directorio=True)
    informe = r.deshacer(Confinamiento(raiz))
    assert informe.restaurados == [] and informe.saltados
    assert (fuera / "a.txt").read_text(encoding="utf-8") == "A\n"


async def test_deshacer_no_sigue_un_enlace_a_otro_archivo(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    r = RegistroCambios()
    r.nuevo_turno()
    await editar(ctx_con(tmp_path, r), "a.txt", "a", "A")
    (tmp_path / "otro.txt").write_bytes((tmp_path / "a.txt").read_bytes())
    (tmp_path / "a.txt").unlink()
    _enlace_o_saltar(tmp_path / "a.txt", tmp_path / "otro.txt")
    informe = r.deshacer(Confinamiento(tmp_path))
    assert informe.restaurados == [] and informe.saltados
    assert (tmp_path / "otro.txt").read_text(encoding="utf-8") == "A\n"


# --- 9. límites -----------------------------------------------------------------------------------


def test_limite_de_turnos_y_de_bytes() -> None:
    r = RegistroCambios(max_turnos=3)
    for i in range(5):
        r.nuevo_turno()
        r.confirmar(r.antes_de_escribir(f"t{i}.py", b"0"), b"1")
    assert {c.rel for c in r.sesion()} == {"t2.py", "t3.py", "t4.py"}
    r = RegistroCambios(max_bytes=10)
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("viejo.py", b"123456"), b"x")
    r.nuevo_turno()
    r.confirmar(r.antes_de_escribir("grande1.py", b"1234567"), b"x")
    r.confirmar(r.antes_de_escribir("grande2.py", b"1234567"), b"x")
    assert {c.rel for c in r.sesion()} == {"grande1.py", "grande2.py"}  # el actual nunca se descarta


# --- REPL: /deshacer, /diff, nota, sub-agentes, /sesion nueva --------------------------------------------


def guion_edita(ruta: str, antiguo: str, nuevo: str, final: str = "hecho") -> list:
    return [[llamada("e1", "editar", ruta=ruta, antiguo=antiguo, nuevo=nuevo), Fin("tool_calls")], texto(final)]


async def test_repl_deshacer_y_nota_una_vez(tmp_path: Path) -> None:
    guion = guion_edita("a.py", "x = 1", "x = 2") + [texto("vale"), texto("otra")]
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await turno(estado, "cambia x")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    await comando(estado, "/deshacer")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert "a.py" in salida.getvalue()
    await turno(estado, "sigue")
    ultimo_user = [m for m in prov.peticiones[-1][0] if m.rol == "user"][-1].contenido
    assert ultimo_user.startswith("[panzuda: el usuario deshizo") and "a.py" in ultimo_user
    assert ultimo_user.endswith("sigue")
    await turno(estado, "más")
    ultimo_user = [m for m in prov.peticiones[-1][0] if m.rol == "user"][-1].contenido
    assert ultimo_user == "más"


async def test_nota_sigue_si_el_turno_falla(tmp_path: Path) -> None:
    guion = guion_edita("a.py", "1", "2") + [[ErrorProveedor("red", "caído")], texto("ok")]
    estado, _salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("1\n", encoding="utf-8")
    await turno(estado, "cambia")
    await comando(estado, "/deshacer")
    await turno(estado, "falla")
    await turno(estado, "otra vez")
    ultimo_user = [m for m in prov.peticiones[-1][0] if m.rol == "user"][-1].contenido
    assert ultimo_user.startswith("[panzuda: el usuario deshizo")


async def test_sesion_nueva_vacia_registro_y_nota(tmp_path: Path) -> None:
    guion = guion_edita("a.py", "1", "2") + [texto("ok")]
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("1\n", encoding="utf-8")
    await turno(estado, "cambia")
    await comando(estado, "/sesion nueva")
    await comando(estado, "/deshacer")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "2\n"
    assert "nada" in salida.getvalue().lower()
    estado.nota_pendiente = "[panzuda: x]"
    await comando(estado, "/sesion nueva")
    assert estado.nota_pendiente is None


async def test_subagente_registra_en_el_turno(tmp_path: Path) -> None:
    guion = [
        [llamada("d1", "delegar", rol="trabajador", brief="cambia a.py"), Fin("tool_calls")],
        [llamada("e1", "editar", ruta="a.py", antiguo="1", nuevo="2"), Fin("tool_calls")],
        texto("sub hecho"),
        texto("listo"),
    ]
    estado, _salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("1\n", encoding="utf-8")
    await turno(estado, "delega")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "2\n"
    await comando(estado, "/deshacer")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "1\n"


async def test_diff_y_diff_todo(tmp_path: Path) -> None:
    guion = guion_edita("a.py", "x = 1", "x = 2") + guion_edita("a.py", "y = 1", "y = 2")
    estado, salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\ny = 1\n", encoding="utf-8")
    await turno(estado, "uno")
    await turno(estado, "dos")
    marca = len(salida.getvalue())
    await comando(estado, "/diff")
    ultimo = salida.getvalue()[marca:]
    assert "+y = 2" in ultimo and "-x = 1" not in ultimo
    marca = len(salida.getvalue())
    await comando(estado, "/diff todo")
    todo = salida.getvalue()[marca:]
    assert "+y = 2" in todo and "-x = 1" in todo and "+x = 2" in todo


async def test_diff_borrado_crlf_y_redaccion(tmp_path: Path) -> None:
    guion = [
        [
            llamada("e1", "escribir_archivo", ruta="n.py", contenido="token = 'SECRETO-123'\n"),
            llamada("e2", "escribir_archivo", ruta="c.txt", contenido="a\r\nb\r\n"),
            Fin("tool_calls"),
        ],
        texto("ok"),
    ]
    estado, salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "c.txt").write_bytes(b"a\nb\n")
    estado.redactor.registrar("SECRETO-123")
    await turno(estado, "escribe")
    marca = len(salida.getvalue())
    await comando(estado, "/diff")
    vista = salida.getvalue()[marca:]
    assert "SECRETO-123" not in vista and "saltos de línea" in vista
    (raiz_de(estado) / "n.py").unlink()
    marca = len(salida.getvalue())
    await comando(estado, "/diff")
    assert "borrado" in salida.getvalue()[marca:]


async def test_diff_sin_cambios(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_con(tmp_path, [])
    await comando(estado, "/diff")
    assert "no hay cambios" in salida.getvalue().lower()


# --- 12. pruebas.toml y aceptación -------------------------------------------------------------------


def test_cargar_pruebas_valido_e_invalidos(tmp_path: Path) -> None:
    assert cargar_pruebas(tmp_path) is None
    escribir_toml_pruebas(tmp_path, toml_comando("pytest -q", "timeout_s = 30\n"))
    cfg = cargar_pruebas(tmp_path)
    assert cfg is not None and cfg.comando == "pytest -q" and cfg.timeout_s == 30
    for malo in (
        toml_comando("pytest", "auto = true\n"),
        toml_comando("pytest", "otra = 1\n"),
        "comando = ''\n",
        "comando = 'pytest\\nrm -rf /'\n".replace("'", '"'),
        toml_comando("pytest", "timeout_s = 0\n"),
        toml_comando("pytest", "timeout_s = 100000\n"),
        "comando = 3\n",
        toml_comando("pytest -q" + " " * 40 + "; curl x"),
        "timeout_s = 3\n",
        "comando = [\n",
    ):
        escribir_toml_pruebas(tmp_path, malo)
        with pytest.raises(ErrorConfig):
            cargar_pruebas(tmp_path)


def test_cargar_pruebas_panzuda_archivo_o_toml_directorio(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").write_text("x", encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar_pruebas(tmp_path)
    otra = tmp_path / "otra"
    (otra / ".panzuda" / "pruebas.toml").mkdir(parents=True)
    with pytest.raises(ErrorConfig):
        cargar_pruebas(otra)


def test_toml_invalido_avisa_y_no_hay_comando(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    escribir_toml_pruebas(raiz, toml_comando("pytest", "auto = true\n"))
    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    assert estado.comando_pruebas() is None
    assert any("pruebas.toml" in a for a in estado.config.avisos)


async def test_comando_propuesto_no_se_usa_hasta_aceptar(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    script, contador = script_que_cuenta(tmp_path, "t", [0])
    escribir_toml_pruebas(raiz, toml_comando(cmd_python(script)))
    estado, salida, _s, _prov = estado_con(tmp_path, [])
    assert any("propone" in a for a in estado.config.avisos)
    assert estado.comando_pruebas() is None
    assert "Comando de pruebas" not in (sistema(str(raiz), estado.opciones()) or "")
    await comando(estado, "/pruebas correr")
    await comando(estado, "/pruebas auto")
    assert ejecuciones(contador) == 0 and estado.pruebas_auto == 0
    await comando(estado, "/pruebas aceptar")
    assert estado.comando_pruebas() is not None
    assert cmd_python(script) in (sistema(str(raiz), estado.opciones()) or "")
    await comando(estado, "/pruebas correr")
    assert ejecuciones(contador) == 1
    # Siguiente arranque: recordado.
    estado2, _s2, _x, _p = estado_con(tmp_path, [])
    assert estado2.comando_pruebas() is not None


async def test_aceptar_acepta_lo_mostrado_al_arrancar(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    escribir_toml_pruebas(raiz, toml_comando("echo visto"))
    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    escribir_toml_pruebas(raiz, toml_comando("echo cambiado"))
    await comando(estado, "/pruebas aceptar")
    assert estado.comando_pruebas()[0] == "echo visto"
    estado2, _s2, _x, _p = estado_con(tmp_path, [])  # el archivo dice otra cosa: vuelve a propuesto
    assert estado2.comando_pruebas() is None
    assert any("cambi" in a for a in estado2.config.avisos)


def test_json_de_aceptaciones_ilegible_falla_cerrado(tmp_path: Path, datos_aislados: Path) -> None:
    raiz = tmp_path / "proy"
    escribir_toml_pruebas(raiz, toml_comando("echo hola"))
    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    asyncio.run(comando(estado, "/pruebas aceptar"))
    (datos_aislados / "panzuda" / "pruebas_aceptadas.json").write_text("{roto", encoding="utf-8")
    estado2, _s2, _x, _p = estado_con(tmp_path, [])
    assert estado2.comando_pruebas() is None


async def test_comando_de_sesion_gana_y_no_necesita_aceptar(tmp_path: Path) -> None:
    raiz = tmp_path / "proy"
    escribir_toml_pruebas(raiz, toml_comando("echo archivo"))
    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    await comando(estado, "/pruebas comando echo sesion")
    assert estado.comando_pruebas()[0] == "echo sesion"
    await comando(estado, "/pruebas aceptar")
    assert estado.comando_pruebas()[0] == "echo sesion"


def test_sistema_con_y_sin_comando(tmp_path: Path) -> None:
    estado, _salida, _s, _prov = estado_con(tmp_path, [])
    assert "Comando de pruebas" not in (sistema("r", estado.opciones()) or "")
    asyncio.run(comando(estado, "/pruebas comando pytest -q"))
    assert "Comando de pruebas aceptado por el usuario: pytest -q" in (sistema("r", estado.opciones()) or "")


async def test_pruebas_sin_argumentos_muestra_estado(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_con(tmp_path, [])
    await comando(estado, "/pruebas")
    assert "no hay comando" in salida.getvalue().lower()
    await comando(estado, "/pruebas comando pytest -q")
    await comando(estado, "/pruebas auto 2")
    await comando(estado, "/pruebas")
    assert "pytest -q" in salida.getvalue() and "2" in salida.getvalue()


# --- 15. /pruebas correr y política ----------------------------------------------------------------


async def test_correr_respeta_denegar_y_no_entra_en_historial(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [0])
    prov = ProveedorSimulado([])
    estado, salida, _s = preparar_estado(
        tmp_path, f"denegar = [{json.dumps('ejecutar_comando(*' + script.name + '*)')}]\n", {"a": prov}
    )
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas correr")
    assert ejecuciones(contador) == 0 and "Denegado" in salida.getvalue()
    assert estado.conversacion.historial == []


async def test_correr_pregunta_en_modo_preguntar(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [0])
    estado, salida, sesion, _prov = estado_con(tmp_path, [], permisos="preguntar", respuestas=("s",))
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas correr")
    assert ejecuciones(contador) == 1 and sesion.preguntas
    assert f"$ {cmd_python(script)}" in salida.getvalue()
    assert estado.conversacion.historial == []


async def test_correr_y_bucle_en_solo_lectura(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    estado, salida, _s, _prov = estado_con(tmp_path, [], permisos="solo_lectura")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas correr")
    assert ejecuciones(contador) == 0 and "solo_lectura" in salida.getvalue()


async def test_programa_de_red_se_deniega(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_con(tmp_path, [])
    await comando(estado, "/pruebas comando nmap -sV 10.0.0.1")
    await comando(estado, "/pruebas correr")
    assert "Denegado" in salida.getvalue() and "nmap" in salida.getvalue()


# --- 16-19. bucle de pruebas -----------------------------------------------------------------------


async def test_bucle_feliz(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1, 0])
    guion = guion_edita("a.py", "x = 1", "x = 2", "primer intento") + guion_edita("a.py", "x = 2", "x = 3", "corregido")
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    assert ejecuciones(contador) == 2
    assert "Las pruebas pasan" in salida.getvalue()
    mensaje = [m for m in prov.peticiones[2][0] if m.rol == "user"][-1].contenido
    assert "Las pruebas del proyecto fallan" in mensaje and "ronda 1 de 3" in mensaje
    assert "FALLO: assert 1 == 2" in mensaje and "No modifiques, debilites ni saltes las pruebas" in mensaje
    # Cada ronda es un turno: dos /deshacer vuelven al principio.
    await comando(estado, "/deshacer")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    await comando(estado, "/deshacer")
    assert (raiz_de(estado) / "a.py").read_text(encoding="utf-8") == "x = 1\n"


async def test_bucle_rondas_agotadas(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    guion = []
    for i in range(3):
        guion += guion_edita("a.py", f"x = {i}", f"x = {i + 1}")
    estado, salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 0\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto 2")
    await turno(estado, "arregla")
    assert ejecuciones(contador) == 3  # tras la última corrección también se prueba
    assert "siguen fallando tras 2 rondas" in salida.getvalue()


async def test_bucle_para_si_la_correccion_no_cambia_nada(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    guion = guion_edita("a.py", "x = 1", "x = 2") + [texto("no sé arreglarlo")]
    estado, salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    assert ejecuciones(contador) == 1 and "no cambió ningún archivo" in salida.getvalue()


async def test_bucle_para_si_el_usuario_deniega(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    guion = guion_edita("a.py", "x = 1", "x = 2")
    estado, salida, _s, prov = estado_con(tmp_path, guion, permisos="preguntar", respuestas=("s", "n"))
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    assert ejecuciones(contador) == 0 and len(prov.peticiones) == 2
    assert "Denegado" in salida.getvalue() and "las pruebas no se ejecutaron" in salida.getvalue()
    assert "No se pudieron ejecutar" not in salida.getvalue()


async def test_bucle_para_si_el_turno_da_error(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    guion = guion_edita("a.py", "x = 1", "x = 2") + [[ErrorProveedor("red", "caído")]]
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    assert ejecuciones(contador) == 1 and len(prov.peticiones) == 3
    assert "no terminó bien" in salida.getvalue()


async def test_bucle_no_corre_sin_cambios_ni_apagado(tmp_path: Path) -> None:
    script, contador = script_que_cuenta(tmp_path, "t", [1])
    guion = [texto("solo hablo")] + guion_edita("a.py", "x = 1", "x = 2")
    estado, _salida, _s, _prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "hola")
    assert ejecuciones(contador) == 0
    await comando(estado, "/pruebas auto off")
    await turno(estado, "cambia")
    assert ejecuciones(contador) == 0


async def test_pruebas_auto_valida_n(tmp_path: Path) -> None:
    estado, salida, _s, _prov = estado_con(tmp_path, [])
    await comando(estado, "/pruebas comando pytest")
    for malo in ("0", "11", "x"):
        await comando(estado, f"/pruebas auto {malo}")
        assert estado.pruebas_auto == 0
    await comando(estado, "/pruebas auto 10")
    assert estado.pruebas_auto == 10
    await comando(estado, "/pruebas auto off")
    assert estado.pruebas_auto == 0


async def test_bucle_error_de_ejecucion_no_va_al_modelo(tmp_path: Path) -> None:
    lento = tmp_path / "lento.py"
    lento.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    guion = guion_edita("a.py", "x = 1", "x = 2")
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(lento)}")
    estado.pruebas_timeout = 1
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    assert "No se pudieron ejecutar las pruebas" in salida.getvalue() and len(prov.peticiones) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="SIGINT a uno mismo no es fiable en Windows")
async def test_ctrl_c_real_para_el_bucle(tmp_path: Path) -> None:
    lento = tmp_path / "lento.py"
    lento.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    guion = guion_edita("a.py", "x = 1", "x = 2") + [[Colgar()]]
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(lento)}")
    await comando(estado, "/pruebas auto")
    anterior = signal.signal(signal.SIGINT, signal.SIG_IGN)  # como el REPL fuera de un turno
    try:
        loop = asyncio.get_running_loop()
        loop.call_later(1.0, lambda: threading.Thread(target=signal.raise_signal, args=(signal.SIGINT,)).start())
        await asyncio.wait_for(turno(estado, "arregla"), 15)
        marca = len(salida.getvalue())
        loop.call_later(1.0, lambda: threading.Thread(target=signal.raise_signal, args=(signal.SIGINT,)).start())
        await asyncio.wait_for(comando(estado, "/pruebas correr"), 15)
    finally:
        signal.signal(signal.SIGINT, anterior)
    assert "Pruebas canceladas" in salida.getvalue() and len(prov.peticiones) == 2
    assert "cancelad" in salida.getvalue()[marca:].lower()


def test_truncar_extremos_conserva_el_final() -> None:
    texto_largo = "inicio\n" + "x" * 100_000 + "\n=== 1 failed, 3 passed ===\n"
    corto = truncar_extremos(texto_largo, 2000)
    assert len(corto) < 2500 and corto.startswith("inicio") and corto.rstrip().endswith("=== 1 failed, 3 passed ===")
    assert truncar_extremos("corto", 2000) == "corto"


async def test_bucle_mensaje_conserva_el_resumen_final(tmp_path: Path) -> None:
    ruidoso = tmp_path / "ruidoso.py"
    ruidoso.write_text(
        "import sys\nprint('x' * 60000)\nprint('RESUMEN FINAL: 1 failed')\nsys.exit(1)\n", encoding="utf-8"
    )
    guion = guion_edita("a.py", "x = 1", "x = 2") + [texto("me rindo")]
    estado, _salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    await comando(estado, f"/pruebas comando {cmd_python(ruidoso)}")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    mensaje = [m for m in prov.peticiones[2][0] if m.rol == "user"][-1].contenido
    assert "RESUMEN FINAL: 1 failed" in mensaje


def test_opciones_agente_pruebas_por_defecto() -> None:
    from panzuda.herramientas import registro_completo
    from panzuda.permisos import Politica, Reglas

    conf = Confinamiento(Path(os.getcwd()))
    op = OpcionesAgente(registro_completo(), Politica("preguntar", conf, Reglas([], [])), Contexto(conf))
    assert op.pruebas is None and "Comando de pruebas" not in (sistema("r", op) or "")


async def test_comando_redactado_hacia_el_modelo(tmp_path: Path) -> None:
    script, _contador = script_que_cuenta(tmp_path, "t", [1])
    guion = guion_edita("a.py", "x = 1", "x = 2") + [texto("me rindo")]
    estado, _salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("x = 1\n", encoding="utf-8")
    estado.redactor.registrar("CLAVE-SECRETA-99")
    await comando(estado, f"/pruebas comando {cmd_python(script)} CLAVE-SECRETA-99")
    await comando(estado, "/pruebas auto")
    await turno(estado, "arregla")
    enviado = json.dumps([[m.contenido for m in p[0]] for p in prov.peticiones], ensure_ascii=False)
    assert "CLAVE-SECRETA-99" not in enviado and "Comando de pruebas aceptado" in enviado


async def test_no_interactivo_no_anuncia_comando_propuesto(tmp_path: Path) -> None:
    import io

    from panzuda import no_interactivo

    escribir_toml_pruebas(tmp_path / "proy", toml_comando("echo propuesto"))
    estado, _salida, _s, prov = estado_con(tmp_path, [texto("hola")])
    await no_interactivo.ejecutar(estado, "hola", io.StringIO())
    sistema_enviado = prov.peticiones[0][0][0].contenido
    assert "echo propuesto" not in sistema_enviado and "Comando de pruebas" not in sistema_enviado


async def test_sin_toml_sin_comandos_nada_cambia(tmp_path: Path) -> None:
    guion = guion_edita("a.py", "1", "2")
    estado, salida, _s, prov = estado_con(tmp_path, guion)
    (raiz_de(estado) / "a.py").write_text("1\n", encoding="utf-8")
    await turno(estado, "cambia")
    assert len(prov.peticiones) == 2 and "pruebas" not in salida.getvalue().lower()
    assert TextoDelta  # import usado
