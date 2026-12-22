"""Reglas de seguridad de red y redacción de secretos (spec §3.3, RNF-01)."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

REDACTADO = "<REDACTADO>"
_LONGITUD_MINIMA_SECRETO = 6
# "Authorization: <valor>" siempre; "Bearer <token>" suelto solo si el token parece un secreto
# (8+ caracteres con al menos un dígito), para no estropear texto como "Bearer authentication".
_PATRON_BEARER = re.compile(
    r"(?i)(authorization\s*:\s*)(bearer\s+)?\S+|(bearer\s+)(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,}"
)


def es_loopback(host: str | None) -> bool:
    """True si el host es literalmente ``localhost`` o una IP de loopback.

    Los nombres DNS que resuelven a loopback (p. ej. ``127.0.0.1.nip.io``) NO cuentan.
    """
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_de(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def is_secure_endpoint(url: str) -> bool:
    """Indica si a ``url`` se le puede enviar una API key: HTTPS, o HTTP a loopback."""
    try:
        partes = urlsplit(url)
        host = partes.hostname
    except ValueError:
        return False
    if not host:
        return False
    esquema = partes.scheme.lower()
    if esquema == "https":
        return True
    return esquema == "http" and es_loopback(host)


class Redactor:
    """Sustituye los valores de secretos conocidos y las cabeceras Authorization."""

    def __init__(self) -> None:
        self._secretos: set[str] = set()

    def registrar(self, secreto: str | None) -> None:
        if secreto and len(secreto) >= _LONGITUD_MINIMA_SECRETO:
            self._secretos.add(secreto)

    def contiene_secreto(self, texto: str) -> bool:
        """Solo secretos registrados: el patrón de cabeceras no cuenta (F12.1 §2.3)."""
        return any(s in texto for s in self._secretos)

    def __call__(self, texto: str) -> str:
        if not texto:
            return texto
        # Los más largos primero, por si un secreto contiene a otro.
        for secreto in sorted(self._secretos, key=len, reverse=True):
            if secreto in texto:
                texto = texto.replace(secreto, REDACTADO)
        return _PATRON_BEARER.sub(_sustituir_bearer, texto)


def _sustituir_bearer(m: re.Match[str]) -> str:
    if m.group(1) is not None:
        return f"{m.group(1)}{m.group(2) or ''}{REDACTADO}"
    return f"{m.group(3)}{REDACTADO}"
