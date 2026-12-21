"""Comandos /tools, /mcp y /agentes (F11.0: trasladados de repl.py sin cambios de comportamiento)."""

from __future__ import annotations

from rich.markup import escape

from panzuda import repl
from panzuda.subagentes import roles


def cmd_tools(estado: repl.Estado) -> None:
    c = estado.consola
    modo = estado.config.perfiles[estado.perfil].herramientas if estado.perfil else "nativo"
    if modo == "ninguno":
        c.print(f"El perfil '{escape(estado.perfil or '')}' tiene herramientas = \"ninguno\": solo chat.")
        return
    c.print(
        f"Herramientas (modo {escape(modo)}, permisos {escape(estado.politica.modo)}, "
        f"{'modo plan, ' if estado.modo_plan else ''}"
        f"directorio {escape(str(estado.confinamiento.raiz))}):"
    )
    for h in estado.registro_activo().todas():
        origen = "" if h.origen == "integrada" else f", {h.origen}"
        red = " [red]" if h.objetivos_red is not None else ""
        c.print(
            f"  [cyan]{escape(h.nombre)}[/] [dim]({h.categoria}{escape(origen)})[/]{escape(red)} "
            f"{escape(repl.visible(h.descripcion))}"
        )


async def cmd_mcp(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if args and args[0] == "conectar":
        if len(args) != 2 or args[1] not in estado.config.mcp:
            c.print(f"Uso: /mcp conectar <servidor> ({escape(', '.join(estado.config.mcp) or 'no hay servidores')})")
            return
        _, cancelado = await repl.ejecutar_cancelable(estado.conectar_mcp([args[1]]))
        for aviso in estado.avisos_mcp:
            c.print(f"[yellow]Aviso:[/] {repl._seguro(estado.redactor, aviso)}")
        if cancelado:
            c.print("Conexión cancelada.")
        servidor = estado.servidores_mcp.get(args[1])
        if servidor is not None and servidor.cliente is not None and servidor.cliente.estado == "conectado":
            c.print(f"MCP '{escape(args[1])}': conectado, {len(servidor.herramientas)} herramientas.")
        return
    if args:
        c.print("Uso: /mcp | /mcp conectar <servidor>")
        return
    if not estado.config.mcp:
        c.print(escape("No hay servidores MCP. Decláralos en [mcp.<servidor>] de config.toml."))
        return
    for nombre, decl in estado.config.mcp.items():
        servidor = estado.servidores_mcp.get(nombre)
        cliente = servidor.cliente if servidor else None
        situacion = cliente.estado if cliente else ("sin conectar" if decl.auto else "sin conectar (auto = false)")
        c.print(f"[bold]{escape(nombre)}[/]: {repl._seguro(estado.redactor, situacion)}")
        programa = cliente.programa if cliente and cliente.programa else decl.comando[0]
        c.print(f"  programa: {repl._seguro(estado.redactor, programa)}")
        if not decl.red_declarada:
            c.print(f"  [yellow]{escape(repl.AVISO_SIN_RED)}[/]")
        if servidor and servidor.herramientas:
            for n in servidor.herramientas:
                h = estado.registro.obtener(n)
                c.print(f"  [cyan]{escape(n)}[/] [dim]({h.categoria if h else '?'})[/]")
        if cliente and cliente.errores.strip():
            c.print("  últimos errores:")
            for linea in cliente.errores.strip().splitlines()[-10:]:
                c.print(f"    [dim]{repl._seguro(estado.redactor, linea)}[/]")


def cmd_agentes(estado: repl.Estado) -> None:
    c = estado.consola
    c.print(escape("Roles para delegar (se cambian en [agentes.<rol>] de config.toml):"))
    for rol in roles(estado.config).values():
        if rol.externo:
            c.print(
                escape(
                    f"  {rol.nombre}: externo: {rol.externo[0]} (brief por {rol.entrada}, máx. {rol.timeout_s} s)"
                    f" — {rol.descripcion}"
                )
            )
            continue
        modelo = rol.modelo or f"{estado.etiqueta} (el activo)"
        herramientas = ", ".join(rol.categorias) or "sin herramientas"
        con_respaldo = rol.respaldo if rol.respaldo is not None else rol.modelo is None
        respaldo = "con respaldo" if con_respaldo and estado.config.respaldo else "sin respaldo"
        c.print(
            escape(
                f"  {rol.nombre}: {modelo} ({respaldo}) · {herramientas} · máx. {rol.max_pasos} pasos"
                f" — {rol.descripcion}"
            )
        )
    c.print(
        escape("El modelo de cada rol recibe lo que lee el sub-agente: si es remoto, esos archivos salen del equipo.")
    )
    if estado.config.delegar_modelos:
        c.print(escape(f"Modelos que el agente puede elegir: {', '.join(estado.config.delegar_modelos)}"))
