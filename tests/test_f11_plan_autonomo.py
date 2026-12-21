"""F11: modo plan y modo autónomo (docs/designs/2026-12-21-f11-plan-autonomo.md).

Los números de cada prueba son los de la spec (§3, §7, §7.1, §7.2 y §7.3).
"""

from __future__ import annotations

import asyncio
import io
import subprocess
from pathlib import Path

import pytest
from test_f4_sesiones import estado_para
from test_f10_cambios_pruebas import cmd_python
from test_f55_cli import llamada, preparar_estado, texto
from test_f101_git import (
    crear_repo,
    entorno_aislado,  # noqa: F401 - fixture autouse: HOME y git de prueba
    estado_repo,
    guion_escribe,
)

from panzuda import autonomo, cli, plan
from panzuda import repl as repl_mod
from panzuda.config import ErrorConfig, cargar
from panzuda.conversacion import ResultadoEjecucion, sistema
from panzuda.eventos import (
    AutoIniciado,
    AutoTerminado,
    CommitHecho,
    PlanPropuesto,
    PruebasTerminadas,
    TurnoCancelado,
    TurnoIniciado,
    TurnoTerminado,
)
from panzuda.herramientas import Herramienta
from panzuda.mensajes import Fin
from panzuda.no_interactivo import ejecutar
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import comando, texto_prompt, turno

TODOS = (
    TurnoIniciado,
    TurnoCancelado,
    TurnoTerminado,
    PruebasTerminadas,
    CommitHecho,
    PlanPropuesto,
    AutoIniciado,
    AutoTerminado,
)
ESCRITURA = {"editar", "escribir_archivo", "ejecutar_comando", "delegar"}


def captura(estado, tipos=TODOS) -> list:  # type: ignore[no-untyped-def]
    eventos: list = []
    estado.eventos.suscribir(lambda e: eventos.append(e) if isinstance(e, tipos) else None)
    return eventos


def ofrecidas(prov: ProveedorSimulado, peticion: int = -1) -> set[str]:
    return {h["nombre"] for h in prov.peticiones[peticion][1]}


def mensajes_usuario(prov: ProveedorSimulado, peticion: int = -1) -> list[str]:
    return [m.contenido for m in prov.peticiones[peticion][0] if m.rol == "user"]


def herramienta_falsa(nombre: str, categoria: str, origen: str) -> Herramienta:
    async def nada(_a, _c):  # type: ignore[no-untyped-def]
        return "nada"

    return Herramienta(nombre, "falsa", {"type": "object", "properties": {}}, categoria, nada, origen=origen)  # type: ignore[arg-type]


# --- Modo plan (§2.1) --------------------------------------------------------------------------------------


async def test_1_plan_no_ofrece_escritura_y_si_git(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("## Plan\n1. x")])
    estado.modo_plan = True
    await turno(estado, "planifica")
    nombres = ofrecidas(prov)
    assert not nombres & ESCRITURA
    assert {"leer_archivo", "git_diff", "git_log"} <= nombres


async def test_1b_plan_no_ofrece_mcp_ni_cli_de_ejecucion(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("plan")])
    estado.registro.agregar(herramienta_falsa("mcp_borra", "ejecucion", "mcp:srv"))
    estado.registro.agregar(herramienta_falsa("cli_escanea", "ejecucion", "cli"))
    estado.registro.agregar(herramienta_falsa("mcp_lee", "lectura", "mcp:srv"))
    estado.modo_plan = True
    await turno(estado, "planifica")
    nombres = ofrecidas(prov)
    assert "mcp_borra" not in nombres and "cli_escanea" not in nombres
    assert "mcp_lee" in nombres


async def test_1c_solo_lectura_manda_sobre_el_plan(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("plan")], permisos="solo_lectura")
    estado.modo_plan = True
    await turno(estado, "planifica")
    assert ofrecidas(prov) == {"leer_archivo", "listar", "buscar"}


async def test_2_plan_escribir_archivo_no_crea_el_archivo(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    estado.modo_plan = True
    await turno(estado, "crea a")
    assert not (estado.confinamiento.raiz / "a.txt").exists()


async def test_3_automatico_no_da_escritura_en_plan(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("plan")], permisos="automatico")
    assert estado.politica.modo == "automatico"
    await comando(estado, "/plan planifica")
    assert not ofrecidas(prov) & ESCRITURA


async def test_4_prefijo_en_el_mensaje_y_sistema_del_registro_de_plan(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("plan")])
    estado.modo_plan = True
    esperado = sistema(str(estado.confinamiento.raiz), estado.opciones(), estado.conversacion.bloque())
    await turno(estado, "planifica")
    mensajes = prov.peticiones[0][0]
    assert mensajes[0].rol == "system" and mensajes[0].contenido == esperado
    assert plan.PREFIJO_PLAN not in mensajes[0].contenido
    assert "editar" not in mensajes[0].contenido and "ejecutar_comando" not in mensajes[0].contenido
    assert mensajes_usuario(prov)[-1] == plan.entrada_plan("planifica")


async def test_5_plan_pendiente_evento_y_aviso(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, [texto("## Plan\n1. crear a")])
    estado.modo_plan = True
    eventos = captura(estado, (PlanPropuesto,))
    await turno(estado, "planifica")
    assert estado.plan_pendiente == "## Plan\n1. crear a"
    assert eventos == [PlanPropuesto(1, "## Plan\n1. crear a")]
    assert "Plan listo: /plan aprobar" in salida.getvalue()


async def test_5_turno_de_plan_que_falla_no_propone(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [])  # guion vacío: el turno falla
    estado.modo_plan = True
    estado.plan_pendiente = "anterior"
    eventos = captura(estado, (PlanPropuesto,))
    await turno(estado, "planifica")
    assert eventos == [] and estado.plan_pendiente == "anterior"


async def test_5b_las_tres_rutas_usan_el_mismo_prefijo_y_evento(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("p1"), texto("p2")])
    eventos = captura(estado, (TurnoIniciado, PlanPropuesto))
    estado.modo_plan = True
    await turno(estado, "uno")  # texto libre en modo plan
    await comando(estado, "/plan dos")
    (tmp_path / "p").mkdir()
    estado_p, _s2, _s3 = preparar_estado(tmp_path / "p", "", {"a": ProveedorSimulado([texto("p3")])})
    estado_p.modo_plan = True
    eventos_p = captura(estado_p, (TurnoIniciado, PlanPropuesto))
    assert await ejecutar(estado_p, "tres", io.StringIO()) == 0
    assert [e.entrada for e in eventos + eventos_p if isinstance(e, TurnoIniciado)] == [
        plan.entrada_plan("uno"),
        plan.entrada_plan("dos"),
        plan.entrada_plan("tres"),
    ]
    assert [e for e in eventos + eventos_p if isinstance(e, PlanPropuesto)] == [
        PlanPropuesto(1, "p1"),
        PlanPropuesto(2, "p2"),
        PlanPropuesto(1, "p3"),
    ]


async def test_6_aprobar_sale_del_modo_y_ejecuta_con_todas_las_herramientas(tmp_path: Path) -> None:
    guion = [texto("## Plan\n1. crear a.txt"), *guion_escribe("a.txt", "a\n")]
    estado, _salida, _s, prov = estado_repo(tmp_path, guion)
    await comando(estado, "/plan crea a")
    await comando(estado, "/plan aprobar")
    assert not estado.modo_plan and estado.plan_pendiente is None
    assert {"editar", "escribir_archivo", "ejecutar_comando"} <= ofrecidas(prov)
    assert (estado.confinamiento.raiz / "a.txt").read_text(encoding="utf-8") == "a\n"


async def test_6_aprobar_sin_plan_es_un_error_y_no_lanza_nada(tmp_path: Path) -> None:
    estado, salida, _s, prov = estado_repo(tmp_path, [])
    eventos = captura(estado, (TurnoIniciado,))
    await comando(estado, "/plan aprobar")
    assert "No hay ningún plan pendiente" in salida.getvalue()
    assert eventos == [] and prov.peticiones == []


async def test_7_salir_descarta_el_plan(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, [texto("plan")])
    await comando(estado, "/plan tarea")
    assert estado.modo_plan and estado.plan_pendiente == "plan"
    await comando(estado, "/plan salir")
    assert not estado.modo_plan and estado.plan_pendiente is None
    assert "Modo plan desactivado" in salida.getvalue()


async def test_7b_aprobar_lleva_el_plan_recortado(tmp_path: Path) -> None:
    largo = "P" * 9000
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto(largo), texto("hecho")])
    await comando(estado, "/plan tarea")
    await comando(estado, "/plan aprobar")
    enviado = mensajes_usuario(prov)[-1]
    assert enviado.startswith("Ejecuta este plan aprobado; si algo ha cambiado, adáptalo y dilo:\n\n")
    assert "PPPP" in enviado and len(enviado) < 8200


async def test_7b_sesion_nueva_y_reanudar_reinician_el_plan(tmp_path: Path) -> None:
    prov = ProveedorSimulado([texto("uno"), texto("dos")])
    estado, _salida = estado_para(tmp_path / "proy", prov, tmp_path / "ses")
    await turno(estado, "a")
    primera = estado.sesion.id  # type: ignore[union-attr]
    estado.modo_plan, estado.plan_pendiente = True, "x"
    await comando(estado, "/sesion nueva")
    assert not estado.modo_plan and estado.plan_pendiente is None
    await turno(estado, "b")
    estado.modo_plan, estado.plan_pendiente = True, "y"
    await comando(estado, f"/sesion reanudar {primera}")
    assert [m.contenido for m in estado.conversacion.historial if m.rol == "user"] == ["a"]
    assert not estado.modo_plan and estado.plan_pendiente is None


async def test_8_plan_con_tarea_activa_el_modo_y_lanza_el_turno(tmp_path: Path) -> None:
    estado, _salida, _s, prov = estado_repo(tmp_path, [texto("plan")])
    await comando(estado, "/plan revisa el módulo")
    assert estado.modo_plan
    assert mensajes_usuario(prov)[-1] == plan.entrada_plan("revisa el módulo")


async def test_9_turno_de_plan_no_dispara_pruebas_ni_commit(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"), respuestas=("n",))
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, "/pruebas auto 2")
    await comando(estado, "/git auto on")
    eventos = captura(estado, (PruebasTerminadas, CommitHecho))
    await comando(estado, "/plan crea a")
    assert eventos == []


async def test_9b_comandos_del_usuario_en_modo_plan(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    estado, salida, _s, _p = estado_repo(tmp_path, [])
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    estado.modo_plan = True
    await comando(estado, "/pruebas correr")
    assert "El modo plan no ejecuta comandos: apruébalo con /plan aprobar o sal con /plan salir." in salida.getvalue()
    await comando(estado, "/git")
    assert "main" in salida.getvalue()


async def test_10_y_30_no_interactivo_plan_por_stdout_sin_escritura(tmp_path: Path) -> None:
    crear_repo(tmp_path / "proy")
    prov = ProveedorSimulado([texto("## Plan\n1. x")])
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": prov}, permisos="automatico")
    estado.modo_plan = True
    salida = io.StringIO()
    assert await ejecutar(estado, "planifica", salida) == 0
    assert salida.getvalue() == "## Plan\n1. x\n"
    assert not ofrecidas(prov) & ESCRITURA


def test_10_cli_plan_activa_el_modo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from panzuda import no_interactivo

    vistos: list[bool] = []
    monkeypatch.setattr(
        no_interactivo, "ejecutar_sincrono", lambda estado, _t, _to: vistos.append(estado.modo_plan) or 0
    )
    ruta = tmp_path / "config.toml"
    ruta.write_text(
        'modelo_por_defecto = "loc:m"\n[proveedores.loc]\ntipo = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\nmodelos = ["m"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert cli.main(["--config", str(ruta), "-p", "hola", "--plan", "--sin-sesion"]) == 0
    assert vistos == [True]


def test_24_plan_sin_p_es_error_de_uso(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--plan"]) == 2
    assert "--plan solo funciona con -p" in capsys.readouterr().err


async def test_25_prompt_muestra_plan(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [])
    assert texto_prompt(estado) == f"[{estado.etiqueta}] > "
    estado.modo_plan = True
    assert texto_prompt(estado) == f"[plan] [{estado.etiqueta}] > "


async def test_26_aprobar_en_solo_lectura_avisa_y_sigue_sin_escritura(tmp_path: Path) -> None:
    estado, salida, _s, prov = estado_repo(tmp_path, [texto("plan"), texto("hecho")], permisos="solo_lectura")
    await comando(estado, "/plan tarea")
    await comando(estado, "/plan aprobar")
    assert "solo_lectura" in salida.getvalue() and "no podrá escribir" in salida.getvalue()
    assert len(prov.peticiones) == 2
    assert ofrecidas(prov) == {"leer_archivo", "listar", "buscar"}


async def test_27_tools_muestra_modo_plan(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, [])
    await comando(estado, "/tools")
    assert "modo plan" not in salida.getvalue()
    estado.modo_plan = True
    await comando(estado, "/tools")
    assert "modo plan" in salida.getvalue()


async def test_29_plan_sin_argumentos_con_el_modo_activo(tmp_path: Path) -> None:
    estado, salida, _s, prov = estado_repo(tmp_path, [])
    await comando(estado, "/plan")
    assert estado.modo_plan and "Modo plan activado" in salida.getvalue()
    estado.plan_pendiente = "pendiente"
    await comando(estado, "/plan")
    assert estado.modo_plan and estado.plan_pendiente == "pendiente"
    assert "Hay un plan pendiente" in salida.getvalue()
    assert prov.peticiones == []


# --- Cancelación (§7.1 R2-M1, §7.2, §7.3) ----------------------------------------------------------------


async def _cancelado(aw):  # type: ignore[no-untyped-def]
    aw.close()
    return None, True


async def test_16f_turno_cancelado_emite_cancelado_antes_de_terminado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    monkeypatch.setattr(repl_mod, "ejecutar_cancelable", _cancelado)
    eventos = captura(estado)
    await turno(estado, "hola")
    assert eventos == [TurnoIniciado(1, "hola", "repl"), TurnoCancelado(1), TurnoTerminado(1, False)]


async def test_16h_cancelled_error_dentro_de_turno(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancela(*_a):  # type: ignore[no-untyped-def]
        raise asyncio.CancelledError

    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    monkeypatch.setattr(repl_mod, "_turno", cancela)
    eventos = captura(estado)
    with pytest.raises(asyncio.CancelledError):
        await turno(estado, "hola")
    assert eventos == [TurnoIniciado(1, "hola", "repl"), TurnoCancelado(1), TurnoTerminado(1, False)]


async def test_turno_normal_no_emite_cancelado(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x"), texto("y")])
    eventos = captura(estado)
    await turno(estado, "a")
    await turno(estado, "b")
    assert not any(isinstance(e, TurnoCancelado) for e in eventos)


async def test_16b_cancelacion_dentro_del_bucle_de_pruebas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def pruebas_canceladas(_estado, *_a):  # type: ignore[no-untyped-def]
        return None, True

    estado, _salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))
    await comando(estado, "/pruebas comando x")
    await comando(estado, "/pruebas auto 1")
    monkeypatch.setattr(repl_mod, "_correr_pruebas", pruebas_canceladas)
    eventos = captura(estado)
    await comando(estado, "/auto 3 crea a")
    assert TurnoCancelado(1) in eventos
    assert eventos[-1] == AutoTerminado("cancelado", 1)


async def test_16c_timeout_de_p_no_es_cancelacion(tmp_path: Path) -> None:
    crear_repo(tmp_path / "proy")
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([[Colgar()]])})
    eventos = captura(estado)
    assert await ejecutar(estado, "tarea", io.StringIO(), timeout=0.05) != 0
    assert eventos == [TurnoIniciado(1, "tarea", "no_interactivo"), TurnoTerminado(1, False)]


async def test_16g_cancelacion_de_p_emite_cancelado(tmp_path: Path) -> None:
    crear_repo(tmp_path / "proy")
    estado, _salida, _s = preparar_estado(tmp_path, "", {"a": ProveedorSimulado([[Colgar()]])})
    eventos = captura(estado)
    tarea = asyncio.ensure_future(ejecutar(estado, "tarea", io.StringIO()))
    for _ in range(50):
        await asyncio.sleep(0)
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert eventos == [TurnoIniciado(1, "tarea", "no_interactivo"), TurnoCancelado(1), TurnoTerminado(1, False)]


# --- Modo autónomo (§2.3, §7.2) ---------------------------------------------------------------------------


def con_marcador(final: str = "OBJETIVO CUMPLIDO") -> list:
    return [texto(f"hecho\n{final}")]


@pytest.mark.parametrize(
    "final",
    [
        "OBJETIVO CUMPLIDO",
        "**OBJETIVO CUMPLIDO**",
        "OBJETIVO CUMPLIDO.",
        "   OBJETIVO CUMPLIDO  \n\n",
        "OBJETIVO CUMPLIDO\n```",
    ],
)
async def test_11_marcador_valido(tmp_path: Path, final: str) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, con_marcador(final))
    eventos = captura(estado, (AutoIniciado, AutoTerminado))
    await comando(estado, "/auto 5 terminar")
    assert eventos == [AutoIniciado("terminar", 5, 60), AutoTerminado("cumplido", 1)]
    assert "objetivo cumplido" in salida.getvalue()


@pytest.mark.parametrize("final", ["objetivo cumplido", "OBJETIVO CUMPLIDO\ny algo más", "Objetivo Cumplido"])
async def test_11_marcador_invalido(tmp_path: Path, final: str) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, con_marcador(final))
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 1 terminar")
    assert eventos == [AutoTerminado("limite_turnos", 1)]


def test_11_marcador_solo_mira_los_ultimos_200_caracteres() -> None:
    assert autonomo.tiene_marcador("x" * 10_000 + "\nOBJETIVO CUMPLIDO")
    assert not autonomo.tiene_marcador("OBJETIVO CUMPLIDO\n" + " " * 300 + "fin")
    assert not autonomo.tiene_marcador("")


def _falla_n_veces(dir_: Path, n: int) -> Path:
    """Script de pruebas que falla las ``n`` primeras ejecuciones y después pasa."""
    contador = dir_ / "c.n"
    script = dir_ / "t.py"
    script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(contador)!r})\n"
        "v = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(v))\n"
        f"sys.exit(1 if v <= {n} else 0)\n",
        encoding="utf-8",
    )
    return script


async def _con_pruebas(estado, script: Path, rondas: int = 1) -> None:  # type: ignore[no-untyped-def]
    await comando(estado, f"/pruebas comando {cmd_python(script)}")
    await comando(estado, f"/pruebas auto {rondas}")


async def test_11b_marcador_con_pruebas_fallando_sigue_con_prompt_de_pruebas(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("a.txt", "b\n", final="OBJETIVO CUMPLIDO") + [texto("sigo")]
    estado, _salida, _s, prov = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, _falla_n_veces(tmp_path, 99))
    eventos = captura(estado, (TurnoIniciado, AutoTerminado))
    await comando(estado, "/auto 2 arregla")
    assert eventos[1].entrada == autonomo.PROMPT_AUTO_PRUEBAS
    assert eventos[-1] == AutoTerminado("limite_turnos", 2)
    assert mensajes_usuario(prov)[-1] == autonomo.PROMPT_AUTO_PRUEBAS


async def test_11c_y_13b_fallo_anterior_invalida_un_marcador_sin_cambios(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("a.txt", "b\n") + con_marcador()
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, _falla_n_veces(tmp_path, 99))
    eventos = captura(estado, (PruebasTerminadas, AutoTerminado))
    await comando(estado, "/auto 2 arregla")
    assert eventos == [PruebasTerminadas("fallan", 1), AutoTerminado("limite_turnos", 2)]


async def test_11d_pruebas_no_ejecutables_con_marcador_es_sin_verificar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sin_codigo(_estado, *_a):  # type: ignore[no-untyped-def]
        return ResultadoEjecucion(True, None, "no se encontró el programa"), False

    estado, salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n", final="OBJETIVO CUMPLIDO"))
    await _con_pruebas(estado, tmp_path / "x.py")
    monkeypatch.setattr(repl_mod, "_correr_pruebas", sin_codigo)
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 5 crea a")
    assert eventos == [AutoTerminado("sin_verificar", 1)]
    assert "el bucle de pruebas se detuvo sin confirmar que pasan" in salida.getvalue()


async def test_11e_marcador_en_la_ronda_de_correccion_cuenta(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("a.txt", "b\n", final="OBJETIVO CUMPLIDO")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, _falla_n_veces(tmp_path, 1))
    eventos = captura(estado, (PruebasTerminadas, AutoTerminado))
    await comando(estado, "/auto 5 arregla")
    assert eventos == [PruebasTerminadas("pasan", 1), AutoTerminado("cumplido", 1)]


async def test_11f_marcador_solo_en_el_primer_subturno_no_cuenta(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n", final="OBJETIVO CUMPLIDO") + guion_escribe("a.txt", "b\n")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, _falla_n_veces(tmp_path, 1))
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 1 arregla")
    assert eventos == [AutoTerminado("limite_turnos", 1)]


async def test_11g_fallo_y_correccion_sin_cambios_con_marcador_es_sin_verificar(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + con_marcador()
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, _falla_n_veces(tmp_path, 99))
    eventos = captura(estado, (PruebasTerminadas, AutoTerminado))
    await comando(estado, "/auto 5 arregla")
    assert eventos == [PruebasTerminadas("paradas", 1), AutoTerminado("sin_verificar", 1)]


async def test_12_sin_avances_tras_dos_turnos_sin_cambios(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + [texto("nada"), texto("nada")]
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 10 algo")
    assert eventos == [AutoTerminado("sin_avances", 3)]


async def test_12_un_turno_con_cambios_reinicia_la_cuenta(tmp_path: Path) -> None:
    guion = [texto("nada"), *guion_escribe("a.txt", "a\n"), texto("nada"), texto("nada")]
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 10 algo")
    assert eventos == [AutoTerminado("sin_avances", 4)]


def _escrituras(n: int) -> list:
    return [paso for i in range(n) for paso in guion_escribe(f"f{i}.txt", f"{i}\n")]


async def test_13_limite_de_turnos(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, _escrituras(3))
    eventos = captura(estado, (TurnoIniciado, AutoTerminado))
    await comando(estado, "/auto 2 algo")
    assert eventos[-1] == AutoTerminado("limite_turnos", 2)
    assert [e.entrada for e in eventos if isinstance(e, TurnoIniciado)] == [
        autonomo.PROMPT_AUTO_INICIO.format(objetivo="algo"),
        autonomo.PROMPT_AUTO_SEGUIR,
    ]


async def test_14_limite_de_tiempo(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, _escrituras(3))
    tiempos = iter([0.0, 100.0, 3600.0, 3600.0])  # inicio, tras el turno 1, tras el 2 y el resumen
    estado.reloj = lambda: next(tiempos)  # type: ignore[method-assign]
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 10 algo")
    assert eventos == [AutoTerminado("limite_tiempo", 2)]


async def test_15_fallo_del_proveedor(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, guion_escribe("a.txt", "a\n"))  # el 2.º turno agota el guion
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 5 algo")
    assert eventos == [AutoTerminado("fallo", 2)]
    assert "el turno no terminó bien" in salida.getvalue()


async def test_16_y_16e_ctrl_c_en_un_turno_autonomo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("x")])
    monkeypatch.setattr(repl_mod, "ejecutar_cancelable", _cancelado)
    eventos = captura(estado)
    await comando(estado, "/auto 5 algo")
    assert eventos[1:] == [
        TurnoIniciado(1, autonomo.PROMPT_AUTO_INICIO.format(objetivo="algo"), "repl"),
        TurnoCancelado(1),
        TurnoTerminado(1, False),
        AutoTerminado("cancelado", 1),
    ]


async def test_16i_cancelacion_entre_turnos(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, _escrituras(3))
    llamadas = iter([0.0])

    def reloj() -> float:
        try:
            return next(llamadas)
        except StopIteration:
            raise asyncio.CancelledError from None

    estado.reloj = reloj  # type: ignore[method-assign]
    eventos = captura(estado, (AutoTerminado,))
    with pytest.raises(asyncio.CancelledError):
        await comando(estado, "/auto 5 algo")
    assert eventos == [AutoTerminado("cancelado", 1)]


@pytest.mark.parametrize("excepcion", [RuntimeError, ValueError])
async def test_16d_y_17_excepcion_en_el_bucle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, excepcion: type[Exception]
) -> None:
    async def roto(*_a, **_k):  # type: ignore[no-untyped-def]
        raise excepcion("x")

    estado, _salida, _s, _p = estado_repo(tmp_path, [])
    monkeypatch.setattr(repl_mod, "turno", roto)
    eventos = captura(estado, (AutoTerminado,))
    with pytest.raises(excepcion):
        await comando(estado, "/auto 5 algo")
    assert eventos == [AutoTerminado("fallo", 0)]


async def test_auto_desuscribe_su_oyente(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, con_marcador())
    antes = len(estado.eventos._suscriptores)
    await comando(estado, "/auto 5 algo")
    assert len(estado.eventos._suscriptores) == antes


@pytest.mark.parametrize(
    ("permisos", "plan_activo", "con_modelo", "mensaje"),
    [
        ("solo_lectura", False, True, "solo_lectura"),
        ("automatico", True, False, "Sal del modo plan o aprueba el plan antes"),
        ("automatico", False, False, "No hay modelo activo"),
    ],
)
async def test_18_precondiciones(
    tmp_path: Path, permisos: str, plan_activo: bool, con_modelo: bool, mensaje: str
) -> None:
    estado, salida, _s, prov = estado_repo(tmp_path, [], permisos=permisos)
    estado.modo_plan = plan_activo
    if not con_modelo and not plan_activo:
        estado.perfil = estado.modelo = None
    eventos = captura(estado)
    await comando(estado, "/auto 5 algo")
    assert eventos == [] and prov.peticiones == []
    assert mensaje in salida.getvalue()


async def test_19_avisa_en_preguntar(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, con_marcador(), permisos="preguntar")
    await comando(estado, "/auto 5 algo")
    assert "Modo preguntar: te pediré permiso en cada escritura o comando" in salida.getvalue()
    assert estado.politica.modo == "preguntar"


@pytest.mark.parametrize(
    ("resto", "esperado"),
    [
        ("3 x", (3, "x")),
        ("50 x y", (50, "x y")),
        ("0 x", (10, "0 x")),
        ("51 x", (10, "51 x")),
        ("2026 objetivo", (10, "2026 objetivo")),
        ("x", (10, "x")),
        ("٣ x", (10, "٣ x")),
        ("", (10, "")),
        ("4", (4, "")),
    ],
)
def test_20_analisis_de_n(resto: str, esperado: tuple[int, str]) -> None:
    assert autonomo.analizar(resto, 10) == esperado


async def test_20_auto_3_da_tres_turnos_como_maximo(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, _escrituras(4))
    eventos = captura(estado, (AutoTerminado,))
    await comando(estado, "/auto 3 algo")
    assert eventos == [AutoTerminado("limite_turnos", 3)]


async def test_29_auto_sin_objetivo_muestra_el_uso(tmp_path: Path) -> None:
    estado, salida, _s, prov = estado_repo(tmp_path, [])
    eventos = captura(estado)
    await comando(estado, "/auto")
    await comando(estado, "/auto 4")
    assert salida.getvalue().count("Uso: /auto [N] <objetivo>") == 2
    assert eventos == [] and prov.peticiones == []


@pytest.mark.parametrize(
    "linea",
    [
        "autonomo_max_turnos = 0",
        "autonomo_max_turnos = 51",
        "autonomo_max_turnos = true",
        'autonomo_max_turnos = "5"',
        "autonomo_max_minutos = 0",
        "autonomo_max_minutos = 1441",
        "autonomo_max_minutos = 2.5",
    ],
)
def test_21_config_fuera_de_rango(tmp_path: Path, linea: str) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(linea + "\n", encoding="utf-8")
    with pytest.raises(ErrorConfig, match="autonomo_max"):
        cargar(ruta)


def test_21_config_valida(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text("autonomo_max_turnos = 50\nautonomo_max_minutos = 1440\n", encoding="utf-8")
    config = cargar(ruta)
    assert (config.autonomo_max_turnos, config.autonomo_max_minutos) == (50, 1440)


async def test_21_la_config_fija_los_limites(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, _escrituras(3))
    estado.config.autonomo_max_turnos, estado.config.autonomo_max_minutos = 2, 7
    eventos = captura(estado, (AutoIniciado, AutoTerminado))
    await comando(estado, "/auto algo")
    assert eventos == [AutoIniciado("algo", 2, 7), AutoTerminado("limite_turnos", 2)]


async def test_22_cada_turno_autonomo_corre_las_pruebas(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("pass\n", encoding="utf-8")
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("b.txt", "b\n", final="OBJETIVO CUMPLIDO")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion)
    await _con_pruebas(estado, script)
    eventos = captura(estado, (PruebasTerminadas, AutoTerminado))
    await comando(estado, "/auto 5 algo")
    assert eventos == [PruebasTerminadas("pasan", 0), PruebasTerminadas("pasan", 0), AutoTerminado("cumplido", 2)]


async def test_23_resumen_cuenta_los_archivos_de_todos_los_turnos(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n") + guion_escribe("b.txt", "b\n", final="OBJETIVO CUMPLIDO")
    estado, salida, _s, _p = estado_repo(tmp_path, guion)
    await comando(estado, "/auto 5 algo")
    assert "2 turno(s)" in salida.getvalue() and "al menos 2 archivo(s)" in salida.getvalue()


def _ultimo_mensaje(raiz: Path) -> str:
    return subprocess.run(
        ["git", "log", "-1", "--format=%s"], cwd=raiz, capture_output=True, text=True, check=True
    ).stdout.strip()


async def test_23b_mensaje_del_auto_commit(tmp_path: Path) -> None:
    guion = guion_escribe("a.txt", "a\n", final="OBJETIVO CUMPLIDO")
    estado, _salida, _s, _p = estado_repo(tmp_path, guion, respuestas=("n",))
    await comando(estado, "/git auto on")
    await comando(estado, "/auto 5 crear el archivo a")
    assert _ultimo_mensaje(estado.confinamiento.raiz) == "panzuda: crear el archivo a"


async def test_23b_mensaje_del_auto_commit_al_aprobar_un_plan(tmp_path: Path) -> None:
    guion = [texto("## Plan\n1. a"), *guion_escribe("a.txt", "a\n")]
    estado, _salida, _s, _p = estado_repo(tmp_path, guion, respuestas=("n",))
    await comando(estado, "/git auto on")
    await comando(estado, "/plan crea a")
    await comando(estado, "/plan aprobar")
    assert _ultimo_mensaje(estado.confinamiento.raiz) == "panzuda: plan aprobado"


async def test_28_origen_de_los_turnos(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [*con_marcador(), texto("plan")])
    eventos = captura(estado, (TurnoIniciado,))
    await comando(estado, "/auto 5 algo")
    await comando(estado, "/plan tarea")
    (tmp_path / "p").mkdir()
    estado_p, _s2, _s3 = preparar_estado(tmp_path / "p", "", {"a": ProveedorSimulado([texto("p")])})
    estado_p.modo_plan = True
    eventos_p = captura(estado_p, (TurnoIniciado,))
    await ejecutar(estado_p, "tarea", io.StringIO())
    assert [e.origen for e in eventos] == ["repl", "repl"]
    assert [e.origen for e in eventos_p] == ["no_interactivo"]


_ = (llamada, Fin)


# --- Revisión de la diff (§9) ------------------------------------------------------------------------------


async def test_9_m1_plan_con_el_modo_activo_muestra_el_plan_redactado_y_sin_markup(tmp_path: Path) -> None:
    estado, salida, _s, _p = estado_repo(tmp_path, [])
    estado.redactor.registrar("SECRETO-XYZ")
    estado.modo_plan, estado.plan_pendiente = True, "1. usar SECRETO-XYZ [bold]negrita[/bold]"
    await comando(estado, "/plan")
    assert "[bold]negrita[/bold]" in salida.getvalue()
    assert "SECRETO-XYZ" not in salida.getvalue()


async def test_9_m2_aprobar_conserva_el_plan_si_el_turno_no_termina_bien(tmp_path: Path) -> None:
    estado, _salida, _s, _p = estado_repo(tmp_path, [texto("## Plan\n1. a")])  # la aprobación agota el guion
    await comando(estado, "/plan tarea")
    await comando(estado, "/plan aprobar")
    assert not estado.modo_plan and estado.plan_pendiente == "## Plan\n1. a"
