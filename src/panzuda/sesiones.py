"""Sesiones JSONL (spec F4 §2): guardar cada conversación paso a paso y reanudarla."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import re
import secrets
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from panzuda import __version__
from panzuda.mensajes import LlamadaHerramienta, Mensaje

VERSION_FORMATO = 1
PATRON_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
INTERRUMPIDA = "no ejecutado: sesión interrumpida"
ROLES = ("user", "assistant", "tool")


class ErrorSesion(Exception):
    """Sesión inexistente, id inválido, archivo ilegible o en uso por otro proceso."""


def dir_datos() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "panzuda"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "panzuda"


def dir_sesiones() -> Path:
    return dir_datos() / "sesiones"


def nuevo_id() -> str:
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def validar_id(id_sesion: str) -> str:
    if not PATRON_ID.fullmatch(id_sesion):
        raise ErrorSesion(f"id de sesión inválido: {id_sesion!r} (forma AAAAMMDD-HHMMSS-xxxxxx)")
    return id_sesion


def misma_ruta(a: str | Path, b: str | Path) -> bool:
    def norm(p: str | Path) -> str:
        try:
            return os.path.normcase(str(Path(p).resolve()))
        except OSError:
            return os.path.normcase(str(p))

    return norm(a) == norm(b)


# --- Redacción y serialización -------------------------------------------------------------


def redactar_valor(valor: Any, redactar: Callable[[str], str]) -> Any:
    """Redacta todo texto (claves incluidas) de una estructura JSON, de forma recursiva."""
    if isinstance(valor, str):
        return redactar(valor)
    if isinstance(valor, list):
        return [redactar_valor(x, redactar) for x in valor]
    if isinstance(valor, dict):
        return {redactar(k): redactar_valor(x, redactar) for k, x in valor.items()}
    return valor


def redactar_json(texto: str, redactar: Callable[[str], str]) -> str:
    """Redacta los valores de texto de un JSON sin romperlo; si no es JSON, redacta el texto (F4 §2.2)."""
    try:
        valor = json.loads(texto)
    except (ValueError, TypeError, RecursionError):
        return redactar(texto)
    redactado = redactar_valor(valor, redactar)
    return texto if redactado == valor else json.dumps(redactado, ensure_ascii=False)


def mensaje_a_dict(m: Mensaje, redactar: Callable[[str], str]) -> dict[str, Any]:
    return {
        "rol": m.rol,
        "contenido": redactar(m.contenido),
        "razonamiento": redactar(m.razonamiento) if m.razonamiento else None,
        "llamadas": [
            {"id": ll.id, "nombre": ll.nombre, "argumentos_json": redactar_json(ll.argumentos_json, redactar)}
            for ll in m.llamadas
        ],
        "id_llamada": m.id_llamada,
        "nombre_herramienta": m.nombre_herramienta,
        "es_resultado": m.es_resultado,
        "extra": redactar_valor(m.extra, redactar) if m.extra else None,
    }


def _texto(d: dict[str, Any], clave: str) -> str:
    valor = d.get(clave)
    if not isinstance(valor, str):
        raise ValueError(f"'{clave}' debe ser texto")
    return valor


def _opcional(d: dict[str, Any], clave: str) -> str | None:
    valor = d.get(clave)
    if valor is not None and not isinstance(valor, str):
        raise ValueError(f"'{clave}' debe ser texto o null")
    return valor


def mensaje_de_dict(d: Any) -> Mensaje:
    if not isinstance(d, dict):
        raise ValueError("mensaje que no es un objeto")
    if d.get("rol") not in ROLES:
        raise ValueError(f"rol no permitido: {d.get('rol')!r}")
    llamadas_crudas = d.get("llamadas") or []
    if not isinstance(llamadas_crudas, list):
        raise ValueError("'llamadas' debe ser una lista")
    llamadas = []
    for ll in llamadas_crudas:
        if not isinstance(ll, dict):
            raise ValueError("llamada inválida")
        llamadas.append(LlamadaHerramienta(_texto(ll, "id"), _texto(ll, "nombre"), _texto(ll, "argumentos_json")))
    return Mensaje(
        d["rol"],
        _texto(d, "contenido"),
        razonamiento=_opcional(d, "razonamiento"),
        llamadas=llamadas,
        id_llamada=_opcional(d, "id_llamada"),
        nombre_herramienta=_opcional(d, "nombre_herramienta"),
        es_resultado=bool(d.get("es_resultado")),
        extra=_extra(d.get("extra")),
    )


def _extra(valor: Any) -> dict[str, Any] | None:
    if valor is None:
        return None
    if not isinstance(valor, dict):
        raise ValueError("'extra' debe ser un objeto o null")
    return valor


def reparar(historial: list[Mensaje]) -> list[Mensaje]:
    """Valida TODO el historial: cada llamada con su resultado justo detrás y sin tools huérfanos."""
    salida: list[Mensaje] = []
    pendientes: dict[str, LlamadaHerramienta] = {}

    def cerrar_pendientes() -> None:
        for ll in pendientes.values():
            salida.append(Mensaje("tool", INTERRUMPIDA, id_llamada=ll.id, nombre_herramienta=ll.nombre))
        pendientes.clear()

    for m in historial:
        if m.rol == "tool":
            if m.id_llamada is not None and m.id_llamada in pendientes:
                pendientes.pop(m.id_llamada)
                salida.append(m)
            continue  # tool huérfano o de otra llamada: se descarta
        cerrar_pendientes()
        salida.append(m)
        if m.rol == "assistant":
            pendientes = {ll.id: ll for ll in m.llamadas}
    cerrar_pendientes()
    return salida


# --- Bloqueo -------------------------------------------------------------------------------


def _bloquear_fd(fd: int) -> bool:
    """Bloqueo exclusivo del sistema, sin esperar. El sistema lo suelta si el proceso muere."""
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


class Bloqueo:
    """``<id>.lock`` con un bloqueo del sistema (flock / msvcrt.locking) mientras viva el proceso (F4 §2.2).

    No hay bloqueos huérfanos: si el proceso muere, el sistema operativo lo libera. El archivo guarda el PID
    solo como información para el usuario.
    """

    def __init__(self, ruta_sesion: Path) -> None:
        self.ruta = ruta_sesion.with_suffix(".lock")
        self._fd: int | None = None
        self._registrado = False

    @property
    def tomado(self) -> bool:
        return self._fd is not None

    def tomar(self) -> None:
        if self._fd is not None:
            return
        for _ in range(5):
            fd = os.open(self.ruta, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
            if not _bloquear_fd(fd):
                os.close(fd)
                raise ErrorSesion(f"la sesión {self.ruta.stem} está en uso por otro proceso")
            # Otro proceso pudo borrar el archivo entre el open y el bloqueo: entonces se reintenta.
            # En Windows no hace falta: un archivo abierto sin FILE_SHARE_DELETE no se puede borrar.
            vigente = True
            if sys.platform != "win32":
                try:
                    vigente = os.path.samestat(os.fstat(fd), os.stat(self.ruta))
                except OSError:
                    vigente = False
            if not vigente:
                os.close(fd)
                continue
            if sys.platform != "win32":  # en Windows el byte bloqueado no se puede escribir desde otro handle
                with contextlib.suppress(OSError):
                    os.ftruncate(fd, 0)
                    os.write(fd, str(os.getpid()).encode("ascii"))
            self._fd = fd
            if not self._registrado:
                self._registrado = True
                atexit.register(self.soltar)
            return
        raise ErrorSesion(f"no se pudo bloquear la sesión {self.ruta.stem}")

    def soltar(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                self.ruta.unlink()  # falla sin daño si otro proceso ya lo abrió
        else:
            with contextlib.suppress(OSError):
                self.ruta.unlink()  # antes de soltar: quien abrió el inodo viejo lo detecta y reintenta
            with contextlib.suppress(OSError):
                os.close(fd)


# --- Archivo de sesión ---------------------------------------------------------------------


@dataclass
class DatosSesion:
    id: str
    ruta: Path
    raiz: str | None = None
    modelo: str | None = None
    historial: list[Mensaje] = field(default_factory=list)
    resumen: str | None = None
    tarea: str | None = None
    uso: dict[str, list[int]] = field(default_factory=dict)  # modelo -> [entrada, salida]
    avisos: list[str] = field(default_factory=list)
    primer_mensaje: str = ""
    # Modo privado (F9 §2.3): el más restrictivo de los registrados en la sesión.
    suelo: str = "abierta"
    nivel_max: str = "abierta"


def _ahora() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _crear_directorio(directorio: Path) -> None:
    padre_nuevo = not directorio.parent.exists()
    directorio.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(directorio, 0o700)
        if padre_nuevo:  # <datos>/panzuda también guarda registros (arranque-*.log)
            os.chmod(directorio.parent, 0o700)


class Sesion:
    """Escribe eventos en ``<dir>/<id>.jsonl``. Todo texto pasa por ``redactar`` antes del disco."""

    def __init__(self, ruta: Path, redactar: Callable[[str], str]) -> None:
        self.ruta = ruta
        self.id = ruta.stem
        self._redactar = redactar
        self.persistidos = 0  # mensajes del historial ya escritos
        self.uso: dict[str, list[int]] = {}
        self.bloqueo = Bloqueo(ruta)
        self._revisar_final = ruta.exists()
        self._inicio: dict[str, Any] | None = None
        self._pendientes: list[dict[str, Any]] = []  # eventos que se escriben con el primer paso (F9 §2.3)
        self.suelo = "abierta"  # se repite en mensajes y compactado si no es abierta (F9 §2.3)

    @classmethod
    def crear(
        cls,
        raiz: Path,
        modelo: str | None,
        redactar: Callable[[str], str],
        directorio: Path | None = None,
        *,
        suelo: str | None = None,
        nivel: str | None = None,
    ) -> Sesion:
        directorio = directorio or dir_sesiones()
        _crear_directorio(directorio)
        while True:
            ruta = directorio / f"{nuevo_id()}.jsonl"
            if not ruta.exists():
                break
        sesion = cls(ruta, redactar)
        sesion.bloqueo.tomar()
        # El archivo se crea con el primer paso (F4 §2.1): una sesión sin pasos no deja rastro.
        sesion._inicio = {"tipo": "inicio", "version": __version__, "raiz": str(raiz), "modelo": modelo}
        if suelo is not None:
            sesion.suelo = suelo
            sesion._pendientes.append(_evento_privacidad(suelo, nivel or suelo))
        return sesion

    @classmethod
    def continuar(
        cls,
        datos: DatosSesion,
        redactar: Callable[[str], str],
        *,
        suelo: str | None = None,
        nivel: str | None = None,
    ) -> tuple[Sesion, DatosSesion]:
        """Bloquea y **después** vuelve a leer: otro proceso pudo escribir entre la lectura y el bloqueo.

        Devuelve la sesión y los datos leídos bajo el bloqueo, que son los que hay que usar. Con ``suelo``,
        registra el evento de privacidad combinado con el de los datos releídos (F9 §2.3); si no se puede
        escribir, no se reanuda.
        """
        sesion = cls(datos.ruta, redactar)
        sesion.bloqueo.tomar()
        try:
            datos = leer(datos.ruta)
            if suelo is not None:
                from panzuda.privacidad import mas_restrictivo

                sesion.suelo = mas_restrictivo(suelo, datos.suelo)
                nivel_max = mas_restrictivo(nivel or suelo, datos.nivel_max, sesion.suelo)
                try:
                    sesion._escribir(_evento_privacidad(sesion.suelo, nivel_max))
                except OSError as e:
                    raise ErrorSesion(
                        f"no se pudo registrar el nivel de privacidad en la sesión ({e.strerror or e})"
                    ) from None
        except BaseException:
            sesion.bloqueo.soltar()
            raise
        sesion.persistidos = len(datos.historial)
        sesion.uso = {k: list(v) for k, v in datos.uso.items()}
        return sesion, datos

    def cerrar(self) -> None:
        self.bloqueo.soltar()

    def _evento(self, evento: dict[str, Any]) -> None:
        if self._inicio is not None:
            inicio, self._inicio = self._inicio, None
            self._escribir(inicio)
        while self._pendientes:
            self._escribir(self._pendientes[0])
            self._pendientes.pop(0)
        if evento.get("tipo") in ("mensajes", "compactado") and self.suelo != "abierta":
            evento = {**evento, "suelo": self.suelo}
        self._escribir(evento)

    def registrar_privacidad(self, suelo: str, nivel: str) -> None:
        """Sube el suelo o el nivel máximo registrados (F9 §2.3). Sin archivo aún, queda pendiente."""
        self.suelo = suelo
        evento = _evento_privacidad(suelo, nivel)
        if self._inicio is not None:
            self._pendientes = [e for e in self._pendientes if e.get("tipo") != "privacidad"] + [evento]
            return
        self._evento(evento)

    @property
    def existe(self) -> bool:
        return self._inicio is None

    def _escribir(self, evento: dict[str, Any]) -> None:
        linea = json.dumps({"v": VERSION_FORMATO, "t": _ahora(), **evento}, ensure_ascii=False) + "\n"
        datos = linea.encode("utf-8")
        if self._revisar_final:
            # Una línea final rota (el proceso murió escribiendo) no debe pegarse a la nueva (F4 §2.2).
            self._revisar_final = False
            with contextlib.suppress(OSError), self.ruta.open("rb") as f:
                f.seek(0, os.SEEK_END)
                if f.tell() > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        datos = b"\n" + datos
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(self.ruta, flags, 0o600)
        try:
            vista = memoryview(datos)
            while vista:  # una escritura corta (disco casi lleno) no debe dejar la línea a medias sin avisar
                escritos = os.write(fd, vista)
                if escritos <= 0:
                    raise OSError("escritura incompleta en el archivo de sesión")
                vista = vista[escritos:]
        except OSError:
            self._revisar_final = True  # si quedó una línea rota, la siguiente empieza con \n
            raise
        finally:
            os.close(fd)

    def guardar_historial(self, historial: list[Mensaje], uso: tuple[str, int, int] | None = None) -> None:
        """Escribe en UNA línea los mensajes nuevos desde la última llamada (por índice, F4 §2.2).

        ``uso`` (modelo, entrada, salida) acumulado desde la última línea viaja en la misma línea.
        """
        if len(historial) < self.persistidos:
            raise ValueError("el historial se acortó sin compactar")
        nuevos = historial[self.persistidos :]
        if not nuevos and not uso:
            return
        evento: dict[str, Any] = {"tipo": "mensajes", "mensajes": [mensaje_a_dict(m, self._redactar) for m in nuevos]}
        if uso:
            evento["uso"] = {"modelo": uso[0], "entrada": uso[1], "salida": uso[2]}
        self._evento(evento)
        self.persistidos = len(historial)
        if uso:
            self._sumar_uso(*uso)

    def _sumar_uso(self, etiqueta: str, entrada: int, salida: int) -> None:
        acumulado = self.uso.setdefault(etiqueta, [0, 0])
        acumulado[0] += entrada
        acumulado[1] += salida

    def modelo(self, etiqueta: str) -> None:
        if self._inicio is not None:
            self._inicio["modelo"] = etiqueta  # aún sin archivo: basta con actualizar el inicio
            return
        self._evento({"tipo": "modelo", "modelo": etiqueta})

    def registrar_uso(self, etiqueta: str, entrada: int, salida: int) -> None:
        self._sumar_uso(etiqueta, entrada, salida)
        self._evento({"tipo": "uso", "modelo": etiqueta, "entrada": entrada, "salida": salida})

    def compactado(self, historial: list[Mensaje], resumen: str, tarea: str) -> None:
        self._evento(
            {
                "tipo": "compactado",
                "historial": [mensaje_a_dict(m, self._redactar) for m in historial],
                "resumen": self._redactar(resumen),
                "tarea": self._redactar(tarea),
            }
        )
        self.persistidos = len(historial)


def leer(ruta: Path) -> DatosSesion:
    """Reconstruye una sesión. Las líneas inválidas se descartan con un aviso (spec F4 §2.3)."""
    if not ruta.is_file():
        raise ErrorSesion(f"no existe la sesión {ruta.stem}")
    datos = DatosSesion(ruta.stem, ruta)
    try:
        texto = ruta.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise ErrorSesion(f"no se pudo leer {ruta}: {e.strerror or e}") from None
    # Solo \n: splitlines también parte por U+2028 o U+0085, que json.dumps deja sin escapar (auditoría A3).
    for n, linea in enumerate(texto.split("\n"), 1):
        if not linea.strip():
            continue
        try:
            evento = json.loads(linea)
            if not isinstance(evento, dict):
                raise ValueError("no es un objeto")
            if evento.get("v") != VERSION_FORMATO:
                raise ValueError(f"versión de formato {evento.get('v')!r} no soportada")
            _aplicar(datos, evento)
        except (ValueError, KeyError, TypeError) as e:
            datos.avisos.append(f"{ruta.name}: línea {n} descartada ({e})")
    datos.historial = reparar(datos.historial)
    return datos


def _evento_privacidad(suelo: str, nivel: str) -> dict[str, Any]:
    return {"tipo": "privacidad", "suelo": suelo, "nivel": nivel}


def _nivel_o_local(valor: object) -> str:
    """Un nivel registrado inválido o ausente cuenta como ``local``: falla cerrado (F9 §2.3)."""
    from panzuda.privacidad import NIVELES

    return valor if isinstance(valor, str) and valor in NIVELES else "local"


def _acumular_privacidad(datos: DatosSesion, suelo: object, nivel: object) -> None:
    from panzuda.privacidad import mas_restrictivo

    datos.suelo = mas_restrictivo(datos.suelo, _nivel_o_local(suelo))
    datos.nivel_max = mas_restrictivo(datos.nivel_max, _nivel_o_local(nivel), datos.suelo)


def _aplicar(datos: DatosSesion, evento: dict[str, Any]) -> None:
    tipo = evento.get("tipo")
    if tipo in ("mensajes", "compactado") and "suelo" in evento:
        _acumular_privacidad(datos, evento["suelo"], evento["suelo"])
    if tipo == "inicio":
        datos.raiz = _opcional(evento, "raiz")
        datos.modelo = _opcional(evento, "modelo")
    elif tipo == "mensajes":
        lista = evento["mensajes"]
        if not isinstance(lista, list):
            raise ValueError("'mensajes' debe ser una lista")
        nuevos = [mensaje_de_dict(m) for m in lista]  # todo o nada: la línea es un bloque coherente
        uso = evento.get("uso")
        if uso is not None:
            _sumar_uso(datos, uso)
        datos.historial.extend(nuevos)
        if not datos.primer_mensaje:
            for m in nuevos:
                if m.rol == "user" and not m.es_resultado:
                    datos.primer_mensaje = m.contenido
                    break
    elif tipo == "modelo":
        datos.modelo = _texto(evento, "modelo")
    elif tipo == "privacidad":
        _acumular_privacidad(datos, evento.get("suelo"), evento.get("nivel"))
    elif tipo == "uso":
        _sumar_uso(datos, evento)
    elif tipo == "compactado":
        historial = evento["historial"]
        if not isinstance(historial, list):
            raise ValueError("historial no es una lista")
        nuevo = [mensaje_de_dict(m) for m in historial]
        resumen, tarea = _texto(evento, "resumen"), _texto(evento, "tarea")
        datos.historial, datos.resumen, datos.tarea = nuevo, resumen, tarea
    else:
        raise ValueError(f"tipo de evento desconocido {tipo!r}")


def _sumar_uso(datos: DatosSesion, uso: Any) -> None:
    if not isinstance(uso, dict):
        raise ValueError("uso no es un objeto")
    entrada, salida = uso.get("entrada"), uso.get("salida")
    if type(entrada) is not int or type(salida) is not int or entrada < 0 or salida < 0:
        raise ValueError("uso sin enteros válidos")
    acumulado = datos.uso.setdefault(_texto(uso, "modelo"), [0, 0])
    acumulado[0] += entrada
    acumulado[1] += salida


def ruta_de(id_sesion: str, directorio: Path | None = None) -> Path:
    return (directorio or dir_sesiones()) / f"{validar_id(id_sesion)}.jsonl"


def listar(directorio: Path | None = None) -> list[Path]:
    """Sesiones de más reciente a más antigua (el id empieza por la fecha UTC)."""
    directorio = directorio or dir_sesiones()
    if not directorio.is_dir():
        return []
    rutas = [p for p in directorio.glob("*.jsonl") if PATRON_ID.fullmatch(p.stem)]
    return sorted(rutas, key=lambda p: p.stem, reverse=True)


def _raiz_de(ruta: Path) -> str | None:
    try:
        with ruta.open(encoding="utf-8", errors="replace") as f:
            primera = json.loads(f.readline() or "{}")
    except (OSError, ValueError):
        return None
    if isinstance(primera, dict) and primera.get("tipo") == "inicio" and isinstance(primera.get("raiz"), str):
        return primera["raiz"]
    return None


def mas_reciente(raiz: Path, directorio: Path | None = None) -> Path | None:
    """La sesión más reciente cuya raíz es ``raiz`` (comparada con resolve + normcase)."""
    for ruta in listar(directorio):
        guardada = _raiz_de(ruta)
        if guardada is not None and misma_ruta(guardada, raiz):
            return ruta
    return None


def borrar(id_sesion: str, directorio: Path | None = None) -> None:
    ruta = ruta_de(id_sesion, directorio)
    if not ruta.is_file():
        raise ErrorSesion(f"no existe la sesión {id_sesion}")
    bloqueo = Bloqueo(ruta)
    bloqueo.tomar()  # falla si está en uso
    try:
        ruta.unlink()
    finally:
        bloqueo.soltar()


def resumen(rutas: Iterable[Path]) -> list[tuple[str, str, str]]:
    """(id, raíz, primer mensaje de usuario) para /sesion lista."""
    filas = []
    for ruta in rutas:
        try:
            datos = leer(ruta)
        except ErrorSesion:
            continue
        filas.append((datos.id, datos.raiz or "?", datos.primer_mensaje))
    return filas
