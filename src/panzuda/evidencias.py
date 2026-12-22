"""Registro de evidencias de las herramientas de red (spec F8 §2.7) y hallazgos (spec F8.1 §2.4).

Una línea JSON por decisión (``autorizada`` o ``denegada_*``), otra por resultado y una por hallazgo, encadenadas con
SHA-256. Un archivo nuevo por proceso y por carga de alcance, fuera del proyecto.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from panzuda.alcance import Alcance

CEROS = "0" * 64
MAX_ARGUMENTOS = 16 * 1024
TIPOS_DENEGADA = frozenset(
    {"denegada_alcance", "denegada_programa_red", "denegada_politica", "denegada_confirmacion", "denegada_hook"}
)
SEVERIDADES = ("critica", "alta", "media", "baja", "informativa")
_ANADIR = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
_FLAGS = os.O_CREAT | os.O_EXCL | _ANADIR


def serializar(registro: dict[str, Any]) -> bytes:
    return json.dumps(registro, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8",
        "backslashreplace",  # un surrogate suelto no puede dejar la llamada sin línea (§6.8)
    )


def _hash(linea: bytes) -> str:
    return hashlib.sha256(linea).hexdigest()


def _escribir_todo(fd: int, datos: bytes) -> None:
    vista = memoryview(datos)
    while vista:
        n = os.write(fd, vista)
        vista = vista[n:]


def _crear(ruta: Path) -> int:
    return os.open(ruta, _FLAGS, 0o600)


def _redactar_valor(valor: Any, redactar: Callable[[str], str]) -> Any:
    if isinstance(valor, str):
        return redactar(valor)
    if isinstance(valor, list):
        return [_redactar_valor(v, redactar) for v in valor]
    if isinstance(valor, dict):
        return {redactar(str(k)): _redactar_valor(v, redactar) for k, v in valor.items()}
    return valor


def _directorio_privado(ruta: Path) -> None:
    ruta.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(ruta, 0o700)


class Evidencias:
    """Escritor de la cadena de un proceso y una carga de alcance. Todo se crea en la primera escritura."""

    def __init__(self, base: Path, alcance: Alcance, redactar: Callable[[str], str]) -> None:
        self.base = base
        self.alcance = alcance
        self.redactar = redactar
        self.ruta = self._nombre()
        self._creado = False
        self._n = 0
        self._ultimo = CEROS
        self._abiertas: set[int] = set()
        # F8.1 §2.2: llamadas que se pueden citar en un hallazgo.
        self._llamadas: dict[int, tuple[str, list[str]]] = {}
        self._completadas: set[int] = set()

    def _nombre(self) -> Path:
        marca = f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{os.getpid()}-{secrets.token_hex(3)}"
        return self.base / self.alcance.nombre / f"{marca}.jsonl"

    @property
    def dir_salidas(self) -> Path:
        return self.ruta.with_suffix("")

    def _abrir(self) -> int:
        """Descriptor para añadir una línea; la primera vez crea el archivo con O_EXCL (§2.7)."""
        if self._creado:
            return os.open(self.ruta, _ANADIR)
        _directorio_privado(self.base)
        _directorio_privado(self.ruta.parent)
        for intento in range(4):
            try:
                fd = _crear(self.ruta)
                self._creado = True
                return fd
            except FileExistsError:
                if intento == 3:
                    raise
                self.ruta = self._nombre()
        raise AssertionError("inalcanzable")

    def _escribir(self, registro: dict[str, Any]) -> int:
        n = self._n + 1
        registro = {**registro, "n": n, "ts": _ahora(), "previo": self._ultimo}
        linea = serializar(registro)
        fd = self._abrir()
        try:
            _escribir_todo(fd, linea + b"\n")
        finally:
            os.close(fd)
        self._n, self._ultimo = n, _hash(linea)
        return n

    def _identificacion(self, herramienta: str, argumentos: dict[str, Any], objetivos: list[str]) -> dict[str, Any]:
        args = _redactar_valor(argumentos, self.redactar)
        cuerpo = json.dumps(args, ensure_ascii=False, sort_keys=True)
        datos: dict[str, Any] = {
            "alcance": self.alcance.nombre,
            "huella_alcance": self.alcance.huella,
            "herramienta": herramienta,
            "objetivos": [self.redactar(o) for o in objetivos],
        }
        if len(cuerpo.encode("utf-8", "backslashreplace")) > MAX_ARGUMENTOS:
            recorte = cuerpo.encode("utf-8", "backslashreplace")[:MAX_ARGUMENTOS]
            datos["argumentos_recortados"] = recorte.decode("utf-8", "ignore")
        else:
            datos["argumentos"] = args
        return datos

    def autorizada(self, herramienta: str, argumentos: dict[str, Any], objetivos: list[str]) -> int:
        datos = self._identificacion(herramienta, argumentos, objetivos)
        n = self._escribir({"tipo": "autorizada", **datos})
        self._abiertas.add(n)
        self._llamadas[n] = (herramienta, list(datos["objetivos"]))
        return n

    def llamada(self, n: int) -> tuple[str, list[str]] | None:
        """Herramienta y objetivos (redactados) de la autorizada ``n`` si terminó sin cancelarse (F8.1 §2.2)."""
        if n not in self._completadas:
            return None
        return self._llamadas.get(n)

    def hallazgo(
        self,
        *,
        titulo: str,
        severidad: str,
        objetivo: str,
        objetivo_pedido: str,
        descripcion: str,
        evidencias: list[int],
        recomendacion: str | None = None,
    ) -> int:
        """Línea ``hallazgo`` (F8.1 §2.4). Las comprobaciones de las citas las hace registrar_hallazgo."""
        if severidad not in SEVERIDADES:
            raise ValueError(f"severidad desconocida: {severidad}")
        registro: dict[str, Any] = {
            "tipo": "hallazgo",
            "alcance": self.alcance.nombre,
            "huella_alcance": self.alcance.huella,
            "titulo": self.redactar(titulo),
            "severidad": severidad,
            "objetivo": self.redactar(objetivo),
            "objetivo_pedido": self.redactar(objetivo_pedido),
            "descripcion": self.redactar(descripcion),
            "evidencias": sorted(evidencias),
        }
        if recomendacion is not None:
            registro["recomendacion"] = self.redactar(recomendacion)
        return self._escribir(registro)

    def denegada(
        self, tipo: str, herramienta: str, argumentos: dict[str, Any], objetivos: list[str], motivo: str
    ) -> int:
        if tipo not in TIPOS_DENEGADA:
            raise ValueError(f"tipo de denegación desconocido: {tipo}")
        datos = self._identificacion(herramienta, argumentos, objetivos)
        return self._escribir({"tipo": tipo, "motivo": self.redactar(motivo), **datos})

    def resultado(self, de: int, *, ok: bool, cancelada: bool, duracion_s: float, salida: str | None) -> int:
        registro: dict[str, Any] = {
            "tipo": "resultado",
            "de": de,
            "ok": ok,
            "cancelada": cancelada,
            "duracion_s": round(duracion_s, 3),
        }
        if salida is not None:
            n = self._n + 1
            nombre = f"salida-{n:04d}.txt"
            datos = self.redactar(salida).encode("utf-8", "backslashreplace")
            if not self._creado:
                os.close(self._abrir())
            _directorio_privado(self.dir_salidas)
            fd = _crear(self.dir_salidas / nombre)
            try:
                _escribir_todo(fd, datos)
            finally:
                os.close(fd)
            registro["salida"] = {"archivo": nombre, "sha256": _hash(datos), "bytes": len(datos)}
        n = self._escribir(registro)
        self._abiertas.discard(de)
        if not cancelada:
            self._completadas.add(de)
        return n

    def comprobar(self) -> list[str]:
        """verificar() más el ancla en memoria y las autorizadas sin resultado (§2.7)."""
        if self._n == 0:
            return []
        errores = verificar(self.ruta)
        try:
            lineas = [x for x in self.ruta.read_bytes().split(b"\n") if x]
        except OSError as e:
            return [*errores, f"no se puede leer {self.ruta}: {e.strerror or e}"]
        if len(lineas) < self._n or _hash(lineas[self._n - 1]) != self._ultimo:
            errores.append("el final del registro fue truncado o reescrito (no coincide con el ancla en memoria)")
        elif len(lineas) > self._n:
            errores.append("hay líneas que panzuda no escribió al final del registro")
        errores += [f"línea {n}: autorizada sin resultado" for n in sorted(self._abiertas)]
        return errores


def objetivo_cubierto(objetivo: str, objetivos: list[str]) -> bool:
    """El objetivo es uno de ``objetivos`` o una IP dentro de una red CIDR de ellos (F8.1 §2.3, regla 4)."""
    if objetivo in objetivos:
        return True
    try:
        ip = ipaddress.ip_address(objetivo)
    except ValueError:
        return False
    for o in objetivos:
        if "/" not in o:
            continue
        try:
            red = ipaddress.ip_network(o, strict=False)
        except ValueError:
            continue
        if red.version == ip.version and ip in red:
            return True
    return False


def _ahora() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def verificar(ruta: Path) -> list[str]:
    """Errores de la cadena: JSON, ``n`` consecutiva, ``previo``, ``de`` y salidas (§2.7)."""
    errores: list[str] = []
    try:
        crudo = ruta.read_bytes()
    except OSError as e:
        return [f"no se puede leer {ruta}: {e.strerror or e}"]
    previo = CEROS
    autorizadas: set[int] = set()
    con_resultado: set[int] = set()
    objetivos_de: dict[int, list[str]] = {}
    terminadas: set[int] = set()  # con resultado y sin cancelar: las que un hallazgo puede citar (F8.1 §2.2)
    salidas = ruta.with_suffix("")
    for i, linea in enumerate((x for x in crudo.split(b"\n") if x), start=1):
        try:
            d = json.loads(linea)
        except ValueError:
            errores.append(f"línea {i}: no es JSON")
            previo = _hash(linea)
            continue
        if not isinstance(d, dict):
            errores.append(f"línea {i}: no es un objeto")
            previo = _hash(linea)
            continue
        if d.get("n") != i:
            errores.append(f"línea {i}: n={d.get('n')!r} no es consecutiva")
        if d.get("previo") != previo:
            errores.append(f"línea {i}: 'previo' no coincide con la línea anterior")
        previo = _hash(linea)
        tipo = d.get("tipo")
        if tipo == "autorizada":
            autorizadas.add(i)
            objs = d.get("objetivos")
            objetivos_de[i] = [o for o in objs if isinstance(o, str)] if isinstance(objs, list) else []
        elif tipo == "resultado":
            de = d.get("de")
            if not isinstance(de, int) or isinstance(de, bool) or de not in autorizadas:
                errores.append(f"línea {i}: 'de' no apunta a una autorizada anterior")
            elif de in con_resultado:
                errores.append(f"línea {i}: segundo resultado para la línea {de}")
            else:
                con_resultado.add(de)
                if d.get("cancelada") is not True:
                    terminadas.add(de)
            errores += _verificar_salida(i, d.get("salida"), salidas)
        elif tipo == "hallazgo":
            errores += _verificar_hallazgo(i, d, terminadas, objetivos_de)
    return errores


def _verificar_hallazgo(
    i: int, d: dict[str, Any], terminadas: set[int], objetivos_de: dict[int, list[str]]
) -> list[str]:
    """F8.1 §2.5: severidad, textos, evidencias terminadas anteriores y objetivo cubierto."""
    errores: list[str] = []
    if d.get("severidad") not in SEVERIDADES:
        errores.append(f"línea {i}: severidad de hallazgo inválida")
    for campo in ("titulo", "objetivo", "descripcion"):
        valor = d.get(campo)
        if not isinstance(valor, str) or not valor.strip():
            errores.append(f"línea {i}: el hallazgo no tiene '{campo}'")
    citas = d.get("evidencias")
    if not isinstance(citas, list) or not citas:
        return [*errores, f"línea {i}: el hallazgo no cita evidencias"]
    objetivos: list[str] = []
    citas_validas = True
    for n in citas:
        if not isinstance(n, int) or isinstance(n, bool) or n not in terminadas:
            citas_validas = False
            errores.append(f"línea {i}: el hallazgo cita la evidencia {n!r}, que no es una llamada terminada anterior")
        else:
            objetivos += objetivos_de.get(n, [])
    objetivo = d.get("objetivo")
    # Con citas válidas, el objetivo debe estar cubierto; sin objetivos en ellas, no lo está.
    if citas_validas and isinstance(objetivo, str) and not objetivo_cubierto(objetivo, objetivos):
        errores.append(f"línea {i}: el objetivo del hallazgo no aparece en sus evidencias")
    return errores


def _verificar_salida(i: int, salida: object, directorio: Path) -> list[str]:
    if salida is None:
        return []
    if not isinstance(salida, dict) or not isinstance(salida.get("archivo"), str):
        return [f"línea {i}: 'salida' mal formada"]
    nombre = salida["archivo"]
    if "/" in nombre or "\\" in nombre or nombre.startswith("."):
        return [f"línea {i}: nombre de salida inválido"]
    try:
        datos = (directorio / nombre).read_bytes()
    except OSError:
        return [f"línea {i}: falta la salida {nombre}"]
    if len(datos) != salida.get("bytes") or _hash(datos) != salida.get("sha256"):
        return [f"línea {i}: la salida {nombre} no coincide con su hash"]
    return []
