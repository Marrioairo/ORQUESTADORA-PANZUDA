"""Comandos de git del REPL: /commit, /git, /git auto y /rama (F10.1 §2.3–§2.5 y §6–§6.5)."""

from __future__ import annotations

import asyncio
import os
import stat
from datetime import datetime
from typing import TYPE_CHECKING

from rich.markup import escape

from panzuda.conversacion import truncar_extremos
from panzuda.eventos import CommitHecho
from panzuda.git import ErrorGit, Repo, abrir_repo, validar_mensaje, validar_rama
from panzuda.herramientas.git import GIT_DIFF
from panzuda.herramientas.rutas import es_sensible
from panzuda.mensajes import ErrorProveedor, Fin, Mensaje, TextoDelta

if TYPE_CHECKING:
    from panzuda.repl import Estado

RAMAS_POR_DEFECTO = ("main", "master", "trunk")
MAX_PROMPT = 12_000
MAX_NUEVO = 4_000
MAX_ARCHIVOS_PROMPT = 200
MAX_AUTO = 72
SISTEMA_COMMIT = (
    "Escribe un único mensaje de commit en una línea, formato Conventional Commits en español "
    "(tipo(ámbito opcional): descripción), de 72 caracteres como máximo. Responde solo con esa línea."
)
AVISO_ALCANCE = (
    "panzuda solo conoce los archivos que cambió con editar o escribir_archivo en esta sesión "
    "(ni los de ejecutar_comando ni los de antes de /sesion nueva)."
)


def _seguro(estado: Estado, texto: str) -> str:
    from panzuda.repl import _seguro as seguro

    return seguro(estado.redactor, texto)


def _error(estado: Estado, texto: str) -> None:
    from panzuda.repl import mostrar_error

    mostrar_error(estado.consola, estado.redactor, texto)


def _solo_lectura(estado: Estado, que: str) -> bool:
    if estado.politica.modo == "solo_lectura":
        estado.consola.print(f"[yellow]Modo solo lectura: {que} no se ejecuta.[/] Cambia el modo con /permisos.")
        return True
    return False


# --- pendientes (§2.3, §6.1) -----------------------------------------------------------------------


async def pendientes(estado: Estado, repo: Repo, rutas: list[str]) -> tuple[list[str], list[str], set[str]]:
    """(pendientes, sensibles omitidos, nuevos sin seguimiento) de ``rutas`` según git status."""
    norm = os.path.normcase
    entradas = {norm(e.ruta): e for e in await repo.estado()}
    pend, sens, nuevos = [], [], set()
    for rel in rutas:
        e = entradas.get(norm(rel))
        if e is None:
            continue
        if es_sensible(rel):
            sens.append(rel)
            continue
        pend.append(rel)
        if e.xy == "??":
            nuevos.add(rel)
    return pend, sens, nuevos


def _avisar_externos(estado: Estado, pend: list[str]) -> None:
    from panzuda.cambios import huella

    finales = {os.path.normcase(c.rel): c.final for c in estado.cambios.sesion()}
    for rel in pend:
        clave = os.path.normcase(rel)
        if clave not in finales:
            estado.consola.print(
                f"[yellow]No se puede comprobar si {_seguro(estado, rel)} tiene cambios hechos fuera de panzuda.[/]"
            )
            continue
        try:
            actual = huella(estado.confinamiento.resolver(rel).read_bytes())
        except FileNotFoundError:
            actual = None
        except Exception:  # noqa: BLE001 - solo es un aviso
            continue
        if finales[clave] is not None and actual is not None and actual != finales[clave]:
            estado.consola.print(
                f"[yellow]{_seguro(estado, rel)} tiene cambios hechos fuera de panzuda; el commit incluye el archivo "
                "entero.[/]"
            )


async def _comprobar_commit(repo: Repo, pend: list[str]) -> None:
    operacion = await repo.operacion_en_curso()
    if operacion is not None:
        raise ErrorGit(f"hay una operación de git en curso ({operacion}: merge, rebase…); termínala antes.")
    filtros = await repo.filtros_de(pend)
    if filtros:
        ruta, valor = next(iter(filtros.items()))
        raise ErrorGit(
            f"{ruta} usa el filtro git «{valor}» (p. ej. Git LFS); panzuda no ejecuta filtros, así que el commit "
            "guardaría el contenido sin filtrar. Haz este commit a mano."
        )


async def _confirmar(estado: Estado, repo: Repo, pend: list[str], mensaje: str, automatico: bool = False) -> None:
    """add + commit --only; un Ctrl+C no lo interrumpe a medias (§6 m6)."""
    from panzuda.repl import ejecutar_cancelable

    tarea = asyncio.ensure_future(repo.commit(pend, mensaje))
    _r, cancelado = await ejecutar_cancelable(asyncio.shield(tarea))
    if cancelado:
        estado.consola.print("[yellow]El commit termina antes de cancelar.[/]")
    hash_ = await tarea
    rama = await repo.rama() or "HEAD separado"
    estado.eventos.emitir(CommitHecho(hash_, rama, tuple(pend), automatico))  # F11.0 §7.1
    estado.consola.print(
        f"[green]Commit {escape(hash_)} en {_seguro(estado, rama)}:[/] "
        f"{_seguro(estado, mensaje)} ({len(pend)} archivos)"
    )


# --- /commit (§2.4) ----------------------------------------------------------------------------------


async def _diff_para_modelo(estado: Estado, repo: Repo, pend: list[str], nuevos: set[str]) -> str:
    # Lo que el modelo no puede leer tampoco se le envía para que proponga el mensaje (auditoría A2).
    visibles = [p for p in pend if not estado.politica.ruta_denegada(GIT_DIFF, [p])]
    nuevos = nuevos & set(visibles)
    seguidos = [p for p in visibles if p not in nuevos][:MAX_ARCHIVOS_PROMPT]
    partes = ["Archivos:\n" + "\n".join(f"- {p}" for p in visibles)]
    if len(visibles) < len(pend):
        partes.append(f"Otros {len(pend) - len(visibles)} archivo(s) no se muestran por una regla denegar.")
    if seguidos:
        base = await repo.arbol_vacio() if await repo.sin_commits() else "HEAD"
        args = ["diff", base, "--no-renames", "--relative", "--ignore-submodules=all", "--no-ext-diff"]
        datos = await repo.git_por_lotes(*args, "--no-textconv", rutas=seguidos)
        partes.append(datos.decode("utf-8", errors="replace"))
    for rel in sorted(nuevos)[:MAX_ARCHIVOS_PROMPT]:
        try:
            real = estado.confinamiento.resolver(rel)
            if real.is_symlink() or os.path.islink(estado.confinamiento.raiz / rel):
                continue
            if not stat.S_ISREG(real.stat().st_mode):  # FIFO, dispositivo…: abrirlo podría bloquear
                continue
            with real.open("rb") as f:
                datos = f.read(MAX_NUEVO * 4)
        except Exception:  # noqa: BLE001 - fuera de la raíz, borrado…: no se envía
            continue
        texto = "(binario)" if b"\x00" in datos else datos.decode("utf-8", errors="replace")[:MAX_NUEVO]
        partes.append(f"Archivo nuevo {rel}:\n{texto}")
    return truncar_extremos(estado.redactor("\n\n".join(partes)), MAX_PROMPT)


def _limpiar_propuesta(texto: str) -> str | None:
    for linea in texto.splitlines():
        linea = linea.strip().strip("`\"'").strip()
        if linea.lower().startswith("mensaje:"):
            linea = linea[len("mensaje:") :].strip().strip("`\"'").strip()
        if linea:
            try:
                return validar_mensaje(linea)
            except ValueError:
                return None
    return None


async def _proponer(estado: Estado, repo: Repo, pend: list[str], nuevos: set[str]) -> str | None:
    from panzuda.config import ErrorConfig
    from panzuda.repl import ejecutar_cancelable

    if not estado.perfil or not estado.modelo:
        _error(estado, "No hay modelo activo; usa /commit <mensaje>.")
        return None
    cuerpo = await _diff_para_modelo(estado, repo, pend, nuevos)
    peticion = [Mensaje("system", SISTEMA_COMMIT), Mensaje("user", cuerpo)]
    estado.consola.print("[dim]Pidiendo un mensaje de commit al modelo activo…[/]")

    async def pedir() -> str | ErrorProveedor:
        texto: list[str] = []
        async for evento in estado.proveedor(estado.perfil).chat(peticion, [], estado.modelo):
            if isinstance(evento, ErrorProveedor):
                return evento
            if isinstance(evento, TextoDelta):
                texto.append(evento.texto)
            elif isinstance(evento, Fin):
                break
        return "".join(texto)

    try:
        respuesta, cancelado = await ejecutar_cancelable(pedir())
    except ErrorConfig as e:
        from panzuda.repl import mostrar_error

        mostrar_error(estado.consola, estado.redactor, e)
        return None
    if cancelado or respuesta is None:
        estado.consola.print("[yellow]Cancelado.[/]")
        return None
    if isinstance(respuesta, ErrorProveedor):
        from panzuda.repl import mostrar_error

        mostrar_error(estado.consola, estado.redactor, respuesta)
        return None
    propuesta = _limpiar_propuesta(respuesta)
    if propuesta is None:
        _error(estado, "El modelo no propuso un mensaje válido; usa /commit <mensaje>.")
    return propuesta


async def _elegir_mensaje(estado: Estado, propuesta: str) -> str | None:
    if estado.preguntar is None:
        estado.consola.print(f"Propuesta: {_seguro(estado, propuesta)}. Usa /commit <mensaje> para confirmar.")
        return None
    estado.consola.print(f"Mensaje propuesto: [bold]{_seguro(estado, propuesta)}[/]")
    respuesta = (await estado.preguntar("¿Confirmar con este mensaje? [s]í / [e]ditar / [N]o ")).strip().lower()
    if respuesta in ("s", "si", "sí"):
        return propuesta
    if respuesta in ("e", "editar"):
        nuevo = await estado.preguntar("Mensaje: ")
        try:
            return validar_mensaje(nuevo)
        except ValueError as e:
            _error(estado, f"Mensaje no válido: {e}.")
            return None
    estado.consola.print("Commit cancelado.")
    return None


async def cmd_commit(estado: Estado, resto: str) -> None:
    if _solo_lectura(estado, "/commit"):
        return
    mensaje: str | None = None
    if resto.strip():
        try:
            mensaje = validar_mensaje(resto)
        except ValueError as e:
            _error(estado, f"Mensaje no válido: {e}.")
            return
    try:
        repo = await abrir_repo(estado.contexto(), adoptar=True)
        pend, sens, nuevos = await pendientes(estado, repo, estado.cambios.rutas_sesion())
        for rel in sens:
            estado.consola.print(
                f"[yellow]Se omite {_seguro(estado, rel)}: archivo sensible; confírmalo a mano si de verdad debe ir al "
                "repositorio.[/]"
            )
        if not pend:
            estado.consola.print("No hay cambios de panzuda pendientes de commit.")
            return
        await _comprobar_commit(repo, pend)
        _avisar_externos(estado, pend)
        if mensaje is None:
            propuesta = await _proponer(estado, repo, pend, nuevos)
            if propuesta is None:
                return
            mensaje = await _elegir_mensaje(estado, propuesta)
            if mensaje is None:
                return
        await _confirmar(estado, repo, pend, mensaje)
    except ErrorGit as e:
        _error(estado, str(e))


# --- auto-commit (§2.5, §6.1) ------------------------------------------------------------------------


def mensaje_auto(estado: Estado, entrada: str) -> str:
    primera = next((linea.strip() for linea in entrada.splitlines() if linea.strip()), "")
    limpia = "".join(c for c in estado.redactor(primera) if c.isprintable())
    if len(limpia) > MAX_AUTO:
        limpia = limpia[: MAX_AUTO - 1] + "…"
    return f"panzuda: {limpia or 'cambios'}"


async def _auto(estado: Estado, rutas: list[str], mensaje: str) -> None:
    if estado.politica.modo == "solo_lectura":
        return
    try:
        repo = await abrir_repo(estado.contexto())
        pend, _sens, _nuevos = await pendientes(estado, repo, rutas)
        if not pend:
            return
        await _comprobar_commit(repo, pend)
        await _confirmar(estado, repo, pend, validar_mensaje(mensaje), automatico=True)
    except (ErrorGit, ValueError) as e:
        estado.git_auto = False
        _error(estado, f"auto-commit desactivado: {e}")


async def auto_commit_turno(estado: Estado, numero: int, bien: bool, entrada: str) -> None:
    if not estado.git_auto:
        return
    rutas = estado.cambios.rutas_desde(numero)
    if not rutas:
        return
    if not bien:
        estado.consola.print("[yellow]auto-commit omitido: el turno no terminó bien; usa /commit.[/]")
        return
    await _auto(estado, rutas, mensaje_auto(estado, entrada))


async def auto_commit_deshacer(estado: Estado, restaurados: list[str]) -> None:
    if estado.git_auto and restaurados:
        await _auto(estado, restaurados, f"panzuda: deshacer {len(restaurados)} archivo(s)")


# --- /rama y /git (§2.5) ------------------------------------------------------------------------------


async def _crear_rama(estado: Estado, repo: Repo, nombre: str) -> None:
    validar_rama(nombre)
    r = await repo.ejecutar("check-ref-format", "--branch", nombre)
    if r.codigo != 0:
        raise ErrorGit(f"nombre de rama no válido: {nombre!r}.")
    await repo.git("switch", "-c", nombre)
    estado.consola.print(f"[green]Rama {_seguro(estado, nombre)} creada; ahora trabajas en ella.[/]")


async def cmd_rama(estado: Estado, args: list[str]) -> None:
    if _solo_lectura(estado, "/rama"):
        return
    if len(args) != 1:
        estado.consola.print("Uso: /rama <nombre>")
        return
    try:
        repo = await abrir_repo(estado.contexto(), adoptar=True)
        await _crear_rama(estado, repo, args[0])
    except ErrorGit as e:
        _error(estado, str(e))


async def _activar_auto(estado: Estado) -> None:
    repo = await abrir_repo(estado.contexto(), adoptar=True)
    rama = await repo.rama()
    if rama is None:
        raise ErrorGit("HEAD está separado; crea una rama con /rama <nombre> antes de activar auto.")
    if rama in RAMAS_POR_DEFECTO and estado.preguntar is not None:
        nueva = "panzuda/" + datetime.now().strftime("%Y%m%d-%H%M%S")
        respuesta = await estado.preguntar(f"Estás en {rama}. ¿Crear y cambiar a la rama {nueva}? [S/n] ")
        if respuesta.strip().lower() in ("", "s", "si", "sí"):
            await _crear_rama(estado, repo, nueva)
    estado.git_auto = True
    estado.consola.print("Auto-commit activado: tras cada turno con cambios, commit de los archivos de panzuda.")


async def cmd_git(estado: Estado, args: list[str]) -> None:
    c = estado.consola
    if args == ["auto", "off"]:
        estado.git_auto = False
        c.print("Auto-commit desactivado.")
        return
    if args == ["auto", "on"]:
        if _solo_lectura(estado, "/git auto on"):
            return
        try:
            await _activar_auto(estado)
        except ErrorGit as e:
            _error(estado, str(e))
        return
    if args:
        c.print("Uso: /git  |  /git auto on|off")
        return
    try:
        repo = await abrir_repo(estado.contexto(), adoptar=True)
        rama = await repo.rama() or "HEAD separado"
        pend, sens, _nuevos = await pendientes(estado, repo, estado.cambios.rutas_sesion())
    except ErrorGit as e:
        _error(estado, str(e))
        return
    c.print(f"Repositorio: {_seguro(estado, str(repo.toplevel))}")
    c.print(f"Rama: {_seguro(estado, rama)} · auto-commit: {'sí' if estado.git_auto else 'no'}")
    if pend or sens:
        c.print("Pendientes de panzuda: " + ", ".join(_seguro(estado, p) for p in [*pend, *sens]))
    else:
        c.print("Pendientes de panzuda: ninguno.")
    c.print(f"[dim]{escape(AVISO_ALCANCE)}[/]")
