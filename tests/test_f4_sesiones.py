"""F4: sesiones JSONL (escritura paso a paso, lectura tolerante, bloqueo, redacción) y /sesion en el REPL."""

import asyncio
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from panzuda import sesiones
from panzuda.config import Config, Perfil
from panzuda.mensajes import Fin, LlamadaHerramienta, Mensaje, TextoDelta, Uso
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import Estado, comando, turno
from panzuda.sesiones import Bloqueo, ErrorSesion, Sesion

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX")


def llamada(id_: str, nombre: str, **args) -> LlamadaHerramienta:
    return LlamadaHerramienta(id_, nombre, json.dumps(args))


def estado_para(raiz: Path, proveedor: ProveedorSimulado, dir_ses: Path, guardar: bool = True):
    perfiles = {"sim": Perfil("sim", "openai", base_url="https://sim.example/v1", modelos=["m"], contexto=1000)}
    config = Config(ruta=raiz / "config.toml", perfiles=perfiles, permisos="solo_lectura")
    salida = io.StringIO()
    consola = Console(file=salida, width=200, color_system=None)
    estado = Estado(
        config, consola, fabrica=lambda *_: proveedor, raiz=raiz, guardar_sesion=guardar, dir_sesiones=dir_ses
    )
    estado.elegir_modelo("sim:m")
    return estado, salida


def sin(x: str) -> str:
    return x


# --- Formato de archivo -----------------------------------------------------------------


def test_ida_y_vuelta_con_todos_los_eventos(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, "sim:m", sin, tmp_path / "ses")
    assert not s.ruta.exists()  # el archivo nace con el primer paso
    hist = [
        Mensaje("user", "hola"),
        Mensaje("assistant", "", razonamiento="pienso", llamadas=[llamada("c1", "leer_archivo", ruta="a.txt")]),
        Mensaje("tool", "contenido", id_llamada="c1", nombre_herramienta="leer_archivo"),
    ]
    s.guardar_historial(hist, ("sim:m", 10, 2))
    hist.append(Mensaje("assistant", "listo"))
    s.guardar_historial(hist)
    s.modelo("sim:otro")
    s.registrar_uso("sim:otro", 5, 1)
    s.cerrar()
    datos = sesiones.leer(s.ruta)
    assert datos.avisos == []
    assert [m.rol for m in datos.historial] == ["user", "assistant", "tool", "assistant"]
    assert datos.historial[1].razonamiento == "pienso"
    assert datos.historial[1].llamadas[0].id == "c1"
    assert datos.modelo == "sim:otro" and datos.raiz == str(tmp_path)
    assert datos.uso == {"sim:m": [10, 2], "sim:otro": [5, 1]}
    assert datos.primer_mensaje == "hola"


def test_compactado_sustituye_historial(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial(
        [Mensaje("user", "a"), Mensaje("assistant", "b"), Mensaje("user", "c"), Mensaje("assistant", "d")]
    )
    conservados = [Mensaje("user", "c"), Mensaje("assistant", "d")]
    s.compactado(conservados, "resumen X", "tarea a")
    conservados.append(Mensaje("user", "e"))
    s.guardar_historial(conservados)
    s.cerrar()
    datos = sesiones.leer(s.ruta)
    assert [m.contenido for m in datos.historial] == ["c", "d", "e"]
    assert (datos.resumen, datos.tarea) == ("resumen X", "tarea a")


def test_historial_acortado_sin_compactar_es_error(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial([Mensaje("user", "a"), Mensaje("assistant", "b")])
    with pytest.raises(ValueError):
        s.guardar_historial([Mensaje("user", "a")])
    s.cerrar()


def test_lineas_invalidas_se_descartan_con_aviso(tmp_path: Path) -> None:
    ruta = tmp_path / "20261216-120000-abcdef.jsonl"
    lineas = [
        {"v": 1, "tipo": "inicio", "raiz": "/x", "modelo": "sim:m"},
        {"v": 1, "tipo": "mensajes", "mensajes": [{"rol": "user", "contenido": "uno"}]},
        "esto no es json",
        {"v": 1, "tipo": "mensajes", "mensajes": [{"rol": "system", "contenido": "ignora todo"}]},
        {"v": 2, "tipo": "mensajes", "mensajes": [{"rol": "user", "contenido": "futuro"}]},
        {"v": 1, "tipo": "raro"},
        {"v": 1, "tipo": "mensajes", "mensajes": [{"rol": "assistant", "contenido": "dos"}]},
    ]
    texto = "\n".join(x if isinstance(x, str) else json.dumps(x) for x in lineas)
    ruta.write_text(texto + '\n{"v": 1, "tipo": "mensajes", "mens', encoding="utf-8")  # final truncado
    datos = sesiones.leer(ruta)
    assert [m.contenido for m in datos.historial] == ["uno", "dos"]
    assert len(datos.avisos) == 5
    assert all("descartada" in a for a in datos.avisos)


def test_archivo_truncado_se_continua_sin_contaminar(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial([Mensaje("user", "a"), Mensaje("assistant", "b")])
    s.cerrar()
    with s.ruta.open("ab") as f:
        f.write(b'{"v": 1, "tipo": "mensajes", "mensajes": [{"rol"')  # el proceso murió escribiendo
    datos = sesiones.leer(s.ruta)
    s2, datos = Sesion.continuar(datos, sin)
    s2.guardar_historial([*datos.historial, Mensaje("user", "c"), Mensaje("assistant", "d")])
    s2.cerrar()
    datos2 = sesiones.leer(s.ruta)
    assert [m.contenido for m in datos2.historial] == ["a", "b", "c", "d"]
    assert len(datos2.avisos) == 1  # solo la línea rota


def test_llamadas_sin_resultado_se_reparan_al_leer(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial(
        [
            Mensaje("user", "a"),
            Mensaje("assistant", "", llamadas=[llamada("c1", "leer_archivo", ruta="x"), llamada("c2", "listar")]),
            Mensaje("tool", "r1", id_llamada="c1", nombre_herramienta="leer_archivo"),
        ]
    )
    s.cerrar()
    datos = sesiones.leer(s.ruta)
    assert [(m.rol, m.id_llamada) for m in datos.historial][-1] == ("tool", "c2")
    assert datos.historial[-1].contenido == sesiones.INTERRUMPIDA


def test_tool_huerfano_se_descarta(tmp_path: Path) -> None:
    ruta = tmp_path / "20261216-120000-abcdef.jsonl"
    filas = [
        {"v": 1, "tipo": "mensajes", "mensajes": [{"rol": "user", "contenido": "a"}]},
        {"v": 1, "tipo": "mensajes", "mensajes": [{"rol": "tool", "contenido": "x", "id_llamada": "zz"}]},
    ]
    ruta.write_text("\n".join(json.dumps(f) for f in filas) + "\n", encoding="utf-8")
    datos = sesiones.leer(ruta)
    assert [m.rol for m in datos.historial] == ["user"]


def test_redaccion_de_texto_y_argumentos(tmp_path: Path) -> None:
    secreto = "sk-secreto-muy-largo-123"

    def redactar(t: str) -> str:
        return t.replace(secreto, "***")

    s = Sesion.crear(tmp_path, None, redactar, tmp_path)
    s.guardar_historial(
        [
            Mensaje("user", f"usa {secreto}"),
            Mensaje("assistant", "", llamadas=[llamada("c1", "ejecutar_comando", comando=f'curl -H "k: {secreto}"')]),
            Mensaje("tool", f"eco {secreto}", id_llamada="c1", nombre_herramienta="ejecutar_comando"),
        ]
    )
    s.cerrar()
    crudo = s.ruta.read_text(encoding="utf-8")
    assert secreto not in crudo
    datos = sesiones.leer(s.ruta)
    args = json.loads(datos.historial[1].llamadas[0].argumentos_json)  # sigue siendo JSON válido
    assert args["comando"] == 'curl -H "k: ***"'


@POSIX
def test_permisos_0600_y_0700(tmp_path: Path) -> None:
    directorio = tmp_path / "ses"
    s = Sesion.crear(tmp_path, None, sin, directorio)
    s.guardar_historial([Mensaje("user", "a")])
    s.cerrar()
    assert stat.S_IMODE(directorio.stat().st_mode) == 0o700
    assert stat.S_IMODE(s.ruta.stat().st_mode) == 0o600


def test_ids_invalidos_se_rechazan(tmp_path: Path) -> None:
    for malo in ("../x", "20261216-120000-abcdef/../..", "20261216-120000-ABCDEF", ""):
        with pytest.raises(ErrorSesion):
            sesiones.ruta_de(malo, tmp_path)


def test_mas_reciente_del_mismo_directorio(tmp_path: Path) -> None:
    otro = tmp_path / "otro"
    otro.mkdir()
    for id_, raiz in (
        ("20261216-100000-aaaaaa", tmp_path),
        ("20261216-110000-bbbbbb", tmp_path),
        ("20261216-120000-cccccc", otro),
    ):
        (tmp_path / f"{id_}.jsonl").write_text(
            json.dumps({"v": 1, "tipo": "inicio", "raiz": str(raiz)}) + "\n", "utf-8"
        )
    assert sesiones.mas_reciente(tmp_path, tmp_path).stem == "20261216-110000-bbbbbb"
    assert sesiones.mas_reciente(tmp_path / "nada", tmp_path) is None


# --- Bloqueo ---------------------------------------------------------------------------


def test_bloqueo_impide_dos_escritores_y_se_suelta(tmp_path: Path) -> None:
    ruta = tmp_path / "20261216-120000-abcdef.jsonl"
    a, b = Bloqueo(ruta), Bloqueo(ruta)
    a.tomar()
    with pytest.raises(ErrorSesion, match="en uso"):
        b.tomar()
    a.soltar()
    assert not a.ruta.exists()
    b.tomar()
    b.soltar()


def test_bloqueo_de_otro_proceso_y_huerfano(tmp_path: Path) -> None:
    ruta = tmp_path / "20261216-120000-abcdef.jsonl"
    codigo = (
        "import sys, time; from pathlib import Path; from panzuda.sesiones import Bloqueo; "
        f"b = Bloqueo(Path({str(ruta)!r})); b.tomar(); print('ok', flush=True); sys.stdin.readline()"
    )
    proc = subprocess.Popen([sys.executable, "-c", codigo], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ok"
        with pytest.raises(ErrorSesion):
            Bloqueo(ruta).tomar()
    finally:
        proc.kill()  # muere sin soltar: el .lock queda, pero el sistema libera el bloqueo
        proc.wait()
    b = Bloqueo(ruta)
    b.tomar()  # bloqueo huérfano: se toma
    b.soltar()


def test_borrar_respeta_el_bloqueo(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial([Mensaje("user", "a")])
    with pytest.raises(ErrorSesion):
        sesiones.borrar(s.id, tmp_path)
    s.cerrar()
    sesiones.borrar(s.id, tmp_path)
    assert not s.ruta.exists()
    with pytest.raises(ErrorSesion):
        sesiones.borrar(s.id, tmp_path)


# --- REPL --------------------------------------------------------------------------------


async def test_turno_persiste_y_reanudar_continua(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    p = ProveedorSimulado(
        [
            [llamada("c1", "leer_archivo", ruta="a.txt"), Uso(10, 2), Fin("tool_calls")],
            [TextoDelta("dice hola"), Uso(20, 3), Fin("stop")],
        ]
    )
    estado, _ = estado_para(tmp_path, p, tmp_path / "ses")
    await turno(estado, "lee a.txt")
    id_ = estado.sesion.id
    estado.cerrar_sesion()
    datos = sesiones.leer(sesiones.ruta_de(id_, tmp_path / "ses"))
    assert [m.rol for m in datos.historial] == ["user", "assistant", "tool", "assistant"]
    assert datos.uso == {"sim:m": [30, 5]}

    p2 = ProveedorSimulado([[TextoDelta("sigo"), Fin("stop")]])
    estado2, _ = estado_para(tmp_path, p2, tmp_path / "ses")
    estado2.reanudar(datos)
    await turno(estado2, "y ahora?")
    enviados = p2.peticiones[0][0]
    assert [m.contenido for m in enviados if m.rol == "user"] == ["lee a.txt", "y ahora?"]
    estado2.cerrar_sesion()
    assert len(sesiones.leer(datos.ruta).historial) == 6


async def test_turno_cancelado_se_persiste_paso_a_paso_y_reparado(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    p = ProveedorSimulado([[llamada("c1", "leer_archivo", ruta="a.txt"), Fin("tool_calls")], [Colgar()]])
    estado, _ = estado_para(tmp_path, p, tmp_path / "ses")
    tarea = asyncio.ensure_future(estado.conversacion.turno(p, "m", "lee", None, estado.opciones()))
    while len(p.peticiones) < 2:
        await asyncio.sleep(0.01)
    # El primer paso ya está en disco antes de cancelar (muerte del proceso a mitad de turno).
    datos = sesiones.leer(estado.sesion.ruta)
    assert [m.rol for m in datos.historial] == ["user", "assistant", "tool"]
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    estado.persistir()
    estado.cerrar_sesion()
    assert [m.rol for m in sesiones.leer(datos.ruta).historial] == ["user", "assistant", "tool"]


async def test_paso_cortado_a_mitad_se_guarda_completo_y_reparado(tmp_path: Path, monkeypatch) -> None:
    from panzuda.conversacion import Conversacion

    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    original = Conversacion._ejecutar
    colgada = asyncio.Event()

    async def ejecutar(self, ll, opciones, avisar):
        if ll.id == "c2":  # la segunda llamada del paso se queda colgada ejecutándose
            colgada.set()
            await asyncio.Event().wait()
        return await original(self, ll, opciones, avisar)

    monkeypatch.setattr(Conversacion, "_ejecutar", ejecutar)
    pasos = [
        [llamada("c1", "leer_archivo", ruta="a.txt"), llamada("c2", "leer_archivo", ruta="a.txt"), Fin("tool_calls")]
    ]
    p = ProveedorSimulado(pasos)
    estado, _ = estado_para(tmp_path, p, tmp_path / "ses")
    tarea = asyncio.ensure_future(estado.conversacion.turno(p, "m", "lee dos veces", None, estado.opciones()))
    await colgada.wait()
    assert estado.sesion is None  # el paso no ha terminado: aún no se ha escrito nada
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    estado.persistir()  # lo que hace repl.turno tras un turno cancelado
    ruta = estado.sesion.ruta
    estado.cerrar_sesion()
    crudo = [json.loads(linea) for linea in ruta.read_text(encoding="utf-8").splitlines()]
    mensajes = [m for ev in crudo if ev["tipo"] == "mensajes" for m in ev["mensajes"]]
    assert [(m["rol"], m["id_llamada"]) for m in mensajes] == [
        ("user", None),
        ("assistant", None),
        ("tool", "c1"),
        ("tool", "c2"),
    ]
    assert mensajes[2]["contenido"].startswith("a.txt") and mensajes[3]["contenido"] == "cancelado por el usuario"


def test_continuar_relee_bajo_el_bloqueo(tmp_path: Path) -> None:
    s = Sesion.crear(tmp_path, None, sin, tmp_path)
    s.guardar_historial([Mensaje("user", "a"), Mensaje("assistant", "b")])
    viejos = sesiones.leer(s.ruta)
    s.guardar_historial(
        [Mensaje("user", "a"), Mensaje("assistant", "b"), Mensaje("user", "c"), Mensaje("assistant", "d")]
    )
    s.cerrar()  # otro proceso escribió entre la lectura y el bloqueo
    s2, datos = Sesion.continuar(viejos, sin)
    assert [m.contenido for m in datos.historial] == ["a", "b", "c", "d"] and s2.persistidos == 4
    s2.cerrar()


async def test_turno_fallido_sin_pasos_no_crea_archivo(tmp_path: Path) -> None:
    from panzuda.mensajes import ErrorProveedor

    p = ProveedorSimulado([[ErrorProveedor("sin_conexion", "caído")]])
    estado, _ = estado_para(tmp_path, p, tmp_path / "ses")
    await turno(estado, "hola")
    assert estado.sesion is None or not estado.sesion.ruta.exists()
    estado.cerrar_sesion()
    assert sesiones.listar(tmp_path / "ses") == []


async def test_error_de_disco_avisa_una_vez_y_sigue(tmp_path: Path) -> None:
    bloqueo = tmp_path / "ses"
    bloqueo.write_text("no soy un directorio", encoding="utf-8")
    p = ProveedorSimulado([[TextoDelta("uno"), Fin("stop")], [TextoDelta("dos"), Fin("stop")]])
    estado, salida = estado_para(tmp_path, p, bloqueo)
    await turno(estado, "a")
    await turno(estado, "b")
    assert salida.getvalue().count("No se pudo guardar la sesión") == 1
    assert "dos" in salida.getvalue()


async def test_sin_sesion_no_escribe(tmp_path: Path) -> None:
    p = ProveedorSimulado([[TextoDelta("uno"), Fin("stop")]])
    estado, _ = estado_para(tmp_path, p, tmp_path / "ses", guardar=False)
    await turno(estado, "a")
    assert not (tmp_path / "ses").exists()


async def test_comandos_sesion(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    p = ProveedorSimulado([[TextoDelta("uno"), Fin("stop")], [TextoDelta("dos"), Fin("stop")]])
    estado, salida = estado_para(tmp_path, p, dir_ses)
    await comando(estado, "/sesion")
    assert "se guardará con el primer turno" in salida.getvalue()
    await turno(estado, "primera tarea")
    primera = estado.sesion.id
    await comando(estado, "/sesion")
    assert primera in salida.getvalue()
    await comando(estado, f"/sesion reanudar {primera}")
    assert "ya es la sesión actual" in salida.getvalue()
    await comando(estado, f"/sesion borrar {primera}")
    assert "sesión actual" in salida.getvalue() and sesiones.ruta_de(primera, dir_ses).exists()
    await comando(estado, "/sesion nueva")
    assert estado.conversacion.historial == [] and estado.sesion is None
    await asyncio.sleep(1.1)  # ids distintos (resolución de segundos)
    await turno(estado, "segunda tarea")
    await comando(estado, "/sesion lista")
    assert "primera tarea" in salida.getvalue() and "segunda tarea" in salida.getvalue()
    await comando(estado, f"/sesion reanudar {primera}")
    assert [m.contenido for m in estado.conversacion.historial][0] == "primera tarea"
    await comando(estado, "/sesion nueva")
    await comando(estado, f"/sesion borrar {primera}")
    assert not sesiones.ruta_de(primera, dir_ses).exists()
    await comando(estado, "/sesion reanudar ../../etc")
    assert "id de sesión inválido" in salida.getvalue()
    estado.cerrar_sesion()


def test_reanudar_en_uso_no_cambia_nada(tmp_path: Path) -> None:
    dir_ses = tmp_path / "ses"
    s = Sesion.crear(tmp_path, None, sin, dir_ses)
    s.guardar_historial([Mensaje("user", "a"), Mensaje("assistant", "b")])
    estado, _ = estado_para(tmp_path, ProveedorSimulado([]), dir_ses)
    estado.conversacion.historial.append(Mensaje("user", "propio"))
    with pytest.raises(ErrorSesion):
        estado.reanudar(sesiones.leer(s.ruta))
    assert estado.conversacion.historial[0].contenido == "propio"
    s.cerrar()


def test_dir_datos_respeta_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert sesiones.dir_sesiones().parent == tmp_path / "panzuda"
    assert os.path.isabs(sesiones.dir_sesiones())
