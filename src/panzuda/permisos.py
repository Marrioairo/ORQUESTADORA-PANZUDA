"""Política de permisos (spec §6): modos, reglas permitir/denegar, denegados por defecto y sesión."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

from panzuda.alcance import MAX_OBJETIVOS, Alcance, forma_normalizada, menciona_programa_red
from panzuda.config import MODOS_PERMISOS
from panzuda.herramientas import Herramienta

if TYPE_CHECKING:
    from panzuda.evidencias import Evidencias

from panzuda.herramientas.rutas import ES_WINDOWS, Confinamiento, FueraDelDirectorio, coincide_ruta, es_sensible

CATEGORIAS = ("lectura", "escritura", "ejecucion")
MUESTRAN_CONTENIDO = frozenset({"buscar", "git_diff", "skill"})  # además de leer_archivo (auditoría A2)
MAX_CLAVE_SESION = 4096  # argumentos JSON de la opción 't' de una herramienta MCP (F5.6 §2.4)
_REGLA = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\((.*)\)\s*$", re.DOTALL)

# Lista blanca de caracteres para que una regla `permitir` de comando se aplique (spec §6.2).
_LISTA_BLANCA = re.compile(r"[A-Za-z0-9 _./:=@+,'-]*")  # se usa con fullmatch (sin \n final)

# Escrituras denegadas siempre (spec §6.2). `.git` ejecuta código (hooks, core.fsmonitor);
# `.panzuda` guarda las restricciones del proyecto y el agente no debe poder quitarlas.
DENEGAR_POR_DEFECTO = ("escritura(**/.env*)", "escritura(**/.git/**)", "escritura(**/.panzuda/**)")

# Comandos destructivos denegados por defecto. Son una ayuda, no una barrera (spec §6.2):
# se comparan sin distinguir mayúsculas y con los espacios normalizados.
_FIN = r"(?=\s|$|[;&|)'\"])"
_RAIZ_O_PERFIL = (
    r"(?:/|/\*|~|~/|~/\*|\$home|\$\{home\}|\$home/\*?|/home(?:/[^\s/;&|]*)?/?|/root/?"
    r"|[a-z]:\\?|[a-z]:\\\*|\$env:userprofile\\?|\$env:homedrive\\?|%userprofile%\\?)"
)
# Coste lineal (auditoría A1): el texto lo escribe el modelo y una regex colgada no suelta el GIL. Los patrones
# de una sola pieza se buscan en todo el comando; los de varias condiciones, por palabras o por segmentos.
_BORRADO = "borrado recursivo de la raíz o del perfil de usuario"
_RAIZ_SUELTA = re.compile(r"['\"]?" + _RAIZ_O_PERFIL + r"['\"]?" + _FIN)
_ACABA_EN_RM = re.compile(r"\brm$")
_OPCION = re.compile(r"-[\w-]+")
_OPCION_RECURSIVA = re.compile(r"-[a-qs-z]*r[a-z]*+|--recursive")
COMANDOS_DENEGADOS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("borrado con --no-preserve-root", re.compile(r"--no-preserve-root\b")),
    ("formatear discos", re.compile(r"\b(?:mkfs(?:\.\w+)?|format-volume|clear-disk|diskpart)\b")),
    ("formatear discos", re.compile(r"\bformat(?:\.com)?\s+[a-z]:")),
)
_SEPARADORES = re.compile(r"[;&|]")
_BORRAR = re.compile(r"\b(?:remove-item|ri|rm|rmdir|rd|del|erase)\b")
_RECURSIVO = re.compile(r"\s[-/](?:r|s|recurse)\b")
_OBJETIVO_BORRAR = re.compile(r"\s" + _RAIZ_SUELTA.pattern)
_DD = re.compile(r"\bdd\b")
_DISCO = re.compile(r"\bof=/dev/")
_GIT = re.compile(r"\bgit\b")
_PUSH = re.compile(r"\bpush\b")
_FORZAR = re.compile(r"\s(?:--force\S*|-[a-eg-z]*f[a-z]*|\+\S+)" + _FIN)


class Decision(Enum):
    PERMITIR = "permitir"
    PREGUNTAR = "preguntar"
    DENEGAR = "denegar"


_TABLA = {
    "solo_lectura": {"lectura": Decision.PERMITIR, "escritura": Decision.DENEGAR, "ejecucion": Decision.DENEGAR},
    "preguntar": {"lectura": Decision.PERMITIR, "escritura": Decision.PREGUNTAR, "ejecucion": Decision.PREGUNTAR},
    "automatico": {"lectura": Decision.PERMITIR, "escritura": Decision.PERMITIR, "ejecucion": Decision.PERMITIR},
}


class ErrorReglas(ValueError):
    """Una regla de permisos no tiene la forma ``herramienta(patrón)`` o ``categoría(patrón)``."""


@dataclass(frozen=True)
class Regla:
    sujeto: str  # nombre de herramienta o categoría
    patron: str
    texto: str

    def aplica_a(self, herramienta: Herramienta) -> bool:
        return self.sujeto in (herramienta.nombre, herramienta.categoria) or (
            herramienta.grupo is not None and self.sujeto == herramienta.grupo
        )


def sujetos_validos(extra: frozenset[str] = frozenset()) -> frozenset[str]:
    """Categorías, integradas, delegar, agente_externo, registrar_hallazgo y ``extra`` (herramientas CLI, F5.5)."""
    from panzuda.herramientas import registro_completo

    # delegar no está en registro_completo (los sub-agentes no la reciben), pero admite reglas (F5 §2.2).
    integradas = {h.nombre for h in registro_completo().todas()}
    # registrar_hallazgo (F8.1 §2.3) y skill (F12 §7 M2) se construyen en el Estado, como delegar.
    return frozenset(CATEGORIAS) | integradas | {"delegar", "agente_externo", "registrar_hallazgo", "skill"} | extra


def parsear_regla(texto: str, extra: frozenset[str] = frozenset()) -> Regla:
    m = _REGLA.match(texto)
    if not m or not m.group(2).strip():
        raise ErrorReglas(f"regla inválida {texto!r}: usa herramienta(patrón) o categoría(patrón)")
    if m.group(1) not in sujetos_validos(extra):
        validos = ", ".join(sorted(sujetos_validos(extra)))
        raise ErrorReglas(f"regla {texto!r}: '{m.group(1)}' no es una herramienta ni una categoría ({validos})")
    return Regla(m.group(1), m.group(2).strip(), texto.strip())


def parsear_reglas(textos: list[str] | tuple[str, ...], extra: frozenset[str] = frozenset()) -> list[Regla]:
    return [parsear_regla(t, extra) for t in textos]


@dataclass
class Reglas:
    permitir: list[Regla] = field(default_factory=list)
    denegar: list[Regla] = field(default_factory=list)


def cargar_reglas_proyecto(raiz: Path, extra: frozenset[str] = frozenset()) -> tuple[list[Regla], list[str]]:
    """Lee ``.panzuda/permisos.toml``. Solo cuenta ``denegar``: el proyecto restringe, nunca amplía.

    Devuelve (reglas denegar, avisos). Un archivo ilegible se ignora con un aviso.
    """
    ruta = raiz / ".panzuda" / "permisos.toml"
    if not ruta.is_file():
        return [], []
    try:
        datos = tomllib.loads(ruta.read_text(encoding="utf-8"))
        denegar = datos.get("denegar", [])
        if not isinstance(denegar, list):
            raise ErrorReglas("'denegar' debe ser una lista de textos")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError, ErrorReglas) as e:
        return [], [f"{ruta} se ignora: {e}"]
    # Una regla inválida no anula las demás: se descarta solo ella (las restricciones válidas siguen).
    reglas: list[Regla] = []
    avisos = []
    for texto in denegar:
        try:
            if not isinstance(texto, str):
                raise ErrorReglas(f"regla {texto!r}: debe ser un texto")
            reglas.append(parsear_regla(texto, extra))
        except ErrorReglas as e:
            avisos.append(f"{ruta}: se descarta {e}")
    if "permitir" in datos:
        avisos.append(f"{ruta}: 'permitir' se ignora; las reglas del proyecto solo pueden restringir.")
    return reglas, avisos


def es_comando_simple(comando: str) -> bool:
    """El comando cumple la lista blanca de caracteres y sus comillas simples están balanceadas."""
    return bool(_LISTA_BLANCA.fullmatch(comando)) and comando.count("'") % 2 == 0


def usa_comando_codificado(comando: str) -> bool:
    """Algún argumento es un prefijo de -EncodedCommand/-EncodedArguments (con - o /), o -ec/-ea."""
    for token in re.split(r"[\s;&|()]+", comando):
        token = token.strip("'\"").lower()
        if len(token) < 2 or token[0] not in "-/":
            continue
        nombre = token.lstrip("-/").split(":", 1)[0]
        if not nombre:
            continue
        if nombre in ("ec", "ea") or "encodedcommand".startswith(nombre) or "encodedarguments".startswith(nombre):
            return True
    return False


def comando_denegado(comando: str) -> str | None:
    """Motivo si el comando coincide con la lista de denegados por defecto."""
    normal = " ".join(comando.lower().split())
    for motivo, patron in COMANDOS_DENEGADOS:
        if patron.search(normal):
            return motivo
    if _rm_recursivo(normal.split(" ")):
        return _BORRADO
    for segmento in _SEPARADORES.split(normal):
        motivo = _segmento_denegado(segmento)
        if motivo:
            return motivo
    return None


def _tras(patron: re.Pattern[str], texto: str) -> str:
    """Lo que sigue a la primera aparición de ``patron``, o "" si no aparece."""
    m = patron.search(texto)
    return texto[m.end() :] if m else ""


def _rm_recursivo(palabras: list[str]) -> bool:
    """``rm`` + opciones (alguna recursiva) + la raíz o el perfil, seguidos. Una pasada, sin retroceso."""
    tras_rm = recursiva = False
    for palabra in palabras:
        if tras_rm and _OPCION.fullmatch(palabra):
            recursiva = recursiva or _OPCION_RECURSIVA.fullmatch(palabra) is not None
            continue
        if tras_rm and recursiva and _RAIZ_SUELTA.match(palabra):
            return True
        tras_rm, recursiva = _ACABA_EN_RM.search(palabra) is not None, False
    return False


def _segmento_denegado(segmento: str) -> str | None:
    """Condiciones que deben darse juntas entre dos separadores (``;``, ``&``, ``|``), en cualquier orden.

    Basta mirar tras la PRIMERA aparición del programa: ese resto contiene al de las siguientes.
    """
    resto = _tras(_BORRAR, segmento)
    if resto and _RECURSIVO.search(resto) and _OBJETIVO_BORRAR.search(resto):
        return _BORRADO
    if _DISCO.search(_tras(_DD, segmento)):
        return "escritura directa en un disco"
    if _FORZAR.search(_tras(_PUSH, _tras(_GIT, segmento))):
        return "git push --force"
    return None


def _por_objetivo(regla: Regla, herramienta: Herramienta, objetivo: str | None, minusculas: bool) -> bool:
    """Regla que nombra la herramienta o su servidor MCP (no su categoría), comparada con el objetivo.

    F5.5 §2.6 (agente_externo) y F5.6 §2.4: el objetivo de una herramienta MCP es su nombre remoto.
    """
    if objetivo is None or regla.sujeto not in (herramienta.nombre, herramienta.grupo):
        return False
    if minusculas:
        return fnmatchcase(objetivo.lower(), regla.patron.lower())
    return fnmatchcase(objetivo, regla.patron)


class Politica:
    def __init__(
        self,
        modo: str,
        confinamiento: Confinamiento,
        reglas: Reglas | None = None,
        windows: bool = ES_WINDOWS,
    ) -> None:
        if modo not in MODOS_PERMISOS:
            raise ValueError(f"modo de permisos desconocido: {modo}")
        self.modo = modo
        self._confinamiento = confinamiento
        self._windows = windows
        self.reglas = reglas or Reglas()
        self._por_defecto = parsear_reglas(DENEGAR_POR_DEFECTO)
        self._sesion: set[tuple[str, str]] = set()
        # Rutas de la configuración y los datos de panzuda que caen dentro de la raíz (auditoría A8).
        self._protegidas: list[str] = []
        # Alcance de las pruebas de seguridad y su registro de evidencias (F8 §2.6). Los fija el REPL o -p.
        self.alcance: Alcance | None = None
        self.evidencias: Evidencias | None = None
        self.reloj: Callable[[], datetime] = lambda: datetime.now(UTC)

    def proteger(self, rutas: Iterable[Path]) -> None:
        """Deniega siempre escribir en estas rutas o debajo. Las que quedan fuera de la raíz no hacen falta."""
        for ruta in rutas:
            try:
                real = ruta.resolve()
            except (OSError, RuntimeError):
                continue
            if real != self._confinamiento.raiz and self._confinamiento.contiene(real):
                self._protegidas.append(self._confinamiento.relativa(real).casefold())

    # --- Consulta ----------------------------------------------------------------

    def evaluar(self, herramienta: Herramienta, args: dict[str, Any]) -> tuple[Decision, str]:
        """Devuelve la decisión y su motivo (para mostrarlo o enviarlo al modelo).

        Orden (spec §6.2): confinamiento, denegar (siempre gana), modo solo_lectura, archivos
        sensibles, opciones que siempre preguntan, permitir, permisos de sesión y, por último, el modo.
        """
        categoria = herramienta.categoria
        rutas, fuera = self._rutas(herramienta, args)
        if fuera and categoria != "lectura":
            return Decision.DENEGAR, fuera
        if categoria != "lectura" and any(self._protegida(r) for r in rutas):
            return Decision.DENEGAR, "la configuración y los datos de panzuda no se pueden escribir desde una sesión"
        motivo_red = self.revisar_red(herramienta, args)
        if motivo_red:
            return Decision.DENEGAR, motivo_red
        comando = herramienta.comando(args)

        motivo = self._denegado(herramienta, rutas, comando, herramienta.objetivo(args))
        if motivo:
            return Decision.DENEGAR, motivo
        if self.modo == "solo_lectura" and categoria != "lectura":
            return Decision.DENEGAR, f"el modo 'solo_lectura' no permite herramientas de {categoria}"

        sensibles = [r for r in rutas if es_sensible(r, self._windows)]
        if categoria == "lectura":
            if sensibles:
                # Archivos con secretos: se pregunta en TODOS los modos (spec §6.1).
                return Decision.PREGUNTAR, f"'{sensibles[0]}' puede contener secretos y su contenido iría al proveedor"
            return Decision.PERMITIR, ""

        if comando is not None and usa_comando_codificado(comando):
            return Decision.PREGUNTAR, "el comando usa un argumento tipo -EncodedCommand, que siempre se pregunta"
        if sensibles:
            # Escribir un archivo de secretos nunca se autopermite: ni reglas, ni 't', ni automatico.
            return Decision.PREGUNTAR, f"'{sensibles[0]}' es un archivo sensible"
        if self._permitido(herramienta, rutas, comando, herramienta.objetivo(args)):
            return Decision.PERMITIR, ""
        if self.objetivo_sesion(herramienta, args) in self._sesion:
            return Decision.PERMITIR, ""
        return _TABLA[self.modo][categoria], ""

    def revisar_red(self, herramienta: Herramienta, args: dict[str, Any]) -> str | None:
        """Control del alcance (F8 §2.6): motivo de la denegación, o None. Va antes que cualquier regla."""
        if herramienta.objetivos_red is None:
            if herramienta.nombre == "ejecutar_comando" and herramienta.origen == "integrada":
                programa = menciona_programa_red(herramienta.comando(args) or "")
                if programa:
                    return (
                        f"'{programa}': las herramientas de seguridad de red solo se lanzan como herramientas "
                        "declaradas con red = true, para poder comprobar el alcance"
                    )
            return None
        if self.alcance is None:
            return "no hay alcance cargado (usa --alcance o /alcance cargar)"
        motivo = self.alcance.motivo_ventana(self.reloj())
        if motivo:
            return motivo
        try:
            objetivos = herramienta.objetivos_red(args)
        except Exception as e:  # noqa: BLE001 - cualquier fallo al extraer los objetivos deniega (F8 §2.2)
            return str(e) or f"no se pudieron determinar los objetivos ({type(e).__name__})"
        if not objetivos:
            return "no se pudo determinar el objetivo de red de esta llamada"
        if len(objetivos) > MAX_OBJETIVOS:
            return f"demasiados objetivos en una llamada (máximo {MAX_OBJETIVOS})"
        for objetivo in objetivos:
            motivo = self.alcance.comprobar(objetivo)
            if motivo:
                return motivo
        return None

    def objetivos_de(self, herramienta: Herramienta, args: dict[str, Any]) -> list[str]:
        """Objetivos para la evidencia, sin lanzar nunca."""
        if herramienta.objetivos_red is None:
            return []
        try:
            objetivos = herramienta.objetivos_red(args)[:MAX_OBJETIVOS]
        except Exception:  # noqa: BLE001
            return []
        return list(dict.fromkeys(forma_normalizada(o) for o in objetivos))

    def objetivo_sesion(self, herramienta: Herramienta, args: dict[str, Any]) -> tuple[str, str] | None:
        """Clave exacta para la opción 't' (este comando o esta ruta), o None si no se admite."""
        if herramienta.categoria == "lectura":
            return None
        comando = herramienta.comando(args)
        if comando is not None:
            if usa_comando_codificado(comando):
                return None
            return herramienta.nombre, comando
        rutas, fuera = self._rutas(herramienta, args)
        if not rutas and not fuera and herramienta.objetivo(args) is not None:
            # Herramientas MCP (F5.6 §2.4): exactamente esta llamada, con estos argumentos.
            clave = json.dumps(args, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            return None if len(clave) > MAX_CLAVE_SESION else (herramienta.nombre, clave)
        if fuera or len(rutas) != 1 or es_sensible(rutas[0], self._windows):
            return None
        ruta = rutas[0].casefold() if self._windows else rutas[0]
        return herramienta.nombre, ruta

    def recordar(self, herramienta: Herramienta, args: dict[str, Any]) -> bool:
        """Permite durante la sesión exactamente este comando o esta ruta (opción 't')."""
        objetivo = self.objetivo_sesion(herramienta, args)
        if objetivo is None:
            return False
        self._sesion.add(objetivo)
        return True

    def cambiar_modo(self, modo: str) -> None:
        if modo not in MODOS_PERMISOS:
            raise ValueError(f"modo de permisos desconocido: {modo}")
        self.modo = modo

    def describir(self) -> list[str]:
        lineas = [f"modo: {self.modo}"]
        lineas += [f"permitir: {r.texto}" for r in self.reglas.permitir]
        lineas += [f"denegar: {r.texto}" for r in self.reglas.denegar]
        lineas += [f"denegar (por defecto): {r.texto}" for r in self._por_defecto]
        lineas.append(
            "denegar (por defecto): borrados recursivos de la raíz o del perfil, formatear discos, git push --force"
        )
        # Las claves de MCP llevan hasta 4 KB de argumentos JSON: se recortan (F5.6 n-B).
        lineas += [
            f"permitido en esta sesión: {h}({o if len(o) <= 200 else o[:200] + '…'})" for h, o in sorted(self._sesion)
        ]
        return lineas

    def ruta_denegada(self, herramienta: Herramienta, rutas: list[str]) -> bool:
        """Una regla ``denegar`` prohíbe a esta herramienta revelar alguna de las ``rutas`` (auditoría A2).

        Las que muestran contenido obedecen también a las reglas de ``leer_archivo``. Las de escritura, además, a
        las de lectura: su diff enseña lo que había.
        """
        sujetos = {herramienta.nombre, herramienta.categoria}
        if herramienta.categoria == "escritura":
            sujetos |= {"leer_archivo", "lectura"}
        elif herramienta.nombre in MUESTRAN_CONTENIDO:
            sujetos.add("leer_archivo")
        return any(
            coincide_ruta(regla.patron, ruta, windows=True)
            for regla in self.reglas.denegar
            if regla.sujeto in sujetos
            for ruta in rutas
        )

    # --- Internos ----------------------------------------------------------------

    def _protegida(self, ruta: str) -> bool:
        baja = ruta.casefold()
        return any(baja == p or baja.startswith(p + "/") for p in self._protegidas)

    def rutas_de(self, herramienta: Herramienta, args: dict[str, Any]) -> tuple[list[str], str]:
        """Rutas declaradas por la llamada, resueltas, y el motivo si alguna sale de la raíz (F12.1 §2.3)."""
        return self._rutas(herramienta, args)

    def _rutas(self, herramienta: Herramienta, args: dict[str, Any]) -> tuple[list[str], str]:
        rutas: list[str] = []
        for ruta in herramienta.rutas_objetivo(args):
            try:
                rutas.append(self._confinamiento.relativa(self._confinamiento.resolver(ruta)))
            except FueraDelDirectorio as e:
                return rutas, str(e)
        return rutas, ""

    def _coincide(self, regla: Regla, rutas: list[str], comando: str | None, minusculas: bool) -> bool:
        """denegar (minusculas=True): basta una ruta. permitir: todas las rutas deben coincidir."""
        if comando is not None:
            if minusculas:
                return fnmatchcase(" ".join(comando.lower().split()), regla.patron.lower())
            return fnmatchcase(comando, regla.patron)
        if minusculas:
            # denegar: sin distinguir mayúsculas también fuera de Windows (WSL en /mnt/c, exFAT,
            # ext4 con casefold…): .GIT/hooks también es .git/hooks allí. Más restrictivo.
            return any(coincide_ruta(regla.patron, r, windows=True) for r in rutas)
        return bool(rutas) and all(coincide_ruta(regla.patron, r, self._windows) for r in rutas)

    def _denegado(
        self, herramienta: Herramienta, rutas: list[str], comando: str | None, objetivo: str | None = None
    ) -> str:
        for regla in [*self.reglas.denegar, *self._por_defecto]:
            # denegar se compara sin distinguir mayúsculas: más restrictivo (PowerShell no las distingue).
            if not regla.aplica_a(herramienta):
                continue
            if (
                self._coincide(regla, rutas, comando, minusculas=True)
                or (
                    # Sin rutas ni comando (delegar, F5 §2.2): el patrón se compara con el objetivo, p. ej. el rol.
                    objetivo is not None
                    and not rutas
                    and comando is None
                    and fnmatchcase(objetivo.lower(), regla.patron.lower())
                )
                # Regla por nombre de una herramienta con objetivo (agente_externo, F5.5 §2.6): el objetivo
                # manda aunque haya comando. Se añade a lo anterior (F5 n1: lectura(*) sigue bloqueando delegar).
                or _por_objetivo(regla, herramienta, objetivo, minusculas=True)
            ):
                return f"la regla denegar {regla.texto} lo prohíbe"
        if comando is not None:
            motivo = comando_denegado(comando)
            if motivo:
                return f"comando en la lista de denegados por defecto ({motivo})"
        return ""

    def _permitido(
        self, herramienta: Herramienta, rutas: list[str], comando: str | None, objetivo: str | None = None
    ) -> bool:
        # Antes del filtro de comando simple (F5.5 m-A): `permitir agente_externo(recon)` es una decisión
        # explícita del usuario sobre ese agente, sea cual sea su argv (modo argumento, rutas con '\\').
        if any(_por_objetivo(r, herramienta, objetivo, minusculas=False) for r in self.reglas.permitir):
            return True
        if comando is not None and not es_comando_simple(comando):
            return False  # encadenamientos, redirecciones, variables…: siempre se pregunta
        if comando is None and not rutas:
            return False
        return any(
            regla.aplica_a(herramienta) and self._coincide(regla, rutas, comando, minusculas=False)
            for regla in self.reglas.permitir
        )
