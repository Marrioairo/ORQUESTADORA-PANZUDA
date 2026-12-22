"""Sub-agentes: la herramienta ``delegar`` y sus roles (spec F5 §2).

Un sub-agente es una ``Conversacion`` nueva, sin el historial del principal, con su prompt de rol,
su modelo y sus herramientas. Todas sus acciones pasan por la misma política de permisos.
"""

from __future__ import annotations

import asyncio
import shlex
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from panzuda.config import ErrorConfig, separar_modelo
from panzuda.conversacion import Confirmador, Conversacion, OpcionesAgente
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta, Registro
from panzuda.herramientas.cli import entorno_pasado, resolver_programa, ruta_path, sustituir
from panzuda.herramientas.ejecucion import ejecutar_proceso
from panzuda.mensajes import Uso
from panzuda.permisos import Decision
from panzuda.privacidad import DESCRIPCION

if TYPE_CHECKING:
    from panzuda.config import Config
    from panzuda.hooks import Hooks
    from panzuda.permisos import Politica
    from panzuda.proveedores import Provider

CATEGORIAS_ROL = ("lectura", "escritura", "ejecucion")
MAX_PARALELO = 4
# Por encima, el brief en un argumento choca con el límite de la línea de órdenes de Windows (F5.5 §2.6).
MAX_BRIEF_ARGUMENTO = 30_000
VISTA_BRIEF = 500


@dataclass(frozen=True)
class Rol:
    nombre: str
    descripcion: str
    prompt: str
    categorias: tuple[str, ...] = ()
    modelo: str | None = None  # "perfil:modelo"; None = el modelo activo del principal
    max_pasos: int = 25
    respaldo: bool | None = None  # None: con respaldo solo si no fija modelo (§2.3)
    # Agente externo (F5.5 §2.6): un programa en lugar de un modelo. El brief va por stdin o en {brief}.
    externo: tuple[str, ...] | None = None
    entrada: str = "stdin"
    timeout_s: int = 600
    entorno_pasar: tuple[str, ...] = ()
    ubicacion: str = "nube"  # agente externo: clase para el modo privado (F9 §2.6)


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
        if "externo" in valores:
            valores["externo"] = tuple(valores["externo"])
            valores["entorno_pasar"] = tuple(valores.get("entorno_pasar", ()))
            valores.setdefault("prompt", "")
        base = tabla.get(nombre)
        tabla[nombre] = replace(base, **valores) if base else Rol(nombre=nombre, **valores)
    return tabla


# --- Eventos de interfaz (§2.7) ------------------------------------------------------------


@dataclass
class InicioSubagente:
    rol: str
    etiqueta: str
    externo: bool = False  # agente externo por CLI (F5.5): sin modelo ni pasos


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
    externo: bool = False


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


@dataclass
class _Externo:
    """Agente externo listo para ejecutar: argv con la ruta ya resuelta y la herramienta sintética."""

    rol: Rol
    argv: list[str]
    entrada: bytes | None
    herramienta: Herramienta
    args: dict[str, Any]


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
        hooks: Callable[[], Hooks | None] = lambda: None,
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
        self._hooks = hooks
        self._semaforo = asyncio.Semaphore(MAX_PARALELO)
        self._lock = asyncio.Lock()  # una confirmación a la vez
        self._retenidos: list[tuple[Callable[[object], None], object]] = []
        # Ctrl+C en una confirmación: las que esperaban el lock no llegan a preguntar (se cancelan).
        self._cancelando = False
        self._activos = 0
        # Herramienta sintética de cada agente externo pendiente de confirmar: (rol, brief) -> herramienta.
        self._en_curso: dict[tuple[str, str], Herramienta] = {}

    @property
    def registro_base(self) -> Registro:
        """Herramientas que pueden recibir los sub-agentes (integradas, CLI y MCP; sin delegar).

        Es un objeto distinto del registro principal: las herramientas MCP se añaden y se quitan en los dos.
        """
        return self._registro_base

    # --- Herramienta ------------------------------------------------------------------

    def herramienta(self) -> Herramienta:
        tabla = roles(self.config)
        lineas = "\n".join(
            f"- {r.nombre} ({'externo' if r.externo else ', '.join(r.categorias) or 'sin herramientas'}): "
            f"{r.descripcion}"
            for r in tabla.values()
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
        rol = roles(self.config).get(args["rol"])
        externo = self._preparar_externo(rol, args, contexto) if rol and rol.externo else None
        preparado = None if externo else self._preparar(args)
        with self._contada():
            async with self._semaforo:
                if externo is not None:
                    return await self._correr_externo(externo, contexto)
                assert preparado is not None
                return await self._correr(preparado, args["brief"], contexto)

    @contextmanager
    def _contada(self) -> Iterator[None]:
        """Cuenta una llamada en curso: ``_cancelando`` vale hasta que termina la última del paso."""
        self._activos += 1
        try:
            yield
        finally:
            self._activos -= 1
            if self._activos == 0:
                self._cancelando = False  # la cancelación de un paso no afecta al siguiente

    @asynccontextmanager
    async def sin_pregunta(self) -> AsyncIterator[None]:
        """Envuelve un hook (F12.1 §2.6): al salir no hay ninguna confirmación abierta y se puede pintar.

        La llamada cuenta como activa mientras tanto. Si no, un Ctrl+C en la pregunta de un hermano se
        olvidaría y esta seguiría adelante.
        """
        with self._contada():
            yield
            await self._esperar_pregunta()
            if self._cancelando:
                raise asyncio.CancelledError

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

    def _registro_de(self, categorias: tuple[str, ...]) -> Registro:
        """Herramientas del rol; sin las de git si el rol solo lee (F10.1 §7)."""
        from panzuda.herramientas.git import sin_git

        registro = self._registro_base.filtrar(categorias)
        return registro if set(categorias) - {"lectura"} else sin_git(registro)

    async def _correr(self, p: _Preparado, brief: str, contexto: Contexto) -> str:
        rol, conversacion, activa = p.rol, p.conversacion, p.activa
        destino = contexto.avisar or (lambda _e: None)

        def avisar(evento: object) -> None:
            self._emitir(destino, EventoSubagente(rol.nombre, activa[0], evento))

        opciones = OpcionesAgente(
            registro=self._registro_de(p.categorias),
            politica=self._politica,
            contexto=replace(contexto, avisar=None),
            confirmar=self._confirmador(rol.nombre),
            modo=p.modo,
            max_pasos=rol.max_pasos,
            redactar=self._redactar,
            instrucciones=self._instrucciones(),
            prompt_rol=rol.prompt,
            hooks=self._hooks(),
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

    # --- Agentes externos (F5.5 §2.6) -------------------------------------------------------

    def herramienta_externa(self, args: dict[str, Any]) -> Herramienta:
        """Herramienta sintética ``agente_externo`` de una llamada (la usa Estado.preparar para la vista previa).

        Si la llamada ya se preparó, devuelve esa misma herramienta: la ruta que se muestra es la que se
        ejecuta (m-D). Si no, construye una equivalente resolviendo el programa ahora.
        """
        clave = (str(args.get("rol", "")), str(args.get("brief", "")))
        if clave in self._en_curso:
            return self._en_curso[clave]
        rol = roles(self.config).get(clave[0])
        if rol is None or not rol.externo:
            raise ErrorHerramienta(f"'{clave[0]}' no es un rol externo.")
        return self._construir_externa(rol, clave[1], None)

    def _construir_externa(self, rol: Rol, brief: str, programa: str | None) -> Herramienta:
        """El comando lleva el texto literal ``<brief>``: el brief no dispara la lista de denegados ni cambia
        la clave de 't' (que permite ese programa con cualquier brief). La vista previa sí lo muestra.
        """
        assert rol.externo is not None
        externo = rol.externo
        argv_reglas = [externo[0], *(sustituir(e, {"brief": "<brief>"}) for e in externo[1:])]
        comando = shlex.join(argv_reglas)

        def vista_previa(a: dict[str, Any], ctx: Contexto) -> str:
            ruta = programa
            if ruta is None:
                try:
                    ruta = resolver_programa(externo[0], path=ruta_path(), raiz=ctx.confinamiento.raiz)
                except ErrorHerramienta as e:
                    ruta = f"(no disponible: {e})"
            texto = str(a.get("brief", brief))
            corto = texto[:VISTA_BRIEF] + ("…" if len(texto) > VISTA_BRIEF else "")
            return f"$ {comando}\nprograma: {ruta}\nbrief ({rol.entrada}): {corto}"

        async def no_ejecutable(_a: dict[str, Any], _c: Contexto) -> str:
            raise ErrorHerramienta("agente_externo solo se ejecuta a través de delegar.")

        return Herramienta(
            nombre="agente_externo",
            descripcion=f"Agente externo {rol.nombre}: {rol.descripcion}",
            parametros={"type": "object"},
            categoria="ejecucion",
            ejecutar=no_ejecutable,
            comando=lambda _a: comando,
            vista_previa=vista_previa,
            objetivo=lambda _a: rol.nombre,
        )

    def _preparar_externo(self, rol: Rol, args: dict[str, Any], contexto: Contexto) -> _Externo:
        assert rol.externo is not None
        self._comprobar_privacidad(rol)
        if "modelo" in args:
            raise ErrorHerramienta(f"el rol {rol.nombre} es externo: no admite el argumento 'modelo'.")
        if self._politica.modo == "solo_lectura":
            raise ErrorHerramienta(f"el rol {rol.nombre} es externo y el modo solo_lectura no permite ejecutar.")
        brief = str(args["brief"])
        if rol.entrada == "argumento":
            if len(brief) > MAX_BRIEF_ARGUMENTO:
                raise ErrorHerramienta(
                    f'el brief supera {MAX_BRIEF_ARGUMENTO} caracteres; usa entrada = "stdin" en el rol {rol.nombre}.'
                )
            if "\0" in brief:
                raise ErrorHerramienta("el brief contiene un carácter nulo.")
        # Se resuelve una vez: esa ruta es la que se muestra (herramienta_externa la devuelve mientras la
        # llamada está en curso) y la que se ejecuta (m-D).
        programa = resolver_programa(rol.externo[0], path=ruta_path(), raiz=contexto.confinamiento.raiz)
        argv = [programa, *(sustituir(e, {"brief": brief}) for e in rol.externo[1:])]
        herramienta = self._construir_externa(rol, brief, programa)
        entrada = brief.encode("utf-8") if rol.entrada == "stdin" else None
        return _Externo(rol, argv, entrada, herramienta, {"rol": rol.nombre, "brief": brief})

    async def _correr_externo(self, p: _Externo, contexto: Contexto) -> str:
        clave = (p.rol.nombre, p.args["brief"])
        self._en_curso[clave] = p.herramienta
        try:
            denegado = await self._autorizar_externo(p)
        finally:
            self._en_curso.pop(clave, None)
        if denegado:
            await self._esperar_pregunta()  # tampoco se pinta sobre la pregunta de un hermano (m3)
            raise ErrorHerramienta(denegado)
        self._comprobar_privacidad(p.rol)  # el nivel pudo subir mientras se esperaba la confirmación
        return await self._lanzar_externo(p, contexto)

    async def _autorizar_externo(self, p: _Externo) -> str:
        """Mensaje de denegación, o "" si se puede ejecutar."""
        decision, motivo = self._politica.evaluar(p.herramienta, p.args)
        if decision is Decision.DENEGAR:
            return f"Denegado: {motivo}."
        if decision is Decision.PREGUNTAR:
            confirmar = self._confirmador(p.rol.nombre)
            if confirmar is None:
                return f"Denegado: requiere confirmación ({motivo}) y no hay a quién preguntar."
            permitido, motivo_usuario = await confirmar(p.herramienta.nombre, p.args, motivo)
            if not permitido:
                return "Denegado por el usuario." + (f" Motivo: {motivo_usuario}" if motivo_usuario else "")
        return ""

    def _comprobar_privacidad(self, rol: Rol) -> None:
        privacidad = self.config.privacidad
        if not privacidad.permite(rol.ubicacion):
            raise ErrorHerramienta(
                f"bloqueado por el modo privado «{privacidad.nivel}»: el agente externo '{rol.nombre}' es "
                f'{DESCRIPCION[rol.ubicacion]}. Si es local, decláralo con ubicacion = "local" en '
                f"[agentes.{rol.nombre}]."
            )

    async def _lanzar_externo(self, p: _Externo, contexto: Contexto) -> str:
        rol = p.rol
        destino = contexto.avisar or (lambda _e: None)
        self._emitir(destino, InicioSubagente(rol.nombre, "externo", externo=True))
        resultado = None
        try:
            resultado = await ejecutar_proceso(
                p.argv,
                contexto,
                rol.timeout_s,
                entrada=p.entrada,
                separar_stderr=True,
                entorno_extra=entorno_pasado(rol.entorno_pasar),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._esperar_pregunta()
            raise
        finally:
            ok = resultado is not None and resultado.codigo == 0 and not resultado.agotado
            self._emitir(destino, FinSubagente(rol.nombre, "externo", ok, 0, None, externo=True))
        await self._esperar_pregunta()  # solo en el camino normal, como en F5 (m-H)
        if resultado.agotado:
            causa = f"se detuvo: tiempo agotado tras {rol.timeout_s} s; el proceso se mató"
        elif resultado.codigo != 0:
            causa = f"terminó con código {resultado.codigo}"
        else:
            return f"[{rol.nombre} · externo] {resultado.salida or '(sin salida)'}"
        partes = [f"el agente externo {rol.nombre} {causa}."]
        if resultado.salida:
            partes.append(f"stdout:\n{resultado.salida}")
        if resultado.errores:
            partes.append(f"stderr:\n{resultado.errores}")
        raise ErrorHerramienta("\n".join(partes))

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
