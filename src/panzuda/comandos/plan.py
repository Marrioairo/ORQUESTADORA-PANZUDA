"""/plan (F11 §2.1): activa el modo plan, lanza un turno de plan, lo aprueba o lo descarta."""

from __future__ import annotations

from panzuda import plan, repl


async def cmd_plan(estado: repl.Estado, resto: str) -> None:
    c = estado.consola
    arg = resto.strip()
    orden = arg.lower()
    if not arg:
        if not estado.modo_plan:
            estado.modo_plan = True
            c.print(
                "Modo plan activado: el agente solo lee y propone un plan. Escribe la tarea (/plan salir para salir)."
            )
        elif estado.plan_pendiente:
            c.print(
                "Modo plan activo. Hay un plan pendiente: /plan aprobar para ejecutarlo o /plan salir para descartarlo."
            )
            # Texto del modelo: redactado, visible y sin markup (revisión de la diff, m1).
            c.print(repl.visible(estado.redactor(estado.plan_pendiente)), markup=False, highlight=False)
        else:
            c.print("Modo plan activo: escribe la tarea, o /plan salir para salir.")
        return
    if orden == "salir":
        estado.salir_plan()
        c.print("Modo plan desactivado; el plan pendiente se descartó.")
        return
    if orden == "aprobar":
        await _aprobar(estado)
        return
    estado.modo_plan = True
    await repl.turno(estado, arg)


async def _aprobar(estado: repl.Estado) -> None:
    c = estado.consola
    pendiente = estado.plan_pendiente
    if not pendiente:
        c.print("[yellow]No hay ningún plan pendiente.[/] Pide uno con /plan <tarea>.")
        return
    estado.salir_plan()
    if estado.politica.modo == "solo_lectura":
        c.print(
            "[yellow]Modo solo_lectura: el plan no podrá escribir ni ejecutar comandos;[/] "
            "cambia el modo con /permisos."
        )
    resultado = await repl.turno(estado, plan.mensaje_aprobar(pendiente), titulo="plan aprobado")
    if resultado is None or not resultado.ok:  # revisión de la diff, m2: el plan sigue pendiente para reintentar
        estado.plan_pendiente = pendiente
        c.print("[yellow]El plan no se completó y sigue pendiente:[/] /plan aprobar para reintentarlo.")
