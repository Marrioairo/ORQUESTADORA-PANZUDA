"""Confinamiento al directorio de trabajo y comparador de patrones de ruta (spec §5, §6.1, §6.2)."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable, Collection
from fnmatch import fnmatchcase
from itertools import accumulate
from operator import or_
from pathlib import Path

ES_WINDOWS = sys.platform == "win32"

SENSIBLES = (
    "**/.env*",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa*",
    "**/id_ed25519*",
    "**/secrets.*",
    "**/*credentials*",
    # Auditoría A11: otras claves privadas, almacenes de claves y archivos con contraseñas o tokens.
    "**/id_ecdsa*",
    "**/id_dsa*",
    "**/*.p12",
    "**/*.pfx",
    "**/*.ppk",
    "**/*.kdbx",
    "**/*.jks",
    "**/*.keystore",
    "**/*.tfstate*",
    "**/*.tfvars*",
    "**/.netrc",
    "**/_netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/.pgpass",
    "**/.htpasswd",
    "**/.docker/config.json",
    "**/.kube/config",
    "**/.git/config",
)


# Tope de una ruta o un patrón del modelo: el de Linux y el de Windows con rutas largas. pathlib es cuadrático con
# textos mayores y bloquearía el bucle de eventos (auditoría, §7 M3).
MAX_RUTA = 32_767 if ES_WINDOWS else 4_096
MAX_SEGMENTOS_GLOB = 64
MAX_ENTRADAS_GLOB = 200_000


class FueraDelDirectorio(Exception):
    """La ruta pedida queda fuera del directorio de trabajo (o es una forma prohibida)."""


def _normalizar_segmento(segmento: str, windows: bool) -> str:
    if windows:
        # Windows ignora puntos y espacios finales: "id.key." abre "id.key".
        return segmento.rstrip(". ").casefold() or segmento.casefold()
    return segmento


def coincide_ruta(patron: str, ruta_relativa: str, windows: bool = ES_WINDOWS) -> bool:
    """``**`` coincide con cero o más segmentos; el resto de segmentos usa fnmatchcase.

    En Windows se compara sin distinguir mayúsculas y sin puntos/espacios finales. Coste patrón × ruta:
    un patrón del proyecto con muchos ``**`` no puede bloquear la política (auditoría A9).
    """
    p = [_normalizar_segmento(s, windows) for s in patron.split("/") if s]
    r = [_normalizar_segmento(s, windows) for s in ruta_relativa.replace("\\", "/").split("/") if s and s != "."]

    # alcanza[j]: los segmentos del patrón vistos hasta ahora casan con los j primeros de la ruta.
    alcanza = [True] + [False] * len(r)
    for segmento in p:
        if segmento == "**":
            alcanza = list(accumulate(alcanza, or_))
        else:
            alcanza = [False] + [a and fnmatchcase(s, segmento) for a, s in zip(alcanza, r, strict=False)]
    return alcanza[-1]


def segmentos_glob(patron: str) -> list[str]:
    """Segmentos de un glob relativo, con los ``**`` seguidos reducidos a uno. ``ValueError`` si no es válido."""
    if len(patron) > MAX_RUTA:
        raise ValueError(f"supera {MAX_RUTA} caracteres")
    segmentos: list[str] = []
    for segmento in Path(patron).parts:
        if segmento != "**" or segmentos[-1:] != ["**"]:
            segmentos.append(segmento)
    if len(segmentos) > MAX_SEGMENTOS_GLOB:
        raise ValueError(f"supera {MAX_SEGMENTOS_GLOB} segmentos")
    return segmentos


def expandir_glob(
    base: Path,
    patron: str,
    omitir: Collection[str] = (),
    vigilar: Callable[[], None] = lambda: None,
    windows: bool = ES_WINDOWS,
) -> list[Path]:
    """Entradas de ``base`` que casan con un glob relativo (``**``: cero o más carpetas, sin seguir enlaces).

    Sustituye a ``Path.glob``: en Python 3.13 traduce ``*a*a*a…`` a una regex con retroceso exponencial que no
    suelta el GIL (auditoría A15). ``fnmatchcase`` no retrocede.

    Un solo recorrido: cada carpeta lleva las posiciones del patrón que ha alcanzado, así que el coste es entradas ×
    segmentos. Un enlace solo se atraviesa si lo nombra un segmento distinto de ``**``; varios enlaces en bucle con
    ``*/*/*…`` aún multiplican el árbol, y por eso ``vigilar`` se llama en cada entrada y puede cortar lanzando.
    ``omitir``: carpetas en las que no se entra. ``ValueError`` si el patrón no es válido o casa con más de
    ``MAX_ENTRADAS_GLOB``: el tope acota la memoria y lo que tarde después quien las ordene.
    """
    segmentos = [_normalizar_segmento(s, windows) for s in segmentos_glob(patron)]
    if any("**" in s and s != "**" for s in segmentos):  # como pathlib hasta 3.12; fnmatch lo tomaría por '*'
        raise ValueError("'**' solo puede ser un segmento entero")
    final = len(segmentos)
    solo_carpetas = patron.endswith(("/", "\\") if windows else "/")

    def con_vacios(posiciones: set[int]) -> set[int]:
        """``**`` puede no consumir ninguna carpeta: su posición incluye la siguiente (nunca hay dos seguidos)."""
        return posiciones | {p + 1 for p in posiciones if p < final and segmentos[p] == "**"}

    inicio = con_vacios({0})
    salida = [base] if final in inicio else []
    pendientes = [(base, inicio)]
    while pendientes:
        carpeta, posiciones = pendientes.pop()
        profundas = {p for p in posiciones if p < final and segmentos[p] == "**"}
        concretas = [p for p in posiciones if p < final and segmentos[p] != "**"]
        with contextlib.suppress(OSError), os.scandir(carpeta) as entradas:  # sin permiso o borrada: nada
            for entrada in entradas:
                vigilar()
                if len(salida) + len(pendientes) > MAX_ENTRADAS_GLOB:
                    raise ValueError(f"alcanza más de {MAX_ENTRADAS_GLOB} entradas; usa uno más concreto")
                nombre = _normalizar_segmento(entrada.name, windows)
                siguientes = {p + 1 for p in concretas if fnmatchcase(nombre, segmentos[p])}
                es_carpeta = _es_carpeta(entrada)
                enlace = entrada.is_symlink()
                alcanzadas = con_vacios(siguientes | profundas)
                if final in alcanzadas and (es_carpeta or not solo_carpetas):
                    salida.append(Path(entrada.path))
                if not es_carpeta or entrada.name in omitir:
                    continue
                descenso = {p for p in (con_vacios(siguientes) if enlace else alcanzadas) if p < final}
                if descenso:
                    pendientes.append((Path(entrada.path), descenso))
    return salida


def _es_carpeta(entrada: os.DirEntry[str]) -> bool:
    try:
        return entrada.is_dir()
    except OSError:  # enlace en bucle o sin permiso
        return False


def es_sensible(ruta_relativa: str, windows: bool = ES_WINDOWS) -> bool:
    """Sin distinguir mayúsculas en todas las plataformas: ID_RSA o server.PEM también son secretos.

    ``windows`` se conserva por compatibilidad; la comparación es siempre la más restrictiva.
    """
    return any(coincide_ruta(p, ruta_relativa, windows=True) for p in SENSIBLES)


class Confinamiento:
    """Resuelve rutas del modelo y exige que queden dentro de ``raiz`` (enlaces simbólicos incluidos)."""

    def __init__(self, raiz: Path, windows: bool = ES_WINDOWS) -> None:
        self.raiz = raiz.resolve()
        self._windows = windows

    def resolver(self, ruta: str | None) -> Path:
        texto = (ruta or ".").strip() or "."
        if len(texto) > MAX_RUTA:
            raise FueraDelDirectorio(f"la ruta supera {MAX_RUTA} caracteres")
        if "\x00" in texto:
            raise FueraDelDirectorio("la ruta contiene un carácter nulo")
        if self._windows:
            if texto.startswith(("\\\\", "//")):
                raise FueraDelDirectorio("no se permiten rutas UNC")
            sin_unidad = texto[2:] if len(texto) >= 2 and texto[1] == ":" and texto[0].isalpha() else texto
            if ":" in sin_unidad:
                raise FueraDelDirectorio("no se permiten flujos de datos alternativos (':' en la ruta)")
        candidato = Path(texto)
        if not candidato.is_absolute():
            candidato = self.raiz / candidato
        try:
            real = candidato.resolve()
        except (OSError, RuntimeError, ValueError) as e:
            # Bucle de enlaces (RuntimeError hasta Python 3.12), nombre imposible…: falla cerrado (auditoría A10).
            raise FueraDelDirectorio(f"la ruta no se puede resolver ({type(e).__name__})") from None
        if not self.contiene(real):
            raise FueraDelDirectorio(f"'{ruta}' queda fuera del directorio de trabajo")
        return real

    def contiene(self, real: Path) -> bool:
        if self._windows:
            raiz, otra = str(self.raiz).casefold(), str(real).casefold()
            return otra == raiz or otra.startswith(raiz.rstrip("\\") + "\\")
        return real == self.raiz or real.is_relative_to(self.raiz)

    def relativa(self, real: Path) -> str:
        if real == self.raiz:
            return "."
        try:
            return real.relative_to(self.raiz).as_posix()
        except ValueError:
            # Windows con distinta capitalización: contiene() ya lo validó.
            return str(real)[len(str(self.raiz)) :].lstrip("\\/").replace("\\", "/")
