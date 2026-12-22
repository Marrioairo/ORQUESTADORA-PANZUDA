"""Registro de cambios de editar y escribir_archivo, y /deshacer (F10 §2.1, §2.2)."""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from panzuda.herramientas.rutas import Confinamiento, FueraDelDirectorio

MAX_TURNOS = 50
MAX_BYTES = 100 * 1024 * 1024
MAX_REFIJAR = 20 * 1024 * 1024  # archivo más grande que se relee tras un hook


def huella(datos: bytes) -> str:
    return hashlib.sha256(datos).hexdigest()


@dataclass
class CambioArchivo:
    rel: str  # ruta relativa a la raíz, para mostrar
    clave: str  # normcase(rel): en Windows, A.py y a.py son el mismo archivo
    original: bytes | None  # bytes antes del primer cambio del turno; None = no existía
    final: str | None = None  # sha256 de lo escrito en el último confirmar; None = aún ninguno
    en_curso: int = 0  # marcas vivas
    escrituras: int = field(default=0, compare=False)  # veces confirmada; la usa refijar (F12.1 §2.5)


@dataclass
class _Turno:
    entradas: dict[str, CambioArchivo] = field(default_factory=dict)  # por clave, en orden de primer cambio
    numero: int = 0  # creciente; el de __init__ es el 0 (F10.1 §6.2)

    def con_cambios(self) -> list[CambioArchivo]:
        return [c for c in self.entradas.values() if c.final is not None]

    def vivas(self) -> bool:
        return any(c.en_curso > 0 for c in self.entradas.values())

    def bytes_guardados(self) -> int:
        return sum(len(c.original or b"") for c in self.entradas.values())


@dataclass(frozen=True)
class Marca:
    turno: _Turno
    clave: str
    creada: bool


@dataclass(frozen=True)
class Anotado:
    """Entrada cuyo archivo era el de panzuda justo antes de un hook (F12.1 §2.5)."""

    entrada: CambioArchivo
    escrituras: int
    final: str


@dataclass
class InformeDeshacer:
    restaurados: list[str] = field(default_factory=list)
    saltados: list[tuple[str, str]] = field(default_factory=list)  # (ruta, motivo)
    aviso: str | None = None


class RegistroCambios:
    def __init__(
        self,
        normcase: Callable[[str], str] = os.path.normcase,
        max_turnos: int = MAX_TURNOS,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self._normcase = normcase
        self._max_turnos = max_turnos
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._pila: list[_Turno] = []  # turnos con alguna entrada (confirmada o en curso), del más antiguo al actual
        self._siguiente = 1
        self._actual = _Turno()
        # Rutas confirmadas por número de turno, sin recortar (F10.1 §6.1): /commit y el auto-commit las
        # necesitan aunque el turno salga de la pila por los límites o por /deshacer.
        self._tocadas: dict[int, dict[str, str]] = {}

    # --- turnos ---------------------------------------------------------------------------

    def _nuevo(self) -> _Turno:
        turno = _Turno(numero=self._siguiente)
        self._siguiente += 1
        return turno

    def nuevo_turno(self) -> None:
        with self._lock:
            self._actual = self._nuevo()

    def vaciar(self) -> None:
        with self._lock:
            self._pila = []
            self._tocadas = {}
            self._actual = self._nuevo()

    def siguiente_numero(self) -> int:
        with self._lock:
            return self._siguiente

    # --- escrituras ----------------------------------------------------------------------

    def antes_de_escribir(self, rel: str, actual: bytes | None) -> Marca:
        clave = self._normcase(rel)
        with self._lock:
            turno = self._actual
            entrada = turno.entradas.get(clave)
            creada = entrada is None
            if entrada is None:
                entrada = turno.entradas[clave] = CambioArchivo(rel, clave, actual)
                if turno not in self._pila:
                    self._pila.append(turno)
            entrada.en_curso += 1
            return Marca(turno, clave, creada)

    def confirmar(self, marca: Marca, escritos: bytes) -> None:
        with self._lock:
            entrada = marca.turno.entradas[marca.clave]
            entrada.final = huella(escritos)
            entrada.escrituras += 1
            entrada.en_curso -= 1
            self._tocadas.setdefault(marca.turno.numero, {}).setdefault(marca.clave, entrada.rel)
            self._recortar()

    def anular(self, marca: Marca) -> None:
        """La escritura falló o no cambió nada: el archivo no cambió, así que ``final`` sigue valiendo (M5)."""
        with self._lock:
            turno = marca.turno
            entrada = turno.entradas[marca.clave]
            entrada.en_curso -= 1
            if entrada.en_curso == 0 and entrada.final is None:
                del turno.entradas[marca.clave]
                if not turno.entradas and turno in self._pila:
                    self._pila.remove(turno)

    def _recortar(self) -> None:
        """Límites (§2.1): nunca se descarta el turno actual ni uno con marcas vivas."""

        def descartable() -> list[_Turno]:
            return [t for t in self._pila if t is not self._actual and not t.vivas()]

        while len(self._pila) > self._max_turnos and descartable():
            self._pila.remove(descartable()[0])
        while sum(t.bytes_guardados() for t in self._pila) > self._max_bytes and descartable():
            self._pila.remove(descartable()[0])

    # --- consultas -----------------------------------------------------------------------

    def hubo_cambios_en_turno(self) -> bool:
        with self._lock:
            return bool(self._actual.con_cambios())

    def _ultimo_turno(self) -> _Turno | None:
        for turno in reversed(self._pila):
            if turno.con_cambios():
                return turno
        return None

    def ultimo(self) -> list[CambioArchivo] | None:
        with self._lock:
            turno = self._ultimo_turno()
            return [_copia(c) for c in turno.con_cambios()] if turno else None

    def rutas_desde(self, numero: int) -> list[str]:
        """Rutas confirmadas en los turnos con número ≥ ``numero``, en orden de primera aparición."""
        with self._lock:
            return self._rutas(lambda n: n >= numero)

    def rutas_sesion(self) -> list[str]:
        """Todas las rutas confirmadas desde el último vaciado, también las restauradas por /deshacer."""
        with self._lock:
            return self._rutas(lambda _n: True)

    def _rutas(self, incluir: Callable[[int], bool]) -> list[str]:
        vistas: dict[str, str] = {}
        for numero in sorted(self._tocadas):
            if incluir(numero):
                for clave, rel in self._tocadas[numero].items():
                    vistas.setdefault(clave, rel)
        return list(vistas.values())

    def sesion(self) -> list[CambioArchivo]:
        """Por archivo: el original más antiguo y el final más reciente."""
        with self._lock:
            union: dict[str, CambioArchivo] = {}
            for turno in self._pila:
                for c in turno.con_cambios():
                    if c.clave in union:
                        union[c.clave].final = c.final
                    else:
                        union[c.clave] = _copia(c)
            return list(union.values())

    # --- hooks que cambian archivos (F12.1 §2.5) -----------------------------------------------

    def intactos(self, confinamiento: Confinamiento, desde: int | None = None) -> list[Anotado]:
        """Entradas del turno actual, o de los de número ≥ ``desde``, cuyo archivo sigue como lo dejó panzuda."""
        with self._lock:
            turnos = [self._actual] if desde is None else [t for t in self._pila if t.numero >= desde]
            # Si varios turnos tocaron un archivo, solo cuenta el último: es el que /deshacer revierte primero.
            ultimas = {clave: c for t in turnos for clave, c in t.entradas.items() if c.final is not None or c.en_curso}
            candidatos = [
                Anotado(c, c.escrituras, c.final) for c in ultimas.values() if c.final is not None and c.en_curso == 0
            ]
        return [a for a in candidatos if self._huella_actual(a.entrada, confinamiento) == a.final]

    def refijar(self, anotados: list[Anotado], confinamiento: Confinamiento) -> list[str]:
        """Da por buenos los cambios de un hook, para que /deshacer siga valiendo. Devuelve las rutas cambiadas."""
        cambiadas: dict[str, None] = {}
        for a in anotados:
            actual = self._huella_actual(a.entrada, confinamiento)
            if actual is None or actual == a.final:
                continue
            with self._lock:
                if a.entrada.en_curso == 0 and a.entrada.escrituras == a.escrituras:
                    a.entrada.final = actual
                    cambiadas[a.entrada.rel] = None
        return list(cambiadas)

    def _huella_actual(self, c: CambioArchivo, confinamiento: Confinamiento) -> str | None:
        """Huella del archivo, o None si no es uno regular, no se puede leer o es demasiado grande."""
        try:
            real = confinamiento.resolver(c.rel)
            if self._normcase(confinamiento.relativa(real)) != c.clave:
                return None
            # O_NONBLOCK: abrir un FIFO no se queda esperando.
            fd = os.open(real, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REFIJAR:
                    return None
                with open(fd, "rb", closefd=False) as f:
                    return huella(f.read(MAX_REFIJAR + 1))
            finally:
                os.close(fd)
        except (OSError, FueraDelDirectorio):
            return None

    # --- /deshacer -------------------------------------------------------------------------

    def deshacer(self, confinamiento: Confinamiento) -> InformeDeshacer:
        from panzuda.herramientas import escritura

        with self._lock:
            turno = self._ultimo_turno()
            if turno is None:
                return InformeDeshacer(aviso="no hay nada que deshacer.")
            if any(t.vivas() for t in self._pila):  # también un turno posterior aún sin confirmar
                return InformeDeshacer(aviso="hay escrituras en curso de ese turno; espera un momento y repite.")
            self._pila.remove(turno)
            cambios = list(reversed(turno.con_cambios()))
        informe = InformeDeshacer()
        for c in cambios:
            motivo = self._restaurar(c, confinamiento, escritura)
            if motivo:
                informe.saltados.append((c.rel, motivo))
            else:
                informe.restaurados.append(c.rel)
        informe.restaurados.reverse()
        informe.saltados.reverse()
        return informe

    def _restaurar(self, c: CambioArchivo, confinamiento: Confinamiento, escritura) -> str | None:  # type: ignore[no-untyped-def]
        """Restaura un archivo; devuelve el motivo si se salta (§2.2)."""
        try:
            real = confinamiento.resolver(c.rel)
        except FueraDelDirectorio:
            return "la ruta ahora sale del directorio de trabajo"
        if self._normcase(confinamiento.relativa(real)) != c.clave:
            return "la ruta ahora apunta a otro archivo (enlace)"
        try:
            actual = real.read_bytes()
        except FileNotFoundError:
            return "ya no existe: se cambió después"
        except OSError as e:
            return f"no se puede leer ({e.strerror or e})"
        if huella(actual) != c.final:
            return "se cambió después de panzuda"
        try:
            if c.original is None:
                os.remove(real)
            else:
                escritura.escribir_bytes_atomico(real, c.original)
        except OSError as e:
            return f"no se pudo restaurar ({e.strerror or e})"
        return None


def _copia(c: CambioArchivo) -> CambioArchivo:
    return CambioArchivo(c.rel, c.clave, c.original, c.final, c.en_curso)
