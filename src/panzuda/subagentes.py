"""Sub-agentes: la herramienta ``delegar`` y sus roles (spec F5 §2).

Un sub-agente es una ``Conversacion`` nueva, sin el historial del principal, con su prompt de rol,
su modelo y sus herramientas. Todas sus acciones pasan por la misma política de permisos.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from panzuda.config import ErrorConfig, separar_modelo
from panzuda.conversacion import Confirmador, Conversacion, OpcionesAgente
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta, Registro
from panzuda.mensajes import Uso

if TYPE_CHECKING:
    from panzuda.config import Config
    from panzuda.permisos import Politica
    from panzuda.proveedores import Provider

CATEGORIAS_ROL = ("lectura", "escritura", "ejecucion")
MAX_PARALELO = 4


@dataclass(frozen=True)
class Rol:
    nombre: str
    descripcion: str
    prompt: str
    categorias: tuple[str, ...] = ()
    modelo: str | None = None  # "perfil:modelo"; None = el modelo activo del principal
    max_pasos: int = 25
    respaldo: bool | None = None  # None: con respaldo solo si no fija modelo (§2.3)


ROLES_PREDEFINIDOS: dict[str, Rol] = {
    "planificador": Rol(
        "planificador",
        "Escribe una spec o un plan a partir del brief. Solo lee.",
        "Eres el planificador. Lee lo necesario y escribe una spec breve: alcance, diseño, pruebas y "
        "criterios de aceptación verificables. No cambies archivos: tu informe final es la spec.",
        ("lectura",),
        max_pasos=15,
    ),
    "trabajador": Rol(
        "trabajador",
        "Implementa y prueba lo que pide el brief. Lee, escribe y ejecuta.",
        "Eres el trabajador. Implementa exactamente lo que pide el brief, con cambios mínimos, y ejecuta "
        "las pruebas. Tu informe final dice qué cambiaste, qué comandos ejecutaste y su resultado real.",
        ("lectura", "escritura", "ejecucion"),
        max_pasos=25,
    ),
    "revisor": Rol(
        "revisor",
        "Revisión Goldfish: revisa sin contexto previo y clasifica hallazgos. Solo lee.",
        "Eres el revisor Goldfish: no conoces la conversación, solo el brief. Revisa los archivos que "
        "indica y clasifica cada hallazgo como Blocker, Major, Minor o Nit, con evidencia archivo:línea y "
        "una propuesta. Termina con un veredicto. No cambies archivos.",
        ("lectura",),
        max_pasos=15,
    ),
}


def roles(config: Config) -> dict[str, Rol]:
    """Los predefinidos con los cambios del usuario, más los roles nuevos de ``[agentes]``."""
    tabla = dict(ROLES_PREDEFINIDOS)
    for nombre, campos in config.agentes.items():
        valores: dict[str, Any] = dict(campos)
        if "herramientas" in valores:
            valores["categorias"] = tuple(valores.pop("herramientas"))
        base = tabla.get(nombre)
        tabla[nombre] = replace(base, **valores) if base else Rol(nombre=nombre, **valores)
    return tabla


# --- Eventos de interfaz (§2.7) ------------------------------------------------------------


@dataclass
class InicioSubagente:
    rol: str
    etiqueta: str


@dataclass
class EventoSubagente:
    rol: str
    etiqueta: str
    evento: object


@dataclass
class FinSubagente:
    rol: str
    etiqueta: str
    ok: bool
    pasos: int
    uso: Uso | None


@dataclass
class _Preparado:
    """Lo que se resuelve antes de ocupar una plaza del semáforo."""

    rol: Rol
    categorias: tuple[str, ...]
    modo: str
    conversacion: Conversacion
    activa: list[str]  # etiqueta del eslabón que responde; cambia con un salto de respaldo
    proveedor: Provider | None = None
    modelo: str = ""


# (etiqueta, con_respaldo, al_cambiar) -> (proveedor, modelo)
Resolver = Callable[[str, bool, Callable[[str], None]], "tuple[Provider, str]"]


class Delegador:
    def __init__(
        self,
        *,
        config: Config,
        resolver: Resolver,
        registro_base: Registro,
        politica: Politica,
        confirmar: Callable[[], Confirmador | None],
        redactar: Callable[[str], str],
        instrucciones: Callable[[], tuple[str, str] | None],
        registrar_uso: Callable[[str, Uso], None],
        etiqueta_activa: Callable[[], str],
    ) -> None:
        self.config = config
        self._resolver = resolver
        self._registro_base = registro_base
        self._politica = politica
        self._confirmar = confirmar
        self._redactar = redactar
        self._instrucciones = instrucciones
        self._registrar_uso = registrar_uso
        self._etiqueta_activa = etiqueta_activa
        self._semaforo = asyncio.Semaphore(MAX_PARALELO)
        self._lock = asyncio.Lock()  # una confirmación a la vez
        self._retenidos: list[tuple[Callable[[object], None], object]] = []
        # Ctrl+C en una confirmación: las que esperaban el lock no llegan a preguntar (se cancelan).
        self._cancelando = False
        self._activos = 0

    # --- Herramienta ------------------------------------------------------------------

    def herramienta(self) -> Herramienta:
        tabla = roles(self.config)
        lineas = "\n".join(
            f"- {r.nombre} ({', '.join(r.categorias) or 'sin herramientas'}): {r.descripcion}" for r in tabla.values()
        )
        propiedades: dict[str, Any] = {
            "rol": {"type": "string", "enum": list(tabla), "description": "Rol del sub-agente."},
            "brief": {
                "type": "string",
                "description": "Encargo autocontenido: objetivo, archivos y criterios de aceptación.",
            },
        }
        if self.config.delegar_modelos:
            propiedades["modelo"] = {
                "type": "string",
                "enum": list(self.config.delegar_modelos),
                "description": "Modelo perfil:modelo para este sub-agente (opcional).",
            }
        return Herramienta(
            nombre="delegar",
            descripcion=(
                "Lanza un sub-agente con contexto limpio: no ve esta conversación, solo el brief. "
                "Devuelve su informe final. Varias llamadas en la misma respuesta se ejecutan a la vez. "
                f"Roles:\n{lineas}"
            ),
            parametros={"type": "object", "properties": propiedades, "required": ["rol", "brief"]},
            categoria="lectura",  # no actúa por sí misma: cada acción del sub-agente pasa por la política
            ejecutar=self.ejecutar,
            objetivo=lambda a: str(a.get("rol", "")),
            paralela=True,
        )

    # --- Ejecución --------------------------------------------------------------------

    async def ejecutar(self, args: dict[str, Any], contexto: Contexto) -> str:
        # Validar y preparar ANTES del semáforo: todas las llamadas del paso pasan por aquí antes de que
        # nadie pueda tener el lock de confirmación, así un fallo temprano no se pinta sobre una pregunta.
        preparado = self._preparar(args)
        self._activos += 1
        try:
            async with self._semaforo:
                return await self._correr(preparado, args["brief"], contexto)
        finally:
            self._activos -= 1
            if self._activos == 0:
                self._cancelando = False  # la cancelación de un paso no afecta al siguiente

    def _preparar(self, args: dict[str, Any]) -> _Preparado:
        tabla = roles(self.config)
        rol = tabla.get(args["rol"])
        if rol is None:
            raise ErrorHerramienta(f"rol desconocido '{args['rol']}'. Roles: {', '.join(tabla)}.")
        etiqueta, elegido = self._modelo(rol, args)
        perfil = self._validar(etiqueta, elegido)
        categorias, modo = self._herramientas(rol, perfil)
        con_respaldo = rol.respaldo if rol.respaldo is not None else not elegido
        preparado = _Preparado(rol, categorias, modo, Conversacion(), [etiqueta])

        def al_cambiar(nueva: str) -> None:  # reparte el uso entre eslabones (§2.3, §2.6)
            self._uso(preparado.activa[0], preparado.conversacion.uso_pendiente)
            preparado.conversacion.uso_pendiente = None
            preparado.activa[0] = nueva

        try:
            preparado.proveedor, preparado.modelo = self._resolver(etiqueta, con_respaldo, al_cambiar)
        except ErrorConfig as e:
            raise ErrorHerramienta(f"no se pudo preparar {etiqueta}: {e}") from None
        return preparado

    async def _correr(self, p: _Preparado, brief: str, contexto: Contexto) -> str:
        rol, conversacion, activa = p.rol, p.conversacion, p.activa
        destino = contexto.avisar or (lambda _e: None)

        def avisar(evento: object) -> None:
            self._emitir(destino, EventoSubagente(rol.nombre, activa[0], evento))

        opciones = OpcionesAgente(
            registro=self._registro_base.filtrar(p.categorias),
            politica=self._politica,
            contexto=replace(contexto, avisar=None),
            confirmar=self._confirmador(rol.nombre),
            modo=p.modo,
            max_pasos=rol.max_pasos,
            redactar=self._redactar,
            instrucciones=self._instrucciones(),
            prompt_rol=rol.prompt,
        )
        self._emitir(destino, InicioSubagente(rol.nombre, activa[0]))
        resultado = None
        try:
            assert p.proveedor is not None
            resultado = await conversacion.turno(p.proveedor, p.modelo, brief, avisar, opciones)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._esperar_pregunta()  # un fallo interno tampoco se pinta sobre una pregunta
            raise
        finally:
            self._uso(activa[0], conversacion.uso_pendiente)  # también si se cancela o falla (§2.4)
            conversacion.uso_pendiente = None
            ok = resultado is not None and resultado.ok
            pasos = resultado.pasos if resultado else 0
            self._emitir(destino, FinSubagente(rol.nombre, activa[0], ok, pasos, conversacion.uso_turno))
        await self._esperar_pregunta()  # el informe no se entrega encima de la pregunta de otro (§2.7)
        if resultado.ok:
            return f"[{rol.nombre} · {activa[0]}] {resultado.texto}"
        error = resultado.error
        detalle = f"{error.tipo}: {error.mensaje}" if error else "sin detalle"
        raise ErrorHerramienta(f"el sub-agente {rol.nombre} ({activa[0]}) falló: {detalle}")

    async def _esperar_pregunta(self) -> None:
        async with self._lock:
            pass
        self._vaciar()

    def _modelo(self, rol: Rol, args: dict[str, Any]) -> tuple[str, bool]:
        """(etiqueta, elegida): argumento > rol > activo (§2.2)."""
        if "modelo" in args:
            if args["modelo"] not in self.config.delegar_modelos:
                permitidos = ", ".join(self.config.delegar_modelos) or "ninguno (falta delegar_modelos)"
                raise ErrorHerramienta(f"modelo '{args['modelo']}' no permitido. Permitidos: {permitidos}.")
            return args["modelo"], True
        if rol.modelo:
            return rol.modelo, True
        return self._etiqueta_activa(), False

    def _validar(self, etiqueta: str, elegido: bool) -> str:
        try:
            perfil, modelo = separar_modelo(etiqueta, self.config.perfiles)
        except ErrorConfig as e:
            raise ErrorHerramienta(f"modelo '{etiqueta}' no válido: {e}") from None
        declarados = self.config.perfiles[perfil].modelos
        if elegido and declarados and modelo not in declarados:
            raise ErrorHerramienta(
                f"el perfil '{perfil}' no declara el modelo '{modelo}'. Declarados: {', '.join(declarados)}."
            )
        return perfil

    def _herramientas(self, rol: Rol, perfil: str) -> tuple[tuple[str, ...], str]:
        """Categorías efectivas y modo de herramientas del sub-agente (§2.4, paso 2)."""
        categorias = rol.categorias
        if self._politica.modo == "solo_lectura":
            categorias = tuple(c for c in categorias if c == "lectura")
            if rol.categorias and not categorias:
                raise ErrorHerramienta(
                    f"el rol {rol.nombre} no tiene herramientas disponibles en el modo solo_lectura."
                )
        modo = self.config.perfiles[perfil].herramientas
        if categorias and modo == "ninguno":
            raise ErrorHerramienta(
                f"el rol {rol.nombre} necesita herramientas y el perfil '{perfil}' tiene herramientas = \"ninguno\"."
            )
        return categorias, modo if categorias else "ninguno"

    def _uso(self, etiqueta: str, uso: Uso | None) -> None:
        if uso and (uso.entrada or uso.salida):
            self._registrar_uso(etiqueta, uso)

    # --- Confirmaciones y eventos (§2.7) -------------------------------------------------

    def _confirmador(self, rol: str) -> Confirmador | None:
        confirmar = self._confirmar()
        if confirmar is None:
            return None

        async def serializado(nombre: str, argumentos: dict[str, Any], motivo: str) -> tuple[bool, str]:
            try:
                async with self._lock:
                    if self._cancelando:
                        raise asyncio.CancelledError  # el usuario ya canceló otra pregunta de este paso
                    try:
                        return await confirmar(nombre, argumentos, f"[{rol}] {motivo}".rstrip())
                    except asyncio.CancelledError:
                        self._cancelando = True
                        raise
            finally:
                self._vaciar()  # también si se cancela: no se pierde ningún evento retenido

        return serializado

    def _emitir(self, destino: Callable[[object], None], evento: object) -> None:
        if self._lock.locked():
            self._retenidos.append((destino, evento))  # no se pinta encima de la pregunta
        else:
            destino(evento)

    def _vaciar(self) -> None:
        if self._lock.locked():
            return
        retenidos, self._retenidos = self._retenidos, []
        for destino, evento in retenidos:
            destino(evento)
