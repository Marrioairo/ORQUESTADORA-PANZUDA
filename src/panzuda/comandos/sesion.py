"""Comandos /sesion, /contexto y /compactar (F11.0: trasladados de repl.py sin cambios de comportamiento)."""

from __future__ import annotations

from rich.markup import escape

from panzuda import repl, sesiones
from panzuda.config import ErrorConfig
from panzuda.contexto import FalloCompactar, NadaQueCompactar, compactar, inicios_de_turno
from panzuda.mensajes import Uso
from panzuda.sesiones import ErrorSesion


async def cmd_sesion(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    sub = args[0].lower() if args else ""
    try:
        if not sub:
            if not estado.guardar_sesion:
                c.print("Esta ejecución no guarda la sesión (--sin-sesion).")
            elif estado.sesion is None:
                c.print("La sesión se guardará con el primer turno.")
            else:
                c.print(f"Sesión {escape(estado.sesion.id)} · {escape(str(estado.sesion.ruta))}")
            c.print(f"Mensajes en el historial: {len(estado.conversacion.historial)}")
        elif sub == "lista" and len(args) == 1:
            filas = sesiones.resumen(sesiones.listar(estado.dir_sesiones)[:10])
            if not filas:
                c.print("No hay sesiones guardadas.")
            for id_, raiz, primero in filas:
                c.print(
                    f"  [cyan]{escape(id_)}[/] [dim]{repl._seguro(estado.redactor, raiz)}[/] "
                    f"{repl._seguro(estado.redactor, primero[:60])}",
                    emoji=False,
                )
        elif sub == "nueva" and len(args) == 1:
            estado.nueva_sesion()
            c.print("Sesión nueva: historial vacío.")
        elif sub == "borrar" and len(args) == 2:
            estado.borrar_sesion(args[1])
            c.print(f"Sesión {escape(args[1])} borrada.")
        elif sub == "reanudar" and len(args) == 2:
            datos = sesiones.leer(sesiones.ruta_de(args[1], estado.dir_sesiones))
            avisos = estado.reanudar(datos)
            avisos += await estado.aplicar_nivel()  # el suelo pudo subir: cierra los MCP no permitidos
            for aviso in avisos:
                c.print(f"[yellow]Aviso:[/] {repl._seguro(estado.redactor, aviso)}", emoji=False)
            c.print(
                f"Sesión {escape(datos.id)} reanudada: {len(datos.historial)} mensajes · modelo "
                f"{escape(estado.etiqueta)}."
            )
        else:
            c.print("Uso: /sesion [lista | nueva | reanudar <id> | borrar <id>]")
    except (ErrorSesion, OSError) as e:
        repl.mostrar_error(c, estado.redactor, str(e))


def cmd_contexto(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if args and args[0].lower() == "recargar":
        estado.recargar_instrucciones()
        estado.config.avisos.extend(a for a in estado.recargar_skills() if a not in estado.config.avisos)  # F12
    tokens, real = estado.tokens()
    limite = estado.limite_contexto()
    tipo = "según el último uso" if real else "estimados"
    porcentaje = f" de {limite} ({tokens / limite:.0%})" if limite else " (el perfil no declara 'contexto')"
    c.print(f"Tokens {tipo}: {tokens}{porcentaje}")
    historial = estado.conversacion.historial
    c.print(f"Mensajes: {len(historial)} · turnos: {len(inicios_de_turno(historial))}")
    if estado.instrucciones:
        extra = " (truncadas)" if estado.instrucciones.truncado else ""
        nombre, n = escape(estado.instrucciones.nombre), len(estado.instrucciones.texto)
        c.print(f"Instrucciones del proyecto: {nombre}, {n} caracteres{extra}")
    else:
        c.print(f"Instrucciones del proyecto: ninguna ({escape(', '.join(estado.config.instrucciones_proyecto))})")
    uso = estado.sesion.uso if estado.sesion else {}
    for etiqueta, (entrada, salida) in sorted(uso.items()):
        linea = f"Uso de {etiqueta}: entrada {entrada} · salida {salida}"
        coste = repl.coste_estimado(estado.config, etiqueta, entrada, salida)
        if coste is not None:
            linea += f" · coste estimado ${coste:.4f}"
        c.print(escape(linea))


async def cmd_compactar(estado: repl.Estado, args: list[str]) -> None:
    c = estado.consola
    if len(args) > 1 or (args and not args[0].isdigit()):
        c.print("Uso: /compactar [N]  (N = turnos recientes que se conservan, por defecto 2)")
        return
    if not estado.perfil or not estado.modelo:
        repl.mostrar_error(c, estado.redactor, "No hay modelo activo para resumir. Elige uno con /model.")
        return
    conservar = int(args[0]) if args else 2
    c.print("[dim]Compactando con el modelo activo…[/]")
    try:
        conversacion = estado.conversacion
        resultado = await compactar(
            conversacion.historial,
            estado.proveedor(estado.perfil),
            estado.modelo,
            conservar,
            estado.redactor,
            resumen_previo=conversacion.resumen,
            tarea_previa=conversacion.tarea,
            limite_contexto=estado.limite_contexto(),
        )
    except NadaQueCompactar as e:
        c.print(escape(str(e)) + ".")
        return
    except FalloCompactar as e:
        repl.mostrar_error(c, estado.redactor, e.error)
        c.print("El historial no ha cambiado.")
        return
    except ErrorConfig as e:
        repl.mostrar_error(c, estado.redactor, e)
        return
    antes, _ = estado.tokens()
    conversacion.historial = resultado.historial
    # El resumen se redacta antes de entrar en el prompt y en el disco (F4 §4.3).
    conversacion.resumen, conversacion.tarea = estado.redactor(resultado.resumen), estado.redactor(resultado.tarea)
    estado.ultimo_uso = None
    if resultado.uso is not None:
        conversacion.uso_pendiente = Uso(
            (conversacion.uso_pendiente.entrada if conversacion.uso_pendiente else 0) + resultado.uso.entrada,
            (conversacion.uso_pendiente.salida if conversacion.uso_pendiente else 0) + resultado.uso.salida,
        )
    if estado.guardar_sesion and estado.sesion is not None and not estado.guardado_roto:
        try:
            estado.sesion.compactado(conversacion.historial, conversacion.resumen, conversacion.tarea)
        except OSError as e:
            estado.guardado_roto = True
            repl.mostrar_error(
                c, estado.redactor, f"No se pudo guardar la sesión ({e.strerror or e}); se deja de guardar."
            )
    estado.persistir()  # el uso de la compactación (F4 §4.3)
    despues, _ = estado.tokens()
    c.print(
        f"Compactado: {resultado.resumidos} mensajes resumidos; se conservan los últimos "
        f"{resultado.conservados} turnos. Tokens: ~{antes} → ~{despues}."
    )
