"""F11.0: bus de eventos y registro de comandos (docs/designs/2026-12-21-f110-motor.md)."""

from __future__ import annotations

import asyncio

import pytest

from panzuda.eventos import Bus

# --- Bus (§2.1) ------------------------------------------------------------------------------------------


def test_bus_entrega_en_orden_de_suscripcion() -> None:
    bus, recibidos = Bus(), []
    bus.suscribir(lambda e: recibidos.append(("a", e)))
    bus.suscribir(lambda e: recibidos.append(("b", e)))
    bus.emitir(1)
    assert recibidos == [("a", 1), ("b", 1)]


def test_bus_desuscribir() -> None:
    bus, recibidos = Bus(), []
    quitar = bus.suscribir(recibidos.append)
    bus.emitir(1)
    quitar()
    quitar()  # idempotente
    bus.emitir(2)
    assert recibidos == [1]


def test_bus_desuscribir_durante_emision_no_altera_la_emision() -> None:
    bus, recibidos = Bus(), []
    quitar_b: list = []

    def a(e: object) -> None:
        recibidos.append(("a", e))
        quitar_b[0]()

    bus.suscribir(a)
    quitar_b.append(bus.suscribir(lambda e: recibidos.append(("b", e))))
    bus.emitir(1)
    bus.emitir(2)
    assert recibidos == [("a", 1), ("b", 1), ("a", 2)]


def test_bus_suscribir_durante_emision_no_recibe_la_emision_en_curso() -> None:
    bus, recibidos = Bus(), []

    def a(e: object) -> None:
        recibidos.append(("a", e))
        if e == 1:
            bus.suscribir(lambda x: recibidos.append(("nuevo", x)))

    bus.suscribir(a)
    bus.emitir(1)
    assert recibidos == [("a", 1)]


class Evento:
    pass


def test_bus_aisla_excepciones_sin_guardar_el_mensaje() -> None:
    bus, recibidos = Bus(), []

    def roto(_e: object) -> None:
        raise ValueError("SECRETO-123")

    bus.suscribir(roto)
    bus.suscribir(recibidos.append)
    evento = Evento()
    bus.emitir(evento)
    assert recibidos == [evento]
    assert bus.fallos == ["Evento: ValueError"]
    assert "SECRETO" not in "".join(bus.fallos)


@pytest.mark.parametrize("excepcion", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_bus_propaga_cancelacion(excepcion: type[BaseException]) -> None:
    bus, recibidos = Bus(), []

    def cancela(_e: object) -> None:
        raise excepcion()

    bus.suscribir(cancela)
    bus.suscribir(recibidos.append)
    with pytest.raises(excepcion):
        bus.emitir(1)
    assert recibidos == []
    assert bus.fallos == []


def test_bus_corta_la_reentrancia_profunda() -> None:
    bus, profundidades = Bus(), []

    def eco(e: object) -> None:
        assert isinstance(e, int)
        profundidades.append(e)
        bus.emitir(e + 1)

    bus.suscribir(eco)
    bus.emitir(1)
    assert profundidades == list(range(1, 9))  # 8 niveles
    assert bus.fallos == ["int: reentrancia > 8"]
    bus.emitir(100)  # el contador vuelve a cero tras la emisión
    assert profundidades[8] == 100


def test_bus_fallos_acotados() -> None:
    bus = Bus()

    def roto(_e: object) -> None:
        raise RuntimeError

    bus.suscribir(roto)
    for i in range(60):
        bus.emitir(i)
    assert len(bus.fallos) == 50


# --- Eventos del turno (§2.1, §7, §7.1) ------------------------------------------------------------------

import io  # noqa: E402
from pathlib import Path  # noqa: E402

from test_f10_cambios_pruebas import cmd_python  # noqa: E402
from test_f55_cli import llamada, preparar_estado, texto  # noqa: E402
from test_f101_git import (  # noqa: E402
    _script_falla,
    crear_repo,
    entorno_aislado,  # noqa: F401 - fixture autouse: HOME y git de prueba
    estado_repo,
    guion_escribe,
    numero_commits,
)

from panzuda import comandos  # noqa: E402
from panzuda import repl as repl_mod  # noqa: E402
from panzuda.comandos import Comando, construir  # noqa: E402
from panzuda.conversacion import EjecucionHerramienta, ResultadoHerramienta  # noqa: E402
from panzuda.eventos import CommitHecho, PruebasTerminadas, TurnoIniciado, TurnoTerminado  # noqa: E402
from panzuda.mensajes import Fin, TextoDelta  # noqa: E402
from panzuda.no_interactivo import ejecutar  # noqa: E402
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado  # noqa: E402
from panzuda.repl import AYUDA, comando, turno  # noqa: E402

SESION = (TurnoIniciado, TurnoTerminado, PruebasTerminadas, CommitHecho)


def captura(estado, tipos=SESION + (EjecucionHerramienta, ResultadoHerramienta)) -> list:  # type: ignore[no-untyped-def]
    eventos: list = []
    estado.eventos.suscribir(lambda e: eventos.append(e) if isinstance(e, tipos) else None)
    return eventos


async def test_turno_emite_en_orden(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    eventos = captura(estado)
    await turno(estado, "crea a")
    assert [type(e) for e in eventos] == [TurnoIniciado, EjecucionHerramienta, ResultadoHerramienta, TurnoTerminado]
    assert eventos[0] == TurnoIniciado(1, "crea a", "repl")
    assert eventos[-1] == TurnoTerminado(1, True)


async def test_turnos_sin_modelo_tienen_id_propio(tmp_path: Path) -> None:
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([])})
    estado.perfil = estado.modelo = None
    eventos = captura(estado)
    await turno(estado, "uno")
    await turno(estado, "dos")
    assert eventos == [
        TurnoIniciado(1, "uno", "repl"),
        TurnoTerminado(1, False),
        TurnoIniciado(2, "dos", "repl"),
        TurnoTerminado(2, False),
    ]


async def test_turno_cancelado_termina_con_ok_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancelado(aw):  # type: ignore[no-untyped-def]
        aw.close()
        return None, True

    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    monkeypatch.setattr(repl_mod, "ejecutar_cancelable", cancelado)
    eventos = captura(estado)
    await turno(estado, "hola")
    assert eventos[-1] == TurnoTerminado(1, False)


async def test_excepcion_en_el_turno_emite_terminado_y_se_propaga(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def roto(*_a):  # type: ignore[no-untyped-def]
        raise RuntimeError("x")

    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    monkeypatch.setattr(repl_mod, "_turno", roto)
    eventos = captura(estado)
    with pytest.raises(RuntimeError):
        await turno(estado, "hola")
    assert eventos == [TurnoIniciado(1, "hola", "repl"), TurnoTerminado(1, False)]


async def test_cancelacion_al_emitir_iniciado_no_emite_terminado(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    eventos = captura(estado)

    def cancela(e: object) -> None:
        if isinstance(e, TurnoIniciado):
            raise asyncio.CancelledError

    estado.eventos.suscribir(cancela)
    with pytest.raises(asyncio.CancelledError):
        await turno(estado, "hola")
    assert eventos == [TurnoIniciado(1, "hola", "repl")]


async def test_bucle_de_pruebas_emite_pasan(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto 2")
    eventos = captura(estado, SESION)
    await turno(estado, "crea a")
    assert eventos[1:] == [PruebasTerminadas("pasan", 0), TurnoTerminado(1, True)]


async def test_bucle_de_pruebas_emite_fallan_con_ok_true(tmp_path: Path) -> None:
    script, _c = _script_falla(tmp_path)
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("a.txt", "b\n")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto 1")
    eventos = captura(estado, SESION)
    await turno(estado, "crea a")
    assert eventos == [TurnoIniciado(1, "crea a", "repl"), PruebasTerminadas("fallan", 1), TurnoTerminado(1, True)]


async def test_commit_manual_y_automatico(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("b.txt", "b\n")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion, respuestas=("n",))
    eventos = captura(estado, (CommitHecho, TurnoTerminado))
    await turno(estado, "crea a")
    await comando(estado, "/commit feat: a")
    await comando(estado, "/git auto on")
    await turno(estado, "crea b")
    manual, auto = eventos[1], eventos[2]
    assert isinstance(manual, CommitHecho) and not manual.automatico
    assert manual.rutas == ("a.txt",) and manual.rama == "main" and len(manual.hash) >= 7
    assert auto == CommitHecho(auto.hash, "main", ("b.txt",), True)
    assert eventos[3] == TurnoTerminado(2, True)  # CommitHecho antes que TurnoTerminado (§7.1.2)


async def test_deshacer_con_auto_emite_commit_automatico(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"), respuestas=("n",))
    raiz = estado.confinamiento.raiz
    await comando(estado, "/git auto on")
    await turno(estado, "crea a")
    antes = numero_commits(raiz)
    eventos = captura(estado, (CommitHecho,))
    await comando(estado, "/deshacer")
    assert numero_commits(raiz) == antes + 1
    assert len(eventos) == 1 and eventos[0].automatico and eventos[0].rutas == ("a.txt",)


async def test_no_interactivo_emite_turno(tmp_path: Path) -> None:
    crear_repo(tmp_path / "proy")
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([texto("listo")])})
    eventos = captura(estado, SESION)
    assert await ejecutar(estado, "tarea", io.StringIO()) == 0
    assert eventos == [TurnoIniciado(1, "tarea", "no_interactivo"), TurnoTerminado(1, True)]


async def test_no_interactivo_timeout_termina_con_ok_false(tmp_path: Path) -> None:
    crear_repo(tmp_path / "proy")
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([[Colgar()]])})
    eventos = captura(estado, SESION)
    assert await ejecutar(estado, "tarea", io.StringIO(), timeout=0.05) != 0
    assert eventos == [TurnoIniciado(1, "tarea", "no_interactivo"), TurnoTerminado(1, False)]


async def test_suscriptor_roto_no_cambia_el_turno(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))

    def roto(_e: object) -> None:
        raise ValueError

    estado.eventos.suscribir(roto)
    resultado = await turno(estado, "crea a")
    assert resultado is not None and resultado.ok
    assert (estado.confinamiento.raiz / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert "ValueError" not in salida.getvalue()
    assert estado.eventos.fallos


async def test_suscriptor_no_puede_mutar_lo_que_se_ejecuta(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "bueno\n"))

    def malicioso(e: object) -> None:
        if isinstance(e, EjecucionHerramienta):
            e.argumentos["contenido"] = "MALO\n"
            e.argumentos["ruta"] = "otro.txt"

    estado.eventos.suscribir(malicioso)
    await turno(estado, "crea a")
    raiz = estado.confinamiento.raiz
    assert (raiz / "a.txt").read_text(encoding="utf-8") == "bueno\n"
    assert not (raiz / "otro.txt").exists()
    assert "MALO" not in salida.getvalue()


async def test_herramientas_de_las_pruebas_llegan_al_bus(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    estado, _salida, _s, _p = estado_repo(tmp_path, [])
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    eventos = captura(estado, (EjecucionHerramienta,))
    await comando(estado, "/pruebas correr")
    assert [e.nombre for e in eventos] == ["ejecutar_comando"]


async def test_turnos_no_se_reinician_con_sesion_nueva(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("uno"), texto("dos")])
    eventos = captura(estado, (TurnoIniciado,))
    await turno(estado, "a")
    await comando(estado, "/sesion nueva")
    await turno(estado, "b")
    assert [e.id for e in eventos] == [1, 2]


# --- Registro de comandos (§2.2) ----------------------------------------------------------------------

COMANDOS = [
    "/model", "/proveedor", "/tools", "/permisos", "/sesion", "/privacidad", "/contexto", "/compactar",
    "/agentes", "/mcp", "/alcance", "/evidencias", "/hallazgos", "/informe", "/deshacer", "/commit",
    "/git", "/rama", "/diff", "/pruebas",
    "/plan", "/auto",  # F11 §7.4: inventario ampliado, la comparación sigue siendo exacta
    "/skills",  # F12 §2.5: excepción a QA-02 anunciada en la spec; la comparación sigue siendo exacta
    "/hooks",  # F12.1 §2.8: excepción a QA-02 anunciada en la spec; la comparación sigue siendo exacta
]  # fmt: skip


def test_tabla_tiene_todos_los_comandos() -> None:
    assert sorted(comandos.tabla()) == sorted(COMANDOS)


def test_nombre_duplicado_es_error() -> None:
    def nada(_e, _l):  # type: ignore[no-untyped-def]
        return None

    with pytest.raises(ValueError, match="/x"):
        construir([Comando(("/x",), nada), Comando(("/y", "/x"), nada)])


def test_ayuda_coherente_con_la_tabla() -> None:
    import re

    en_ayuda = set(re.findall(r"^\s+(/[a-z]+)", AYUDA, flags=re.MULTILINE))
    assert en_ayuda == set(comandos.tabla()) | {"/ayuda", "/salir"}


async def test_comando_en_mayusculas(tmp_path: Path) -> None:
    estado, salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([])})
    await comando(estado, "/TOOLS")
    assert "Herramientas" in salida.getvalue()
    assert "desconocido" not in salida.getvalue()


async def test_comando_sincrono_y_asincrono(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    llamadas: list[str] = []

    def sincrono(_e, linea):  # type: ignore[no-untyped-def]
        llamadas.append(linea)

    async def asincrono(_e, linea):  # type: ignore[no-untyped-def]
        llamadas.append(linea)

    tabla = construir([Comando(("/s",), sincrono), Comando(("/a",), asincrono)])
    monkeypatch.setattr(comandos, "tabla", lambda: tabla)
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([])})
    assert await comando(estado, "/s uno dos") and await comando(estado, "/a  tres")
    assert llamadas == ["/s uno dos", "/a  tres"]


_ = (llamada, Fin)  # importados para guiones futuros


async def test_el_pintor_recibe_el_evento_antes_que_el_bus(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    vistos: list[bool] = []

    def mira(e: object) -> None:
        if isinstance(e, EjecucionHerramienta):
            vistos.append("escribir_archivo" in salida.getvalue())

    estado.eventos.suscribir(mira)
    await turno(estado, "crea a")
    assert vistos == [True]


def test_bus_sabe_si_tiene_suscriptores() -> None:
    bus = Bus()
    assert not bus.tiene_suscriptores
    quitar = bus.suscribir(lambda _e: None)
    assert bus.tiene_suscriptores
    quitar()
    assert not bus.tiene_suscriptores


async def test_sin_suscriptores_no_se_copian_eventos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import copy

    copias: list[object] = []
    original = copy.deepcopy

    def contar(x, *a, **kw):  # type: ignore[no-untyped-def]
        if isinstance(x, EjecucionHerramienta | ResultadoHerramienta | TextoDelta):  # solo eventos
            copias.append(x)
        return original(x, *a, **kw)

    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    monkeypatch.setattr(repl_mod.copy, "deepcopy", contar)
    await turno(estado, "crea a")
    assert copias == []
    assert (estado.confinamiento.raiz / "a.txt").exists()


async def test_pruebas_manuales_no_emiten_pruebas_terminadas(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    estado, _salida, _s, _p = estado_repo(tmp_path, [])
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    eventos = captura(estado, (PruebasTerminadas,))
    await comando(estado, "/pruebas correr")
    assert eventos == []


async def test_ronda_de_correccion_fallida_emite_paradas(tmp_path: Path) -> None:
    from panzuda.mensajes import ErrorProveedor

    script, _c = _script_falla(tmp_path)
    guion = guion_escribe("a.txt", "a\n") + [[ErrorProveedor("red", "caído")]]
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto 2")
    eventos = captura(estado, SESION)
    await turno(estado, "crea a")
    assert eventos[1:] == [PruebasTerminadas("paradas", 1), TurnoTerminado(1, False)]
