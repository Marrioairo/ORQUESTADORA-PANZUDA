"""Historial multi-turno y bucle de agente modelo → herramientas → resultados (spec §4)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, NamedTuple

from panzuda import protocolo_json
from panzuda.contexto import bloque_resumen
from panzuda.eventos import HookEjecutado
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
    texto_valido,
    valor_valido,
)
from panzuda.permisos import Decision, Politica
from panzuda.proveedores import Provider

if TYPE_CHECKING:
    from panzuda.hooks import Hooks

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


@dataclass
class AvisoEvidencia:
    """Evento de interfaz: no se pudo escribir una línea del registro de evidencias (F8 §2.6)."""

    texto: str


EventoTurno = Evento | EjecucionHerramienta | ResultadoHerramienta | AvisoEvidencia | HookEjecutado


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
    # Prompt del rol de un sub-agente (F5 §2.4); va antes de las instrucciones del proyecto.
    prompt_rol: str | None = None
    # Comando de pruebas activo (aceptado o de la sesión, F10 §2.4); None si no hay.
    pruebas: str | None = None
    # Catálogo de skills (F12 §2.3), ya formado; None si no hay skills o la herramienta no se ofrece.
    skills: str | None = None
    # Hooks del usuario (F12.1); None si no hay.
    hooks: Hooks | None = None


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


def truncar_extremos(texto: str, limite: int = MAX_RESULTADO) -> str:
    """Conserva el principio y el final, donde está el resumen de las pruebas (F10 §2.6, m12)."""
    if len(texto) <= limite:
        return texto
    cabeza = limite // 3
    cola = limite - cabeza
    return texto[:cabeza] + f"\n[… omitidos {len(texto) - limite} caracteres …]\n" + texto[-cola:]


class _Ejecutada(NamedTuple):
    """Resultado interno de _ejecutar (F10 m-c): ``salida`` es el texto en bruto de la herramienta."""

    contenido: str
    invalida: bool
    ejecutada: bool
    salida: str


_CODIGO = re.compile(r"^Código de salida: (-?\d+)\.")


@dataclass
class ResultadoEjecucion:
    """Una herramienta ejecutada fuera del bucle del modelo, con su política (F10 §2.6)."""

    ejecutada: bool  # False si fue inválida o se denegó
    codigo: int | None  # código de salida de ejecutar_comando; None si no lo hay (error, tiempo agotado)
    contenido: str  # redactado y recortado, como lo vería el modelo


def sistema(raiz: str, opciones: OpcionesAgente | None, resumen: str | None = None) -> str | None:
    """Prompt de sistema. ``resumen``: bloque de /compactar (F4 §4.3), que va al final."""
    if opciones is None:
        return resumen
    prompt_rol = getattr(opciones, "prompt_rol", None)  # admite objetos que imitan OpcionesAgente
    if opciones.modo == "ninguno":
        # Solo chat: sin instrucciones de herramientas, pero sí las del proyecto y el resumen (F4 §3).
        partes = [f"Tu rol: {prompt_rol}"] if prompt_rol else []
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
    if "delegar" in nombres:
        texto += (
            "\nPara encargar una parte del trabajo a un sub-agente usa delegar. El sub-agente no ve esta "
            "conversación: escribe un brief autocontenido (objetivo, archivos y criterios de aceptación)."
        )
    if nombres - {"leer_archivo", "listar", "buscar", "delegar", "skill"}:
        texto += "\nEl usuario puede denegar cualquier escritura o comando; si lo hace, respeta su motivo."
    pruebas = getattr(opciones, "pruebas", None)
    if pruebas and "ejecutar_comando" in nombres:
        texto += (
            f"\nComando de pruebas aceptado por el usuario: {pruebas}. "
            "Ejecútalo con ejecutar_comando para comprobar tus cambios."
        )
    if prompt_rol:
        texto += f"\n\nTu rol: {prompt_rol}"
    if opciones.instrucciones:
        nombre, contenido = opciones.instrucciones
        texto += f"\n\nInstrucciones del proyecto ({nombre}):\n{contenido}"
    catalogo_skills = getattr(opciones, "skills", None)  # F12 §7 Minor 5: no va en el modo ninguno
    if catalogo_skills:
        texto += "\n\n" + catalogo_skills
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
        # Contador de llamadas ejecutadas fuera del bucle (ejecutar_herramienta, F10 §2.6).
        self._llamadas_externas = 0
        # Resultado de llamadas terminadas cuyo hook posterior se canceló (F12.1 §2.6). Se busca por identidad:
        # los id se repiten entre pasos (j1, llamada_0).
        self._terminadas: list[tuple[LlamadaHerramienta, str]] = []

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
        self.historial.append(Mensaje("user", texto_valido(entrada)))
        self._pendientes = []
        self._terminadas = []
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

        def contenido(llamada: LlamadaHerramienta) -> str:
            return next((c for ll, c in self._terminadas if ll is llamada), motivo)

        if self._modo_pendientes == "json":
            resultados = self._resultados_json + [(ll.id, ll.nombre, contenido(ll)) for ll in self._pendientes]
            texto = protocolo_json.formatear_resultados(resultados, self._errores_json)
            self.historial.append(Mensaje("user", texto, es_resultado=True))
        else:
            for ll in self._pendientes:
                self.historial.append(Mensaje("tool", contenido(ll), id_llamada=ll.id, nombre_herramienta=ll.nombre))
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
        raiz = str(opciones.contexto.confinamiento.raiz) if opciones else ""
        texto_sistema = texto_valido(sistema(raiz, opciones, self.bloque()) or "")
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
            llamadas = [protocolo_json.normalizar(ll) for ll in llamadas]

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

            resultados_json: list[tuple[str, str, str]] = []
            self._resultados_json, self._errores_json = resultados_json, errores_formato
            if _paralelas(llamadas, opciones.registro):
                invalidas_paso = await self._ejecutar_paralelo(llamadas, opciones, avisar, resultados_json)
            else:
                invalidas_paso = False
                for llamada in llamadas:
                    contenido, invalida, _ejecutada, _salida = await self._ejecutar(llamada, opciones, avisar)
                    invalidas_paso = invalidas_paso or invalida
                    self._anotar(llamada, contenido, opciones.modo, resultados_json)
            paso_invalido = bool(errores_formato) or invalidas_paso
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
        # Se une antes de sanear: un par de sustitutos puede llegar partido entre dos deltas (auditoría A4).
        r.texto, r.razonamiento = texto_valido("".join(texto)), texto_valido("".join(razonamiento))
        try:
            r.extra = valor_valido(r.extra)
        except (RecursionError, ValueError):
            r.extra = None  # demasiado anidados o con NaN: el proveedor reconstruye el mensaje
        return r, uso

    def _anotar(
        self, llamada: LlamadaHerramienta, contenido: str, modo: str, resultados_json: list[tuple[str, str, str]]
    ) -> None:
        """Pasa el resultado de una llamada al historial (o al bloque json del paso) y la saca de pendientes."""
        if modo == "json":
            resultados_json.append((llamada.id, llamada.nombre, contenido))
        else:
            self.historial.append(Mensaje("tool", contenido, id_llamada=llamada.id, nombre_herramienta=llamada.nombre))
        self._pendientes.remove(llamada)

    async def _ejecutar_paralelo(
        self,
        llamadas: list[LlamadaHerramienta],
        opciones: OpcionesAgente,
        avisar: Callable[[EventoTurno], None],
        resultados_json: list[tuple[str, str, str]],
    ) -> bool:
        """Ejecuta a la vez las llamadas de un paso (F5 §2.5). Devuelve si hubo alguna inválida.

        Cada resultado se guarda en su ranura al terminar. Si una tarea falla o se cancela, o se cancela
        el turno, se cancelan y se ESPERAN las demás; los resultados ya obtenidos pasan al historial en
        el orden de las llamadas y las que quedan pendientes las cierra _reparar.
        """
        ranuras: list[_Ejecutada | None] = [None] * len(llamadas)

        async def una(i: int) -> None:
            ranuras[i] = await self._ejecutar(llamadas[i], opciones, avisar)

        tareas = [asyncio.create_task(una(i)) for i in range(len(llamadas))]
        causa: BaseException | None = None
        try:
            pendientes: set[asyncio.Task[None]] = set(tareas)
            while pendientes and causa is None:
                hechas, pendientes = await asyncio.wait(pendientes, return_when=asyncio.FIRST_COMPLETED)
                for t in hechas:
                    if t.cancelled():
                        causa = asyncio.CancelledError()
                    elif t.exception() is not None:
                        causa = t.exception()
        except asyncio.CancelledError as e:
            causa = e
        if causa is not None and await _drenar(tareas):
            causa = asyncio.CancelledError()  # otro Ctrl+C mientras se esperaba a las tareas
        for llamada, ranura in zip(llamadas, ranuras, strict=True):
            if ranura is not None:
                self._anotar(llamada, ranura[0], opciones.modo, resultados_json)
        if causa is not None:
            raise causa
        return any(r is not None and r[1] for r in ranuras)

    async def ejecutar_herramienta(
        self,
        nombre: str,
        args: dict[str, Any],
        opciones: OpcionesAgente,
        avisar: Callable[[EventoTurno], None],
        recortar: Callable[[str], str] = truncar,
    ) -> ResultadoEjecucion:
        """Ejecuta una herramienta con la misma validación, política y confirmación que el bucle (F10 §2.6)."""
        self._llamadas_externas += 1
        llamada = LlamadaHerramienta(f"pruebas-{self._llamadas_externas}", nombre, json.dumps(args, ensure_ascii=False))
        r = await self._ejecutar(llamada, opciones, avisar, recortar)
        m = _CODIGO.match(r.salida) if r.ejecutada else None
        return ResultadoEjecucion(r.ejecutada, int(m.group(1)) if m else None, r.contenido)

    async def _ejecutar(
        self,
        llamada: LlamadaHerramienta,
        opciones: OpcionesAgente,
        avisar: Callable[[EventoTurno], None],
        recortar: Callable[[str], str] = truncar,
    ) -> _Ejecutada:
        """Valida, pide permiso y ejecuta. ``recortar`` acorta el contenido redactado (F10 §2.6)."""
        herramienta = opciones.registro.obtener(llamada.nombre)
        if herramienta is None:
            nombres = ", ".join(h.nombre for h in opciones.registro.todas())
            return _Ejecutada(
                self._fallo(
                    llamada, f"Error: herramienta desconocida '{llamada.nombre}'. Disponibles: {nombres}.", avisar
                ),
                True,
                False,
                "",
            )
        if llamada.invalida:
            return _Ejecutada(self._fallo(llamada, f"Error: {llamada.invalida}.", avisar), True, False, "")
        try:
            args = json.loads(llamada.argumentos_json or "{}")
        except json.JSONDecodeError as e:
            return _Ejecutada(
                self._fallo(llamada, f"Error: los argumentos no son JSON válido ({e.msg}).", avisar), True, False, ""
            )
        errores = validar(herramienta.parametros, args, buscar=herramienta.origen == "mcp")
        if errores:
            return _Ejecutada(
                self._fallo(llamada, "Error: argumentos inválidos: " + "; ".join(errores), avisar), True, False, ""
            )

        politica = opciones.politica
        es_red = herramienta.objetivos_red is not None

        def registrar(tipo: str, motivo_: str) -> None:
            """Denegación de una llamada de red con alcance cargado (F8 §2.6); un fallo no corta el turno."""
            ev = politica.evidencias
            if ev is None or politica.alcance is None:
                return
            try:
                ev.denegada(tipo, herramienta.nombre, args, politica.objetivos_de(herramienta, args), motivo_)
            except OSError as e:
                avisar(AvisoEvidencia(f"no se pudo registrar la evidencia: {e.strerror or e}"))

        motivo_red = politica.revisar_red(herramienta, args)
        if motivo_red:
            registrar("denegada_alcance" if es_red else "denegada_programa_red", motivo_red)
            return _Ejecutada(self._fallo(llamada, f"Denegado: {motivo_red}.", avisar), False, False, "")

        decision, motivo = politica.evaluar(herramienta, args)
        if decision is Decision.PREGUNTAR:
            if opciones.confirmar is None:
                if es_red:
                    registrar("denegada_politica", f"requiere confirmación ({motivo}) y no hay a quién preguntar")
                return _Ejecutada(
                    self._fallo(
                        llamada, f"Denegado: requiere confirmación ({motivo}) y no hay a quién preguntar.", avisar
                    ),
                    False,
                    False,
                    "",
                )
            try:
                permitido, motivo_usuario = await opciones.confirmar(herramienta.nombre, args, motivo)
            except asyncio.CancelledError:
                if es_red:
                    registrar("denegada_confirmacion", "cancelada")
                raise
            if not permitido:
                if es_red:
                    registrar("denegada_confirmacion", motivo_usuario or "denegada en la confirmación")
                extra = f" Motivo: {motivo_usuario}" if motivo_usuario else ""
                return _Ejecutada(self._fallo(llamada, f"Denegado por el usuario.{extra}", avisar), False, False, "")
        elif decision is Decision.DENEGAR:
            if es_red:
                registrar("denegada_politica", motivo)
            return _Ejecutada(self._fallo(llamada, f"Denegado: {motivo}.", avisar), False, False, "")

        if opciones.hooks is not None:
            # Antes del bloque de red: entre la segunda revisión y la línea autorizada no puede haber await.
            try:
                denegado = await opciones.hooks.antes(herramienta, args, politica, opciones.contexto, avisar)
            except asyncio.CancelledError:
                if es_red:
                    registrar("denegada_hook", "cancelada")
                raise
            if denegado:
                if es_red:
                    registrar("denegada_hook", denegado)
                return _Ejecutada(self._fallo(llamada, denegado, avisar), False, False, "")

        evidencias, n_autorizada, con_resultado = None, 0, False
        if es_red:
            # Sin await entre la segunda revisión y la línea autorizada (F8 §2.6, paso 3).
            motivo_red = politica.revisar_red(herramienta, args)
            if motivo_red:
                registrar("denegada_alcance", motivo_red)
                return _Ejecutada(self._fallo(llamada, f"Denegado: {motivo_red}.", avisar), False, False, "")
            evidencias = politica.evidencias
            if evidencias is None:  # defensa: activar_alcance fija las dos cosas a la vez
                return _Ejecutada(
                    self._fallo(llamada, "Denegado: no hay registro de evidencias para el alcance.", avisar),
                    False,
                    False,
                    "",
                )
            try:
                n_autorizada = evidencias.autorizada(herramienta.nombre, args, politica.objetivos_de(herramienta, args))
            except OSError as e:
                mensaje = f"Denegado: no se pudo registrar la evidencia ({e.strerror or e})."
                return _Ejecutada(self._fallo(llamada, mensaje, avisar), False, False, "")

        avisar(EjecucionHerramienta(herramienta.nombre, args))
        inicio = time.monotonic()
        salida, ok, cancelada = "", False, False
        contexto = replace(
            opciones.contexto, avisar=avisar, ruta_denegada=lambda rutas: politica.ruta_denegada(herramienta, rutas)
        )
        try:
            try:
                salida = await herramienta.ejecutar(args, contexto)
                ok = True
            except ErrorHerramienta as e:
                salida, ok = f"Error: {e}", False
            except OSError as e:
                salida, ok = f"Error de E/S en {herramienta.nombre}: {e.strerror or e}", False
            except Exception as e:  # noqa: BLE001 - un fallo de herramienta no termina el turno (spec §4)
                salida, ok = f"Error interno en {herramienta.nombre} ({type(e).__name__}): {e}", False
            except asyncio.CancelledError:
                cancelada = True
                raise
        finally:
            if evidencias is not None:
                try:
                    evidencias.resultado(
                        n_autorizada,
                        ok=ok,
                        cancelada=cancelada,
                        duracion_s=time.monotonic() - inicio,
                        salida=None if cancelada else salida,
                    )
                    con_resultado = True
                except OSError as e:
                    avisar(AvisoEvidencia(f"no se pudo registrar el resultado: {e.strerror or e}"))
        salida = texto_valido(salida)  # p. ej. un nombre de archivo que no es UTF-8 (auditoría A4)
        contenido = recortar(opciones.redactar(salida))
        if evidencias is not None:
            # F8.1 §2.1: delante, para que el truncado no lo corte.
            marca = (
                f"[evidencia {n_autorizada}]"
                if con_resultado
                else (f"[evidencia {n_autorizada} sin resultado registrado: no se puede citar]")
            )
            contenido = f"{marca}\n{contenido}"
        if opciones.hooks is not None:
            anadidos: list[str] = []
            try:
                await opciones.hooks.despues(
                    herramienta, args, politica, ok, contenido, opciones.contexto, avisar, anadidos
                )
            except asyncio.CancelledError:
                # La herramienta terminó: el modelo debe saberlo, o podría repetirla (F12.1 §2.6).
                contenido = "\n".join([contenido, *anadidos])
                self._terminadas.append((llamada, contenido))
                avisar(ResultadoHerramienta(herramienta.nombre, ok, _resumen(contenido)))
                raise
            contenido = "\n".join([contenido, *anadidos])
        avisar(ResultadoHerramienta(herramienta.nombre, ok, _resumen(contenido)))
        return _Ejecutada(contenido, False, True, salida)

    @staticmethod
    def _fallo(llamada: LlamadaHerramienta, mensaje: str, avisar: Callable[[EventoTurno], None]) -> str:
        mensaje = texto_valido(mensaje)
        avisar(ResultadoHerramienta(llamada.nombre, False, mensaje))
        return mensaje


def _paralelas(llamadas: list[LlamadaHerramienta], registro: Registro) -> bool:
    """Solo van a la vez si son varias y TODAS son de herramientas paralelas (F5 §2.5)."""
    if len(llamadas) < 2:
        return False
    herramientas = [registro.obtener(ll.nombre) for ll in llamadas]
    return all(h is not None and h.paralela for h in herramientas)


async def _drenar(tareas: list[asyncio.Task[None]]) -> bool:
    """Cancela las tareas y espera a que terminen todas, aunque llegue otra cancelación.

    Devuelve True si se recibió una cancelación mientras se esperaba (hay que relanzarla).
    """
    recancelado = False
    for t in tareas:
        t.cancel()
    pendientes = {t for t in tareas if not t.done()}
    while pendientes:
        try:
            _, pendientes = await asyncio.wait(pendientes)
        except asyncio.CancelledError:
            recancelado = True  # ya tienen la cancelación pedida: se deja que terminen su limpieza
    for t in tareas:
        if not t.cancelled():
            t.exception()  # recogida: sin avisos de "exception was never retrieved"
    return recancelado


def _resumen(contenido: str) -> str:
    lineas = contenido.count("\n") + 1 if contenido else 0
    primera = contenido.split("\n", 1)[0][:100]
    return f"{primera}" + (f" (+{lineas - 1} líneas)" if lineas > 1 else "")
