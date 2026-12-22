"""Hooks: programas del usuario en momentos fijos del trabajo del agente (spec F12.1).

Se declaran solo en ``config.toml``. El argv es fijo, con el programa resuelto fuera del proyecto, y los datos
llegan en JSON por la entrada estándar: ningún byte del argv ni del entorno sale del modelo.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from panzuda.eventos import HookEjecutado
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.cli import (
    ErrorPlantilla,
    argumento_en_raiz,
    entorno_saneado,
    es_absoluta,
    resolver_programa,
    ruta_path,
    validar_programa,
    valor_de_opcion,
)
from panzuda.herramientas.ejecucion import ejecutar_proceso
from panzuda.mensajes import texto_valido
from panzuda.permisos import Politica
from panzuda.privacidad import DESCRIPCION, Privacidad
from panzuda.seguridad import REDACTADO, Redactor

EVENTOS = ("antes_herramienta", "despues_herramienta", "turno_terminado")
UBICACIONES = ("local", "propia", "nube")
MAX_HOOKS = 20
MAX_ARGUMENTOS = 64
MAX_ARGUMENTO = 4096
MAX_PATRONES = 50
TIMEOUT_DEFECTO = 30
TIMEOUT_MAX = 600
MAX_ENTRADA = 4_000_000  # bytes del JSON que recibe el hook
MAX_TEXTO = 2000  # caracteres de stderr
MAX_ANADIDO = 8000  # caracteres que añaden entre todos los hooks de una llamada
MAX_RUTAS_AVISO = 10
BLOQUEAR = 2  # código de salida con el que un hook habla al modelo
_PATRON = re.compile(r"[A-Za-z0-9_*?!\[\]-]{1,64}")
_NOMBRE = re.compile(r"[a-zA-Z0-9 _.-]{1,40}")
_CLAVES = {"evento", "herramientas", "comando", "timeout_s", "nombre", "ubicacion"}

Avisar = Callable[[Any], None]


# --- Configuración (§2.1) ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DeclaracionHook:
    nombre: str
    evento: str
    comando: tuple[str, ...]
    herramientas: tuple[str, ...] = ("*",)
    timeout_s: int = TIMEOUT_DEFECTO
    ubicacion: str = "nube"  # como en [mcp] (F9): un programa puede enviar lo que recibe

    def coincide(self, herramienta: str) -> bool:
        return any(fnmatchcase(herramienta, p) for p in self.herramientas)


def leer_hooks(datos: object) -> list[DeclaracionHook]:
    """Valida ``[[hooks]]``. Lanza ``ErrorPlantilla`` con el número del hook."""
    if not isinstance(datos, list) or not all(isinstance(t, dict) for t in datos):
        raise ErrorPlantilla("[[hooks]] debe ser una lista de tablas.")
    if len(datos) > MAX_HOOKS:
        raise ErrorPlantilla(f"[[hooks]]: hay {len(datos)} hooks; el máximo es {MAX_HOOKS}.")
    salida: list[DeclaracionHook] = []
    for n, tabla in enumerate(datos, 1):
        try:
            hook = _leer_hook(n, tabla)
            if any(h.nombre == hook.nombre for h in salida):
                raise ErrorPlantilla(f"el nombre {hook.nombre!r} está repetido.")
        except ErrorPlantilla as e:
            raise ErrorPlantilla(f"[[hooks]] nº {n}: {e}") from None
        salida.append(hook)
    return salida


def _leer_hook(n: int, tabla: dict[str, Any]) -> DeclaracionHook:
    if desconocidas := set(tabla) - _CLAVES:
        raise ErrorPlantilla(f"claves desconocidas {sorted(desconocidas)}.")
    evento = tabla.get("evento")
    if evento not in EVENTOS:
        raise ErrorPlantilla(f"'evento' debe ser uno de {', '.join(EVENTOS)}.")
    comando = tabla.get("comando")
    if not _textos_acotados(comando, MAX_ARGUMENTOS, MAX_ARGUMENTO) or any("\0" in a for a in comando):
        raise ErrorPlantilla(
            f"'comando' debe ser una lista de 1 a {MAX_ARGUMENTOS} textos de hasta {MAX_ARGUMENTO} caracteres."
        )
    validar_programa(comando[0])
    if "herramientas" in tabla and evento == "turno_terminado":
        raise ErrorPlantilla("'herramientas' no se admite en turno_terminado.")
    herramientas = tabla.get("herramientas", ["*"])
    if not _textos_acotados(herramientas, MAX_PATRONES, 64) or not all(_PATRON.fullmatch(p) for p in herramientas):
        raise ErrorPlantilla(f"'herramientas' debe ser una lista de 1 a {MAX_PATRONES} patrones de nombre.")
    timeout = tabla.get("timeout_s", TIMEOUT_DEFECTO)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= TIMEOUT_MAX:
        raise ErrorPlantilla(f"'timeout_s' debe ser un entero de 1 a {TIMEOUT_MAX}.")
    nombre = tabla.get("nombre", f"hook {n}")
    if not isinstance(nombre, str) or not _NOMBRE.fullmatch(nombre):
        raise ErrorPlantilla("'nombre' admite de 1 a 40 letras, cifras, espacios, puntos y guiones.")
    ubicacion = tabla.get("ubicacion", "nube")
    if ubicacion not in UBICACIONES:
        raise ErrorPlantilla('\'ubicacion\' debe ser "local", "propia" o "nube".')
    return DeclaracionHook(nombre, evento, tuple(comando), tuple(herramientas), timeout, ubicacion)


def _textos_acotados(valor: object, maximo: int, largo: int) -> bool:
    return (
        isinstance(valor, list)
        and 1 <= len(valor) <= maximo
        and all(isinstance(x, str) and len(x) <= largo for x in valor)
    )


# --- Entrada estándar (§2.3) ---------------------------------------------------------------------------------


class ErrorEntrada(Exception):
    """El hook no puede recibir esta llamada entera y sin secretos."""


def _textos(valor: Any) -> Iterator[str]:
    if isinstance(valor, dict):
        for k, v in valor.items():
            yield k
            yield from _textos(v)
    elif isinstance(valor, list):
        for v in valor:
            yield from _textos(v)
    elif valor is not None and not isinstance(valor, bool):
        yield str(valor)


def _redactado(valor: Any, redactor: Redactor) -> Any:
    if isinstance(valor, dict):
        return {redactor(k): _redactado(v, redactor) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_redactado(v, redactor) for v in valor]
    if isinstance(valor, str):
        return redactor(valor)
    if isinstance(valor, bool) or valor is None:
        return valor
    return REDACTADO if redactor.contiene_secreto(str(valor)) else valor


def _serializar(comunes: dict[str, Any], llamada: dict[str, Any], redactor: Redactor, *, exacta: bool) -> bytes:
    """JSON en ASCII. ``exacta``: la llamada va tal cual o no va, para que nada quede oculto a un bloqueo."""
    if not exacta:
        llamada = _redactado(llamada, redactor)
    elif any(redactor.contiene_secreto(t) for t in _textos(llamada)):
        raise ErrorEntrada("un argumento contiene el valor de una clave o de una variable de entorno_pasar")
    datos = json.dumps({**comunes, **llamada}, ensure_ascii=True).encode("ascii")
    if len(datos) > MAX_ENTRADA:
        raise ErrorEntrada(f"los datos son demasiado grandes para un hook (máximo {MAX_ENTRADA // 1_000_000} MB)")
    return datos


# --- Ejecución (§2.2, §2.4) ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ResultadoHook:
    codigo: int | None  # None: no se lanzó o no llegó a terminar
    texto: str = ""  # stderr, redactado y recortado
    motivo: str = ""  # por qué falló; vacío con código 0 o 2


def argv_de(hook: DeclaracionHook, raiz: Path) -> list[str]:
    """argv con el programa fuera de la raíz. Lanza ``ErrorHerramienta`` si algo apunta a ella."""
    programa = resolver_programa(hook.comando[0], path=ruta_path(), raiz=raiz)
    if (arg := argumento_en_raiz(hook.comando[1:], raiz)) is not None:
        raise ErrorHerramienta(f"el argumento '{arg}' apunta dentro del proyecto, donde el modelo puede escribir")
    return [programa, *hook.comando[1:]]


class Hooks:
    def __init__(
        self,
        declaraciones: Sequence[DeclaracionHook],
        raiz: Path,
        privacidad: Privacidad,
        redactor: Redactor,
        sin_pregunta: Callable[[], AbstractAsyncContextManager[None]],
    ) -> None:
        self.declaraciones = tuple(declaraciones)
        self.raiz = raiz
        self.privacidad = privacidad
        self._redactor = redactor
        # Al salir del contexto no hay ninguna confirmación abierta (§2.6): se puede pintar.
        self._sin_pregunta = sin_pregunta
        self._privacidad_avisada: set[str] = set()

    def hay(self, evento: str) -> bool:
        return any(h.evento == evento for h in self.declaraciones)

    def _de(self, evento: str, herramienta: str) -> list[DeclaracionHook]:
        return [h for h in self.declaraciones if h.evento == evento and h.coincide(herramienta)]

    # --- eventos -----------------------------------------------------------------------------

    async def antes(
        self, herramienta: Herramienta, args: dict[str, Any], politica: Politica, ctx: Contexto, avisar: Avisar
    ) -> str:
        """Motivo para denegar la llamada, o "" si todos los hooks terminaron con código 0."""
        hooks = self._de("antes_herramienta", herramienta.nombre)
        if not hooks:
            return ""
        entrada, problema = self._entrada_exacta(herramienta, args, politica)
        for hook in hooks:
            r = await self._correr(hook, entrada, ctx) if entrada else ResultadoHook(None, motivo=problema)
            avisar(HookEjecutado(hook.nombre, hook.evento, herramienta.nombre, r.codigo, r.codigo != 0, ""))
            if r.codigo == BLOQUEAR:
                return f"Denegado por el hook «{hook.nombre}»" + (f": {r.texto}" if r.texto else ".")
            if r.codigo != 0:
                return f"Denegado: el hook «{hook.nombre}» falló ({r.motivo})."
        return ""

    def _entrada_exacta(self, herramienta: Herramienta, args: dict[str, Any], politica: Politica) -> tuple[bytes, str]:
        rutas, fuera = politica.rutas_de(herramienta, args)
        if fuera:
            return b"", self._limpio(fuera)
        llamada = {"argumentos": args, "rutas": rutas}
        try:
            comunes = self._comunes("antes_herramienta", herramienta=herramienta.nombre)
            return _serializar(comunes, llamada, self._redactor, exacta=True), ""
        except ErrorEntrada as e:
            return b"", str(e)

    async def despues(
        self,
        herramienta: Herramienta,
        args: dict[str, Any],
        politica: Politica,
        ok: bool,
        resultado: str,
        ctx: Contexto,
        avisar: Avisar,
        anadidos: list[str],
    ) -> None:
        """Deja en ``anadidos`` lo que se suma al resultado del modelo.

        Si se cancela a medias están los de los hooks anteriores y el aviso de archivos cambiados, pero no el
        texto del hook en curso.
        """
        hooks = self._de("despues_herramienta", herramienta.nombre)
        if not hooks:
            return
        llamada = {"argumentos": args, "rutas": politica.rutas_de(herramienta, args)[0]}
        comunes = self._comunes("despues_herramienta", herramienta=herramienta.nombre, ok=ok, resultado=resultado)
        libre = MAX_ANADIDO
        cambiadas: dict[str, None] = {}
        try:
            for hook in hooks:
                r = await self._correr_informativo(hook, comunes, llamada, ctx, cambiadas)
                if r.codigo == BLOQUEAR and r.texto and libre:
                    texto = r.texto[:libre]
                    libre -= len(texto)
                    anadidos.append(f"[hook «{hook.nombre}»] {texto}")
                avisar(self._evento(hook, herramienta.nombre, r, ""))
        finally:
            if cambiadas:
                lista = ", ".join(list(cambiadas)[:MAX_RUTAS_AVISO]) + ("…" if len(cambiadas) > MAX_RUTAS_AVISO else "")
                anadidos.append(
                    self._limpio(f"[hooks] cambiaron después de escribirse: {lista}.", None)
                    + " Vuelve a leerlos antes de editarlos."
                )

    async def fin_turno(self, ok: bool, desde: int, ctx: Contexto, avisar: Avisar) -> None:
        """``desde``: primer número de turno del registro de cambios que cubre este turno (§2.5)."""
        for hook in (h for h in self.declaraciones if h.evento == "turno_terminado"):
            r = await self._correr_informativo(hook, self._comunes(hook.evento, ok=ok), {}, ctx, {}, desde)
            aviso = f"hook «{hook.nombre}»: {r.texto or 'código 2'}" if r.codigo == BLOQUEAR else ""
            avisar(self._evento(hook, None, r, aviso))

    def _evento(self, hook: DeclaracionHook, herramienta: str | None, r: ResultadoHook, aviso: str) -> HookEjecutado:
        if r.motivo:
            aviso = f"el hook «{hook.nombre}» falló ({r.motivo})"
            if not self.privacidad.permite(hook.ubicacion):  # una vez por sesión: se repetiría en cada llamada
                aviso = "" if hook.nombre in self._privacidad_avisada else aviso
                self._privacidad_avisada.add(hook.nombre)
        return HookEjecutado(hook.nombre, hook.evento, herramienta, r.codigo, False, aviso)

    # --- proceso -----------------------------------------------------------------------------

    def _comunes(self, evento: str, **datos: Any) -> dict[str, Any]:
        return {"evento": evento, "raiz": str(self.raiz), **datos}

    def _limpio(self, texto: str, limite: int | None = MAX_TEXTO) -> str:
        return self._redactor(texto_valido(texto)).strip()[:limite]

    def motivo_privacidad(self, hook: DeclaracionHook) -> str:
        if self.privacidad.permite(hook.ubicacion):
            return ""
        return (
            f"bloqueado por el modo privado «{self.privacidad.nivel}»: el hook es {DESCRIPCION[hook.ubicacion]}; "
            'si es local, decláralo con ubicacion = "local" en [[hooks]]'
        )

    async def _correr_informativo(
        self,
        hook: DeclaracionHook,
        comunes: dict[str, Any],
        llamada: dict[str, Any],
        ctx: Contexto,
        cambiadas: dict[str, None],
        desde: int | None = None,
    ) -> ResultadoHook:
        try:
            entrada = _serializar(comunes, llamada, self._redactor, exacta=False)
        except ErrorEntrada as e:
            return ResultadoHook(None, motivo=str(e))
        return await self._correr(hook, entrada, ctx, self._refijando(ctx, cambiadas, desde))

    @contextmanager
    def _refijando(self, ctx: Contexto, cambiadas: dict[str, None], desde: int | None) -> Iterator[None]:
        """Atribuye al hook lo que cambie en los archivos de panzuda mientras vive su proceso (§2.5)."""
        anotados = ctx.cambios.intactos(ctx.confinamiento, desde) if ctx.cambios else []
        try:
            yield
        finally:
            if ctx.cambios:
                cambiadas.update(dict.fromkeys(ctx.cambios.refijar(anotados, ctx.confinamiento)))

    async def _correr(
        self,
        hook: DeclaracionHook,
        entrada: bytes,
        ctx: Contexto,
        refijando: AbstractContextManager[None] | None = None,
    ) -> ResultadoHook:
        if motivo := self.motivo_privacidad(hook):
            return ResultadoHook(None, motivo=motivo)
        async with self._sin_pregunta():
            try:
                # Dentro de sin_pregunta: al salir puede esperar minutos a que el usuario responda, y lo que
                # cambie en ese rato es suyo, no del hook.
                with refijando or nullcontext():
                    r = await ejecutar_proceso(
                        argv_de(hook, self.raiz),
                        ctx,
                        hook.timeout_s,
                        entrada=entrada,
                        separar_stderr=True,
                        entorno={**entorno_saneado(ctx), "PANZUDA_HOOK": hook.evento},
                    )
            except Exception as e:  # noqa: BLE001 - cualquier fallo cuenta como hook fallido, nunca como permiso
                return ResultadoHook(None, motivo=self._limpio(str(e) or type(e).__name__).rstrip("."))
        texto = self._limpio(r.errores)
        if r.agotado:
            return ResultadoHook(None, texto, f"tiempo agotado tras {hook.timeout_s} s")
        if r.codigo in (0, BLOQUEAR):
            return ResultadoHook(r.codigo, texto)
        return ResultadoHook(r.codigo, texto, f"código {r.codigo}" + (f": {texto}" if texto else ""))

    # --- problemas que se pueden ver sin ejecutarlos (§2.1, §2.8) --------------------------------

    def problemas(self, conocidas: set[str], *, con_mcp: bool) -> list[str]:
        """``con_mcp``: ``conocidas`` incluye las herramientas MCP conectadas, así que sus nombres se comprueban."""
        salida: list[str] = []
        for hook in self.declaraciones:
            quien = f"el hook «{hook.nombre}»"
            efecto = " y bloqueará las llamadas que coincidan" if hook.evento == "antes_herramienta" else ""
            try:
                argv_de(hook, self.raiz)
            except ErrorHerramienta as e:
                salida.append(self._limpio(f"{quien} fallará{efecto}: {e}"))
            if motivo := self.motivo_privacidad(hook):
                salida.append(f"{quien} no se ejecutará{efecto}: {motivo}.")
            for arg in hook.comando[1:]:
                if self._archivo_del_proyecto(arg):
                    salida.append(
                        self._limpio(f"{quien} usa '{arg}', un archivo del proyecto que el modelo puede cambiar.")
                    )
            for patron in hook.herramientas:
                literal = not set("*?[") & set(patron)
                if literal and patron not in conocidas and (con_mcp or "__" not in patron):
                    salida.append(f"{quien}: '{patron}' no coincide con ninguna herramienta.")
        return salida

    def _archivo_del_proyecto(self, arg: str) -> bool:
        valor = valor_de_opcion(arg)
        try:
            return bool(valor) and not es_absoluta(valor) and (self.raiz / valor).is_file()
        except (OSError, ValueError):
            return False
