"""Confinamiento al directorio de trabajo y comparador de patrones de ruta (spec §5, §6.1, §6.2)."""

from __future__ import annotations

import sys
from fnmatch import fnmatchcase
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
)


class FueraDelDirectorio(Exception):
    """La ruta pedida queda fuera del directorio de trabajo (o es una forma prohibida)."""


def _normalizar_segmento(segmento: str, windows: bool) -> str:
    if windows:
        # Windows ignora puntos y espacios finales: "id.key." abre "id.key".
        return segmento.rstrip(". ").casefold() or segmento.casefold()
    return segmento


def coincide_ruta(patron: str, ruta_relativa: str, windows: bool = ES_WINDOWS) -> bool:
    """``**`` coincide con cero o más segmentos; el resto de segmentos usa fnmatchcase.

    En Windows se compara sin distinguir mayúsculas y sin puntos/espacios finales.
    """
    p = [_normalizar_segmento(s, windows) for s in patron.split("/") if s]
    r = [_normalizar_segmento(s, windows) for s in ruta_relativa.replace("\\", "/").split("/") if s and s != "."]

    def casa(i: int, j: int) -> bool:
        if i == len(p):
            return j == len(r)
        if p[i] == "**":
            return any(casa(i + 1, k) for k in range(j, len(r) + 1))
        return j < len(r) and fnmatchcase(r[j], p[i]) and casa(i + 1, j + 1)

    return casa(0, 0)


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
        real = candidato.resolve()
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
