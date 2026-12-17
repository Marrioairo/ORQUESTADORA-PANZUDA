"""F5: sub-agentes con la herramienta delegar (spec F5 §4).

Las pruebas se escribieron antes que el código (TDD). Cada perfil tiene su propia instancia de
proveedor simulado: un simulado tiene un único guion.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.conversacion import EjecucionHerramienta
from panzuda.herramientas import ErrorHerramienta
from panzuda.mensajes import ErrorProveedor, Fin, LlamadaHerramienta, TextoDelta, Uso
from panzuda.proveedores.simulado import Colgar, ProveedorSimulado
from panzuda.repl import Estado, Pintor, comando, turno
from panzuda.seguridad import Redactor
from panzuda.subagentes import (
    MAX_PARALELO,
    ROLES_PREDEFINIDOS,
    EventoSubagente,
    FinSubagente,
    InicioSubagente,
    roles,
)

SIN_SALDO = ErrorProveedor("sin_saldo", "sin crédito")
LECTURA = {"leer_archivo", "listar", "buscar"}


def delegar(id_: str, rol: str, brief: str, modelo: str | None = None) -> LlamadaHerramienta:
    args = {"rol": rol, "brief": brief}
    if modelo:
        args["modelo"] = modelo
    return LlamadaHerramienta(id_, "delegar", json.dumps(args))


def bloque_json(nombre: str, argumentos: dict) -> str:
    return "```herramienta\n" + json.dumps({"nombre": nombre, "argumentos": argumentos}) + "\n```\n"


def texto(t: str, entrada: int = 0, salida: int = 0) -> list:
    eventos: list = [TextoDelta(t)]
    if entrada or salida:
        eventos.append(Uso(entrada, salida))
    return [*eventos, Fin("stop")]


def escribir(ruta: str = "a.txt") -> list:
    return [LlamadaHerramienta("w", "escribir_archivo", json.dumps({"ruta": ruta, "contenido": "x"}))]


def estado_f5(
    raiz: Path,
    proveedores: dict,
    *,
    permisos: str = "automatico",
    respaldo: list[str] | None = None,
    agentes: dict | None = None,
    denegar: list[str] | None = None,
    delegar_modelos: list[str] | None = None,
    modos: dict[str, str] | None = None,
    guardar: bool = False,
    confirmar=None,
):
    modos = modos or {}
    perfiles = {
        n: Perfil(n, "openai", base_url=f"https://{n}.example/v1", modelos=["m"], herramientas=modos.get(n, "nativo"))
        for n in proveedores
    }
    config = Config(
        ruta=raiz / "config.toml",
        perfiles=perfiles,
        permisos=permisos,
        respaldo=respaldo or [],
        agentes=agentes or {},
        denegar=denegar or [],
        delegar_modelos=delegar_modelos or [],
    )
    salida = io.StringIO()
    estado = Estado(
        config,
        Console(file=salida, width=200, color_system=None),
        fabrica=lambda perfil, *_: proveedores[perfil.nombre],
        raiz=raiz,
        confirmar=confirmar,
        guardar_sesion=guardar,
        dir_sesiones=raiz / "sesiones" if guardar else None,
    )
    estado.elegir_modelo("a:m")
    return estado, salida


def nombres_herramientas(peticion) -> set[str]:
    return {h["nombre"] for h in peticion[1]}


def resultados_tool(proveedor, peticion: int = -1) -> list[str]:
    return [m.contenido for m in proveedor.peticiones[peticion][0] if m.rol == "tool"]


def esquema_delegar(estado: Estado) -> dict:
    return estado.registro.obtener("delegar").parametros


# --- 1. Aceptación ---------------------------------------------------------------------


async def test_spec_implementacion_y_revision_con_tres_modelos(tmp_path: Path) -> None:
    a = ProveedorSimulado(
        [
            [delegar("1", "planificador", "Escribe la spec de suma")],
            [delegar("2", "trabajador", "Implementa suma en suma.py: suma(a, b) devuelve a + b")],
            [delegar("3", "revisor", "Revisa suma.py contra la spec: suma(a, b) devuelve a + b")],
            texto("hecho"),
        ]
    )
    p = ProveedorSimulado([texto("spec: suma(a, b) devuelve a + b")])
    codigo = "def suma(a, b):\n    return a + b\n"
    t = ProveedorSimulado(
        [
            [LlamadaHerramienta("w", "escribir_archivo", json.dumps({"ruta": "suma.py", "contenido": codigo}))],
            texto("implementado en suma.py"),
        ]
    )
    r = ProveedorSimulado([texto("Sin hallazgos Blocker ni Major")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "p": p, "t": t, "r": r},
        agentes={"planificador": {"modelo": "p:m"}, "trabajador": {"modelo": "t:m"}, "revisor": {"modelo": "r:m"}},
    )
    resultado = await turno(estado, "Haz la función suma con spec, implementación y revisión")
    assert resultado is not None and resultado.ok and resultado.texto == "hecho"
    assert (tmp_path / "suma.py").read_text(encoding="utf-8") == codigo
    for sub, rol, brief in (
        (p, "planificador", "spec de suma"),
        (t, "trabajador", "suma.py"),
        (r, "revisor", "Revisa"),
    ):
        mensajes = sub.peticiones[0][0]
        assert [m.rol for m in mensajes] == ["system", "user"]  # contexto limpio
        assert brief in mensajes[1].contenido
        assert ROLES_PREDEFINIDOS[rol].prompt in mensajes[0].contenido
    # El principal ve cada informe antes de escribir el brief siguiente (ciclo Spec-First/EGM).
    assert "spec: suma" in resultados_tool(a, 1)[-1]
    assert "implementado en suma.py" in resultados_tool(a, 2)[-1]
    assert "Sin hallazgos" in resultados_tool(a, 3)[-1]
    assert estado.etiqueta == "a:m"


# --- 2-4. Herramientas por rol -----------------------------------------------------------


async def test_revisor_solo_lee_y_nadie_recibe_delegar(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], [delegar("2", "trabajador", "haz")], texto("ok")])
    r = ProveedorSimulado([escribir(), texto("no pude")])
    t = ProveedorSimulado([texto("hecho")])
    estado, _ = estado_f5(
        tmp_path, {"a": a, "r": r, "t": t}, agentes={"revisor": {"modelo": "r:m"}, "trabajador": {"modelo": "t:m"}}
    )
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok
    assert nombres_herramientas(r.peticiones[0]) == LECTURA
    assert "delegar" not in nombres_herramientas(t.peticiones[0])
    assert {"escribir_archivo", "ejecutar_comando"} <= nombres_herramientas(t.peticiones[0])
    assert "desconocida" in resultados_tool(r)[0]
    assert not (tmp_path / "a.txt").exists()
    assert "delegar" in nombres_herramientas(a.peticiones[0])


async def test_en_solo_lectura_no_se_ofrece_delegar(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("ok")])
    r = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, permisos="solo_lectura", agentes={"revisor": {"modelo": "r:m"}})
    await turno(estado, "tarea")
    assert nombres_herramientas(a.peticiones[0]) == LECTURA
    assert r.peticiones == []
    assert "desconocida" in resultados_tool(a)[0]


async def test_el_delegador_reduce_a_lectura_en_solo_lectura(tmp_path: Path) -> None:
    # Defensa adicional (§2.4, paso 2): por si el modo cambia con la herramienta ya ofrecida.
    t = ProveedorSimulado([texto("solo leí")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": ProveedorSimulado([]), "t": t},
        agentes={
            "trabajador": {"modelo": "t:m"},
            "escritor": {
                "descripcion": "escribe",
                "prompt": "Escribes",
                "herramientas": ["escritura"],
                "modelo": "t:m",
            },
        },
    )
    await comando(estado, "/permisos solo_lectura")  # el Delegador lee el modo en cada llamada (§2.1)
    contexto = estado.contexto()
    assert "solo leí" in await estado.delegador.ejecutar({"rol": "trabajador", "brief": "haz"}, contexto)
    assert nombres_herramientas(t.peticiones[0]) == LECTURA
    with pytest.raises(ErrorHerramienta, match="solo_lectura"):
        await estado.delegador.ejecutar({"rol": "escritor", "brief": "escribe"}, contexto)
    assert len(t.peticiones) == 1


async def test_permisos_cambiados_en_la_sesion_se_aplican_a_la_siguiente_delegacion(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "trabajador", "haz")], texto("ok"), texto("sin delegar")])
    t = ProveedorSimulado([texto("hecho")])
    estado, _ = estado_f5(tmp_path, {"a": a, "t": t}, agentes={"trabajador": {"modelo": "t:m"}})
    await turno(estado, "tarea")
    assert {"escribir_archivo", "ejecutar_comando"} <= nombres_herramientas(t.peticiones[0])
    await comando(estado, "/permisos solo_lectura")
    await turno(estado, "otra")
    assert nombres_herramientas(a.peticiones[-1]) == LECTURA


# --- 5-7. Reglas denegar -----------------------------------------------------------------


async def test_denegar_delegar_asterisco(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("ok")])
    r = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, denegar=["delegar(*)"], agentes={"revisor": {"modelo": "r:m"}})
    await turno(estado, "tarea")
    assert r.peticiones == []
    assert resultados_tool(a)[0].startswith("Denegado")


async def test_denegar_un_solo_rol(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "trabajador", "haz")], [delegar("2", "revisor", "revisa")], texto("ok")])
    r = ProveedorSimulado([texto("revisado")])
    t = ProveedorSimulado([])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "r": r, "t": t},
        denegar=["delegar(trabajador)"],
        agentes={"revisor": {"modelo": "r:m"}, "trabajador": {"modelo": "t:m"}},
    )
    await turno(estado, "tarea")
    assert t.peticiones == []
    assert resultados_tool(a, 1)[0].startswith("Denegado")
    assert "revisado" in resultados_tool(a)[-1]


async def test_reglas_denegar_sin_distinguir_mayusculas_y_por_categoria(tmp_path: Path) -> None:
    for regla in ("delegar(TRABAJADOR)", "lectura(*)"):
        a = ProveedorSimulado([[delegar("1", "trabajador", "haz")], texto("ok")])
        t = ProveedorSimulado([])
        raiz = tmp_path / regla.replace("(", "_").replace(")", "").replace("*", "x")
        raiz.mkdir()
        estado, _ = estado_f5(raiz, {"a": a, "t": t}, denegar=[regla], agentes={"trabajador": {"modelo": "t:m"}})
        await turno(estado, "tarea")
        assert t.peticiones == [], regla
        assert resultados_tool(a)[0].startswith("Denegado"), regla


async def test_el_proyecto_puede_denegar_la_delegacion(tmp_path: Path) -> None:
    (tmp_path / ".panzuda").mkdir()
    (tmp_path / ".panzuda" / "permisos.toml").write_text('denegar = ["delegar(*)"]\n', encoding="utf-8")
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("ok")])
    r = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, agentes={"revisor": {"modelo": "r:m"}})
    await turno(estado, "tarea")
    assert r.peticiones == []
    assert resultados_tool(a)[0].startswith("Denegado")


# --- 8-11. Modelo ------------------------------------------------------------------------


async def test_precedencia_del_modelo_argumento_rol_activo(tmp_path: Path) -> None:
    a = ProveedorSimulado(
        [
            [delegar("1", "revisor", "uno", "p:m")],  # el argumento gana al rol
            [delegar("2", "revisor", "dos")],  # el rol
            [delegar("3", "planificador", "tres")],  # el activo
            texto("tres del activo"),
            texto("fin"),
        ]
    )
    p = ProveedorSimulado([texto("de p")])
    r = ProveedorSimulado([texto("de r")])
    estado, _ = estado_f5(
        tmp_path, {"a": a, "p": p, "r": r}, agentes={"revisor": {"modelo": "r:m"}}, delegar_modelos=["p:m"]
    )
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok
    assert p.peticiones[0][0][1].contenido.endswith("uno")
    assert r.peticiones[0][0][1].contenido.endswith("dos")
    assert [m.rol for m in a.peticiones[3][0]] == ["system", "user"]  # el planificador usó a


async def test_sin_delegar_modelos_no_hay_argumento_modelo(tmp_path: Path) -> None:
    estado, _ = estado_f5(tmp_path, {"a": ProveedorSimulado([])})
    assert "modelo" not in esquema_delegar(estado)["properties"]
    estado2, _ = estado_f5(tmp_path, {"a": ProveedorSimulado([]), "p": ProveedorSimulado([])}, delegar_modelos=["p:m"])
    assert "modelo" in esquema_delegar(estado2)["properties"]


async def test_modelo_fuera_de_delegar_modelos_es_un_error(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa", "q:m")], texto("sigo")])
    q = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "p": ProveedorSimulado([]), "q": q}, delegar_modelos=["p:m"])
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok and resultado.texto == "sigo"
    assert q.peticiones == []
    assert resultados_tool(a)[0].startswith("Error")


async def test_modelo_que_el_perfil_no_declara_es_un_error(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("sigo")])
    p = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "p": p})
    estado.config.agentes = {"revisor": {"modelo": "p:otro"}}  # saltando la validación de cargar()
    await turno(estado, "tarea")
    assert p.peticiones == []
    assert resultados_tool(a)[0].startswith("Error")


async def test_modelo_activo_fuera_de_la_lista_del_perfil_si_delega(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("del sub"), texto("fin")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    estado.elegir_modelo("a:no-listado")
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok and resultado.texto == "fin"
    assert a.peticiones[1][2] == "no-listado"
    assert "del sub" in resultados_tool(a)[0]


async def test_rol_desconocido_lista_los_roles(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "inventado", "x")], texto("sigo")])
    estado, _ = estado_f5(tmp_path, {"a": a})
    await turno(estado, "tarea")
    error = resultados_tool(a)[0]
    assert error.startswith("Error") and "revisor" in error


# --- 12-15. Fallos y modos ---------------------------------------------------------------


async def test_fallo_del_subagente_no_termina_el_turno(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("sigo")])
    r = ProveedorSimulado([[SIN_SALDO]])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, agentes={"revisor": {"modelo": "r:m"}})
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok
    error = resultados_tool(a)[0]
    assert "revisor" in error and "sin_saldo" in error


async def test_limite_de_pasos_del_rol_y_su_uso(tmp_path: Path) -> None:
    listar = [LlamadaHerramienta("l", "listar", json.dumps({})), Uso(4, 2)]
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("sigo")])
    r = ProveedorSimulado([listar, listar])
    estado, _ = estado_f5(
        tmp_path, {"a": a, "r": r}, agentes={"revisor": {"modelo": "r:m", "max_pasos": 1}}, guardar=True
    )
    await turno(estado, "tarea")
    assert len(r.peticiones) == 1
    assert "límite" in resultados_tool(a)[0]
    assert estado.sesion is not None and estado.sesion.uso["r:m"] == [4, 2]


async def test_rol_sin_herramientas_con_perfil_ninguno(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "opinador", "opina")], texto("ok")])
    n = ProveedorSimulado([texto("mi opinión")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "n": n},
        modos={"n": "ninguno"},
        agentes={"opinador": {"descripcion": "opina", "prompt": "Eres un opinador", "modelo": "n:m"}},
    )
    await turno(estado, "tarea")
    sistema = n.peticiones[0][0][0]
    assert sistema.rol == "system" and "Eres un opinador" in sistema.contenido
    assert n.peticiones[0][1] == []
    assert "mi opinión" in resultados_tool(a)[0]


async def test_rol_con_herramientas_y_perfil_ninguno_es_un_error(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("ok")])
    n = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "n": n}, modos={"n": "ninguno"}, agentes={"revisor": {"modelo": "n:m"}})
    await turno(estado, "tarea")
    assert n.peticiones == []
    assert resultados_tool(a)[0].startswith("Error")


async def test_subagente_con_perfil_json(tmp_path: Path) -> None:
    (tmp_path / "nota.txt").write_text("contenido de la nota", encoding="utf-8")
    a = ProveedorSimulado([[delegar("1", "revisor", "lee nota.txt")], texto("ok")])
    j = ProveedorSimulado([[TextoDelta(bloque_json("leer_archivo", {"ruta": "nota.txt"}))], texto("leído")])
    estado, _ = estado_f5(tmp_path, {"a": a, "j": j}, modos={"j": "json"}, agentes={"revisor": {"modelo": "j:m"}})
    await turno(estado, "tarea")
    assert "```herramienta" in j.peticiones[0][0][0].contenido  # protocolo json en el system
    assert "contenido de la nota" in j.peticiones[1][0][-1].contenido
    assert "leído" in resultados_tool(a)[0]


# --- 16-21. Paralelo y cancelación -------------------------------------------------------


class Barrera:
    """Proveedor que no responde hasta que han empezado ``n`` peticiones."""

    def __init__(self, nombre: str, compartido: dict) -> None:
        self.nombre = nombre
        self.c = compartido
        self.peticiones: list = []

    async def listar_modelos(self) -> list[str]:
        return ["m"]

    async def chat(self, mensajes, herramientas, modelo):
        self.peticiones.append((mensajes, herramientas, modelo))
        self.c["empezados"] += 1
        self.c["max"] = max(self.c["max"], self.c["empezados"] - self.c["terminados"])
        if self.c["empezados"] >= self.c["n"]:
            self.c["evento"].set()
        await self.c["evento"].wait()
        self.c["terminados"] += 1
        yield TextoDelta(f"informe de {self.nombre}")
        yield Fin("stop")


def compartido(n: int) -> dict:
    return {"empezados": 0, "terminados": 0, "max": 0, "n": n, "evento": asyncio.Event()}


async def test_dos_delegaciones_en_un_paso_van_en_paralelo_y_en_orden(tmp_path: Path) -> None:
    c = compartido(2)
    a = ProveedorSimulado(
        [[delegar("1", "revisor", "uno", "x:m"), delegar("2", "revisor", "dos", "y:m")], texto("fin")]
    )
    estado, _ = estado_f5(
        tmp_path, {"a": a, "x": Barrera("x", c), "y": Barrera("y", c)}, delegar_modelos=["x:m", "y:m"]
    )
    resultado = await asyncio.wait_for(turno(estado, "tarea"), timeout=5)
    assert resultado is not None and resultado.ok
    tools = [m for m in a.peticiones[-1][0] if m.rol == "tool"]
    assert [m.id_llamada for m in tools] == ["1", "2"]
    assert "informe de x" in tools[0].contenido and "informe de y" in tools[1].contenido


def dos_delegaciones_json() -> str:
    return bloque_json("delegar", {"rol": "revisor", "brief": "uno", "modelo": "x:m"}) + bloque_json(
        "delegar", {"rol": "revisor", "brief": "dos", "modelo": "y:m"}
    )


async def test_principal_json_con_dos_delegaciones_en_paralelo(tmp_path: Path) -> None:
    c = compartido(2)
    a = ProveedorSimulado([[TextoDelta(dos_delegaciones_json())], texto("fin")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "x": Barrera("x", c), "y": Barrera("y", c)},
        modos={"a": "json"},
        delegar_modelos=["x:m", "y:m"],
    )
    resultado = await asyncio.wait_for(turno(estado, "tarea"), timeout=5)
    assert resultado is not None and resultado.ok
    ultimo = a.peticiones[-1][0][-1].contenido
    assert ultimo.index("informe de x") < ultimo.index("informe de y")


@pytest.mark.parametrize("modo", ["nativo", "json"])
async def test_cancelar_conserva_el_informe_ya_terminado(tmp_path: Path, modo: str) -> None:
    if modo == "json":
        a = ProveedorSimulado([[TextoDelta(dos_delegaciones_json())]])
    else:
        a = ProveedorSimulado([[delegar("1", "revisor", "uno", "x:m"), delegar("2", "revisor", "dos", "y:m")]])
    x = ProveedorSimulado([texto("informe de x terminado")])
    y = ProveedorSimulado([[Colgar()]])
    estado, _ = estado_f5(tmp_path, {"a": a, "x": x, "y": y}, modos={"a": modo}, delegar_modelos=["x:m", "y:m"])
    tarea = asyncio.create_task(
        estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones())
    )
    for _ in range(100):
        await asyncio.sleep(0)
    assert x.peticiones and y.peticiones
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    historial = estado.conversacion.historial
    if modo == "json":
        resultados = historial[-1].contenido
        assert "informe de x terminado" in resultados and "cancelado" in resultados
    else:
        tools = [m for m in historial if m.rol == "tool"]
        assert len(tools) == 2
        assert "informe de x terminado" in tools[0].contenido and tools[0].id_llamada == "1"
        assert "cancelado" in tools[1].contenido and tools[1].id_llamada == "2"


async def test_ctrl_c_en_una_confirmacion_cancela_y_espera_al_hermano(tmp_path: Path) -> None:
    hermano_cancelado = asyncio.Event()

    class Colgado:
        def __init__(self) -> None:
            self.peticiones: list = []

        async def listar_modelos(self):
            return ["m"]

        async def chat(self, mensajes, herramientas, modelo):
            self.peticiones.append(mensajes)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                hermano_cancelado.set()
                raise
            yield Fin("stop")  # pragma: no cover

    async def confirmar(nombre, argumentos, motivo):
        for _ in range(5):
            await asyncio.sleep(0)
        raise asyncio.CancelledError  # lo que hace la consola con Ctrl+C

    a = ProveedorSimulado([[delegar("1", "trabajador", "uno", "x:m"), delegar("2", "trabajador", "dos", "y:m")]])
    x = ProveedorSimulado([escribir(), texto("no llega")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "x": x, "y": Colgado()},
        permisos="preguntar",
        confirmar=confirmar,
        delegar_modelos=["x:m", "y:m"],
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones()),
            timeout=5,
        )
    assert hermano_cancelado.is_set()  # el hermano se canceló y se esperó antes de reparar
    tools = [m for m in estado.conversacion.historial if m.rol == "tool"]
    assert sorted(m.id_llamada for m in tools) == ["1", "2"]
    assert not (tmp_path / "a.txt").exists()


async def test_tras_ctrl_c_en_una_pregunta_no_se_abre_la_del_hermano(tmp_path: Path) -> None:
    motivos: list[str] = []

    async def confirmar(nombre, argumentos, motivo):
        motivos.append(motivo)
        for _ in range(5):
            await asyncio.sleep(0)
        raise asyncio.CancelledError  # Ctrl+C en la consola

    a = ProveedorSimulado([[delegar("1", "trabajador", "uno", "x:m"), delegar("2", "trabajador", "dos", "y:m")]])
    x = ProveedorSimulado([escribir("a.txt"), texto("no")])
    y = ProveedorSimulado([escribir("b.txt"), texto("no")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "x": x, "y": y},
        permisos="preguntar",
        confirmar=confirmar,
        delegar_modelos=["x:m", "y:m"],
    )
    with pytest.raises(asyncio.CancelledError):
        await estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones())
    assert len(motivos) == 1
    assert not (tmp_path / "a.txt").exists() and not (tmp_path / "b.txt").exists()
    # La marca de cancelación no se arrastra al paso siguiente.
    assert estado.delegador._cancelando is False


async def test_el_secreto_del_informe_se_redacta(tmp_path: Path) -> None:
    secreto = "sk-SECRETO-1234567890abcdef"
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("ok")])
    r = ProveedorSimulado([texto(f"encontré la clave {secreto}")])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, agentes={"revisor": {"modelo": "r:m"}})
    estado.redactor.registrar(secreto)
    await turno(estado, "tarea")
    informe = resultados_tool(a)[0]
    assert "encontré la clave" in informe and secreto not in informe


async def test_confirmaciones_en_paralelo_no_se_solapan_y_retienen_eventos(tmp_path: Path) -> None:
    activas = 0
    maximo = 0
    motivos: list[str] = []
    eventos_durante: list[int] = []
    registrados: list = []

    async def confirmar(nombre, argumentos, motivo):
        nonlocal activas, maximo
        activas += 1
        maximo = max(maximo, activas)
        motivos.append(motivo)
        antes = len(registrados)
        for _ in range(10):
            await asyncio.sleep(0)
        eventos_durante.append(len(registrados) - antes)
        activas -= 1
        return False, "no"

    a = ProveedorSimulado(
        [[delegar("1", "trabajador", "uno", "x:m"), delegar("2", "trabajador", "dos", "y:m")], texto("fin")]
    )
    x = ProveedorSimulado([escribir(), texto("denegado x")])
    y = ProveedorSimulado([escribir(), texto("denegado y")])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "x": x, "y": y},
        permisos="preguntar",
        confirmar=confirmar,
        delegar_modelos=["x:m", "y:m"],
    )
    await estado.conversacion.turno(
        estado.proveedor_turno(), estado.modelo, "tarea", registrados.append, estado.opciones()
    )
    assert len(motivos) == 2 and maximo == 1
    assert all(m.startswith("[trabajador]") for m in motivos)
    assert eventos_durante == [0, 0]  # nada se emite mientras se pregunta
    assert sum(isinstance(e, FinSubagente) for e in registrados) == 2


async def test_segundo_cancel_durante_la_espera_no_deja_tareas_vivas(tmp_path: Path) -> None:
    terminados: list[str] = []

    class Lento:
        def __init__(self, nombre: str) -> None:
            self.nombre = nombre
            self.peticiones: list = []

        async def listar_modelos(self):
            return ["m"]

        async def chat(self, mensajes, herramientas, modelo):
            self.peticiones.append(mensajes)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                for _ in range(20):  # tarda en limpiar: el drenaje tiene que esperarla
                    await asyncio.shield(asyncio.sleep(0))
                terminados.append(self.nombre)
                raise
            yield Fin("stop")  # pragma: no cover

    a = ProveedorSimulado([[delegar("1", "revisor", "uno", "x:m"), delegar("2", "revisor", "dos", "y:m")]])
    x, y = Lento("x"), Lento("y")
    estado, _ = estado_f5(tmp_path, {"a": a, "x": x, "y": y}, delegar_modelos=["x:m", "y:m"])
    tarea = asyncio.create_task(
        estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones())
    )
    for _ in range(50):
        await asyncio.sleep(0)
    assert x.peticiones and y.peticiones
    tarea.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    tarea.cancel()  # segundo Ctrl+C mientras se espera a las hijas
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert sorted(terminados) == ["x", "y"]


async def test_como_mucho_max_paralelo_a_la_vez(tmp_path: Path) -> None:
    n = MAX_PARALELO + 2
    c = compartido(MAX_PARALELO)
    proveedores: dict = {}
    llamadas = []
    for i in range(n):
        proveedores[f"s{i}"] = Barrera(f"s{i}", c)
        llamadas.append(delegar(str(i), "revisor", f"b{i}", f"s{i}:m"))
    proveedores["a"] = ProveedorSimulado([llamadas, texto("fin")])
    estado, _ = estado_f5(tmp_path, proveedores, delegar_modelos=[f"s{i}:m" for i in range(n)])
    resultado = await asyncio.wait_for(turno(estado, "tarea"), timeout=5)
    assert resultado is not None and resultado.ok
    assert c["max"] == MAX_PARALELO


# --- 22-25. Respaldo y uso ---------------------------------------------------------------


async def test_salto_en_un_subagente_reparte_el_uso_y_no_cambia_el_principal(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("sigo")])
    p = ProveedorSimulado([[LlamadaHerramienta("l", "listar", json.dumps({})), Uso(5, 1)], [SIN_SALDO]])
    q = ProveedorSimulado([texto("de q", 7, 3)])
    estado, _ = estado_f5(
        tmp_path,
        {"a": a, "p": p, "q": q},
        respaldo=["q:m"],
        agentes={"revisor": {"modelo": "p:m", "respaldo": True}},
        guardar=True,
    )
    resultado = await turno(estado, "tarea")
    assert resultado is not None and resultado.ok
    assert estado.etiqueta == "a:m" and estado.principal == "a:m"
    assert "de q" in resultados_tool(a)[0]
    assert estado.sesion is not None
    assert estado.sesion.uso["p:m"] == [5, 1] and estado.sesion.uso["q:m"] == [7, 3]


async def test_rol_con_modelo_fijo_no_salta_sin_respaldo(tmp_path: Path) -> None:
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")], texto("sigo")])
    p = ProveedorSimulado([[SIN_SALDO]])
    q = ProveedorSimulado([])
    estado, _ = estado_f5(tmp_path, {"a": a, "p": p, "q": q}, respaldo=["q:m"], agentes={"revisor": {"modelo": "p:m"}})
    await turno(estado, "tarea")
    assert q.peticiones == []
    assert "sin_saldo" in resultados_tool(a)[0]


async def test_uso_de_un_subagente_cancelado_queda_registrado(tmp_path: Path) -> None:
    listar = [LlamadaHerramienta("l", "listar", json.dumps({})), Uso(9, 4)]
    a = ProveedorSimulado([[delegar("1", "revisor", "revisa")]])
    r = ProveedorSimulado([listar, [Colgar()]])
    estado, _ = estado_f5(tmp_path, {"a": a, "r": r}, agentes={"revisor": {"modelo": "r:m"}})
    tarea = asyncio.create_task(
        estado.conversacion.turno(estado.proveedor_turno(), estado.modelo, "tarea", None, estado.opciones())
    )
    for _ in range(500):  # listar hace E/S real: se sondea en vez de contar vueltas del bucle
        if len(r.peticiones) == 2:
            break
        await asyncio.sleep(0.01)
    assert len(r.peticiones) == 2
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea
    assert estado.uso_subagentes == {"r:m": [9, 4]}


async def test_uso_de_cada_subagente_en_la_sesion_y_sin_sesion_se_vacia(tmp_path: Path) -> None:
    def montar(guardar: bool, raiz: Path) -> Estado:
        a = ProveedorSimulado(
            [[delegar("1", "revisor", "uno", "x:m"), delegar("2", "planificador", "dos", "y:m")], texto("fin")]
        )
        x = ProveedorSimulado([texto("x", 10, 5)])
        y = ProveedorSimulado([texto("y", 20, 8)])
        return estado_f5(raiz, {"a": a, "x": x, "y": y}, guardar=guardar, delegar_modelos=["x:m", "y:m"])[0]

    estado = montar(True, tmp_path)
    await turno(estado, "tarea")
    assert estado.sesion is not None
    assert estado.sesion.uso["x:m"] == [10, 5] and estado.sesion.uso["y:m"] == [20, 8]
    assert estado.uso_subagentes == {}
    (tmp_path / "sin").mkdir()
    sin = montar(False, tmp_path / "sin")
    await turno(sin, "tarea")
    assert sin.uso_subagentes == {}


# --- 26-27. Consola ----------------------------------------------------------------------


def test_pintor_prefija_los_eventos_del_subagente_y_calla_su_texto() -> None:
    salida = io.StringIO()
    pintor = Pintor(Console(file=salida, width=200, color_system=None), Redactor())
    pintor(InicioSubagente("revisor", "r:m"))
    pintor(EventoSubagente("revisor", "r:m", EjecucionHerramienta("leer_archivo", {"ruta": "x.py"})))
    pintor(EventoSubagente("revisor", "r:m", TextoDelta("texto-en-streaming")))
    pintor(FinSubagente("revisor", "r:m", True, 2, Uso(5, 1)))
    pintor.cerrar()
    visto = salida.getvalue()
    assert "[revisor]" in visto and "leer_archivo" in visto
    assert "\\[" not in visto  # sin doble escape del markup
    assert "texto-en-streaming" not in visto


async def test_comando_agentes_lista_roles_y_modelo(tmp_path: Path) -> None:
    estado, salida = estado_f5(
        tmp_path, {"a": ProveedorSimulado([]), "r": ProveedorSimulado([])}, agentes={"revisor": {"modelo": "r:m"}}
    )
    await comando(estado, "/agentes")
    visto = salida.getvalue()
    for rol in ("planificador", "trabajador", "revisor"):
        assert rol in visto
    assert "r:m" in visto and "a:m" in visto


# --- 28. Configuración -------------------------------------------------------------------

PERFILES = "[proveedores.a]\ntipo='openai'\nbase_url='https://a.example/v1'\nmodelos=['m']\n"


def test_config_agentes_valida(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(
        "delegar_modelos = ['a:m']\n"
        + PERFILES
        + "[agentes.revisor]\nmodelo='a:m'\nmax_pasos=5\nrespaldo=true\n"
        + "[agentes.documentador]\ndescripcion='Redacta'\nprompt='Eres redactor'\n"
        + "herramientas=['lectura','escritura']\n",
        encoding="utf-8",
    )
    config = cargar(ruta)
    assert config.delegar_modelos == ["a:m"]
    tabla = roles(config)
    assert tabla["revisor"].modelo == "a:m" and tabla["revisor"].max_pasos == 5 and tabla["revisor"].respaldo is True
    assert tabla["revisor"].prompt == ROLES_PREDEFINIDOS["revisor"].prompt
    assert tabla["documentador"].categorias == ("lectura", "escritura")
    assert set(ROLES_PREDEFINIDOS) <= set(tabla)


@pytest.mark.parametrize(
    "malo",
    [
        "[agentes.revisor]\nsabor='fresa'\n",
        "[agentes.revisor]\nherramientas=['todo']\n",
        "[agentes.revisor]\nherramientas=['lectura','lectura']\n",
        "[agentes.revisor]\nmax_pasos=0\n",
        "[agentes.revisor]\nmax_pasos=101\n",
        "[agentes.revisor]\nrespaldo='si'\n",
        "[agentes.revisor]\nmodelo='zz:m'\n",
        "[agentes.Mal]\nprompt='x'\ndescripcion='x'\n",
        "[agentes.nuevo]\ndescripcion='sin prompt'\n",
        "[agentes]\nrevisor='x'\n",
    ],
)
def test_config_agentes_invalida(tmp_path: Path, malo: str) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(PERFILES + malo, encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar(ruta)


@pytest.mark.parametrize("malo", ["delegar_modelos = 'a:m'\n", "delegar_modelos = ['zz:m']\n"])
def test_config_delegar_modelos_invalida(tmp_path: Path, malo: str) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text(malo + PERFILES, encoding="utf-8")
    with pytest.raises(ErrorConfig):
        cargar(ruta)
