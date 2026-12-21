"""F12: skills (docs/designs/2026-12-21-f12-skills.md).

Los números de cada prueba son los de la spec (§3, §7, §7.1 y §7.2).
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console
from test_f55_cli import resultados_tool, texto

from panzuda.comandos import tabla
from panzuda.config import Config, ErrorConfig, Perfil, cargar
from panzuda.conversacion import OpcionesAgente, sistema
from panzuda.eventos import SkillCargada
from panzuda.herramientas import ErrorHerramienta, Registro
from panzuda.herramientas.rutas import Confinamiento
from panzuda.mensajes import LlamadaHerramienta
from panzuda.no_interactivo import ejecutar
from panzuda.permisos import parsear_regla
from panzuda.proveedores.simulado import ProveedorSimulado
from panzuda.repl import Estado, turno
from panzuda.skills import (
    MAX_CATALOGO,
    MAX_CUERPO,
    MAX_SKILLS,
    Skill,
    cargar_skills,
    catalogo,
    leer_archivo,
    listar_apoyo,
)

ES_WINDOWS = sys.platform == "win32"


def pide(id_: str, **args: str) -> LlamadaHerramienta:
    """Llamada a la herramienta skill (llamada() de F5.5 no admite un argumento 'nombre')."""
    return LlamadaHerramienta(id_, "skill", json.dumps(args))


def enlazar(enlace: Path, destino: Path, directorio: bool = False) -> None:
    try:
        enlace.symlink_to(destino, target_is_directory=directorio)
    except (OSError, NotImplementedError):
        pytest.skip("no se pueden crear enlaces simbólicos")


def crear_skill(base: Path, nombre: str, descripcion: str = "Hace algo útil.", cuerpo: str = "Paso 1.", name=None):  # type: ignore[no-untyped-def]
    carpeta = base / nombre
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / "SKILL.md").write_text(
        f"---\nname: {nombre if name is None else name}\ndescription: {descripcion}\n---\n{cuerpo}\n",
        encoding="utf-8",
    )
    return carpeta


def dirs(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """(carpeta de config, raíz del proyecto, skills de usuario, skills de proyecto): separadas (§7 Minor 8)."""
    cfg, raiz = tmp_path / "cfg", tmp_path / "proy"
    cfg.mkdir(exist_ok=True)
    raiz.mkdir(exist_ok=True)
    return cfg, raiz, cfg / "skills", raiz / ".panzuda" / "skills"


def cargar_en(tmp_path: Path) -> tuple[dict[str, Skill], list[str]]:
    _cfg, raiz, usu, _pro = dirs(tmp_path)
    return cargar_skills(usu, Confinamiento(raiz))


def nuevo_estado(tmp_path: Path, guion: list | None = None, permisos: str = "automatico", denegar=()):  # type: ignore[no-untyped-def]
    cfg, raiz, _u, _p = dirs(tmp_path)
    perfiles = {"sim": Perfil("sim", "openai", base_url="https://sim.example/v1", modelos=["m"], contexto=100_000)}
    config = Config(ruta=cfg / "config.toml", perfiles=perfiles, permisos=permisos, denegar=list(denegar))
    prov = ProveedorSimulado(guion or [])
    salida = io.StringIO()
    estado = Estado(config, Console(file=salida, width=200, color_system=None), fabrica=lambda *_: prov, raiz=raiz)
    estado.elegir_modelo("sim:m")
    return estado, prov, salida


def ofrecidas(prov: ProveedorSimulado, peticion: int = -1) -> set[str]:
    return {h["nombre"] for h in prov.peticiones[peticion][1]}


def prompt_sistema(prov: ProveedorSimulado, peticion: int = -1) -> str:
    return next((m.contenido for m in prov.peticiones[peticion][0] if m.rol == "system"), "")


# --- Carga (§2.1, §2.2) --------------------------------------------------------------------------------------


def test_1_carga_usuario_y_proyecto(tmp_path: Path) -> None:
    _c, _r, usu, pro = dirs(tmp_path)
    crear_skill(usu, "informe", "Redacta el informe.", "Usa la plantilla.")
    crear_skill(pro, "cabeceras", "Revisa cabeceras HTTP.", "Mira HSTS.")
    skills, avisos = cargar_en(tmp_path)
    assert avisos == []
    assert list(skills) == ["cabeceras", "informe"]
    assert (skills["informe"].origen, skills["informe"].cuerpo) == ("usuario", "Usa la plantilla.")
    assert (skills["cabeceras"].origen, skills["cabeceras"].descripcion) == ("proyecto", "Revisa cabeceras HTTP.")
    assert skills["cabeceras"].dentro_raiz and not skills["informe"].dentro_raiz


@pytest.mark.parametrize(
    ("contenido", "motivo"),
    [
        ("name: a\ndescription: b\n", "encabezado"),
        ("---\ndescription: b\n---\nx", "falta 'name'"),
        ("---\nname: a\n---\nx", "'description'"),
        ("---\nname: otra\ndescription: b\n---\nx", "no coincide"),
        ("---\nname: A\ndescription: b\n---\nx", "minúsculas"),
        ("---\nname: a/b\ndescription: b\n---\nx", "minúsculas"),
        ("---\nname: a\ndescription:\n---\nx", "'description'"),
        ("---\nname: a\ndescription: " + "d" * 301 + "\n---\nx", "'description'"),
        ("---\nname: a\ndescription: b\nsin dos puntos\n---\nx", "clave: valor"),
    ],
)
def test_2_encabezados_invalidos_se_ignoran_con_aviso(tmp_path: Path, contenido: str, motivo: str) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    (pro / "a").mkdir(parents=True)
    (pro / "a" / "SKILL.md").write_text(contenido + "\nSECRETO_DEL_CUERPO", encoding="utf-8")
    skills, avisos = cargar_en(tmp_path)
    assert skills == {}
    assert len(avisos) == 1 and motivo in avisos[0] and ".panzuda/skills/a" in avisos[0]
    assert "SECRETO_DEL_CUERPO" not in avisos[0]


def test_3_carpeta_de_proyecto_enlazada_fuera_se_ignora(tmp_path: Path) -> None:
    _c, raiz, _u, _p = dirs(tmp_path)
    fuera = tmp_path / "fuera"
    crear_skill(fuera, "x")
    (raiz / ".panzuda").mkdir()
    enlazar(raiz / ".panzuda" / "skills", fuera, directorio=True)
    skills, avisos = cargar_en(tmp_path)
    assert skills == {} and avisos == [".panzuda/skills se ignora: no puede ser un enlace ni salir del proyecto."]


def test_3_skill_md_enlazado_se_ignora(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    (pro / "x").mkdir(parents=True)
    otro = tmp_path / "otro.md"
    otro.write_text("---\nname: x\ndescription: d\n---\nx", encoding="utf-8")
    enlazar(pro / "x" / "SKILL.md", otro)
    skills, avisos = cargar_en(tmp_path)
    assert skills == {} and any("SKILL.md no puede ser un enlace" in a for a in avisos)


def test_3b_carpeta_de_skill_enlazada_a_la_raiz_se_ignora(tmp_path: Path) -> None:
    _c, raiz, _u, pro = dirs(tmp_path)
    (raiz / "SKILL.md").write_text("---\nname: x\ndescription: d\n---\nx", encoding="utf-8")
    pro.mkdir(parents=True)
    enlazar(pro / "x", raiz, directorio=True)
    skills, avisos = cargar_en(tmp_path)
    assert skills == {} and any("la carpeta de una skill no puede ser un enlace" in a for a in avisos)


def test_4_mismo_nombre_gana_el_de_usuario(tmp_path: Path) -> None:
    _c, _r, usu, pro = dirs(tmp_path)
    crear_skill(usu, "x", "de usuario")
    crear_skill(pro, "x", "del repositorio")
    skills, avisos = cargar_en(tmp_path)
    assert skills["x"].origen == "usuario" and skills["x"].descripcion == "de usuario"
    assert any("'x' se ignora" in a for a in avisos)


def test_4b_carpeta_de_usuario_dentro_de_la_raiz_es_de_proyecto(tmp_path: Path) -> None:
    _c, raiz, _u, pro = dirs(tmp_path)
    crear_skill(raiz / "skills", "x", "reetiquetada")
    crear_skill(raiz / "skills", "y", "reetiquetada")
    crear_skill(pro, "y", "de .panzuda")
    skills, avisos = cargar_skills(raiz / "skills", Confinamiento(raiz))
    assert skills["x"].origen == "proyecto" and skills["x"].dentro_raiz
    assert skills["y"].descripcion == "de .panzuda"  # §7.2 Nit 1
    assert any("dentro del proyecto" in a for a in avisos)


def test_5_limites_de_numero_y_de_cuerpo(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    for i in range(MAX_SKILLS + 1):
        crear_skill(pro, f"s{i:02d}")
    crear_skill(pro, "s00", cuerpo="c" * 25_000)
    skills, avisos = cargar_en(tmp_path)
    assert len(skills) == MAX_SKILLS and "s50" not in skills
    assert any("se cargan solo" in a for a in avisos)
    assert len(skills["s00"].cuerpo) < MAX_CUERPO + 100 and any("se recortó" in a for a in avisos)


# --- Catálogo y herramienta en el turno (§2.3, §2.4) ----------------------------------------------------------


async def test_6_sin_skills_no_hay_herramienta_ni_cambia_el_prompt(tmp_path: Path) -> None:
    estado, prov, _s = nuevo_estado(tmp_path, [texto("hola")])
    assert estado.registro.obtener("skill") is None
    opciones = estado.opciones()
    assert opciones.skills is None
    await turno(estado, "hola")
    assert "skill" not in ofrecidas(prov)
    antes = sistema("r", OpcionesAgente(opciones.registro, opciones.politica, opciones.contexto))
    assert sistema("r", opciones) == antes
    assert "Skills disponibles" not in prompt_sistema(prov)


async def test_7_catalogo_en_el_prompt_ordenado_y_con_origen(tmp_path: Path) -> None:
    _c, _r, usu, pro = dirs(tmp_path)
    crear_skill(pro, "zeta", "Última.")
    crear_skill(usu, "alfa", "Primera.")
    estado, prov, _s = nuevo_estado(tmp_path, [texto("ok")])
    await turno(estado, "hola")
    prompt = prompt_sistema(prov)
    assert "skill" in ofrecidas(prov)
    assert "- alfa (usuario): Primera.\n- zeta (proyecto): Última." in prompt
    assert prompt.index("alfa (usuario)") < prompt.index("zeta (proyecto)")


def test_8_catalogo_recortado(tmp_path: Path) -> None:
    skills = {f"s{i:02d}": Skill(f"s{i:02d}", "d" * 300, "proyecto", tmp_path, "", True) for i in range(MAX_SKILLS)}
    texto_catalogo = catalogo(skills)
    assert texto_catalogo is not None and len(texto_catalogo) <= MAX_CATALOGO + 40
    assert texto_catalogo.rstrip().endswith("más (/skills)")


def test_9_cuerpo_y_archivos_de_apoyo_sin_sensibles_ni_ocultos(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x", cuerpo="Instrucciones.")
    (carpeta / "plantilla.md").write_text("P", encoding="utf-8")
    (carpeta / "sub").mkdir()
    (carpeta / "sub" / "lista.txt").write_text("L", encoding="utf-8")
    (carpeta / ".env").write_text("CLAVE=1", encoding="utf-8")
    (carpeta / "id_rsa").write_text("k", encoding="utf-8")
    (carpeta / ".oculta").mkdir()
    (carpeta / ".oculta" / "a.md").write_text("o", encoding="utf-8")
    skills, _a = cargar_en(tmp_path)
    assert listar_apoyo(skills["x"]) == ["plantilla.md", "sub/lista.txt"]


def test_10_lee_un_archivo_de_apoyo(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / "sub").mkdir()
    (carpeta / "sub" / "a.md").write_text("contenido A", encoding="utf-8")
    skills, _a = cargar_en(tmp_path)
    assert "contenido A" in leer_archivo(skills["x"], "sub/a.md")
    assert "contenido A" in leer_archivo(skills["x"], "sub/../sub/a.md")  # §7 Minor 2: queda dentro


@pytest.mark.parametrize("pedido", ["../fuera.md", ".env", "SUB/.ENV", ".git/config", "bin.dat"])
def test_11_rechazos_de_archivo(tmp_path: Path, pedido: str) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (pro / "fuera.md").write_text("FUERA", encoding="utf-8")
    (carpeta / ".env").write_text("CLAVE", encoding="utf-8")
    (carpeta / "bin.dat").write_bytes(b"\x00\x01")
    (carpeta / ".git").mkdir()
    (carpeta / ".git" / "config").write_text("G", encoding="utf-8")
    skills, _a = cargar_en(tmp_path)
    with pytest.raises(ErrorHerramienta):
        leer_archivo(skills["x"], pedido)


def test_11_ruta_absoluta_fuera_se_rechaza(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x")
    fuera = tmp_path / "secreto.txt"
    fuera.write_text("S", encoding="utf-8")
    skills, _a = cargar_en(tmp_path)
    with pytest.raises(ErrorHerramienta, match="fuera"):
        leer_archivo(skills["x"], str(fuera))


def test_11_enlace_fuera_de_la_carpeta_se_rechaza(tmp_path: Path) -> None:
    _c, raiz, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (raiz / "codigo.py").write_text("S", encoding="utf-8")
    enlazar(carpeta / "atajo.md", raiz / "codigo.py")
    skills, _a = cargar_en(tmp_path)
    with pytest.raises(ErrorHerramienta, match="fuera"):
        leer_archivo(skills["x"], "atajo.md")


def test_11b_enlace_interno_a_un_sensible_se_rechaza(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / "secretos.pem").write_text("CLAVE", encoding="utf-8")
    enlazar(carpeta / "notas.md", carpeta / "secretos.pem")
    skills, _a = cargar_en(tmp_path)
    with pytest.raises(ErrorHerramienta, match="sensible"):
        leer_archivo(skills["x"], "notas.md")


def test_11c_enlace_interno_a_un_oculto_se_rechaza(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / ".git").mkdir()
    (carpeta / ".git" / "config").write_text("G", encoding="utf-8")
    enlazar(carpeta / "notas", carpeta / ".git" / "config")
    skills, _a = cargar_en(tmp_path)
    with pytest.raises(ErrorHerramienta, match="oculto"):
        leer_archivo(skills["x"], "notas")


async def test_11_skill_desconocida_lista_las_disponibles(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="nada")], texto("ok")])
    await turno(estado, "usa nada")
    resultado = resultados_tool(prov)[0]
    assert "No hay ninguna skill 'nada'" in resultado and "Disponibles: x" in resultado


async def test_11_archivo_sensible_por_el_turno_no_se_lee(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / ".env").write_text("CLAVE_QUE_NO_SALE", encoding="utf-8")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="x", archivo=".env")], texto("ok")])

    async def acepta(*_a):  # type: ignore[no-untyped-def]
        return True, ""

    estado.confirmar = acepta  # §7.1 Nits: aunque el usuario acepte, la herramienta rechaza
    await turno(estado, "lee")
    assert "CLAVE_QUE_NO_SALE" not in resultados_tool(prov)[0]


async def test_12_skill_en_modo_plan_y_en_solo_lectura(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x")
    estado, prov, _s = nuevo_estado(tmp_path, [texto("a"), texto("b")], permisos="solo_lectura")
    await turno(estado, "uno")
    assert "skill" in ofrecidas(prov) and "editar" not in ofrecidas(prov)
    estado.politica.cambiar_modo("preguntar")
    estado.modo_plan = True
    await turno(estado, "dos")
    assert "skill" in ofrecidas(prov) and "editar" not in ofrecidas(prov)


async def test_13_comando_skills_escapa_y_recarga(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    estado, _p, salida = nuevo_estado(tmp_path)
    await _correr(estado, "/skills")
    assert "No hay skills" in salida.getvalue()
    crear_skill(pro, "x", "Usa [bold]negrita[/bold] y [red]rojo")
    await _correr(estado, "/skills recargar")
    assert estado.registro.obtener("skill") is not None
    assert "[bold]negrita[/bold]" in salida.getvalue()


async def _correr(estado: Estado, linea: str) -> None:
    resultado = tabla()[linea.split()[0]].ejecutar(estado, linea)
    if resultado is not None:
        await resultado


async def test_13b_recarga_idempotente_y_hasta_vaciar(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    estado, _p, _s = nuevo_estado(tmp_path)
    assert estado.recargar_skills() == [] and estado.recargar_skills() == []
    await _correr(estado, "/contexto recargar")
    assert [h.nombre for h in estado.registro.todas()].count("skill") == 1
    (carpeta / "SKILL.md").unlink()
    carpeta.rmdir()
    estado.recargar_skills()
    assert estado.registro.obtener("skill") is None and estado.opciones().skills is None


async def test_14_evento_solo_con_exito(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / "a.md").write_text("A", encoding="utf-8")
    guion = [
        [pide("1", nombre="x"), pide("2", nombre="x", archivo="a.md")],
        [pide("3", nombre="x", archivo="../nada")],
        texto("ok"),
    ]
    estado, _p, _s = nuevo_estado(tmp_path, guion)
    eventos: list = []
    estado.eventos.suscribir(lambda e: eventos.append(e) if isinstance(e, SkillCargada) else None)
    await turno(estado, "usa x")
    assert eventos == [SkillCargada("x", "proyecto", None), SkillCargada("x", "proyecto", "a.md")]


async def test_15_el_resultado_pasa_por_el_redactor(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x", cuerpo="usa la clave sk-SECRETO-123456789")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="x")], texto("ok")])
    estado.redactor.registrar("sk-SECRETO-123456789")
    await turno(estado, "usa x")
    assert "sk-SECRETO-123456789" not in resultados_tool(prov)[0]
    assert "usa la clave" in resultados_tool(prov)[0]


def test_16_texto_hostil_acotado(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    for i in range(MAX_SKILLS):
        crear_skill(pro, f"s{i:02d}", "d" * 300)
    crear_skill(pro, "s00", cuerpo="c" * 1_000_000)
    muchos = pro / "s01"
    for i in range(2000):
        (muchos / f"f{i}.txt").write_text("x", encoding="utf-8")
    inicio = time.monotonic()
    skills, _a = cargar_en(tmp_path)
    apoyo = listar_apoyo(skills["s01"])
    assert time.monotonic() - inicio < 2
    assert len(skills["s00"].cuerpo) < MAX_CUERPO + 100 and len(apoyo) == 50


# --- Política (§7 M1, M2; §7.1) ------------------------------------------------------------------------------


async def test_3c_denegar_por_ruta_de_proyecto(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x", cuerpo="CUERPO_X")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="x")], texto("ok")], denegar=["lectura(.panzuda/**)"])
    await turno(estado, "usa x")
    assert "CUERPO_X" not in resultados_tool(prov)[0] and "denegar" in resultados_tool(prov)[0]


async def test_3d_denegar_todo_bloquea_archivo_de_proyecto(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / "a.md").write_text("APOYO_A", encoding="utf-8")
    estado, prov, _s = nuevo_estado(
        tmp_path, [[pide("1", nombre="x", archivo="a.md")], texto("ok")], denegar=["lectura(**)"]
    )
    await turno(estado, "usa x")
    assert "APOYO_A" not in resultados_tool(prov)[0]


async def test_3e_carpeta_sustituida_por_un_enlace_no_se_lee(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    (carpeta / "a.md").write_text("A", encoding="utf-8")
    skills, _a = cargar_en(tmp_path)
    otra = tmp_path / "personal"
    otra.mkdir()
    (otra / "a.md").write_text("PRIVADO", encoding="utf-8")
    (otra / "nombre_revelador.txt").write_text("P", encoding="utf-8")
    (carpeta / "a.md").unlink()
    (carpeta / "SKILL.md").unlink()
    carpeta.rmdir()
    enlazar(carpeta, otra, directorio=True)
    with pytest.raises(ErrorHerramienta, match="recargar"):
        listar_apoyo(skills["x"])
    with pytest.raises(ErrorHerramienta, match="recargar") as error:
        leer_archivo(skills["x"], "a.md")
    assert "nombre_revelador" not in str(error.value) and "PRIVADO" not in str(error.value)


async def test_3f_config_dentro_del_repo_denegar_por_su_ruta(tmp_path: Path) -> None:
    _c, raiz, _u, _p = dirs(tmp_path)
    crear_skill(raiz / "skills", "x", cuerpo="CUERPO_X")
    perfiles = {"sim": Perfil("sim", "openai", base_url="https://sim.example/v1", modelos=["m"], contexto=100_000)}
    config = Config(ruta=raiz / "config.toml", perfiles=perfiles, permisos="automatico", denegar=["lectura(skills/**)"])
    prov = ProveedorSimulado([[pide("1", nombre="x")], texto("ok")])
    estado = Estado(config, Console(file=io.StringIO(), color_system=None), fabrica=lambda *_: prov, raiz=raiz)
    estado.elegir_modelo("sim:m")
    await turno(estado, "usa x")
    assert "CUERPO_X" not in resultados_tool(prov)[0]


def test_17_skill_es_un_nombre_reservado(tmp_path: Path) -> None:
    ruta = tmp_path / "config.toml"
    ruta.write_text("[herramientas_cli.skill]\nprograma = 'x'\nplantilla = ['{a}']\n", encoding="utf-8")
    with pytest.raises(ErrorConfig, match="'skill' es un nombre reservado"):
        cargar(ruta)
    ruta.write_text("[mcp.skill]\nprograma = 'x'\n", encoding="utf-8")
    with pytest.raises(ErrorConfig, match="'skill' ya es una herramienta"):
        cargar(ruta)


async def test_18_denegar_por_nombre_en_los_dos_origenes(tmp_path: Path) -> None:
    _c, _r, usu, pro = dirs(tmp_path)
    crear_skill(usu, "auditoria-a", cuerpo="CUERPO_A")
    crear_skill(pro, "auditoria-b", cuerpo="CUERPO_B")
    crear_skill(pro, "informe", cuerpo="CUERPO_I")
    pasos = [pide(str(i), nombre=n) for i, n in enumerate(("auditoria-a", "auditoria-b", "informe"))]
    estado, prov, _s = nuevo_estado(tmp_path, [pasos, texto("ok")], denegar=["skill(audit*)"])
    await turno(estado, "usa")
    a, b, i = resultados_tool(prov)
    assert "CUERPO_A" not in a and "CUERPO_B" not in b and "CUERPO_I" in i


async def test_18b_denegar_todas(tmp_path: Path) -> None:
    _c, _r, usu, _p = dirs(tmp_path)
    crear_skill(usu, "x", cuerpo="CUERPO_X")
    assert parsear_regla("skill(*)").sujeto == "skill"
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="x")], texto("ok")], denegar=["skill(*)"])
    await turno(estado, "usa")
    assert "CUERPO_X" not in resultados_tool(prov)[0]


async def test_18c_denegar_lectura_todo_bloquea_tambien_las_de_usuario(tmp_path: Path) -> None:
    _c, _r, usu, _p = dirs(tmp_path)
    crear_skill(usu, "x", cuerpo="CUERPO_X")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="x")], texto("ok")], denegar=["lectura(**)"])
    await turno(estado, "usa")
    assert "CUERPO_X" not in resultados_tool(prov)[0]


async def test_19_modo_no_interactivo_ofrece_skill(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x")
    estado, prov, _s = nuevo_estado(tmp_path, [texto("ok")])
    assert await ejecutar(estado, "tarea", io.StringIO()) == 0
    assert "skill" in ofrecidas(prov)


# --- §7.1 Minor 5 ----------------------------------------------------------------------------------------------


@pytest.mark.skipif(ES_WINDOWS or not hasattr(os, "mkfifo"), reason="sin FIFO")
def test_20_fifo_no_bloquea(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    (pro / "x").mkdir(parents=True)
    os.mkfifo(pro / "x" / "SKILL.md")
    resultado: list = []
    # En un hilo daemon: si alguien abriera el FIFO, la prueba falla en vez de colgar la suite.
    hilo = threading.Thread(target=lambda: resultado.append(cargar_en(tmp_path)), daemon=True)
    hilo.start()
    hilo.join(5)
    assert not hilo.is_alive(), "la carga se bloqueó abriendo el FIFO"
    skills, avisos = resultado[0]
    assert skills == {} and any("no es un archivo regular" in a for a in avisos)


def test_21_modo_ninguno_sin_catalogo(tmp_path: Path) -> None:
    estado, _p, _s = nuevo_estado(tmp_path)
    o = estado.opciones()
    opciones = OpcionesAgente(o.registro, o.politica, o.contexto, modo="ninguno", skills="Skills disponibles: x")
    assert "Skills disponibles" not in (sistema("r", opciones) or "")


def test_22_quitar_es_idempotente() -> None:
    registro = Registro()
    registro.quitar("skill")
    registro.quitar("skill")
    assert registro.todas() == []


def test_23_carpeta_de_usuario_enlazada_se_ignora(tmp_path: Path) -> None:
    _c, _r, usu, _p = dirs(tmp_path)
    fuera = tmp_path / "otra"
    crear_skill(fuera, "x")
    usu.mkdir()
    enlazar(usu / "x", fuera / "x", directorio=True)
    skills, avisos = cargar_en(tmp_path)
    assert skills == {} and any("la carpeta de una skill no puede ser un enlace" in a for a in avisos)


async def test_24_la_herramienta_ve_el_diccionario_vigente(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    crear_skill(pro, "x")
    estado, prov, _s = nuevo_estado(tmp_path, [[pide("1", nombre="nueva")], texto("ok")])
    crear_skill(pro, "nueva", cuerpo="CUERPO_NUEVO")
    await _correr(estado, "/skills recargar")
    await turno(estado, "usa nueva")
    assert "CUERPO_NUEVO" in resultados_tool(prov)[0]


async def test_25_sesion_reanudada_sin_skills(tmp_path: Path) -> None:
    from panzuda.mensajes import Mensaje

    estado, prov, _s = nuevo_estado(tmp_path, [texto("ok")])
    estado.conversacion.historial = [
        Mensaje("user", "antes"),
        Mensaje("assistant", "", llamadas=[pide("c1", nombre="x")]),
        Mensaje("tool", "Skill x…", id_llamada="c1", nombre_herramienta="skill"),
        Mensaje("assistant", "hecho"),
    ]
    assert await turno(estado, "sigue") is not None
    assert "skill" not in ofrecidas(prov)


async def test_26_avisos_escapados(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    (pro / "malo").mkdir(parents=True)
    (pro / "malo" / "SKILL.md").write_text("---\nname: otro\ndescription: d\n---\n", encoding="utf-8")
    (pro / "[red]x").mkdir()
    estado, _p, salida = nuevo_estado(tmp_path)
    await _correr(estado, "/skills recargar")
    assert "Aviso:" in salida.getvalue() and ".panzuda/skills/malo" in salida.getvalue()
    assert "[red]x" in salida.getvalue()  # nombre de carpeta no válido, mostrado tal cual


def test_27_entradas_ocultas_sin_aviso(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    (pro / ".git").mkdir(parents=True)
    (pro / ".DS_Store").write_text("x", encoding="utf-8")
    skills, avisos = cargar_en(tmp_path)
    assert skills == {} and avisos == []


async def test_9_m2_rutas_objetivo_usa_el_archivo_pedido(tmp_path: Path) -> None:
    """Diff §9 m2: la regla de ruta de un archivo de apoyo lo deniega a él y no al cuerpo."""
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x", cuerpo="CUERPO_X")
    (carpeta / "a.md").write_text("APOYO_A", encoding="utf-8")
    guion = [[pide("1", nombre="x", archivo="a.md"), pide("2", nombre="x")], texto("ok")]
    estado, prov, _s = nuevo_estado(tmp_path, guion, denegar=["lectura(.panzuda/skills/x/a.md)"])
    await turno(estado, "usa x")
    apoyo, cuerpo = resultados_tool(prov)
    assert "APOYO_A" not in apoyo and "denegar" in apoyo
    assert "CUERPO_X" in cuerpo


def test_9_m1_el_listado_no_entra_en_directorios_enlazados(tmp_path: Path) -> None:
    _c, _r, _u, pro = dirs(tmp_path)
    carpeta = crear_skill(pro, "x")
    fuera = tmp_path / "fuera"
    fuera.mkdir()
    (fuera / "nombre_ajeno.txt").write_text("x", encoding="utf-8")
    enlazar(carpeta / "dentro", fuera, directorio=True)
    skills, _a = cargar_en(tmp_path)
    assert listar_apoyo(skills["x"]) == []
