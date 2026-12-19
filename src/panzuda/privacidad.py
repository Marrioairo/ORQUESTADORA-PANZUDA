"""Modo privado por proyecto (spec F9).

Cada destino de datos tiene una clase (``local``, ``propia`` o ``nube``) y la sesión un nivel
(``abierta``, ``propia`` o ``local``) que decide a qué clases se les puede enviar algo.
"""

from __future__ import annotations

import os
import stat
import tomllib
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from panzuda.config import ErrorConfig

if TYPE_CHECKING:
    from panzuda.config import Perfil

NIVELES = ("abierta", "propia", "local")  # de menos a más restrictivo
CLASES = ("local", "propia", "nube")
UBICACIONES_PERFIL = ("propia", "nube")  # "local" solo se demuestra con la URL (§2.1)
_PERMITIDAS = {"abierta": frozenset(CLASES), "propia": frozenset({"local", "propia"}), "local": frozenset({"local"})}
_REDES_LOCALES = tuple(
    ip_network(r)
    for r in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)
ARCHIVO_PROYECTO = Path(".panzuda") / "privacidad.toml"


class ErrorPrivacidad(ErrorConfig):
    """Un destino que el nivel no permite, o un cambio de nivel que no se puede hacer."""


def rango(nivel: str) -> int:
    return NIVELES.index(nivel)


def mas_restrictivo(*niveles: str) -> str:
    return max(niveles, key=rango)


def permite(nivel: str, clase: str) -> bool:
    return clase in _PERMITIDAS[nivel]


def _ip(host: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(host)
    except ValueError:
        return None


def _es_red_local(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in red for red in _REDES_LOCALES)


def clase_url(url: str) -> str:
    """``local`` si la URL apunta, sin lugar a dudas, a este equipo o a una red privada; si no, ``nube``.

    Se compara el host al que conecta httpx con el que da ``urlsplit``: si no coinciden, o alguno no es
    ASCII, gana ``nube``. Nunca se consulta DNS (§2.1).
    """
    try:
        conecta = httpx.URL(url).host
        declarado = urlsplit(url).hostname
    except (ValueError, TypeError, httpx.InvalidURL):
        return "nube"
    if not conecta or not declarado or not (conecta.isascii() and declarado.isascii()):
        return "nube"
    a, b = conecta.split("%", 1)[0].lower(), declarado.split("%", 1)[0].lower()
    ip_a, ip_b = _ip(a), _ip(b)
    if ip_a is not None or ip_b is not None:
        if ip_a is None or ip_b is None or ip_a != ip_b:
            return "nube"
        return "local" if _es_red_local(ip_a) else "nube"
    if a != b:
        return "nube"
    return "local" if a in ("localhost", "localhost.") else "nube"


def clase_perfil(perfil: Perfil, url: str) -> str:
    derivada = clase_url(url)
    if perfil.ubicacion == "nube":
        return "nube"
    if perfil.ubicacion == "propia":
        return "local" if derivada == "local" else "propia"
    return derivada


def _validar(nivel: object, donde: str) -> str:
    if nivel not in NIVELES:
        raise ErrorPrivacidad(f"{donde}: el nivel de privacidad debe ser uno de {', '.join(NIVELES)}.")
    return nivel  # type: ignore[return-value]


DESCRIPCION = {"local": "local", "propia": "«propia»", "nube": "de la nube"}


class Privacidad:
    """Nivel de la sesión, compartido por todos los proveedores a través de ``Config`` (§2.4)."""

    def __init__(self, suelo: str = "abierta", origen: str = "configuración") -> None:
        _validar(suelo, origen)
        self.suelo_base = self.suelo = self.nivel = self.nivel_max = suelo
        self.origen_base = self.origen = origen
        self.origen_nivel = origen  # quién fijó el nivel actual (para los mensajes)

    # --- cambios de nivel (§2.3) -----------------------------------------------------------

    def combinar_base(self, nivel: str, origen: str) -> None:
        """Suelo del proyecto: sube el suelo base si es más restrictivo."""
        _validar(nivel, origen)
        if rango(nivel) > rango(self.suelo_base):
            self.suelo_base = self.suelo = nivel
            self.origen_base = self.origen = origen
            self._subir_nivel(nivel, origen)

    def iniciar(self, nivel: str) -> str | None:
        """``--privacidad``: nunca baja del suelo. Devuelve un aviso si se pidió menos."""
        _validar(nivel, "--privacidad")
        if rango(nivel) < rango(self.suelo):
            return (
                f"--privacidad {nivel} no puede bajar del suelo «{self.suelo}» ({self.origen}); se usa «{self.suelo}»."
            )
        self._subir_nivel(nivel, "--privacidad")
        return None

    def fijar(self, nivel: str) -> str | None:
        """``/privacidad``: sube o baja hasta el suelo. Devuelve un aviso al bajar."""
        _validar(nivel, "/privacidad")
        if rango(nivel) < rango(self.suelo):
            pista = " Solo /sesion nueva lo baja." if self.origen.startswith("sesión") else ""
            raise ErrorPrivacidad(f"No se puede bajar de «{self.suelo}»: lo fija {self.origen}.{pista}")
        anterior, self.nivel, self.origen_nivel = self.nivel, nivel, "/privacidad"
        self.nivel_max = mas_restrictivo(self.nivel_max, nivel)
        if rango(nivel) < rango(anterior):
            return (
                f"Nivel «{nivel}». Lo ya conversado se enviará a los destinos que ahora se permiten "
                "en la siguiente petición."
            )
        return None

    def subir_suelo(self, nivel: str, origen: str) -> bool:
        """Sube el suelo (al reanudar una sesión). Devuelve True si el nivel tuvo que subir."""
        _validar(nivel, origen)
        if rango(nivel) <= rango(self.suelo):
            return False
        self.suelo, self.origen = nivel, origen
        return self._subir_nivel(nivel, origen)

    def restablecer(self) -> None:
        """``/sesion nueva``: el suelo vuelve al de la configuración y el proyecto. El nivel no cambia."""
        self.suelo, self.origen = self.suelo_base, self.origen_base

    def _subir_nivel(self, nivel: str, origen: str) -> bool:
        self.nivel_max = mas_restrictivo(self.nivel_max, nivel)
        if rango(nivel) > rango(self.nivel):
            self.nivel, self.origen_nivel = nivel, origen
            return True
        return False

    # --- comprobaciones (§2.4, §2.6) -------------------------------------------------------

    def permite(self, clase: str) -> bool:
        return permite(self.nivel, clase)

    def mensaje_bloqueo(self, que: str, clase: str) -> str:
        return (
            f"Modo privado «{self.nivel}» ({self.origen_nivel}): {que} es {DESCRIPCION[clase]}; no se le envía nada. "
            "Usa /model con un modelo permitido o cambia el nivel con /privacidad."
        )

    def comprobar(self, que: str, clase: str) -> None:
        if not self.permite(clase):
            raise ErrorPrivacidad(self.mensaje_bloqueo(que, clase))

    def comprobar_perfil(self, perfil: Perfil, url: str) -> str:
        clase = clase_perfil(perfil, url)
        self.comprobar(f"el perfil '{perfil.nombre}'", clase)
        return clase

    def trust_env(self, url: str) -> bool:
        """Proxies del entorno: no para destinos locales si el nivel no es ``abierta`` (§2.4)."""
        return not (self.nivel != "abierta" and clase_url(url) == "local")


# --- archivo del proyecto (§2.3) ---------------------------------------------------------------


def _lstat(ruta: Path) -> os.stat_result | None:
    try:
        return os.lstat(ruta)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ErrorConfig(f"{ruta}: no se puede comprobar ({e.strerror or e}).") from None
    except ValueError as e:  # ruta malformada (p. ej. con NUL): falla cerrado
        raise ErrorConfig(f"{ruta!r}: ruta no válida ({e}).") from None


def leer_toml_proyecto(raiz: Path, nombre: str, que: str) -> dict[str, object] | None:
    """Lee ``.panzuda/<nombre>``: ``None`` si no existe; ErrorConfig si no se puede leer con seguridad.

    No valida las claves: eso lo hace cada llamador (F10 §2.4, m10). ``que`` describe el archivo en los errores.
    """
    directorio = raiz / ARCHIVO_PROYECTO.parent
    info = _lstat(directorio)
    if info is None:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ErrorConfig(f"{directorio} no es un directorio: no se puede leer {que} del proyecto.")
    ruta = directorio / nombre
    info = _lstat(ruta)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ErrorConfig(f"{ruta} debe ser un archivo regular (no un enlace ni un directorio).")
    try:
        return tomllib.loads(ruta.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
        raise ErrorConfig(f"{ruta}: no se puede leer ({e}).") from None


def cargar_nivel_proyecto(raiz: Path) -> str | None:
    """Nivel de ``.panzuda/privacidad.toml``. ``None`` si no existe. Falla cerrado con ErrorConfig."""
    datos = leer_toml_proyecto(raiz, ARCHIVO_PROYECTO.name, "el nivel de privacidad")
    if datos is None:
        return None
    ruta = raiz / ARCHIVO_PROYECTO
    if set(datos) != {"nivel"}:
        raise ErrorConfig(f"{ruta}: debe tener solo la clave 'nivel'.")
    return _validar(datos["nivel"], str(ruta))
