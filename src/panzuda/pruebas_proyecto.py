"""Comando de pruebas del proyecto (F10 §2.4): ``.panzuda/pruebas.toml`` y su aceptación por huella."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from panzuda.config import ErrorConfig
from panzuda.herramientas.ejecucion import TIMEOUT_DEFECTO, TIMEOUT_MAX
from panzuda.privacidad import leer_toml_proyecto

NOMBRE = "pruebas.toml"
ARCHIVO_PRUEBAS = Path(".panzuda") / NOMBRE
_CLAVES = {"comando", "timeout_s"}


@dataclass(frozen=True)
class ConfigPruebas:
    comando: str
    timeout_s: int
    ruta: Path  # archivo del que sale (resuelto)


def validar_comando(comando: object, donde: str) -> str:
    """Una cadena no vacía, sin saltos de línea ni caracteres de control (m11)."""
    if not isinstance(comando, str) or not comando.strip():
        raise ErrorConfig(f"{donde}: 'comando' debe ser una cadena no vacía.")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in comando):
        raise ErrorConfig(f"{donde}: 'comando' no puede tener saltos de línea ni caracteres de control.")
    if re.search(r"\s{3,}", comando.strip()):  # una tirada de espacios podría esconder el final del comando
        raise ErrorConfig(f"{donde}: 'comando' no puede tener tres o más espacios seguidos.")
    return comando.strip()


def cargar_pruebas(raiz: Path) -> ConfigPruebas | None:
    """Lee ``.panzuda/pruebas.toml``. ``None`` si no existe; ErrorConfig si es inválido."""
    datos = leer_toml_proyecto(raiz, NOMBRE, "el comando de pruebas")
    if datos is None:
        return None
    ruta = raiz / ARCHIVO_PRUEBAS
    donde = str(ruta)
    sobran = set(datos) - _CLAVES
    if sobran:
        raise ErrorConfig(f"{donde}: claves no admitidas: {', '.join(sorted(sobran))} (solo comando y timeout_s).")
    if "comando" not in datos:
        raise ErrorConfig(f"{donde}: falta 'comando'.")
    comando = validar_comando(datos["comando"], donde)
    timeout = datos.get("timeout_s", TIMEOUT_DEFECTO)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= TIMEOUT_MAX:
        raise ErrorConfig(f"{donde}: 'timeout_s' debe ser un entero entre 1 y {TIMEOUT_MAX}.")
    return ConfigPruebas(comando, timeout, ruta.resolve())


def huella_comando(comando: str) -> str:
    return hashlib.sha256(comando.encode("utf-8")).hexdigest()


class Aceptaciones:
    """``{normcase(ruta del archivo): sha256(comando)}`` en un JSON (§2.4). Ilegible = nada aceptado."""

    def __init__(self, ruta: Path, normcase: Callable[[str], str] = os.path.normcase) -> None:
        self.ruta = ruta
        self._normcase = normcase
        self.aviso: str | None = None

    def _leer(self) -> dict[str, str] | None:
        try:
            crudo = self.ruta.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            return None
        try:
            datos = json.loads(crudo.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(datos, dict) or not all(isinstance(v, str) for v in datos.values()):
            return None
        return datos

    def estado(self, cfg: ConfigPruebas) -> str:
        """'aceptado', 'nuevo' (nunca aceptado) o 'cambiado' (se aceptó otro comando)."""
        datos = self._leer()
        self.aviso = None
        if datos is None:
            self.aviso = f"el registro de comandos aceptados {self.ruta} está ilegible: nada cuenta como aceptado."
            return "nuevo"
        previo = datos.get(self._normcase(str(cfg.ruta)))
        if previo is None:
            return "nuevo"
        return "aceptado" if previo == huella_comando(cfg.comando) else "cambiado"

    def aceptar(self, cfg: ConfigPruebas) -> None:
        """Guarda la aceptación (escritura atómica). OSError si no se puede."""
        datos = self._leer() or {}
        datos[self._normcase(str(cfg.ruta))] = huella_comando(cfg.comando)
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".pruebas_aceptadas.", suffix=".tmp", dir=self.ruta.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(datos, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.ruta)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
