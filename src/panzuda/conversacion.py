"""Historial multi-turno y bucle de agente modelo → herramientas → resultados (spec §4)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from panzuda import protocolo_json
from panzuda.contexto import bloque_resumen
from panzuda.herramientas import Contexto, ErrorHerramienta, Registro
from panzuda.herramientas.esquema import validar
from panzuda.mensajes import (
    BloquesProveedor,
    CambioProveedor,
    ErrorProveedor,
    EsperaProveedor,
    Evento,
    Fin,
    LlamadaHerramienta,
    Mensaje,
    RazonamientoDelta,
    TextoDelta,
    Uso,
)
from panzuda.permisos import Decision, Politica
from panzuda.proveedores import Provider

MAX_PASOS = 25
MAX_RESULTADO = 20_000
MAX_INVALIDAS_SEGUIDAS = 2

# (nombre, argumentos, motivo) -> (permitido, motivo_del_usuario)
Confirmador = Callable[[str, dict[str, Any], str], Awaitable[tuple[bool, str]]]


@dataclass
class EjecucionHerramienta:
    """Evento de interfaz: el harness va a ejecutar una herramienta."""

    nombre: str
    argumentos: dict[str, Any]


@dataclass
class ResultadoHerramienta:
    """Evento de interfaz: resultado (resumido) de una herramienta."""

    nombre: str
    ok: bool
    resumen: str


EventoTurno = Evento | EjecucionHerramienta | ResultadoHerramienta


@dataclass
class OpcionesAgente:
    registro: Registro
    politica: Politica
    contexto: Contexto
    confirmar: Confirmador | None = None
    modo: str = "nativo"  # nativo | json | ninguno (del perfil)
    max_pasos: int = MAX_PASOS
    redactar: Callable[[str], str] = field(default=lambda t: t)
    # Instrucciones del proyecto (AGENTS.md…) para el prompt de sistema: (nombre, texto). F4 §3.
    instrucciones: tuple[str, str] | None = None


@dataclass
class ResultadoTurno:
    ok: bool
    texto: str = ""
    error: ErrorProveedor | None = None
    uso: Uso | None = None  # del último paso: tamaño real del contexto en esa petición
    pasos: int = 0
    uso_total: Uso | None = None  # suma de todos los pasos del turno (registro y coste, F4 §5)


@dataclass
class _Respuesta:
    texto: str = ""
    razonamiento: str = ""
    llamadas: list[LlamadaHerramienta] = field(default_factory=list)
    error: ErrorProveedor | None = None
    extra: dict[str, Any] | None = None  # bloques originales del proveedor (F4.5 §2.4)


def truncar(texto: str, limite: int = MAX_RESULTADO) -> str:
    if len(texto) <= limite:
        return texto
    return texto[:limite] + f"\n[… truncado {len(texto) - limite} caracteres]"


def sistema(raiz: str, opciones: OpcionesAgente | None, resumen: str | None = None) -> str | None:
    """Prompt de sistema. ``resumen``: bloque de /compactar (F4 §4.3), que va al final."""
    if opciones is None:
        return resumen
    if opciones.modo == "ninguno":
        # Solo chat: sin instrucciones de herramientas, pero sí las del proyecto y el resumen (F4 §3).
        partes = []
        if opciones.instrucciones:
            partes.append(f"Instrucciones del proyecto ({opciones.instrucciones[0]}):\n{opciones.instrucciones[1]}")
        if resumen:
            partes.append(resumen)
        return "\n\n".join(partes) or None
    texto = (
        "Eres panzuda, un agente de consola. Directorio de trabajo: "
        f"{raiz}\n"
        "Usa las herramientas para leer, listar y buscar archivos de ese directorio en lugar de suponer "
        "su contenido. No puedes acceder a nada fuera de él. Si una herramienta falla o se deniega, "
        "lee el motivo y decide qué hacer. Cuando tengas la respuesta, contesta sin pedir más "
        "herramientas. Responde en el idioma del usuario."
    )
    nombres = {h.nombre for h in opciones.registro.todas()}
    if nombres & {"editar", "escribir_archivo"}:
        texto += (
            "\nPara cambiar archivos usa editar (cambios parciales: copia el fragmento exacto) o "
            "escribir_archivo (archivos nuevos o reescritos por completo). Lee el archivo antes de editarlo."
        )
    if "ejecutar_comando" in nombres:
        texto += (
            "\nPara compilar, probar o inspeccionar usa ejecutar_comando; no tiene entrada estándar, así que "
            "evita los comandos interactivos. Tras cambiar código, ejecuta las pruebas para comprobarlo."
        )
    if nombres - {"leer_archivo", "listar", "buscar"}:
        texto += "\nEl usuario puede denegar cualquier escritura o comando; si lo hace, respeta su motivo."
    if opciones.instrucciones:
        nombre, contenido = opciones.instrucciones
        texto += f"\n\nInstrucciones del proyecto ({nombre}):\n{contenido}"
    if resumen:
        texto += "\n\n" + resumen
    if opciones.modo == "json":  # el protocolo va al final, tras el resumen (F4 §4.3)
        texto += "\n\n" + protocolo_json.instrucciones(opciones.registro.esquemas())
    return texto


def _sumar(a: Uso | None, b: Uso) -> Uso:
    return Uso((a.entrada if a else 0) + b.entrada, (a.salida if a else 0) + b.salida)


class Conversacion:
    def __init__(self) -> None:
        self.historial: list[Mensaje] = []
        self._pendientes: list[LlamadaHerramienta] = []
        self._modo_pendientes = "nativo"
        # Modo json: resultados ya obtenidos del paso en curso (se conservan si se interrumpe).
        self._resultados_json: list[tuple[str, str, str]] = []
        self._errores_json: list[str] = []
        # Uso acumulado del turno en curso; queda disponible aunque el turno se cancele.
        self.uso_turno: Uso | None = None
        # F4 §4.3: tras /compactar, el resumen (y la tarea original) van al prompt de sistema.
        self.resumen: str | None = None
        self.tarea: str | None = None
        # F4 §2.2: se llama tras cada paso completo (assistant + resultados) para guardar la sesión.
        self.al_paso: Callable[[], None] | None = None
        # Uso aún no guardado en la sesión; quien persiste lo toma y lo pone a None.
        self.uso_pendiente: Uso | None = None
        # Motivo de la próxima cancelación si no la pidió el usuario (p. ej. --timeout en -p).
        self.motivo_cancelacion: str | None = None

    async def turno(
        self,
        proveedor: Provider,
        modelo: str,
        entrada: str,
        al_evento: Callable[[EventoTurno], None] | None = None,
        opciones: OpcionesAgente | None = None,
    ) -> ResultadoTurno:
        """Ejecuta un turno completo del agente.

        Coherencia del historial (spec §2.2):
        - Si el turno falla o se cancela antes de completar ningún paso con herramientas, el
          historial queda exactamente como estaba.
        - Si ya hubo pasos, se conservan; las llamadas sin resultado reciben uno de "cancelado"
          o "no ejecutado" y la respuesta parcial del asistente se descarta.
        La cancelación se propaga (CancelledError) después de reparar el historial.
        """
        previo = len(self.historial)
        self.historial.append(Mensaje("user", entrada))
        self._pendientes = []
        self.uso_turno = None
        try:
            resultado = await self._bucle(proveedor, modelo, al_evento, opciones)
        except asyncio.CancelledError:
            self._reparar(previo, self.motivo_cancelacion or "cancelado por el usuario")
            self.motivo_cancelacion = None
            raise
        except BaseException:
            self._reparar(previo, "no ejecutado: error interno del harness")
            raise
        if not resultado.ok:
            self._reparar(previo, "no ejecutado: el turno terminó con un error")
        resultado.uso_total = self.uso_turno
        return resultado

    def bloque(self) -> str | None:
        """Bloque del resumen para el prompt de sistema, o None si no se ha compactado."""
        return bloque_resumen(self.tarea or "", self.resumen) if self.resumen else None

    # -- reparación del historial ----------------------------------------------------

    def _reparar(self, previo: int, motivo: str) -> None:
        if len(self.historial) == previo + 1:
            del self.historial[previo:]  # solo el user del turno: como si no hubiera ocurrido
            return
        if not self._pendientes:
            return
        if self._modo_pendientes == "json":
            resultados = self._resultados_json + [(ll.id, ll.nombre, motivo) for ll in self._pendientes]
            texto = protocolo_json.formatear_resultados(resultados, self._errores_json)
            self.historial.append(Mensaje("user", texto, es_resultado=True))
        else:
            for ll in self._pendientes:
                self.historial.append(Mensaje("tool", motivo, id_llamada=ll.id, nombre_herramienta=ll.nombre))
        self._pendientes = []

    # -- bucle ---------------------------------------------------------------------------

    async def _bucle(
        self,
        proveedor: Provider,
        modelo: str,
        al_evento: Callable[[EventoTurno], None] | None,
        opciones: OpcionesAgente | None,
    ) -> ResultadoTurno:
        avisar = al_evento or (lambda _e: None)
        nativas = opciones is not None and opciones.modo == "nativo"
        esquemas = opciones.registro.esquemas() if nativas and opciones else []
        texto_sistema = sistema(str(opciones.contexto.confinamiento.raiz) if opciones else "", opciones, self.bloque())
        max_pasos = opciones.max_pasos if opciones else 1
        uso: Uso | None = None
        invalidas = 0

        for paso in range(1, max_pasos + 1):
            mensajes = ([Mensaje("system", texto_sistema)] if texto_sistema else []) + self.historial
            r, uso_paso = await self._recibir(proveedor, mensajes, esquemas, modelo, avisar)
            uso = uso_paso or uso
            if uso_paso:
                self.uso_turno = _sumar(self.uso_turno, uso_paso)
                self.uso_pendiente = _sumar(self.uso_pendiente, uso_paso)
            if r.error:
                return ResultadoTurno(False, error=r.error, uso=uso, pasos=paso)

            errores_formato: list[str] = []
            llamadas = r.llamadas
            if opciones is not None and opciones.modo == "json":
                llamadas, errores_formato = protocolo_json.extraer(r.texto)

            if not llamadas and not errores_formato:
                self.historial.append(Mensaje("assistant", r.texto, razonamiento=r.razonamiento or None, extra=r.extra))
                return ResultadoTurno(True, texto=r.texto, uso=uso, pasos=paso)

            if opciones is None or opciones.modo == "ninguno":
                return ResultadoTurno(
                    False,
                    error=ErrorProveedor(
                        "respuesta_invalida", "El modelo pidió herramientas, pero no se le ofrecieron en este turno."
                    ),
                    uso=uso,
                    pasos=paso,
                )

            # Se guarda el mensaje del asistente con sus llamadas antes de ejecutarlas.
            if opciones.modo == "json":
                self.historial.append(Mensaje("assistant", r.texto, razonamiento=r.razonamiento or None))
            else:
                self.historial.append(
                    Mensaje(
                        "assistant",
                        r.texto,
                        razonamiento=r.razonamiento or None,
                        llamadas=list(llamadas),
                        extra=r.extra,
                    )
                )
            self._pendientes = list(llamadas)
            self._modo_pendientes = opciones.modo

            paso_invalido = bool(errores_formato)
            resultados_json: list[tuple[str, str, str]] = []
            self._resultados_json, self._errores_json = resultados_json, errores_formato
            for llamada in llamadas:
                contenido, invalida = await self._ejecutar(llamada, opciones, avisar)
                paso_invalido = paso_invalido or invalida
                if opciones.modo == "json":
                    resultados_json.append((llamada.id, llamada.nombre, contenido))
                else:
                    self.historial.append(
                        Mensaje("tool", contenido, id_llamada=llamada.id, nombre_herramienta=llamada.nombre)
                    )
                self._pendientes.remove(llamada)
            if opciones.modo == "json":
                self.historial.append(
                    Mensaje(
                        "user", protocolo_json.formatear_resultados(resultados_json, errores_formato), es_resultado=True
                    )
                )
                self._resultados_json, self._errores_json = [], []
            if self.al_paso:
                self.al_paso()  # paso completo (assistant + todos sus resultados): se puede guardar

            invalidas = invalidas + 1 if paso_invalido else 0
            if invalidas >= MAX_INVALIDAS_SEGUIDAS:
                return ResultadoTurno(
                    False,
                    error=ErrorProveedor(
                        "respuesta_invalida",
                        f"El modelo envió {MAX_INVALIDAS_SEGUIDAS} respuestas seguidas con llamadas inválidas. "
                        'Prueba con otro modelo o con herramientas = "json"/"nativo" en el perfil.',
                    ),
                    uso=uso,
                    pasos=paso,
                )

        return ResultadoTurno(
            False,
            error=ErrorProveedor("limite", f"Se alcanzó el límite de {max_pasos} pasos sin una respuesta final."),
            uso=uso,
            pasos=max_pasos,
        )

    async def _recibir(
        self,
        proveedor: Provider,
        mensajes: list[Mensaje],
        esquemas: list[dict[str, Any]],
        modelo: str,
        avisar: Callable[[EventoTurno], None],
    ) -> tuple[_Respuesta, Uso | None]:
        r = _Respuesta()
        texto: list[str] = []
        razonamiento: list[str] = []
        uso: Uso | None = None
        async for evento in proveedor.chat(mensajes, esquemas, modelo):
            avisar(evento)
            if isinstance(evento, TextoDelta):
                texto.append(evento.texto)
            elif isinstance(evento, RazonamientoDelta):
                razonamiento.append(evento.texto)
            elif isinstance(evento, LlamadaHerramienta):
                r.llamadas.append(evento)
            elif isinstance(evento, Uso):
                uso = evento
            elif isinstance(evento, BloquesProveedor):
                r.extra = {evento.proveedor: evento.bloques}
            elif isinstance(evento, CambioProveedor | EsperaProveedor):
                # El respaldo repite el paso con otro proveedor: lo recibido hasta aquí se descarta.
                r, texto, razonamiento, uso = _Respuesta(), [], [], None
            elif isinstance(evento, ErrorProveedor):
                r.error = evento
                break
            elif isinstance(evento, Fin):
                break
        r.texto, r.razonamiento = "".join(texto), "".join(razonamiento)
        return r, uso

    async def _ejecutar(
        self, llamada: LlamadaHerramienta, opciones: OpcionesAgente, avisar: Callable[[EventoTurno], None]
    ) -> tuple[str, bool]:
        """Valida, pide permiso y ejecuta. Devuelve (contenido para el modelo, llamada_invalida)."""
        herramienta = opciones.registro.obtener(llamada.nombre)
        if herramienta is None:
            nombres = ", ".join(h.nombre for h in opciones.registro.todas())
            return self._fallo(
                llamada, f"Error: herramienta desconocida '{llamada.nombre}'. Disponibles: {nombres}.", avisar
            ), True
        try:
            args = json.loads(llamada.argumentos_json or "{}")
        except json.JSONDecodeError as e:
            return self._fallo(llamada, f"Error: los argumentos no son JSON válido ({e.msg}).", avisar), True
        errores = validar(herramienta.parametros, args)
        if errores:
            return self._fallo(llamada, "Error: argumentos inválidos: " + "; ".join(errores), avisar), True

        decision, motivo = opciones.politica.evaluar(herramienta, args)
        if decision is Decision.PREGUNTAR:
            if opciones.confirmar is None:
                return self._fallo(
                    llamada, f"Denegado: requiere confirmación ({motivo}) y no hay a quién preguntar.", avisar
                ), False
            permitido, motivo_usuario = await opciones.confirmar(herramienta.nombre, args, motivo)
            if not permitido:
                extra = f" Motivo: {motivo_usuario}" if motivo_usuario else ""
                return self._fallo(llamada, f"Denegado por el usuario.{extra}", avisar), False
        elif decision is Decision.DENEGAR:
            return self._fallo(llamada, f"Denegado: {motivo}.", avisar), False

        avisar(EjecucionHerramienta(herramienta.nombre, args))
        try:
            salida = await herramienta.ejecutar(args, opciones.contexto)
            ok = True
        except ErrorHerramienta as e:
            salida, ok = f"Error: {e}", False
        except OSError as e:
            salida, ok = f"Error de E/S en {herramienta.nombre}: {e.strerror or e}", False
        except Exception as e:  # noqa: BLE001 - un fallo de herramienta no termina el turno (spec §4)
            salida, ok = f"Error interno en {herramienta.nombre} ({type(e).__name__}): {e}", False
        contenido = truncar(opciones.redactar(salida))
        avisar(ResultadoHerramienta(herramienta.nombre, ok, _resumen(contenido)))
        return contenido, False

    @staticmethod
    def _fallo(llamada: LlamadaHerramienta, mensaje: str, avisar: Callable[[EventoTurno], None]) -> str:
        avisar(ResultadoHerramienta(llamada.nombre, False, mensaje))
        return mensaje


def _resumen(contenido: str) -> str:
    lineas = contenido.count("\n") + 1 if contenido else 0
    primera = contenido.split("\n", 1)[0][:100]
    return f"{primera}" + (f" (+{lineas - 1} líneas)" if lineas > 1 else "")
