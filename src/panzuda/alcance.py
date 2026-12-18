"""Alcance obligatorio de las pruebas de seguridad (spec F8 §2.1–§2.5).

Un objetivo de red solo se acepta si está dentro del alcance que cargó el usuario: IP, redes CIDR,
nombres exactos y comodines ``*.dominio``. Nunca se resuelve DNS: se compara el texto normalizado.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

Ip = ipaddress.IPv4Address | ipaddress.IPv6Address
Red = ipaddress.IPv4Network | ipaddress.IPv6Network

MAX_OBJETIVOS = 100
MAX_ENTRADAS = 1000
MAX_ARCHIVO = 256 * 1024
MAX_AUTORIZACION = 2000
MAX_DURACION = timedelta(days=90)
PREFIJO_MIN_V4 = 16
PREFIJO_MIN_V6 = 48
LIMITE_DECIMAL = 2**24  # getaddrinfo acepta un decimal suelto como IPv4 (134744072 → 8.8.8.8)

NOMBRE_ALCANCE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_CLAVES = {"nombre", "autorizacion", "inicio", "fin", "incluir", "excluir"}

# Prefijos IPv6 que contienen IPv4 de todo Internet (§2.1).
TRADUCCION = tuple(ipaddress.IPv6Network(r) for r in ("::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16"))

PROGRAMAS_RED = frozenset(
    """
    nmap masscan zmap rustscan naabu unicornscan hping3
    ffuf gobuster dirb dirsearch feroxbuster wfuzz katana gau
    nuclei nikto wpscan joomscan whatweb wafw00f sqlmap commix dalfox arjun xsstrike
    hydra medusa ncrack patator kerbrute crackmapexec netexec nxc evil-winrm responder
    amass subfinder assetfinder dnsx dnsrecon dnsenum fierce theharvester
    sslscan sslyze testssl enum4linux enum4linux-ng smbmap msfconsole
    """.split()
)
_EXTENSIONES = r"(?:\.(?:exe|py|sh|ps1|bat|cmd|pl|rb))?"
_PROGRAMA_RED = re.compile(
    r"(?<![A-Za-z0-9._-])("
    + "|".join(sorted((re.escape(p) for p in PROGRAMAS_RED), key=len, reverse=True))
    + r")"
    + _EXTENSIONES
    + r"(?![A-Za-z0-9._-])",
    re.IGNORECASE,
)

# Sondas para los patrones de parámetros que no son objetivo (§2.2).
SONDAS = (
    "fuera.ejemplo.com",
    "ejemplo.com",
    "8.8.8.8",
    "10.1",
    "0x08080808",
    "2001:db8::1",
    "http://fuera.ejemplo.com",
    "//fuera.ejemplo.com",
    "localhost",
    "intranet",
)


class ErrorAlcance(ValueError):
    """Archivo de alcance inválido. El mensaje está pensado para el usuario."""


class NoReconocible(ValueError):
    """El texto no es un objetivo de red que se pueda comparar con el alcance."""


@dataclass(frozen=True)
class Objetivo:
    tipo: str  # "ip" | "red" | "nombre"
    valor: Ip | Red | str

    def __str__(self) -> str:
        return str(self.valor)


# --- Análisis de un objetivo (§2.3) -------------------------------------------------------------

_ETIQUETA = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PARTE_IPV4 = r"(?:0x[0-9a-f]*|\d+)"
_FORMA_IPV4 = re.compile(
    rf"(?:{_PARTE_IPV4}(?:[-,]{_PARTE_IPV4})*|\*)(?:\.(?:{_PARTE_IPV4}(?:[-,]{_PARTE_IPV4})*|\*)){{1,3}}"
)
_HOST_PUERTO = re.compile(r"([^:\[\]]+):(\d{1,5})")
_V6_PUERTO = re.compile(r"\[([^\]]+)\](?::(\d{1,5}))?")


def _mapeada(ip: Ip) -> Ip:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _red_mapeada(red: Red) -> Red:
    if isinstance(red, ipaddress.IPv6Network) and red.prefixlen >= 96 and red.subnet_of(TRADUCCION[0]):
        base = red.network_address.ipv4_mapped
        if base is not None:
            return ipaddress.IPv4Network(f"{base}/{red.prefixlen - 96}")
    return red


def forma_ipv4_no_canonica(texto: str) -> bool:
    """``010.020.0.5``, ``0x0a.1``, ``10.1``, ``10.20-30.0.5``, ``0.5``…: lo que inet_aton o nmap aceptan."""
    t = texto.lower()
    if not _FORMA_IPV4.fullmatch(t):
        return False
    try:
        ip = ipaddress.IPv4Address(t)
    except ValueError:
        return True
    return str(ip) != t


def _es_nombre(texto: str) -> bool:
    if len(texto) > 253:
        return False
    etiquetas = texto.split(".")
    if len(etiquetas) < 2 or etiquetas[-1].isdigit():
        return False
    return all(_ETIQUETA.fullmatch(e) for e in etiquetas)


def _host_de_url(texto: str) -> str:
    inicio = texto.index("//") + 2
    resto = texto[inicio:]
    fin = min((i for i in (resto.find(c) for c in "/?#") if i >= 0), default=len(resto))
    autoridad = resto[:fin]
    if "\\" in autoridad or "%" in autoridad or autoridad.count("@") > 1:
        raise NoReconocible(f"URL ambigua: {texto!r}")
    try:
        host = urlsplit(texto if "://" in texto else "x:" + texto[texto.index("//") :]).hostname
    except ValueError:
        raise NoReconocible(f"URL inválida: {texto!r}") from None
    if not host:
        raise NoReconocible(f"URL sin host: {texto!r}")
    return host


def analizar(texto: str) -> Objetivo:
    """Normaliza un objetivo y lo clasifica (§2.3). Lanza NoReconocible."""
    t = texto.strip()
    if not t or not t.isascii() or any(c.isspace() or not c.isprintable() for c in t):
        raise NoReconocible(f"objetivo no reconocible: {texto!r}")
    if "*" in t:
        raise NoReconocible(f"objetivo no reconocible (comodín): {texto!r}")
    if "://" in t or t.startswith("//"):
        t = _host_de_url(t)
    else:
        if "%" in t:
            raise NoReconocible(f"objetivo no reconocible: {texto!r}")
        if m := _V6_PUERTO.fullmatch(t):
            t = m.group(1)
        elif (m := _HOST_PUERTO.fullmatch(t)) and t.count(":") == 1:
            t = m.group(1)
    t = t.lower()
    if t.endswith("."):
        t = t[:-1]
    if "%" in t:
        raise NoReconocible(f"objetivo no reconocible: {texto!r}")
    try:
        return Objetivo("ip", _mapeada(ipaddress.ip_address(t)))
    except ValueError:
        pass
    if "/" in t:
        try:
            return Objetivo("red", _red_mapeada(ipaddress.ip_network(t, strict=False)))
        except ValueError:
            raise NoReconocible(f"objetivo no reconocible: {texto!r}") from None
    if forma_ipv4_no_canonica(t):
        raise NoReconocible(f"objetivo no reconocible (forma de IP no canónica): {texto!r}")
    if _es_nombre(t):
        return Objetivo("nombre", t)
    raise NoReconocible(f"objetivo no reconocible: {texto!r}")


# --- Extracción (§2.4) --------------------------------------------------------------------------

_PREFIJO_OPCION = re.compile(r"^-{1,2}[A-Za-z0-9][A-Za-z0-9-]*=")
# Esquema acotado (32): sin cota, cada límite de palabra recorre el resto del token y el coste es cuadrático.
_URL_LIBRE = re.compile(r"\b[a-z][a-z0-9+.-]{0,31}://[^\s\"'<>]+", re.IGNORECASE)
# (?<![A-Za-z]/): 'Chrome/131.0.0.0' es una versión del User-Agent, no un objetivo (§6.8).
_IPV4_LIBRE = re.compile(r"(?<![A-Za-z]/)(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?(?!\d|\.\d)")
# Cuantificador posesivo (sin retroceso): lineal con cualquier entrada. El candidato se valida después.
_IPV6_LIBRE = re.compile(r"(?<![0-9A-Za-z:.])[0-9A-Fa-f:.]++(?:/\d{1,3})?(?![0-9A-Za-z:])")


def sin_prefijo_opcion(token: str) -> str:
    return _PREFIJO_OPCION.sub("", token, count=1)


def extraer_estricto(token: str) -> list[str]:
    """Objetivos de un token completo del argv: URL, IP o red. Una forma IPv4 rara lanza NoReconocible."""
    t = sin_prefijo_opcion(token)
    if "://" in t or t.startswith("//"):
        return [t]
    if forma_ipv4_no_canonica(t):
        raise NoReconocible(f"objetivo no reconocible (forma de IP no canónica): {token!r}")
    try:
        o = analizar(t)
    except NoReconocible:
        return []
    return [t] if o.tipo in ("ip", "red") else []


# Tras una URL sin ruta: comilla y '@' (también "'\"@" o "',@" al concatenar en un shell, §6.11).
_TRAS_URL_AMBIGUA = re.compile(r"""['"<>](?:['",]+|[^\s/'"<>,;]*)@""")


def extraer_libre(texto: str) -> list[str]:
    """URL, IPv4 e IPv6 (con /n) dentro de un texto libre. Una IPv4 de cuatro grupos inválida lanza."""
    salida: list[str] = []
    for m in _URL_LIBRE.finditer(texto):
        # 'http://a.com'@evil.com/': la URL se corta en la comilla, pero el host real va tras la '@' (§6.9).
        sin_ruta = not re.search(r"//[^/?#]*[/?#]", m.group(0))  # con ruta, la '@' posterior no es userinfo
        if sin_ruta and _TRAS_URL_AMBIGUA.match(texto, m.end()):
            raise NoReconocible(f"URL ambigua (host tras una comilla y '@'): {m.group(0)!r}")
        salida.append(m.group(0).rstrip(".,;)"))
    sin_urls = _URL_LIBRE.sub(" ", texto)
    for m in _IPV4_LIBRE.finditer(sin_urls):
        valor = m.group(0)
        try:
            ipaddress.ip_network(valor, strict=False)
        except ValueError:
            raise NoReconocible(f"objetivo no reconocible: {valor!r}") from None
        salida.append(valor)
    for m in _IPV6_LIBRE.finditer(sin_urls):
        valor = m.group(0).rstrip(".")
        if valor.count(":") < 2 or not any(c in "0123456789abcdefABCDEF" for c in valor):
            continue
        try:
            ipaddress.ip_network(valor, strict=False)
        except ValueError:
            continue
        salida.append(valor)
    return salida


def parece_objetivo(valor: str) -> bool:
    """Valor de un parámetro que no es objetivo que podría llegar a la red como objetivo (§2.2, paso 3)."""
    base = sin_prefijo_opcion(valor)
    pegada = re.sub(r"^-{1,2}[A-Za-z]", "", base)  # -x192.168.9.9: valor pegado a una opción corta
    trozos = dict.fromkeys([base, pegada, *(t for b in (base, pegada) for t in re.split(r"[@,;:=\s]+", b) if t)])
    return any(_parece(t) for t in trozos)


_NOMBRE_RELAJADO = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)+")


def _parece(t: str) -> bool:
    bajo = t.lower().rstrip(".")
    if bajo == "localhost" or bajo.endswith(".localhost"):
        return True
    if re.fullmatch(r"0+", bajo):  # 0 = 0.0.0.0, que en Linux llega a loopback (§6.8)
        return True
    if _NOMBRE_RELAJADO.fullmatch(bajo) and re.search(r"[a-z_-]", bajo.rsplit(".", 1)[1]):
        return True  # nombres que los programas aceptan aunque _ETIQUETA no: 'a_b.ejemplo.com', 'evil-.test'
    t = re.sub(r"%[0-9a-z_.-]+", "", t, flags=re.IGNORECASE)  # IPv6 con zona: fe80::1%2, [::1%lo]:80
    if bajo.isdigit() and (len(bajo) > 8 or int(bajo) >= LIMITE_DECIMAL):
        return True
    if re.fullmatch(r"0x[0-9a-f]+", bajo):
        return True
    if forma_ipv4_no_canonica(bajo):
        return True
    if "://" in t or t.startswith("//"):
        return True
    try:
        analizar(t)
    except NoReconocible:
        return False
    return True


def forma_normalizada(texto: str) -> str:
    """Forma de §2.3 (sin userinfo, puerto ni punto final) para las evidencias; el texto tal cual si no se reconoce."""
    try:
        return str(analizar(texto).valor)
    except NoReconocible:
        return texto


_LITERAL = re.compile(r"(?:[A-Za-z0-9_,=/@%-]|\\[.\-+=/])+")  # '+' solo escapado: suelto es un cuantificador


def es_lista_literal(patron: str) -> bool:
    """El patrón es una alternancia de literales (``-sS|-sT``), sin clases ni cuantificadores."""
    return all(_LITERAL.fullmatch(alternativa) for alternativa in patron.split("|"))


def patron_admite_objetivo(patron: str) -> bool:
    """Comprobación estática de un patrón con las sondas de §2.2."""
    return any(re.fullmatch(patron, s) for s in SONDAS)


def menciona_programa_red(texto: str) -> str | None:
    """Nombre del primer programa de PROGRAMAS_RED que aparece como palabra (§2.5)."""
    m = _PROGRAMA_RED.search(texto)
    return m.group(1).lower() if m else None


# --- El alcance (§2.1, §2.3) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Alcance:
    nombre: str
    autorizacion: str
    inicio: datetime
    fin: datetime
    incluir: tuple[str, ...]
    excluir: tuple[str, ...]
    huella: str
    ruta: Path | None
    _redes_in: tuple[Red, ...]
    _nombres_in: frozenset[str]
    _comodines_in: tuple[str, ...]
    _redes_ex: tuple[Red, ...]
    _nombres_ex: frozenset[str]
    _comodines_ex: tuple[str, ...]

    def motivo_ventana(self, ahora: datetime) -> str | None:
        if self.inicio <= ahora < self.fin:
            return None
        return f"fuera de la ventana autorizada ({self.inicio.isoformat()} … {self.fin.isoformat()})"

    def comprobar(self, texto: str) -> str | None:
        """Motivo de la denegación, o None si el objetivo está dentro del alcance."""
        try:
            o = analizar(texto)
        except NoReconocible as e:
            return str(e)
        if o.tipo == "ip":
            ip = o.valor
            assert isinstance(ip, ipaddress.IPv4Address | ipaddress.IPv6Address)
            if isinstance(ip, ipaddress.IPv6Address) and any(ip in t for t in TRADUCCION):
                return f"{texto.strip()} es una dirección de traducción IPv6"
            if any(ip in r for r in self._redes_ex if r.version == ip.version):
                return f"{texto.strip()} está excluido del alcance"
            if any(ip in r for r in self._redes_in if r.version == ip.version):
                return None
            return f"{texto.strip()} está fuera del alcance"
        if o.tipo == "red":
            red = o.valor
            assert isinstance(red, ipaddress.IPv4Network | ipaddress.IPv6Network)
            if isinstance(red, ipaddress.IPv6Network) and any(red.overlaps(t) for t in TRADUCCION):
                return f"{texto.strip()} se solapa con un prefijo de traducción IPv6"
            if any(red.overlaps(r) for r in self._redes_ex if r.version == red.version):
                return f"{texto.strip()} se solapa con una exclusión del alcance"
            if any(red.subnet_of(r) for r in self._redes_in if r.version == red.version):  # type: ignore[arg-type]
                return None
            return f"{texto.strip()} está fuera del alcance"
        nombre = str(o.valor)
        if nombre in self._nombres_ex or _cubre(self._comodines_ex, nombre):
            return f"{texto.strip()} está excluido del alcance"
        if nombre in self._nombres_in or _cubre(self._comodines_in, nombre):
            return None
        return f"{texto.strip()} está fuera del alcance"


def _cubre(comodines: tuple[str, ...], nombre: str) -> bool:
    return any(nombre.endswith("." + c) for c in comodines)


def _entradas(valor: object, clave: str, *, incluir: bool) -> tuple[list[Red], set[str], list[str], tuple[str, ...]]:
    if not isinstance(valor, list) or not all(isinstance(e, str) for e in valor):
        raise ErrorAlcance(f"'{clave}' debe ser una lista de textos.")
    if incluir and not valor:
        raise ErrorAlcance("'incluir' no puede estar vacío.")
    if len(valor) > MAX_ENTRADAS:
        raise ErrorAlcance(f"'{clave}' admite como máximo {MAX_ENTRADAS} entradas.")
    redes: list[Red] = []
    nombres: set[str] = set()
    comodines: list[str] = []
    for entrada in valor:
        e = entrada.strip()
        if e.startswith("*."):
            dominio = e[2:].lower().rstrip(".")
            if not _es_nombre(dominio):
                raise ErrorAlcance(f"{clave}: comodín inválido {entrada!r} (el dominio necesita dos etiquetas).")
            comodines.append(dominio)
            continue
        if "/" in e:
            try:
                red = _red_mapeada(ipaddress.ip_network(e, strict=True))
            except ValueError as ex:
                raise ErrorAlcance(f"{clave}: red inválida {entrada!r} ({ex}).") from None
        else:
            try:
                o = analizar(e)
            except NoReconocible:
                raise ErrorAlcance(
                    f"{clave}: entrada inválida {entrada!r} (IP, red CIDR, nombre con dominio o *.dominio;"
                    " para un host de una sola etiqueta usa su IP)."
                ) from None
            if o.tipo == "nombre":
                nombres.add(str(o.valor))
                continue
            if o.tipo != "ip":
                raise ErrorAlcance(f"{clave}: entrada inválida {entrada!r}.")
            red = ipaddress.ip_network(o.valor)
        if incluir:
            minimo = PREFIJO_MIN_V4 if red.version == 4 else PREFIJO_MIN_V6
            if red.prefixlen < minimo:
                raise ErrorAlcance(f"incluir: {entrada!r} es demasiado amplia (mínimo /{minimo}).")
            if isinstance(red, ipaddress.IPv6Network) and any(red.overlaps(t) for t in TRADUCCION):
                raise ErrorAlcance(f"incluir: {entrada!r} se solapa con un prefijo de traducción IPv6.")
        redes.append(red)
    return redes, nombres, comodines, tuple(valor)


def alcance_desde_tabla(tabla: dict[str, Any], *, huella: str = "0" * 64, ruta: Path | None = None) -> Alcance:
    desconocidas = set(tabla) - _CLAVES
    if desconocidas:
        raise ErrorAlcance(f"claves desconocidas {sorted(desconocidas)}.")
    for clave in _CLAVES - {"excluir"}:
        if clave not in tabla:
            raise ErrorAlcance(f"falta '{clave}'.")
    nombre = tabla["nombre"]
    if not isinstance(nombre, str) or not NOMBRE_ALCANCE.fullmatch(nombre):
        raise ErrorAlcance("'nombre' debe usar minúsculas, cifras y '-' (máx. 40).")
    autorizacion = tabla["autorizacion"]
    if not isinstance(autorizacion, str) or not autorizacion.strip() or len(autorizacion) > MAX_AUTORIZACION:
        raise ErrorAlcance(f"'autorizacion' debe ser un texto no vacío de {MAX_AUTORIZACION} caracteres como máximo.")
    inicio, fin = tabla["inicio"], tabla["fin"]
    for clave, valor in (("inicio", inicio), ("fin", fin)):
        if not isinstance(valor, datetime) or valor.tzinfo is None or valor.utcoffset() is None:
            raise ErrorAlcance(
                f"'{clave}' debe ser una fecha y hora con zona horaria (p. ej. 2026-12-18T09:00:00-05:00)."
            )
    if fin <= inicio:
        raise ErrorAlcance("'fin' debe ser posterior a 'inicio'.")
    if fin - inicio > MAX_DURACION:
        raise ErrorAlcance("la ventana no puede durar más de 90 días.")
    redes_in, nombres_in, comodines_in, incluir = _entradas(tabla["incluir"], "incluir", incluir=True)
    redes_ex, nombres_ex, comodines_ex, excluir = _entradas(tabla.get("excluir", []), "excluir", incluir=False)
    return Alcance(
        nombre=nombre,
        autorizacion=autorizacion,
        inicio=inicio,
        fin=fin,
        incluir=incluir,
        excluir=excluir,
        huella=huella,
        ruta=ruta,
        _redes_in=tuple(redes_in),
        _nombres_in=frozenset(nombres_in),
        _comodines_in=tuple(comodines_in),
        _redes_ex=tuple(redes_ex),
        _nombres_ex=frozenset(nombres_ex),
        _comodines_ex=tuple(comodines_ex),
    )


def _dentro(raiz: Path, ruta: Path) -> bool:
    try:
        ruta.relative_to(raiz)
        return True
    except ValueError:
        return False


def cargar_alcance(ruta: Path, raiz: Path, datos: Path | None = None) -> Alcance:
    """Lee el archivo de alcance una sola vez (§2.1). Lanza ErrorAlcance."""
    from panzuda.sesiones import dir_datos

    raiz = raiz.resolve()
    datos = (datos or dir_datos()).resolve()
    if _dentro(raiz, datos):
        raise ErrorAlcance(
            "la carpeta de datos de panzuda está dentro del proyecto, y las evidencias quedarían al alcance de "
            "escribir_archivo; lanza panzuda desde la carpeta del proyecto."
        )
    fuera = "guárdalo fuera del proyecto: el modelo puede escribir en él."
    try:
        resuelta = ruta.expanduser().resolve(strict=True)
    except OSError as e:
        raise ErrorAlcance(f"no se puede leer {ruta}: {e.strerror or e}") from None
    if _dentro(raiz, resuelta):
        raise ErrorAlcance(f"{ruta} está dentro del proyecto; {fuera}")
    try:
        if not stat.S_ISREG(os.stat(resuelta).st_mode):
            raise ErrorAlcance(f"{ruta} no es un archivo normal.")
        # O_NONBLOCK: si entre el stat y el open aparece un FIFO, no se queda bloqueado.
        fd = os.open(resuelta, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        raise ErrorAlcance(f"no se puede leer {ruta}: {e.strerror or e}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ErrorAlcance(f"{ruta} no es un archivo normal.")
        otra = ruta.expanduser().resolve()
        if _dentro(raiz, otra):
            raise ErrorAlcance(f"{ruta} está dentro del proyecto; {fuera}")
        try:
            st2 = os.stat(otra)
        except OSError:
            raise ErrorAlcance(f"{ruta} cambió mientras se leía.") from None
        if (st.st_dev, st.st_ino) != (st2.st_dev, st2.st_ino):
            raise ErrorAlcance(f"{ruta} cambió mientras se leía.")
        if st.st_nlink > 1:
            raise ErrorAlcance(f"{ruta} tiene más de un enlace duro; usa una copia propia del archivo.")
        if st.st_size > MAX_ARCHIVO:
            raise ErrorAlcance(f"{ruta} pasa de 256 KB.")
        try:
            crudo = f.read(MAX_ARCHIVO + 1)
        except OSError as e:
            raise ErrorAlcance(f"no se puede leer {ruta}: {e.strerror or e}") from None
    if len(crudo) > MAX_ARCHIVO:
        raise ErrorAlcance(f"{ruta} pasa de 256 KB.")
    try:
        tabla = tomllib.loads(crudo.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ErrorAlcance(f"{ruta}: TOML inválido ({e}).") from None
    try:
        return alcance_desde_tabla(tabla, huella=hashlib.sha256(crudo).hexdigest(), ruta=resuelta)
    except ErrorAlcance as e:
        raise ErrorAlcance(f"{ruta}: {e}") from None


class RegistroHuellas:
    """Última huella y nombre aceptados por ruta resuelta (§2.1): detecta cambios entre cargas."""

    def __init__(self, ruta: Path) -> None:
        self.ruta = ruta
        self.aviso: str | None = None

    def _leer(self) -> dict[str, dict[str, str]] | None:
        """El registro, {} si no existe, o None si existe y no se puede leer (§6.4 m5)."""
        try:
            crudo = self.ruta.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            return None
        try:
            datos = json.loads(crudo.decode("utf-8"))
        except ValueError:  # incluye UnicodeDecodeError
            return None
        return datos if isinstance(datos, dict) else None

    def estado(self, alcance: Alcance) -> str:
        registro = self._leer()
        if registro is None:
            # Un registro roto no puede convertir un alcance modificado en una "primera carga" silenciosa.
            self.aviso = f"el registro de huellas {self.ruta} está ilegible: se trata como un alcance cambiado."
            return "cambiada"
        self.aviso = None
        if str(alcance.ruta) not in registro:
            if registro.get("_reconstruido"):
                # Tras un registro roto no se sabe si este alcance ya se había aceptado (§6.5, mi3).
                self.aviso = (
                    "el registro de huellas se reconstruyó tras estar ilegible: se trata como un alcance cambiado."
                )
                return "cambiada"
            return "primera"
        previo = registro[str(alcance.ruta)]
        if not isinstance(previo, dict):
            return "cambiada"
        if previo.get("huella") == alcance.huella and previo.get("nombre") == alcance.nombre:
            return "igual"
        return "cambiada"

    def aceptar(self, alcance: Alcance) -> None:
        datos = self._leer()
        if datos is None:
            # Se aparta el registro roto (para revisarlo) y el nuevo queda marcado como reconstruido.
            sello = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            try:
                os.replace(self.ruta, self.ruta.with_name(f"{self.ruta.name}.roto-{sello}"))
            except OSError:
                pass
            datos = {"_reconstruido": True}
        datos[str(alcance.ruta)] = {"huella": alcance.huella, "nombre": alcance.nombre}
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = self.ruta.with_suffix(".tmp")
        temporal.unlink(missing_ok=True)
        fd = os.open(temporal, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(datos, ensure_ascii=False, indent=1).encode("utf-8"))
        os.replace(temporal, self.ruta)
        self.aviso = None


def ruta_huellas() -> Path:
    from panzuda.sesiones import dir_datos

    return dir_datos() / "alcances.json"


Reloj = Callable[[], datetime]
