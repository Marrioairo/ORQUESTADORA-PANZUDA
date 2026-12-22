"""REPL de consola (RF-01, RF-02). Comandos: /model, /proveedor, /tools, /permisos, /ayuda, /salir."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, TypeVar

from rich.console import Console
from rich.markup import escape

from panzuda import comandos, comandos_git, plan, sesiones
from panzuda.alcance import Alcance, RegistroHuellas, cargar_alcance, ruta_huellas
from panzuda.cambios import RegistroCambios
from panzuda.config import (
    Config,
    ErrorConfig,
    Perfil,
    comprobar_envio_clave,
    dir_config,
    separar_modelo,
    validar_url,
)
from panzuda.contexto import (
    Instrucciones,
    cargar_instrucciones,
    debe_avisar,
    estimar_tokens,
)
from panzuda.conversacion import (
    AvisoEvidencia,
    Confirmador,
    Conversacion,
    EjecucionHerramienta,
    OpcionesAgente,
    ResultadoEjecucion,
    ResultadoHerramienta,
    ResultadoTurno,
    sistema,
    truncar_extremos,
)
from panzuda.eventos import Bus, HookEjecutado, PruebasTerminadas, TurnoCancelado, TurnoIniciado, TurnoTerminado
from panzuda.evidencias import Evidencias
from panzuda.git import EstadoGit
from panzuda.herramientas import Contexto, ErrorHerramienta, Registro, registro_completo
from panzuda.herramientas.cli import ErrorPlantilla, herramienta_cli, resolver_programa, validar_programa
from panzuda.herramientas.ejecucion import TIMEOUT_DEFECTO
from panzuda.herramientas.git import sin_git
from panzuda.herramientas.hallazgos import registrar_hallazgo
from panzuda.herramientas.rutas import Confinamiento
from panzuda.hooks import Hooks
from panzuda.mcp import TOPE_HERRAMIENTAS_PROVEEDOR, ClienteMcp, ServidorMcp, herramientas_mcp, mensaje_bloqueo_mcp
from panzuda.mensajes import (
    CambioProveedor,
    ErrorProveedor,
    EsperaProveedor,
    RazonamientoDelta,
    TextoDelta,
    Uso,
    texto_valido,
)
from panzuda.permisos import Politica, Reglas, cargar_reglas_proyecto, parsear_reglas
from panzuda.privacidad import (
    ARCHIVO_PROYECTO,
    cargar_nivel_proyecto,
    mas_restrictivo,
    rango,
)
from panzuda.proveedores import Provider, crear_proveedor
from panzuda.proveedores.respaldo import Eslabon, ProveedorConRespaldo
from panzuda.pruebas_proyecto import Aceptaciones, ConfigPruebas, cargar_pruebas
from panzuda.seguridad import Redactor
from panzuda.sesiones import DatosSesion, ErrorSesion, Sesion
from panzuda.skills import NOMBRE_HERRAMIENTA as NOMBRE_SKILL
from panzuda.skills import Skill, cargar_skills
from panzuda.skills import catalogo as catalogo_skills
from panzuda.skills import herramienta as herramienta_skill
from panzuda.subagentes import Delegador, EventoSubagente, FinSubagente, InicioSubagente

T = TypeVar("T")

AYUDA = """\
Comandos:
  /model                     lista perfiles y modelos configurados
  /model <perfil>            pregunta al servidor qué modelos tiene (no gasta tokens)
  /model <perfil>:<modelo>   cambia de modelo en caliente (se conserva el historial)
  /proveedor url <perfil> <url>   fija la URL de un perfil (p. ej. el túnel de Kaggle/Colab)
  /proveedor arrancar <perfil>    arranca el servidor local del perfil (su 'arranque', p. ej. llama-server)
  /tools                     herramientas disponibles y modo de permisos
  /permisos                  modo y reglas de permisos
  /permisos <modo>           cambia a solo_lectura, preguntar o automatico
  /sesion                    sesión actual; /sesion lista | nueva | reanudar <id> | borrar <id>
  /privacidad                modo privado: nivel, suelo y qué destinos se permiten
  /privacidad <nivel>        cambia a abierta, propia o local (nunca por debajo del suelo)
  /contexto                  tokens, instrucciones del proyecto y uso; /contexto recargar
  /skills                    skills cargadas (usuario y proyecto); /skills recargar las vuelve a leer
  /compactar [N]             resume los turnos antiguos y conserva los últimos N (por defecto 2)
  /agentes                   roles de sub-agente para delegar: modelo, herramientas y pasos
  /hooks                     hooks de config.toml: evento, herramientas, comando y problemas
  /mcp                       servidores MCP: estado, programa, herramientas y últimos errores
  /mcp conectar <servidor>   (re)conecta un servidor MCP y vuelve a leer sus herramientas
  /alcance                   alcance de las pruebas de seguridad: autorización, ventana y objetivos
  /alcance cargar <ruta>     carga un archivo de alcance (fuera del proyecto); /alcance quitar lo quita
  /evidencias                registro de evidencias de las herramientas de red y su verificación
  /hallazgos                 hallazgos registrados en el alcance cargado
  /informe [ruta]            informe en Markdown del alcance (nunca sobrescribe un archivo)
  /diff [todo]               cambios de panzuda del último turno (o de toda la sesión)
  /deshacer                  revierte los archivos del último turno con cambios (repítelo para retroceder)
  /pruebas                   comando de pruebas del proyecto y bucle automático
  /pruebas correr | aceptar | comando <cmd> | auto [N|off]   ejecuta, acepta, fija o activa el bucle
  /plan [tarea]              modo plan: el agente solo lee y propone un plan (con tarea, lo lanza ya)
  /plan aprobar | salir      ejecuta el plan propuesto con todas las herramientas, o lo descarta
  /auto [N] <objetivo>       modo autónomo: hasta N turnos seguidos hacia el objetivo (sin elevar permisos)
  /git                       repositorio git: rama, auto-commit y archivos de panzuda pendientes de commit
  /git auto on|off           commit automático de los archivos de panzuda tras cada turno con cambios
  /commit [mensaje]          commit de los archivos que cambió panzuda (sin mensaje, lo propone el modelo)
  /rama <nombre>             crea una rama de git y cambia a ella
  /ayuda                     esta ayuda
  /salir                     termina (también Ctrl+D)
Ctrl+C durante una respuesta la cancela sin cerrar la sesión. Alt+Enter inserta un salto de línea."""

FabricaProveedor = Callable[[Perfil, Config, Redactor, str | None], Provider]
# (herramienta, argumentos) -> (vista previa, función que activa 't' o None si no se admite)
Preparador = Callable[[str, dict[str, object]], tuple[str, Callable[[], bool] | None]]

AVISO_AUTOMATICO = (
    "En modo automatico el agente escribe archivos y ejecuta comandos SIN preguntar (salvo las reglas "
    "denegar y la lista de denegados por defecto, que son una ayuda y no una barrera). Leer archivos de "
    "secretos sigue preguntando, pero un comando como 'cat .env' o 'Get-Content .env' NO se detecta."
)


class Estado:
    # Espera entre vueltas del respaldo (F4.6 §2.3); las pruebas la sustituyen para no esperar de verdad.
    dormir: Callable[[float], Awaitable[None]] = staticmethod(asyncio.sleep)
    reloj: Callable[[], float] = staticmethod(time.monotonic)

    def __init__(
        self,
        config: Config,
        consola: Console,
        fabrica: FabricaProveedor = crear_proveedor,
        raiz: Path | None = None,
        confirmar: Confirmador | None = None,
        guardar_sesion: bool = False,
        dir_sesiones: Path | None = None,
    ) -> None:
        self.config = config
        self.confinamiento = Confinamiento(raiz or Path.cwd())
        # F9 §2.3: el nivel del proyecto, antes que nada; un archivo inválido impide arrancar (ErrorConfig).
        nivel_proyecto = cargar_nivel_proyecto(self.confinamiento.raiz)
        if nivel_proyecto is not None:
            origen = str(self.confinamiento.raiz / ARCHIVO_PROYECTO)
            config.privacidad.combinar_base(nivel_proyecto, origen)
        self.registro = self._registro_base()
        # Herramientas CLI (F5.5 §2.4) y servidores MCP (F5.6 §2.4): sujetos de reglas.
        extra = frozenset(config.herramientas_cli) | frozenset(config.mcp)
        denegar_proyecto, avisos = cargar_reglas_proyecto(self.confinamiento.raiz, extra)
        config.avisos.extend(avisos)
        reglas = Reglas(
            parsear_reglas(config.permitir, extra), [*parsear_reglas(config.denegar, extra), *denegar_proyecto]
        )
        self.politica = Politica(config.permisos, self.confinamiento, reglas)
        # Si panzuda arranca en una carpeta que contiene su configuración o sus datos, el modelo no los toca.
        self.politica.proteger([config.ruta, self.dir_skills_usuario(), dir_config(), sesiones.dir_datos()])
        if self.politica.modo == "automatico" and AVISO_AUTOMATICO not in config.avisos:
            config.avisos.append(AVISO_AUTOMATICO)  # también si viene de config.toml (p. ej. heredado de F2)
        self.confirmar = confirmar
        # Pregunta libre en la consola (p. ej. confirmar el paso a automatico); la fija bucle().
        self.preguntar: Callable[[str], Awaitable[str]] | None = None
        # Alcance cuya huella cambió y que bucle() pide confirmar antes de activarlo (F8 §2.1).
        self.alcance_pendiente: Alcance | None = None
        self.arrancados: dict[str, subprocess.Popen[bytes]] = {}
        self.consola = consola
        self.redactor = Redactor()
        self.guardar_sesion = guardar_sesion
        self.guardado_roto = False
        self.conversacion = self._nueva_conversacion()
        self.urls: dict[str, str] = {}
        self.perfil: str | None = None
        self.modelo: str | None = None
        self._fabrica = fabrica
        self._proveedores: dict[str, Provider] = {}
        # F4.6: modelo elegido por el usuario y cadena de respaldo que se conserva entre turnos.
        self.principal: str | None = None
        self._cadena: ProveedorConRespaldo | None = None
        self._clave_cadena: tuple[object, ...] | None = None
        # Todas las claves cargadas se redactan, no solo la del perfil en uso (spec §3.3).
        for perfil in config.perfiles.values():
            try:
                self.redactor.registrar(config.clave(perfil))
            except ErrorConfig:
                pass
        # Variables que se pasan a programas externos: se redactan como las claves (F5.5 §2.5, m-G).
        pasadas = [n for d in config.herramientas_cli.values() for n in d.entorno_pasar]
        pasadas += [n for r in config.agentes.values() for n in r.get("entorno_pasar", [])]
        pasadas += [n for d in config.mcp.values() for n in d.entorno_pasar]
        for nombre in pasadas:
            self.redactor.registrar(os.environ.get(nombre))
        # F10: registro de cambios, nota tras /deshacer y comando de pruebas.
        self.cambios = RegistroCambios()
        self.nota_pendiente: str | None = None
        self._deshechos: list[str] = []
        self.pruebas_auto = 0  # rondas de corrección del bucle; 0 = apagado
        self.pruebas_sesion: str | None = None
        self.pruebas_timeout: int | None = None
        self.pruebas_archivo: ConfigPruebas | None = None
        self.pruebas_aceptado = False
        self.aceptaciones = Aceptaciones(sesiones.dir_datos() / "pruebas_aceptadas.json")
        # F10.1: instantánea de confianza del repositorio (se toma antes del primer turno) y auto-commit.
        self.git = EstadoGit()
        self.git_auto = False
        # F11.0: bus de eventos de la sesión y contador de turnos (no se reinicia con /sesion nueva, §7.1).
        self.eventos = Bus()
        self.turnos = 0
        # F11: modo plan (no se guarda en la sesión) y señales del último turno para /auto (§7.1, §7.2).
        self.modo_plan = False
        self.plan_pendiente: str | None = None
        self.cancelado_en_turno = False
        self.ultimo_texto = ""
        self._cargar_pruebas()
        # F4: sesión (se crea el archivo con el primer turno), instrucciones del proyecto y contexto.
        self.dir_sesiones = dir_sesiones
        self.sesion: Sesion | None = None
        self.ultimo_uso: Uso | None = None
        self.instrucciones: Instrucciones | None = None
        self.recargar_instrucciones()
        # F5: sub-agentes. Su uso se acumula aquí hasta el próximo persistir (§2.6).
        self.uso_subagentes: dict[str, list[int]] = {}
        self.delegador = Delegador(
            config=config,
            resolver=self._resolver_subagente,
            registro_base=self._registro_base(),  # sin delegar: los sub-agentes no delegan
            politica=self.politica,
            confirmar=lambda: self.confirmar,
            redactar=self.redactor,
            instrucciones=lambda: (self.instrucciones.nombre, self.instrucciones.texto) if self.instrucciones else None,
            registrar_uso=self._uso_subagente,
            etiqueta_activa=lambda: self.etiqueta,
            hooks=lambda: self.hooks,
        )
        self.registro.agregar(self.delegador.herramienta())
        # F12: skills; la herramienta lee el diccionario vigente y solo se registra si hay alguna (§2.4, §7.1).
        self.skills: dict[str, Skill] = {}
        self._herramienta_skill = herramienta_skill(lambda: self.skills, self.eventos.emitir)
        config.avisos.extend(a for a in self.recargar_skills() if a not in config.avisos)
        # F5.6: servidores MCP conectados (o que fallaron), por nombre.
        self.servidores_mcp: dict[str, ServidorMcp] = {}
        self.avisos_mcp: list[str] = []  # los de la última conexión (se conservan si se cancela)
        # F12.1: hooks del usuario; no cambian durante la sesión.
        self.hooks: Hooks | None = None
        self._avisos_hooks: list[str] = []
        if config.hooks:
            self.hooks = Hooks(
                config.hooks,
                self.confinamiento.raiz,
                config.privacidad,
                self.redactor,
                self.delegador.sin_pregunta,
            )
            self.avisar_hooks()

    def avisar_hooks(self) -> None:
        """Pone en los avisos de arranque los problemas actuales de los hooks, en lugar de los anteriores."""
        otros = [a for a in self.config.avisos if a not in self._avisos_hooks]
        self._avisos_hooks = self.problemas_hooks()
        self.config.avisos[:] = otros + [a for a in self._avisos_hooks if a not in otros]

    def problemas_hooks(self, *, con_mcp: bool = False) -> list[str]:
        """Hooks que no van a funcionar como se espera (F12.1 §2.1)."""
        if self.hooks is None:
            return []
        conocidas = {h.nombre for h in self.registro.todas()} | {NOMBRE_SKILL}
        problemas = self.hooks.problemas(conocidas, con_mcp=con_mcp)
        try:
            dentro = self.confinamiento.contiene(Path(self.config.ruta).resolve())
        except (OSError, RuntimeError):
            dentro = True
        if dentro:
            problemas.append(
                "config.toml, donde se declaran los hooks, está dentro del directorio de trabajo: un comando "
                "autorizado podría cambiarlos para la próxima sesión."
            )
        return problemas

    async def hooks_turno(self, ok: bool, desde: int) -> None:
        """Hooks turno_terminado. ``desde``: primer turno del registro de cambios que abrió este turno."""
        if self.hooks is None or not self.hooks.hay("turno_terminado"):
            return
        pintor = Pintor(self.consola, self.redactor, mostrar_texto=False)  # el del turno ya está cerrado
        try:
            await self.hooks.fin_turno(ok, desde, self.contexto(), al_evento(self, pintor))
        finally:
            pintor.cerrar()

    def _registro_base(self) -> Registro:
        """Integradas y herramientas CLI declaradas (F5.5 §2.4); sin delegar."""
        registro = registro_completo()
        registro.agregar(registrar_hallazgo(lambda: self.politica))  # F8.1 §2.3
        for decl in self.config.herramientas_cli.values():
            registro.agregar(herramienta_cli(decl))
        return registro

    # --- MCP (spec F5.6 §2.5) -------------------------------------------------------

    async def conectar_mcp(self, nombres: list[str] | None = None) -> list[str]:
        """Conecta en paralelo los servidores con ``auto`` (o los nombrados). Devuelve los avisos.

        Un servidor que falla deja un aviso y no afecta a los demás. Cada cliente se guarda antes de
        arrancar, para que ``cerrar_mcp`` lo cubra aunque se cancele la conexión.
        """
        # En el Estado, no en una variable local: si se cancela, los avisos ya reunidos no se pierden (m4).
        self.avisos_mcp = avisos = []
        if nombres is None:
            objetivos = [n for n, d in self.config.mcp.items() if d.auto]
            if objetivos and self.confinamiento.contiene(Path.home().resolve()):
                avisos.append(
                    "El directorio de trabajo contiene tu carpeta personal: el modelo podría cambiar la "
                    "configuración de los servidores MCP (.npmrc, uv…). No se conectan solos; usa /mcp conectar "
                    "<servidor>."
                )
                objetivos = []
        else:
            objetivos = list(nombres)

        async def conectar(nombre: str) -> None:
            decl = self.config.mcp[nombre]
            if not self.config.privacidad.permite(decl.ubicacion):  # F9 §2.6: ni se lanza el proceso
                avisos.append(f"MCP '{nombre}': no se conecta: {mensaje_bloqueo_mcp(self.config.privacidad, decl)}")
                return
            if nombre in self.servidores_mcp:
                await self._desconectar_mcp(nombre)
            servidor = ServidorMcp(decl, ClienteMcp(decl))
            self.servidores_mcp[nombre] = servidor
            cliente = servidor.cliente
            assert cliente is not None
            try:
                remotas = await cliente.iniciar(self.contexto())
                avisos.extend(cliente.avisos)
                ocupados = {h.nombre for h in self.registro.todas()}
                herramientas, omitidas = herramientas_mcp(
                    decl, cliente, remotas, ocupados, privacidad=self.config.privacidad
                )
                avisos.extend(omitidas)
                for h in herramientas:
                    self.registro.agregar(h)
                    self.delegador.registro_base.agregar(h)
                servidor.herramientas = [h.nombre for h in herramientas]
            except Exception as e:  # noqa: BLE001 - cualquier fallo de un servidor es un aviso (Goldfish M1)
                avisos.append(f"MCP '{nombre}': no se pudo conectar: {str(e) or type(e).__name__}")
                self.registro.quitar_grupo(nombre)
                self.delegador.registro_base.quitar_grupo(nombre)
                servidor.herramientas = []
                await cliente.cerrar(inmediato=True)

        await asyncio.gather(*(conectar(n) for n in objetivos))
        total = len(self.registro.todas())
        if objetivos and total > TOPE_HERRAMIENTAS_PROVEEDOR:
            avisos.append(
                f"Hay {total} herramientas y algunos proveedores (OpenAI) no admiten más de "
                f"{TOPE_HERRAMIENTAS_PROVEEDOR} por petición: filtra con 'incluir' o 'excluir' en [mcp.<servidor>]."
            )
        return avisos

    async def _desconectar_mcp(self, nombre: str) -> None:
        servidor = self.servidores_mcp.pop(nombre, None)
        self.registro.quitar_grupo(nombre)
        self.delegador.registro_base.quitar_grupo(nombre)
        if servidor is not None and servidor.cliente is not None:
            await servidor.cliente.cerrar()

    async def aplicar_nivel(self) -> list[str]:
        """Tras subir el nivel: cierra los servidores MCP que ya no se permiten (F9 §2.6) y lo registra."""
        privacidad = self.config.privacidad
        avisos = []
        for nombre in list(self.servidores_mcp):
            decl = self.config.mcp[nombre]
            if not privacidad.permite(decl.ubicacion):
                await self._desconectar_mcp(nombre)
                avisos.append(f"MCP '{nombre}': desconectado por el modo privado «{privacidad.nivel}».")
        self.registrar_privacidad()
        return avisos

    def registrar_privacidad(self) -> None:
        """Guarda en la sesión el suelo y el nivel máximo si subieron (F9 §2.3)."""
        privacidad = self.config.privacidad
        if self.sesion is None or self.guardado_roto:
            return
        try:
            self.sesion.registrar_privacidad(privacidad.suelo, privacidad.nivel_max)
        except OSError as e:
            self.guardado_roto = True
            mostrar_error(self.consola, self.redactor, f"No se pudo guardar la sesión ({e.strerror or e}).")

    async def cerrar_mcp(self) -> None:
        """Cierra todos los servidores. No lanza: va al final de los ``finally``."""
        clientes = [s.cliente for s in self.servidores_mcp.values() if s.cliente is not None]
        resultados = await asyncio.gather(*(c.cerrar() for c in clientes), return_exceptions=True)
        for r in resultados:
            if isinstance(r, Exception):
                self.consola.print(f"[yellow]Aviso:[/] no se pudo cerrar un servidor MCP: {escape(str(r))}")

    def recargar_instrucciones(self) -> None:
        self.instrucciones, avisos = cargar_instrucciones(self.confinamiento, self.config.instrucciones_proyecto)
        self.config.avisos.extend(a for a in avisos if a not in self.config.avisos)

    def dir_skills_usuario(self) -> Path:
        """Carpeta de skills de confianza: junto a config.toml (F12 §2.2, §7.1 Nits)."""
        return Path(self.config.ruta).resolve().parent / "skills"

    def recargar_skills(self) -> list[str]:
        """Único camino de carga (F12 §7.1 Minor 4): sustituye el diccionario y registra o quita la herramienta."""
        skills, avisos = cargar_skills(self.dir_skills_usuario(), self.confinamiento)
        self.skills = skills
        if skills and self.registro.obtener(NOMBRE_SKILL) is None:
            self.registro.agregar(self._herramienta_skill)
        elif not skills:
            self.registro.quitar(NOMBRE_SKILL)
        return avisos

    # --- Sesión (spec F4 §2) ---------------------------------------------------------

    def _nueva_conversacion(self) -> Conversacion:
        conversacion = Conversacion()
        conversacion.al_paso = self.persistir  # guardar tras cada paso completo (F4 §2.2)
        return conversacion

    def persistir(self) -> None:
        """Guarda los mensajes nuevos (por índice) y el uso pendiente.

        Un fallo de disco o de bloqueo avisa una vez y deja de guardar; la sesión del REPL sigue (F4 §2.2).
        """
        subagentes, self.uso_subagentes = self.uso_subagentes, {}  # se vacía siempre (F5 §2.6)
        if not self.guardar_sesion or self.guardado_roto:
            return
        conversacion = self.conversacion
        uso = conversacion.uso_pendiente
        try:
            if self.sesion is None:
                if not conversacion.historial:
                    # Turno fallido sin pasos: aún no hay archivo. El uso se descarta en vez de atribuirlo
                    # después a otro modelo (no se ha creado la sesión que lo registraría).
                    conversacion.uso_pendiente = None
                    return
                modelo = self.etiqueta if self.perfil else None
                privacidad = self.config.privacidad
                registrar = privacidad.suelo != "abierta" or privacidad.nivel_max != "abierta"
                self.sesion = Sesion.crear(
                    self.confinamiento.raiz,
                    modelo,
                    self.redactor,
                    self.dir_sesiones,
                    suelo=privacidad.suelo if registrar else None,
                    nivel=privacidad.nivel_max if registrar else None,
                )
            self.sesion.guardar_historial(
                conversacion.historial, (self.etiqueta, uso.entrada, uso.salida) if uso else None
            )
            conversacion.uso_pendiente = None
            for etiqueta, (entrada, salida) in subagentes.items():
                self.sesion.registrar_uso(etiqueta, entrada, salida)
        except (OSError, ErrorSesion, ValueError) as e:
            self.guardado_roto = True
            detalle = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
            mostrar_error(
                self.consola,
                self.redactor,
                f"No se pudo guardar la sesión ({detalle}). Esta ejecución deja de guardarla; el REPL sigue.",
            )

    def cerrar_sesion(self) -> None:
        if self.sesion is not None:
            self.sesion.cerrar()
            self.sesion = None

    def reanudar(self, datos: DatosSesion) -> list[str]:
        """Sustituye la conversación por la de la sesión. Devuelve avisos para mostrar.

        Lanza ErrorSesion (sin cambiar nada) si la sesión está en uso o ya es la actual.
        """
        if self.sesion is not None and self.sesion.id == datos.id:
            raise ErrorSesion(f"la sesión {datos.id} ya es la sesión actual")
        privacidad = self.config.privacidad
        suelo = self._suelo_al_reanudar(datos)  # primer paso: puede fallar sin cambiar nada (F9 §2.3)
        nueva = None
        if self.guardar_sesion and not self.guardado_roto:
            nueva, datos = Sesion.continuar(  # datos releídos bajo el bloqueo
                datos, self.redactor, suelo=suelo, nivel=mas_restrictivo(privacidad.nivel, suelo)
            )
            suelo = nueva.suelo
        self.cerrar_sesion()
        self.sesion = nueva
        avisos = list(datos.avisos)
        if privacidad.subir_suelo(suelo, f"sesión {datos.id}"):
            avisos.append(f"Modo privado: el nivel sube a «{privacidad.nivel}» por la sesión {datos.id}.")
        if rango(datos.nivel_max) > rango(privacidad.nivel):
            avisos.append(
                f"Esta sesión usó el nivel «{datos.nivel_max}»; ahora estás en «{privacidad.nivel}»: "
                f"/privacidad {datos.nivel_max} para recuperarlo."
            )
        self.conversacion = self._nueva_conversacion()
        self.olvidar_cambios()
        self.salir_plan()
        self.conversacion.historial = list(datos.historial)
        self.conversacion.resumen, self.conversacion.tarea = datos.resumen, datos.tarea
        self.ultimo_uso = None
        if datos.modelo:
            try:
                self.elegir_modelo(datos.modelo, registrar=False)
            except ErrorConfig:
                avisos.append(f"El modelo de la sesión ({datos.modelo}) ya no está configurado; elige otro con /model.")
        if datos.raiz and not sesiones.misma_ruta(datos.raiz, self.confinamiento.raiz):
            avisos.append(f"La sesión se creó en {datos.raiz}; las herramientas trabajan en {self.confinamiento.raiz}.")
        return avisos

    def _suelo_al_reanudar(self, datos: DatosSesion) -> str:
        """Suelo actual, el registrado en la sesión y el del proyecto de su raíz si es otra (F9 §2.3)."""
        suelo = mas_restrictivo(self.config.privacidad.suelo, datos.suelo)
        try:
            otra_raiz = bool(datos.raiz) and not sesiones.misma_ruta(datos.raiz, self.confinamiento.raiz)
        except ValueError:  # raíz malformada (p. ej. con NUL): falla cerrado
            raise ErrorSesion(
                "no se reanuda: la raíz guardada no es válida; no se puede comprobar su privacidad"
            ) from None
        if otra_raiz:
            try:
                nivel = cargar_nivel_proyecto(Path(datos.raiz))
            except ErrorConfig as e:
                raise ErrorSesion(
                    f"no se reanuda: no se puede leer el nivel de privacidad de su proyecto ({e})"
                ) from None
            if nivel is not None:
                suelo = mas_restrictivo(suelo, nivel)
        return suelo

    def nueva_sesion(self) -> None:
        self.config.privacidad.restablecer()
        self.cerrar_sesion()
        self.conversacion = self._nueva_conversacion()
        self.ultimo_uso = None
        self.olvidar_cambios()
        self.salir_plan()

    def salir_plan(self) -> None:
        """Sale del modo plan y descarta el plan pendiente (/plan salir, /plan aprobar y cambio de sesión)."""
        self.modo_plan, self.plan_pendiente = False, None

    def olvidar_cambios(self) -> None:
        """/sesion nueva y /sesion reanudar: el registro de cambios y la nota pendiente se vacían (F10 §2.2)."""
        self.cambios.vaciar()
        self.nota_pendiente, self._deshechos = None, []

    # --- F10: comando de pruebas ----------------------------------------------------------

    def _cargar_pruebas(self) -> None:
        avisos = self.config.avisos
        try:
            cfg = cargar_pruebas(self.confinamiento.raiz)
        except ErrorConfig as e:
            avisos.append(f"Comando de pruebas ignorado: {e}")
            return
        if cfg is None:
            return
        self.pruebas_archivo = cfg
        estado = self.aceptaciones.estado(cfg)
        if self.aceptaciones.aviso:
            avisos.append(self.aceptaciones.aviso)
        self.pruebas_aceptado = estado == "aceptado"
        if self.pruebas_aceptado:
            avisos.append(f"Pruebas del proyecto: {cfg.comando} ({cfg.ruta})")
        elif estado == "cambiado":
            avisos.append(
                f"El comando de pruebas del proyecto cambió desde que lo aceptaste: {cfg.comando} ({cfg.ruta}). "
                "Revísalo y acéptalo con /pruebas aceptar."
            )
        else:
            avisos.append(
                f"El proyecto propone el comando de pruebas: {cfg.comando} ({cfg.ruta}). "
                "Revísalo y acéptalo con /pruebas aceptar."
            )

    def comando_pruebas(self) -> tuple[str, int, str] | None:
        """(comando, timeout, origen) activo: el de la sesión o el del archivo ya aceptado (§2.4)."""
        if self.pruebas_sesion:
            comando, timeout, origen = self.pruebas_sesion, TIMEOUT_DEFECTO, "sesión"
        elif self.pruebas_archivo is not None and self.pruebas_aceptado:
            cfg = self.pruebas_archivo
            comando, timeout, origen = cfg.comando, cfg.timeout_s, str(cfg.ruta)
        else:
            return None
        return comando, self.pruebas_timeout or timeout, origen

    def anotar_deshecho(self, rutas: list[str]) -> None:
        """Nota para el modelo tras /deshacer; varios seguidos se acumulan (§2.2, m9)."""
        for r in rutas:
            if r not in self._deshechos:
                self._deshechos.append(r)
        self.nota_pendiente = (
            f"[panzuda: el usuario deshizo tus cambios del último turno en: {', '.join(self._deshechos)}; "
            "esos archivos vuelven a su contenido anterior.]"
        )

    def borrar_sesion(self, id_sesion: str) -> None:
        if self.sesion is not None and self.sesion.id == id_sesion:
            raise ErrorSesion("es la sesión actual; usa /sesion nueva antes de borrarla")
        sesiones.borrar(id_sesion, self.dir_sesiones)

    def tokens(self) -> tuple[int, bool]:
        """(tokens, es_real). Real: uso del último paso del último turno (F4 §4.1)."""
        if self.ultimo_uso is not None:
            return self.ultimo_uso.entrada + self.ultimo_uso.salida, True
        opciones = self.opciones() if self.perfil else None
        sistema_txt = sistema(str(self.confinamiento.raiz), opciones, self.conversacion.bloque())
        return estimar_tokens(self.conversacion.historial, sistema_txt), False

    def limite_contexto(self) -> int | None:
        return self.config.perfiles[self.perfil].contexto if self.perfil else None

    @property
    def etiqueta(self) -> str:
        return f"{self.perfil}:{self.modelo}" if self.perfil and self.modelo else "sin modelo"

    def proveedor(self, nombre: str) -> Provider:
        if nombre not in self._proveedores:
            perfil = self.config.perfiles[nombre]
            self._proveedores[nombre] = self._fabrica(perfil, self.config, self.redactor, self.urls.get(nombre))
        return self._proveedores[nombre]

    def proveedor_turno(self) -> Provider:
        """Proveedor del modelo activo; con ``respaldo``, la cadena persistente (F4.5 §3 y F4.6 §2.2).

        La cadena se reconstruye solo si cambia su clave (principal, cadena, URLs fijadas o tope de espera),
        y entonces conserva como activo el eslabón de la etiqueta actual.
        """
        assert self.perfil and self.modelo
        if not self.config.respaldo:
            return self.proveedor(self.perfil)
        etiquetas = self.config.cadena(self.principal or self.etiqueta)
        espera = self.config.espera_respaldo_max_s
        clave = (tuple(etiquetas), tuple(sorted(self.urls.items())), espera)
        if self._cadena is None or clave != self._clave_cadena:
            self._cadena = ProveedorConRespaldo(
                [self._eslabon(e) for e in etiquetas],
                espera_max_s=espera,
                dormir=lambda segundos: self.dormir(segundos),
                reloj=lambda: self.reloj(),
                activo=self.etiqueta,
            )
            self._cadena.al_cambiar = self._cambiar_por_respaldo
            self._clave_cadena = clave
        elif self._cadena.etiqueta_activa != self.etiqueta:
            self._cadena.fijar_activo(self.etiqueta)  # /model tras un salto: manda la elección del usuario
        return self._cadena

    def _eslabon(self, etiqueta: str) -> Eslabon:
        perfil, modelo = separar_modelo(etiqueta, self.config.perfiles)
        return Eslabon(etiqueta, self.proveedor(perfil), modelo, self.config.perfiles[perfil].herramientas)

    def _cambiar_por_respaldo(self, etiqueta: str) -> None:
        """El cambio se queda y se registra en la sesión (F4.5 §3.2).

        Si queda uso sin guardar, se guarda antes con la etiqueta del modelo saliente. Solo entonces:
        guardar aquí el ``user`` de un turno que luego falle y se repare rompería la sesión.
        """
        if self.conversacion.uso_pendiente:
            self.persistir()
        self._activar(*separar_modelo(etiqueta, self.config.perfiles))  # el principal no cambia (F4.6 §2.2)

    def _resolver_subagente(
        self, etiqueta: str, con_respaldo: bool, al_cambiar: Callable[[str], None]
    ) -> tuple[Provider, str]:
        """Proveedor de un sub-agente (F5 §2.3): directo, o una cadena NUEVA que no toca el principal."""
        perfil, modelo = separar_modelo(etiqueta, self.config.perfiles)
        if not (con_respaldo and self.config.respaldo):
            return self.proveedor(perfil), modelo
        cadena = ProveedorConRespaldo(
            [self._eslabon(e) for e in self.config.cadena(etiqueta)],
            espera_max_s=self.config.espera_respaldo_max_s,
            dormir=lambda segundos: self.dormir(segundos),
            reloj=lambda: self.reloj(),
        )
        cadena.al_cambiar = al_cambiar
        return cadena, modelo

    def _uso_subagente(self, etiqueta: str, uso: Uso) -> None:
        acumulado = self.uso_subagentes.setdefault(etiqueta, [0, 0])
        acumulado[0] += uso.entrada
        acumulado[1] += uso.salida

    def contexto(self) -> Contexto:
        return Contexto(
            self.confinamiento,
            entorno_nombres=self.config.variables_protegidas(),
            entorno_patrones=tuple(self.config.entorno_excluir),
            cambios=self.cambios,
            git=self.git,
        )

    def registro_activo(self):  # type: ignore[no-untyped-def]
        """Único punto que restringe lo que ve el modelo.

        En solo_lectura, solo leer_archivo, listar y buscar: ni escritura, ni ejecución, ni delegar (F5 §2.9: el
        modo más restrictivo no gasta tokens en otros modelos). En modo plan, toda la categoría lectura (también
        git) salvo delegar (F11 §2.1, §7 M3); solo_lectura manda y el resultado es la intersección (§7 Minor 1).
        """
        if self.politica.modo != "solo_lectura" and not self.modo_plan:
            return self.registro
        lectura = Registro([h for h in self.registro.filtrar(("lectura",)).todas() if h.nombre != "delegar"])
        return sin_git(lectura) if self.politica.modo == "solo_lectura" else lectura  # F10.1 §7

    def preparar(self, nombre: str, argumentos: dict[str, object]) -> tuple[str, Callable[[], bool] | None]:
        if nombre == "agente_externo":  # herramienta sintética del Delegador (F5.5 §2.6)
            try:
                herramienta = self.delegador.herramienta_externa(argumentos)
            except ErrorHerramienta:
                return "", None
        else:
            herramienta = self.registro.obtener(nombre)
        if herramienta is None:
            return "", None
        vista = herramienta.vista_previa(argumentos, self.contexto()) if herramienta.vista_previa else ""
        if self.politica.objetivo_sesion(herramienta, argumentos) is None:
            return vista, None
        return vista, lambda: self.politica.recordar(herramienta, argumentos)

    # --- Alcance (F8 §2.1, §2.8) ---------------------------------------------------------------

    def preparar_alcance(self, ruta: Path) -> tuple[Alcance, str]:
        """Lee y valida el archivo; devuelve el alcance y "primera", "igual" o "cambiada". Lanza ErrorAlcance."""
        alcance = cargar_alcance(ruta, self.confinamiento.raiz, _dir_datos())
        registro = RegistroHuellas(ruta_huellas())
        situacion = registro.estado(alcance)
        if registro.aviso:
            self.consola.print(f"[yellow]Aviso:[/] {escape(registro.aviso)}")
        return alcance, situacion

    def activar_alcance(self, alcance: Alcance) -> None:
        """Activa el alcance con un registro de evidencias nuevo y lo anota como aceptado."""
        try:
            RegistroHuellas(ruta_huellas()).aceptar(alcance)
        except OSError as e:
            self.consola.print(f"[yellow]Aviso:[/] no se pudo guardar la huella del alcance: {escape(str(e))}")
        self.politica.alcance = alcance
        self.politica.evidencias = Evidencias(_dir_datos() / "evidencias", alcance, self.redactor)
        self.consola.print(f"Evidencias en {escape(str(self.politica.evidencias.ruta))}")

    def quitar_alcance(self) -> None:
        self.politica.alcance = None
        self.politica.evidencias = None

    def opciones(self) -> OpcionesAgente:
        modo = self.config.perfiles[self.perfil].herramientas if self.perfil else "nativo"
        registro = self.registro_activo()
        return OpcionesAgente(
            registro=registro,
            politica=self.politica,
            contexto=self.contexto(),
            confirmar=self.confirmar,
            modo=modo,
            redactar=self.redactor,
            instrucciones=(self.instrucciones.nombre, self.instrucciones.texto) if self.instrucciones else None,
            pruebas=self.redactor(activo[0]) if (activo := self.comando_pruebas()) else None,
            skills=catalogo_skills(self.skills) if registro.obtener(NOMBRE_SKILL) else None,
            hooks=self.hooks,
        )

    def elegir_modelo(self, texto: str, registrar: bool = True) -> None:
        """Elección del usuario (/model, --model, reanudar): fija el principal y el activo."""
        perfil, modelo = separar_modelo(texto, self.config.perfiles)
        self.principal = f"{perfil}:{modelo}"
        self._activar(perfil, modelo, registrar)

    def _activar(self, perfil: str, modelo: str, registrar: bool = True) -> None:
        cambia = (perfil, modelo) != (self.perfil, self.modelo)
        self.perfil, self.modelo = perfil, modelo
        if registrar and cambia and self.sesion is not None and not self.guardado_roto:
            try:
                self.sesion.modelo(self.etiqueta)
            except OSError as e:
                self.guardado_roto = True
                aviso = f"No se pudo guardar la sesión ({e.strerror or e}); se deja de guardar."
                mostrar_error(self.consola, self.redactor, aviso)

    def fijar_url(self, nombre: str, url: str) -> None:
        if nombre not in self.config.perfiles:
            raise ErrorConfig(f"no existe el perfil '{nombre}'.")
        perfil = self.config.perfiles[nombre]
        validar_url(url, "/proveedor url")
        comprobar_envio_clave(perfil, url, perfil.clave_env is not None)
        self.urls[nombre] = url
        self._proveedores.pop(nombre, None)


# --- Salida -------------------------------------------------------------------


class Pintor:
    """Muestra el stream: texto normal y razonamiento atenuado, siempre redactado."""

    def __init__(self, consola: Console, redactor: Redactor, mostrar_texto: bool = True) -> None:
        self._c = consola
        self._r = redactor
        self._modo: str | None = None
        self._texto = mostrar_texto  # en -p el texto va a stdout al final y aquí solo el progreso

    def __call__(self, evento: object) -> None:
        if isinstance(evento, InicioSubagente | EventoSubagente | FinSubagente):
            self._subagente(evento)
        elif isinstance(evento, EjecucionHerramienta):
            self._cambiar(None)
            nombre, args = _seguro(self._r, evento.nombre), _seguro(self._r, _args_cortos(evento.argumentos))
            self._c.print(f"[cyan]→ {nombre}[/]({args})", emoji=False)
        elif isinstance(evento, ResultadoHerramienta):
            self._cambiar(None)
            marca = "[green]  ✓[/]" if evento.ok else "[red]  ✗[/]"
            self._c.print(f"{marca} [dim]{_seguro(self._r, evento.resumen)}[/]", emoji=False)
        elif isinstance(evento, AvisoEvidencia):
            self._cambiar(None)
            self._c.print(f"[yellow]Aviso: {_seguro(self._r, evento.texto)}[/]", emoji=False)
        elif isinstance(evento, HookEjecutado):
            if evento.aviso:
                self._cambiar(None)
                self._c.print(f"[yellow]Aviso:[/] {_seguro(self._r, evento.aviso)}", emoji=False, highlight=False)
        elif isinstance(evento, EsperaProveedor):
            self._cambiar(None)
            e = evento.error
            aviso = (
                f"Aviso: fallaron todos los modelos ({e.tipo}: {e.mensaje}). "
                f"Reintento {evento.intento} en {evento.segundos:g} s; Ctrl+C cancela."
            )
            self._c.print(f"[yellow]{_seguro(self._r, aviso)}[/]", emoji=False)
        elif isinstance(evento, CambioProveedor):
            self._cambiar(None)
            e = evento.error
            aviso = f"Aviso: {evento.desde} falló ({e.tipo}: {e.mensaje}); sigo con {evento.hacia}."
            self._c.print(f"[yellow]{_seguro(self._r, aviso)}[/]", emoji=False)
        elif not self._texto:
            return
        elif isinstance(evento, RazonamientoDelta):
            self._cambiar("razonamiento")
            self._c.print(
                _seguro(self._r, evento.texto), end="", style="dim italic", highlight=False, soft_wrap=True, emoji=False
            )
        elif isinstance(evento, TextoDelta):
            self._cambiar("texto")
            self._c.print(_seguro(self._r, evento.texto), end="", highlight=False, soft_wrap=True, emoji=False)

    def _subagente(self, evento: InicioSubagente | EventoSubagente | FinSubagente) -> None:
        """Progreso de un sub-agente con su prefijo; su texto en streaming no se pinta (F5 §2.7)."""
        prefijo = f"  [{evento.rol}]"
        if isinstance(evento, InicioSubagente):
            linea = f"{prefijo} empieza " + ("(agente externo)" if evento.externo else f"con {evento.etiqueta}")
        elif isinstance(evento, FinSubagente) and evento.externo:
            linea = f"{prefijo} {'terminó' if evento.ok else 'falló'} (agente externo)"
        elif isinstance(evento, FinSubagente):
            estado = "terminó" if evento.ok else "falló"
            tokens = f" · tokens {evento.uso.entrada}/{evento.uso.salida}" if evento.uso else ""
            linea = f"{prefijo} {estado} ({evento.etiqueta}, {evento.pasos} pasos{tokens})"
        else:
            interno = evento.evento
            if isinstance(interno, EjecucionHerramienta):
                linea = f"{prefijo} → {interno.nombre}({_args_cortos(interno.argumentos)})"
            elif isinstance(interno, ResultadoHerramienta):
                linea = f"{prefijo}   {'✓' if interno.ok else '✗'} {interno.resumen}"
            elif isinstance(interno, CambioProveedor):
                e = interno.error
                linea = f"{prefijo} aviso: {interno.desde} falló ({e.tipo}: {e.mensaje}); sigo con {interno.hacia}."
            elif isinstance(interno, EsperaProveedor):
                linea = f"{prefijo} aviso: fallaron todos; reintento {interno.intento} en {interno.segundos:g} s."
            elif isinstance(interno, HookEjecutado) and interno.aviso:
                linea = f"{prefijo} aviso: {interno.aviso}"
            else:
                return
        self._cambiar(None)
        self._c.print(f"[dim]{_seguro(self._r, linea)}[/]", emoji=False, highlight=False)

    def _cambiar(self, modo: str | None) -> None:
        if self._modo is not None and self._modo != modo:
            self._c.print()
        self._modo = modo

    def cerrar(self) -> None:
        if self._modo is not None:
            self._c.print()


def _forma_visible(c: int) -> str:
    return f"\\x{c:02x}" if c <= 0xFF else f"\\u{c:04x}"


# Caracteres de control (C0 salvo \n y \t, DEL, C1) y de control bidireccional: un modelo podría
# usarlos para ocultar o reescribir lo que el usuario ve al confirmar (secuencias ANSI, \r, U+202E…).
_INVISIBLES = {
    c: _forma_visible(c)
    for c in [
        *range(0x00, 0x20),
        *range(0x7F, 0xA0),
        *range(0x202A, 0x202F),
        *range(0x2066, 0x206A),
        0x2028,
        0x2029,
        0x061C,
        *range(0x200B, 0x2010),
        *range(0x2060, 0x2065),  # WORD JOINER y operadores invisibles
        0xFEFF,
        0x00AD,  # guion blando
        0x3164,  # relleno Hangul
        *range(0xE0000, 0xE0080),  # etiquetas Unicode
    ]
    if c not in (0x0A, 0x09)
}


def visible(texto: str) -> str:
    """Sustituye los caracteres de control por su forma escapada (\\x1b, \\u202e…)."""
    return texto.translate(_INVISIBLES)


def _seguro(redactor: Redactor, texto: str) -> str:
    """Texto ajeno listo para rich: redactado, sin caracteres de control y sin markup."""
    return escape(visible(redactor(texto_valido(texto))))


def _args_cortos(argumentos: dict[str, object]) -> str:
    partes = []
    for k, v in argumentos.items():
        texto = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        partes.append(f"{k}={texto[:60]}")
    return ", ".join(partes)


def mostrar_error(consola: Console, redactor: Redactor, error: ErrorProveedor | ErrorConfig | str) -> None:
    if isinstance(error, ErrorProveedor):
        texto = f"[{error.tipo}] {error.mensaje}"
    else:
        texto = str(error)
    consola.print(f"[bold red]Error:[/] {_seguro(redactor, texto)}", emoji=False)


# --- Cancelación con Ctrl+C (spec §2.2) -----------------------------------------


async def ejecutar_cancelable(coro: Awaitable[T]) -> tuple[T | None, bool]:
    """Ejecuta ``coro`` como tarea; Ctrl+C (SIGINT) la cancela sin cerrar el REPL.

    Devuelve (resultado, cancelado). Usa ``signal.signal`` + ``call_soon_threadsafe`` porque
    ``loop.add_signal_handler`` no existe en Windows.
    """
    loop = asyncio.get_running_loop()
    tarea = asyncio.ensure_future(coro)

    def manejador(_signum: int, _frame: object) -> None:
        loop.call_soon_threadsafe(tarea.cancel)

    anterior = signal.signal(signal.SIGINT, manejador)
    try:
        return await tarea, False
    except asyncio.CancelledError:
        actual = asyncio.current_task()
        if tarea.cancelled() and (actual is None or not actual.cancelling()):
            return None, True
        raise
    finally:
        signal.signal(signal.SIGINT, anterior)


# --- Comandos -------------------------------------------------------------------


async def comando(estado: Estado, linea: str) -> bool:
    """Ejecuta un comando de barra. Devuelve False si hay que salir."""
    c = estado.consola
    nombre = linea.split()[0].lower()
    try:
        if nombre in ("/salir", "/exit", "/quit"):
            return False
        if nombre in ("/ayuda", "/help"):
            c.print(AYUDA, markup=False, highlight=False)
        elif (registrado := comandos.tabla().get(nombre)) is not None:
            resultado = registrado.ejecutar(estado, linea)
            if inspect.isawaitable(resultado):
                await resultado
        else:
            c.print(f"Comando desconocido: {escape(nombre)}. Escribe /ayuda.")
    except ErrorConfig as e:
        mostrar_error(c, estado.redactor, e)
    return True


AVISO_SIN_RED = "sin marca de red: sus herramientas no pasan por el alcance (declara red = [] o red = [...])"


def _resumen_alcance(estado: Estado, alcance: Alcance) -> None:
    c = estado.consola
    vigente = alcance.motivo_ventana(estado.politica.reloj()) is None
    c.print(f"Alcance [bold]{escape(alcance.nombre)}[/] ({'vigente' if vigente else 'fuera de ventana'})")
    c.print(f"  autorización: {_seguro(estado.redactor, alcance.autorizacion)}")
    c.print(f"  ventana: {alcance.inicio.isoformat()} … {alcance.fin.isoformat()}")
    for clave, entradas in (("incluir", alcance.incluir), ("excluir", alcance.excluir)):
        resto = f" (y {len(entradas) - 50} más)" if len(entradas) > 50 else ""
        c.print(f"  {clave}: {escape(', '.join(entradas[:50]) or '(nada)')}{resto}")
    c.print(f"  archivo: {escape(str(alcance.ruta))} · huella {alcance.huella[:16]}…")
    ev = estado.politica.evidencias
    if ev is not None and ev.alcance is alcance:
        c.print(f"  evidencias: {escape(str(ev.ruta))}")
    for nombre, decl in estado.config.mcp.items():
        if not decl.red_declarada:
            c.print(f"  [yellow]MCP {escape(nombre)}: {escape(AVISO_SIN_RED)}[/]")


def mostrar_carga_alcance(estado: Estado, alcance: Alcance, situacion: str) -> bool:
    """Resumen y aviso de huella. Devuelve True si se puede activar sin preguntar."""
    c = estado.consola
    _resumen_alcance(estado, alcance)
    if situacion == "primera":
        c.print("[yellow]Aviso:[/] primera carga de este archivo de alcance.")
    elif situacion == "cambiada":
        c.print("[yellow]Aviso:[/] el archivo de alcance cambió desde la última carga aceptada.")
    return situacion != "cambiada"


async def confirmar_alcance(estado: Estado, alcance: Alcance, situacion: str) -> bool:
    """Muestra el resumen y, si la huella cambió, pide confirmación (F8 §2.1)."""
    if mostrar_carga_alcance(estado, alcance, situacion):
        return True
    if estado.preguntar is None:
        return False
    respuesta = await estado.preguntar("¿Activar este alcance? [s/N] ")
    return respuesta.strip().lower() in ("s", "si", "sí", "y", "yes")


def coste_estimado(config: Config, etiqueta: str, entrada: int, salida: int) -> float | None:
    perfil = config.perfiles.get(etiqueta.split(":", 1)[0])
    if perfil is None or (perfil.precio_entrada is None and perfil.precio_salida is None):
        return None
    return entrada * (perfil.precio_entrada or 0) / 1e6 + salida * (perfil.precio_salida or 0) / 1e6


def _arrancar(estado: Estado, nombre: str) -> None:
    """Arranca el servidor local del perfil. Solo lo hace este comando explícito del usuario (spec §1.2)."""
    c = estado.consola
    perfil = estado.config.perfiles.get(nombre)
    if perfil is None:
        raise ErrorConfig(f"no existe el perfil '{nombre}'.")
    if not perfil.arranque:
        raise ErrorConfig(f"el perfil '{nombre}' no define 'arranque'.")
    previo = estado.arrancados.get(nombre)
    if previo is not None and previo.poll() is None:
        c.print(f"'{escape(nombre)}' ya está en marcha (PID {previo.pid}).")
        return
    argv = list(perfil.arranque)
    try:
        validar_programa(argv[0])
        argv[0] = resolver_programa(argv[0], path=os.environ.get("PATH", ""), raiz=estado.confinamiento.raiz)
    except (ErrorPlantilla, ErrorHerramienta) as e:
        raise ErrorConfig(f"no se pudo arrancar '{nombre}': {e}") from None
    registro = _dir_datos() / f"arranque-{nombre}.log"
    registro.parent.mkdir(parents=True, exist_ok=True)
    extra: dict[str, object] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if sys.platform == "win32"
        else {"start_new_session": True}
    )
    with open(registro, "ab") as log:
        try:
            proc = subprocess.Popen(  # noqa: S603 - lista de argumentos del perfil, sin shell
                argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **extra
            )
        except OSError as e:
            raise ErrorConfig(f"no se pudo arrancar '{nombre}': {e}") from None
    estado.arrancados[nombre] = proc
    c.print(
        f"Arrancado '{escape(nombre)}' (PID {proc.pid}); registro en {escape(str(registro))}. "
        "Se detendrá al salir de panzuda."
    )


def detener_arrancados(estado: Estado) -> None:
    from panzuda.herramientas.ejecucion import ES_WINDOWS, argumentos_taskkill

    for proc in estado.arrancados.values():
        if proc.poll() is not None:
            continue
        try:
            if ES_WINDOWS:
                subprocess.run(
                    argumentos_taskkill(proc.pid),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
            if not ES_WINDOWS:
                os.killpg(proc.pid, signal.SIGKILL)  # hijos del grupo que ignoraron SIGTERM
        except (OSError, subprocess.SubprocessError):
            try:
                if ES_WINDOWS:
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)  # todo el grupo, no solo el líder
            except OSError:
                pass
    estado.arrancados.clear()


# --- Turno y bucle principal --------------------------------------------------------


async def turno(estado: Estado, entrada: str, *, titulo: str | None = None) -> ResultadoTurno | None:
    """Un turno del usuario; si está activo y el turno cambió archivos, el bucle de pruebas (F10 §2.6) y,
    con /git auto, el commit de todo lo cambiado en el turno y sus rondas de corrección (F10.1 §6.1).

    Emite TurnoIniciado y, pase lo que pase después, TurnoTerminado (F11.0 §7, §7.1); si el turno se canceló,
    TurnoCancelado justo antes (F11 §7.1 R2-M1). En modo plan, la entrada lleva el prefijo y, si el turno
    termina bien, se propone el plan (F11 §2.1). ``titulo`` sustituye a la entrada en el auto-commit."""
    numero = estado.cambios.siguiente_numero()
    estado.turnos += 1
    id_ = estado.turnos
    en_plan = estado.modo_plan
    if en_plan:
        entrada = plan.entrada_plan(entrada)
    estado.cancelado_en_turno, estado.ultimo_texto = False, ""
    estado.eventos.emitir(TurnoIniciado(id_, entrada, "repl"))
    ok = False
    try:
        resultado = await _turno(estado, entrada)
        bien = resultado is not None and resultado.ok
        if (
            bien
            and estado.pruebas_auto
            and estado.cambios.hubo_cambios_en_turno()
            and estado.comando_pruebas() is not None
        ):
            bien = await bucle_pruebas(estado)
        await comandos_git.auto_commit_turno(estado, numero, bien, titulo or entrada)
        ok = bien
        if en_plan and resultado is not None and resultado.ok:
            plan.proponer(estado, id_, resultado.texto)
            estado.consola.print(f"[cyan]{plan.AVISO_PLAN}[/]")
        if estado.hooks is not None and estado.hooks.hay("turno_terminado") and not estado.cancelado_en_turno:
            # Fuera de _turno, el REPL ignora Ctrl+C: hay que volver a atenderlo (F12.1 §2.6).
            _, cancelado = await ejecutar_cancelable(estado.hooks_turno(ok, numero))
            if cancelado:
                estado.cancelado_en_turno = True
                estado.consola.print("[yellow]Hook de fin de turno cancelado.[/]")
        return resultado
    except asyncio.CancelledError:
        estado.cancelado_en_turno = True
        raise
    finally:
        if estado.cancelado_en_turno:
            estado.eventos.emitir(TurnoCancelado(id_))
        estado.eventos.emitir(TurnoTerminado(id_, ok and not estado.cancelado_en_turno))


def al_evento(estado: Estado, pintor: Callable[[object], None]) -> Callable[[object], None]:
    """Pintor con el original; el bus, una copia que no altera lo que se ejecuta (F11.0 §7 M2)."""

    def avisar(evento: object) -> None:
        pintor(evento)
        if not estado.eventos.tiene_suscriptores:
            return  # sin nadie escuchando no se copia cada token (revisión de la diff, m1)
        try:
            copia = copy.deepcopy(evento)
        except Exception:  # noqa: BLE001 - un evento que no se puede copiar no llega al bus
            estado.eventos.anotar(f"{type(evento).__name__}: copia")
            return
        estado.eventos.emitir(copia)

    return avisar


async def _turno(estado: Estado, entrada: str) -> ResultadoTurno | None:
    c = estado.consola
    if not estado.perfil or not estado.modelo:
        mostrar_error(
            c,
            estado.redactor,
            "No hay modelo activo. Elige uno con /model perfil:modelo (lista con /model). No se simulan respuestas.",
        )
        return None
    pintor = Pintor(c, estado.redactor)
    try:
        proveedor = estado.proveedor_turno()
    except ErrorConfig as e:
        mostrar_error(c, estado.redactor, e)
        return None
    # F10 §2.2: la nota de /deshacer va delante de la entrada; si el turno no termina bien, sigue pendiente.
    nota, deshechos = estado.nota_pendiente, list(estado._deshechos)
    estado.nota_pendiente, estado._deshechos = None, []
    if nota:
        entrada = f"{nota}\n\n{entrada}"

    def devolver_nota() -> None:
        if nota and estado.nota_pendiente is None:
            estado.nota_pendiente, estado._deshechos = nota, deshechos

    await estado.git.preparar(estado.contexto())  # F10.1 §6 B2: antes de que el modelo actúe
    estado.cambios.nuevo_turno()
    try:
        resultado, cancelado = await ejecutar_cancelable(
            estado.conversacion.turno(proveedor, estado.modelo, entrada, al_evento(estado, pintor), estado.opciones())
        )
    except Exception as e:  # noqa: BLE001 - un fallo inesperado no debe cerrar la sesión (RF-01)
        pintor.cerrar()
        estado.ultimo_uso = None
        estado.persistir()  # el historial ya está reparado por Conversacion.turno
        mostrar_error(c, estado.redactor, f"Fallo inesperado ({type(e).__name__}): {e}. La sesión sigue abierta.")
        devolver_nota()
        return None
    pintor.cerrar()
    if cancelado or resultado is None or not resultado.ok:
        devolver_nota()
    # El historial ya está reparado (también si se canceló): se guarda tal cual (F4 §2.2).
    estado.ultimo_uso = resultado.uso if resultado is not None and not cancelado else None
    estado.persistir()
    if cancelado:
        estado.cancelado_en_turno = True  # F11 §7.1 R2-M1
        c.print("[yellow]Turno cancelado.[/] La respuesta parcial no se guardó en el historial.")
        return None
    assert resultado is not None
    if resultado.ok:
        estado.ultimo_texto = resultado.texto  # F11 §7.2 R3-M1: el del último sub-turno que terminó bien
    if resultado.error:
        mostrar_error(c, estado.redactor, resultado.error)
    elif resultado.uso:
        c.print(f"[dim]tokens: entrada {resultado.uso.entrada} · salida {resultado.uso.salida}[/]")
    avisar_contexto(estado)
    return resultado


# --- F10: bucle de pruebas ---------------------------------------------------------------------------


async def correr_pruebas(
    estado: Estado, recortar: Callable[[str], str] = truncar_extremos
) -> ResultadoEjecucion | None:
    """Ejecuta el comando de pruebas con la política (§2.6). None si no hay comando, no se puede o se canceló."""
    return (await _correr_pruebas(estado, recortar))[0]


async def _correr_pruebas(
    estado: Estado, recortar: Callable[[str], str] = truncar_extremos
) -> tuple[ResultadoEjecucion | None, bool]:
    """Como correr_pruebas, y además si se canceló con Ctrl+C (F10.1 §6.3)."""
    c = estado.consola
    activo = estado.comando_pruebas()
    if activo is None:
        propuesto = " (hay uno propuesto: revísalo y acéptalo con /pruebas aceptar)" if estado.pruebas_archivo else ""
        c.print(
            f"[yellow]No hay comando de pruebas activo{escape(propuesto)}.[/] "
            "Define .panzuda/pruebas.toml o usa /pruebas comando <cmd>."
        )
        return None, False
    if estado.registro_activo().obtener("ejecutar_comando") is None:
        if estado.modo_plan:
            c.print("[yellow]El modo plan no ejecuta comandos: apruébalo con /plan aprobar o sal con /plan salir.[/]")
        else:
            c.print("[yellow]El modo solo_lectura no ejecuta comandos; cambia el modo con /permisos.[/]")
        return None, False
    comando_, timeout, _origen = activo
    pintor = Pintor(c, estado.redactor)
    coro = estado.conversacion.ejecutar_herramienta(
        "ejecutar_comando",
        {"comando": comando_, "timeout_s": timeout},
        estado.opciones(),
        al_evento(estado, pintor),
        recortar,
    )
    r, cancelado = await ejecutar_cancelable(coro)
    pintor.cerrar()
    if cancelado or r is None:
        c.print("[yellow]Pruebas canceladas.[/]")
        return None, True
    return r, False


def mensaje_fallo(ronda: int, total: int, comando_: str, contenido: str) -> str:
    return (
        f"Las pruebas del proyecto fallan tras tus cambios (`{comando_}`, ronda {ronda} de {total}):\n\n"
        f"{contenido}\n\nCorrige el código para que pasen. No modifiques, debilites ni saltes las pruebas."
    )


async def bucle_pruebas(estado: Estado) -> bool:
    """Ejecuta las pruebas y, si fallan, pide la corrección al modelo, hasta N correcciones (§2.6).

    Devuelve False solo si las pruebas se cancelaron o una ronda de corrección no terminó bien (F10.1 §6.3).
    """
    c = estado.consola
    total, ronda = estado.pruebas_auto, 0

    def fin(devolver: bool, resultado: Literal["pasan", "fallan", "paradas"]) -> bool:
        estado.eventos.emitir(PruebasTerminadas(resultado, ronda))  # F11.0 §2.1
        return devolver

    while True:
        r, cancelado = await _correr_pruebas(estado)
        if r is None:
            if cancelado:
                estado.cancelado_en_turno = True  # F11 §7.1 R2-M1
            c.print("[yellow]Bucle de pruebas parado.[/]")
            return fin(not cancelado, "paradas")
        if not r.ejecutada:
            c.print("[yellow]Bucle de pruebas parado: las pruebas no se ejecutaron.[/]")
            return fin(True, "paradas")
        if r.codigo == 0:
            c.print("[green]✓ Las pruebas pasan.[/]")
            return fin(True, "pasan")
        if r.codigo is None:
            primera = r.contenido.splitlines()[0] if r.contenido else ""
            c.print(f"[yellow]No se pudieron ejecutar las pruebas:[/] {_seguro(estado.redactor, primera)}")
            return fin(True, "paradas")
        if ronda == total:
            c.print(f"[yellow]Las pruebas siguen fallando tras {total} rondas.[/] Revisa el último fallo.")
            return fin(True, "fallan")
        ronda += 1
        c.print(f"[yellow]Las pruebas fallan (código {r.codigo}); ronda de corrección {ronda} de {total}.[/]")
        comando_ = estado.comando_pruebas()
        texto_cmd = estado.redactor(comando_[0]) if comando_ else ""
        resultado = await _turno(estado, mensaje_fallo(ronda, total, texto_cmd, r.contenido))
        if resultado is None or not resultado.ok:
            c.print("[yellow]Bucle de pruebas parado: el turno de corrección no terminó bien.[/]")
            return fin(False, "paradas")
        if not estado.cambios.hubo_cambios_en_turno():
            c.print("[yellow]Bucle de pruebas parado: el modelo no cambió ningún archivo.[/]")
            return fin(True, "paradas")


def avisar_contexto(estado: Estado) -> None:
    tokens, _real = estado.tokens()
    limite = estado.limite_contexto()
    if limite and debe_avisar(tokens, limite):
        estado.consola.print(
            f"[yellow]El contexto va por {tokens}/{limite} tokens ({tokens / limite:.0%}).[/] "
            "Usa /compactar para resumir los turnos antiguos."
        )


def _pintar_vista(consola: Console, vista: str) -> None:
    """``vista`` ya viene redactada. Se divide solo por \\n: cualquier otro control se hace visible."""
    for linea in visible(vista).split("\n"):
        estilo = ""
        if linea.startswith("+") and not linea.startswith("+++"):
            estilo = "green"
        elif linea.startswith("-") and not linea.startswith("---"):
            estilo = "red"
        elif linea.startswith("@@"):
            estilo = "cyan"
        consola.print(f"  {escape(linea)}", style=estilo or None, markup=True, highlight=False, emoji=False)


def confirmador_de_consola(
    consola: Console, redactor: Redactor, sesion: object, preparar: Preparador | None = None
) -> Confirmador:
    """Pregunta s/n/t en la consola (spec §6.3). Ctrl+C cuenta como "n" y cancela el turno.

    ``preparar`` da la vista previa (diff o comando) y, si se admite, la acción de la opción 't'.
    """

    async def confirmar(nombre: str, argumentos: dict[str, object], motivo: str) -> tuple[bool, str]:
        vista, para_sesion = preparar(nombre, argumentos) if preparar else ("", None)
        consola.print(
            f"[bold yellow]Permiso:[/] {_seguro(redactor, nombre)}({_seguro(redactor, _args_cortos(argumentos))})",
            emoji=False,
        )
        if motivo:
            consola.print(f"  [yellow]{_seguro(redactor, motivo)}[/]", emoji=False)
        if vista:
            _pintar_vista(consola, redactor(vista))
        opciones = "s/N/t, o 'n <motivo>'" if para_sesion else "s/N, o 'n <motivo>'"
        while True:
            try:
                respuesta = await sesion.prompt_async(f"¿Permitir? [{opciones}] ")  # type: ignore[attr-defined]
            except (KeyboardInterrupt, EOFError):
                raise asyncio.CancelledError from None
            palabra, _, resto = respuesta.strip().partition(" ")
            if palabra.lower() in ("s", "si", "sí", "y", "yes") and not resto:
                return True, ""
            if palabra.lower() == "t" and not resto:
                if para_sesion is not None and para_sesion():
                    consola.print(
                        "  [dim]Permitido durante esta sesión (exactamente este comando, esta ruta o esta llamada "
                        "con estos argumentos).[/]"
                    )
                    return True, ""
                consola.print("  't' no está disponible para esta operación; responde s o n.")
                continue
            if palabra.lower() in ("n", "no"):
                return False, resto.strip()
            return False, respuesta.strip()  # cualquier otra cosa deniega y se envía como motivo

    return confirmar


def _ignorar_sigint(_signum: int, _frame: object) -> None:
    pass


def _dir_datos() -> Path:
    return sesiones.dir_datos()


async def bucle(estado: Estado) -> int:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings

    datos = _dir_datos()
    datos.mkdir(parents=True, exist_ok=True)
    teclas = KeyBindings()

    @teclas.add("escape", "enter")
    def _salto(evento) -> None:  # type: ignore[no-untyped-def]
        evento.current_buffer.insert_text("\n")

    sesion: PromptSession[str] = PromptSession(
        history=FileHistory(str(datos / "historial_entrada")), key_bindings=teclas
    )
    c = estado.consola
    sesion_confirmar: PromptSession[str] = PromptSession()
    if estado.confirmar is None:
        estado.confirmar = confirmador_de_consola(c, estado.redactor, sesion_confirmar, estado.preparar)
    if estado.preguntar is None:
        estado.preguntar = sesion_confirmar.prompt_async
    # Fuera de un turno, un SIGINT que llegue antes de que prompt_toolkit tome el terminal no debe
    # cerrar la sesión (el manejador de asyncio.run cancelaría el programa entero).
    signal.signal(signal.SIGINT, _ignorar_sigint)
    c.print(f"[bold]panzuda[/] · modelo: [bold]{escape(estado.etiqueta)}[/] · /ayuda para ver los comandos")
    for aviso in estado.config.avisos:  # pueden traer texto del archivo de sesión: se hace visible
        c.print(f"[yellow]Aviso:[/] {escape(visible(aviso))}")
    if estado.alcance_pendiente is not None:  # F8 §2.1: la huella cambió; se pregunta antes de nada
        pendiente, estado.alcance_pendiente = estado.alcance_pendiente, None
        if await confirmar_alcance(estado, pendiente, "cambiada"):
            estado.activar_alcance(pendiente)
        else:
            c.print("Alcance no cargado: las herramientas de red quedan denegadas.")
    try:
        if estado.config.mcp:  # F5.6 §2.5: dentro del try, para que el finally cierre lo que arrancó
            _, cancelado = await ejecutar_cancelable(estado.conectar_mcp())
            for aviso in estado.avisos_mcp:
                c.print(f"[yellow]Aviso:[/] {_seguro(estado.redactor, aviso)}")
            if cancelado:
                c.print("Conexión MCP cancelada; usa /mcp conectar <servidor>.")
        return await _leer_ordenes(estado, sesion)
    finally:
        detener_arrancados(estado)
        estado.cerrar_sesion()
        await estado.cerrar_mcp()  # nunca lanza: va la última


def texto_prompt(estado: Estado) -> str:
    return f"{'[plan] ' if estado.modo_plan else ''}[{estado.etiqueta}] > "


async def _leer_ordenes(estado: Estado, sesion: object) -> int:
    c = estado.consola
    while True:
        try:
            linea = await sesion.prompt_async(texto_prompt(estado))  # type: ignore[attr-defined]
        except KeyboardInterrupt:
            continue
        except EOFError:
            return 0
        linea = linea.strip()
        if not linea:
            continue
        if linea.startswith("/"):
            try:
                seguir, cancelado = await ejecutar_cancelable(comando(estado, linea))
            except Exception as e:  # noqa: BLE001
                mostrar_error(c, estado.redactor, f"Fallo inesperado en el comando ({type(e).__name__}): {e}")
                continue
            if cancelado:
                c.print("[yellow]Comando cancelado.[/]")
            elif not seguir:
                return 0
            continue
        await turno(estado, linea)
