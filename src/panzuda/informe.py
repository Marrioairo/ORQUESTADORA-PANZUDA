"""Hallazgos e informe en Markdown a partir de las cadenas de evidencias de un alcance (spec F8.1 §2.6–§2.8)."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from panzuda.alcance import Alcance
from panzuda.evidencias import SEVERIDADES, _escribir_todo, verificar

MAX_CADENAS = 200
MAX_BYTES = 64 * 1024 * 1024
MAX_ERRORES = 10
NOMBRES_SEVERIDAD = {
    "critica": "Crítica",
    "alta": "Alta",
    "media": "Media",
    "baja": "Baja",
    "informativa": "Informativa",
}
_ESCRIBIR = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
LIMITES = (
    "Los hallazgos los redacta el modelo a partir de las evidencias citadas: revisa cada uno antes de darlo por "
    "bueno. La cadena de hashes detecta cambios sueltos en un registro, no una reescritura completa; y una cadena "
    "de otra sesión no tiene ancla, así que un archivo fabricado entero aparece como verificado. El alcance "
    "controla las herramientas de panzuda, no la red."
)


@dataclass
class Cadena:
    ruta: Path
    registros: list[dict[str, Any]] = field(default_factory=list)
    errores: list[str] = field(default_factory=list)
    huellas: set[str] = field(default_factory=set)


@dataclass
class Lectura:
    cadenas: list[Cadena]
    omitidas: int = 0


@dataclass
class Hallazgo:
    registro: dict[str, Any]
    cadena: Cadena


# --- Lectura (§2.6) ---------------------------------------------------------------------------


def leer_cadenas(directorio: Path, max_cadenas: int = MAX_CADENAS, max_bytes: int = MAX_BYTES) -> Lectura:
    """Las cadenas ``*.jsonl`` del alcance, de la más antigua a la más reciente; las más antiguas que pasen
    de los límites se omiten."""
    try:
        rutas = sorted(directorio.glob("*.jsonl"))
    except OSError:
        rutas = []
    elegidas: list[Path] = []
    total = 0
    for ruta in reversed(rutas):
        try:
            tam = ruta.stat().st_size if ruta.is_file() else 0
        except OSError:
            tam = 0
        if len(elegidas) >= max_cadenas or total + tam > max_bytes:
            break
        total += tam
        elegidas.append(ruta)
    elegidas.reverse()
    return Lectura([_leer(r) for r in elegidas], len(rutas) - len(elegidas))


def _leer(ruta: Path) -> Cadena:
    cadena = Cadena(ruta)
    try:
        # O_NONBLOCK y fstat: una FIFO o un dispositivo con nombre .jsonl no bloquea ni agota la memoria.
        fd = os.open(ruta, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError as e:
        cadena.errores.append(f"no se puede leer: {e.strerror or e}")
        return cadena
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            cadena.errores.append("no es un archivo normal")
            return cadena
        with os.fdopen(fd, "rb") as f:
            fd = -1
            crudo = f.read()
    except OSError as e:
        cadena.errores.append(f"no se puede leer: {e.strerror or e}")
        return cadena
    finally:
        if fd >= 0:
            os.close(fd)
    for linea in crudo.split(b"\n"):
        if not linea:
            continue
        try:
            d = json.loads(linea)
        except ValueError:
            continue
        if isinstance(d, dict):
            cadena.registros.append(d)
            if isinstance(d.get("huella_alcance"), str):
                cadena.huellas.add(d["huella_alcance"])
    cadena.errores = verificar(ruta)
    return cadena


def _orden_severidad(registro: dict[str, Any]) -> int:
    sev = registro.get("severidad")
    return SEVERIDADES.index(sev) if sev in SEVERIDADES else len(SEVERIDADES)


def hallazgos(cadenas: list[Cadena]) -> list[Hallazgo]:
    """Los hallazgos de todas las cadenas, por severidad (de crítica a informativa) y después por fecha."""
    todos = [Hallazgo(r, c) for c in cadenas for r in c.registros if r.get("tipo") == "hallazgo"]
    return sorted(todos, key=lambda h: (_orden_severidad(h.registro), str(h.registro.get("ts", ""))))


def origen(h: Hallazgo) -> str:
    return f"{h.cadena.ruta.name}:{h.registro.get('n')}"


# --- Saneado (§2.8) ---------------------------------------------------------------------------


def limpiar(texto: object) -> str:
    """Sin caracteres de control (salvo \\n y \\t) ni de formato (bidi, anchura cero)."""
    return "".join(
        c for c in str(texto) if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn")
    )


_SIGNOS_MD = re.compile(r"([\\`*_\[\]()#|!~])")


def md_linea(texto: object) -> str:
    """Texto en línea seguro: sin HTML, sin enlaces (tampoco automáticos) y sin romper tablas."""
    t = limpiar(texto).replace("\n", " ").replace("\t", " ")
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = _SIGNOS_MD.sub(r"\\\1", t)
    # Enlaces automáticos de GFM: después de quitar los Cf, para que el U+2060 quede.
    t = re.sub(r":(?=//)", ":\u2060", t)
    t = re.sub(r"(?i)(www)(?=\.)", "\\1\u2060", t)
    t = t.replace("@", "\u2060@")
    t = re.sub(r"(?i)(mailto|xmpp)(?=:)", "\\1\u2060", t)
    return t


def md_bloque(texto: object) -> str:
    """Bloque de código cercado con una valla más larga que cualquier racha de acentos graves del texto."""
    t = limpiar(texto)
    racha = max((len(m) for m in re.findall(r"`+", t)), default=0)
    valla = "`" * max(3, racha + 1)
    return f"{valla}\n{t}\n{valla}"


# --- Informe (§2.8) ---------------------------------------------------------------------------


@dataclass
class _Indice:
    """Autorizadas por ``n`` y resultados por ``de`` de una cadena: el informe es lineal (§6.2)."""

    autorizadas: dict[int, dict[str, Any]]
    resultados: dict[int, dict[str, Any]]


def _indice(cadena: Cadena) -> _Indice:
    autorizadas: dict[int, dict[str, Any]] = {}
    resultados: dict[int, dict[str, Any]] = {}
    for r in cadena.registros:
        if r.get("tipo") == "autorizada" and type(r.get("n")) is int:
            autorizadas.setdefault(r["n"], r)
        elif r.get("tipo") == "resultado" and type(r.get("de")) is int:
            resultados.setdefault(r["de"], r)
    return _Indice(autorizadas, resultados)


def _evidencia(indice: _Indice, n: object) -> str:
    autorizada = indice.autorizadas.get(n) if type(n) is int else None
    if autorizada is None:
        return f"Línea {md_linea(n)}: no encontrada"
    resultado = indice.resultados.get(n)
    objetivos = autorizada.get("objetivos")
    objetivos = ", ".join(str(o) for o in objetivos) if isinstance(objetivos, list) else ""
    partes = [f"Línea {md_linea(n)}", md_linea(autorizada.get("herramienta", "")), md_linea(objetivos)]
    if resultado is None:
        partes.append("sin resultado")
    else:
        partes.append("cancelada" if resultado.get("cancelada") else ("ok" if resultado.get("ok") else "error"))
        salida = resultado.get("salida")
        if isinstance(salida, dict):
            partes.append(
                f"salida {md_linea(salida.get('archivo', ''))} (SHA-256 {md_linea(salida.get('sha256', ''))})"
            )
    return " · ".join(partes)


def _avisos(h: Hallazgo, huella: str) -> list[str]:
    avisos = []
    if h.cadena.errores:
        avisos.append("cadena con errores")
    if h.registro.get("huella_alcance") != huella:
        avisos.append("otra versión del alcance")
    return avisos


def generar_informe(
    alcance: Alcance, lectura: Lectura, ahora: datetime, redactar: Callable[[str], str] = lambda t: t
) -> str:
    lista = hallazgos(lectura.cadenas)
    indices: dict[int, _Indice] = {}
    out: list[str] = [f"# Informe de seguridad: {md_linea(alcance.nombre)}", ""]
    out += [
        f"- Generado: {md_linea(ahora.isoformat(timespec='seconds'))}",
        f"- Autorización: {md_linea(redactar(alcance.autorizacion))}",
        f"- Ventana: {md_linea(alcance.inicio.isoformat())} … {md_linea(alcance.fin.isoformat())}",
        f"- Incluir: {md_linea(', '.join(alcance.incluir) or '(nada)')}",
        f"- Excluir: {md_linea(', '.join(alcance.excluir) or '(nada)')}",
        f"- Archivo del alcance: {md_linea(alcance.ruta or '(sin archivo)')}",
        f"- Huella: {md_linea(alcance.huella)}",
    ]
    if lectura.omitidas:
        out.append(f"- Aviso: se omitieron {lectura.omitidas} registros antiguos por los límites de lectura.")
    out += ["", "## Resumen", "", "| Severidad | Hallazgos |", "|---|---|"]
    cuenta = Counter(str(h.registro.get("severidad")) for h in lista)
    for sev in SEVERIDADES:
        out.append(f"| {NOMBRES_SEVERIDAD[sev]} | {cuenta.get(sev, 0)} |")
    out += [f"| Total | {len(lista)} |", "", "## Hallazgos", ""]
    if not lista:
        out.append("Sin hallazgos registrados.")
    else:
        out += ["| ID | Severidad | Título | Objetivo | Origen |", "|---|---|---|---|---|"]
        for k, h in enumerate(lista, start=1):
            r = h.registro
            sev = NOMBRES_SEVERIDAD.get(str(r.get("severidad")), md_linea(r.get("severidad")))
            aviso = "".join(f" ⚠ {a}" for a in _avisos(h, alcance.huella))
            out.append(
                f"| H-{k} | {sev} | {md_linea(r.get('titulo', ''))} | {md_linea(r.get('objetivo', ''))} | "
                f"{md_linea(origen(h))}{aviso} |"
            )
    for k, h in enumerate(lista, start=1):
        r = h.registro
        out += ["", f"## H-{k} · {md_linea(r.get('titulo', ''))}", ""]
        out += [
            f"- Severidad: {NOMBRES_SEVERIDAD.get(str(r.get('severidad')), md_linea(r.get('severidad')))}",
            f"- Objetivo: {md_linea(r.get('objetivo', ''))}",
            f"- Fecha: {md_linea(r.get('ts', ''))}",
            f"- Origen: {md_linea(origen(h))}",
        ]
        out += [f"- ⚠ Aviso: {a}" for a in _avisos(h, alcance.huella)]
        out += ["", "**Descripción**", "", md_bloque(r.get("descripcion", ""))]
        if "recomendacion" in r:
            out += ["", "**Recomendación**", "", md_bloque(r.get("recomendacion", ""))]
        out += ["", "**Evidencias**", ""]
        citas = r.get("evidencias")
        indice = indices.setdefault(id(h.cadena), _indice(h.cadena))
        out += [f"- {_evidencia(indice, n)}" for n in (citas if isinstance(citas, list) else [])]
    out += ["", "## Actividad", "", "| Herramienta | Autorizadas | Denegadas |", "|---|---|---|"]
    autorizadas: Counter[str] = Counter()
    denegadas: Counter[str] = Counter()
    for c in lectura.cadenas:
        for reg in c.registros:
            tipo = str(reg.get("tipo", ""))
            if tipo == "autorizada":
                autorizadas[str(reg.get("herramienta", ""))] += 1
            elif tipo.startswith("denegada_"):
                denegadas[str(reg.get("herramienta", ""))] += 1
    for nombre in sorted(set(autorizadas) | set(denegadas)):
        out.append(f"| {md_linea(nombre)} | {autorizadas[nombre]} | {denegadas[nombre]} |")
    out += ["", "## Integridad", ""]
    if not lectura.cadenas:
        out.append("Sin registros de evidencias.")
    for c in lectura.cadenas:
        huellas = ", ".join(sorted(c.huellas)) or "(ninguna)"
        otra = " (otra versión del alcance)" if c.huellas - {alcance.huella} else ""
        estado = "verificada" if not c.errores else f"{len(c.errores)} errores"
        out.append(
            f"- {md_linea(c.ruta.name)} · {len(c.registros)} líneas · huella {md_linea(huellas)}{otra} · {estado}"
        )
        out += [f"  - {md_linea(e)}" for e in c.errores[:MAX_ERRORES]]
        if len(c.errores) > MAX_ERRORES:
            out.append(f"  - (y {len(c.errores) - MAX_ERRORES} más)")
    out += ["", "## Límites", "", LIMITES, ""]
    return "\n".join(out)


def escribir_informe(ruta: Path, texto: str) -> None:
    """Crea el archivo (nunca sobrescribe) con permisos 0600; si falla a medias, lo borra (§2.8)."""
    fd = os.open(ruta, _ESCRIBIR, 0o600)
    try:
        _escribir_todo(fd, texto.encode("utf-8", "backslashreplace"))
    except BaseException:
        os.close(fd)
        ruta.unlink(missing_ok=True)
        raise
    os.close(fd)
