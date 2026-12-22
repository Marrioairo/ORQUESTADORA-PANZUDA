"""Registro de herramientas que el modelo puede pedir (spec §5)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from panzuda.herramientas.rutas import Confinamiento

if TYPE_CHECKING:
    from panzuda.cambios import RegistroCambios
    from panzuda.git import EstadoGit

Categoria = Literal["lectura", "escritura", "ejecucion"]


class ErrorHerramienta(Exception):
    """Fallo esperado de una herramienta; su mensaje se devuelve al modelo."""


@dataclass
class Contexto:
    confinamiento: Confinamiento
    # Variables de entorno que nunca llegan a ejecutar_comando: nombres exactos (clave_env y
    # base_url_env de todos los perfiles) y patrones fnmatch (entorno_excluir). Sin distinguir mayúsculas.
    entorno_nombres: frozenset[str] = frozenset()
    entorno_patrones: tuple[str, ...] = ()
    # Eventos de interfaz del turno en curso (F5 §2.4): lo rellena Conversacion._ejecutar. Lo usa
    # delegar para mostrar el progreso del sub-agente. Tipo laxo para no importar conversacion.
    avisar: Callable[[object], None] | None = None
    # Registro de cambios de editar y escribir_archivo (F10 §2.1); vive en Estado y se comparte por referencia.
    cambios: RegistroCambios | None = None
    # Instantánea de confianza del repositorio git (F10.1 §6 B2); vive en Estado y se comparte por referencia.
    git: EstadoGit | None = None
    # Rutas (visible y real) que una regla denegar oculta a la herramienta en curso (auditoría A2). La rellena
    # Conversacion._ejecutar con la política y la herramienta de cada llamada.
    ruta_denegada: Callable[[list[str]], bool] | None = None

    def oculta(self, *rutas: str) -> bool:
        return self.ruta_denegada is not None and self.ruta_denegada(list(rutas))


@dataclass
class Herramienta:
    nombre: str
    descripcion: str
    parametros: dict[str, Any]
    categoria: Categoria
    ejecutar: Callable[[dict[str, Any], Contexto], Awaitable[str]]
    # Rutas (relativas o absolutas, tal como las pide el modelo) que la herramienta va a leer o
    # escribir; la política de permisos las usa para detectar archivos sensibles.
    rutas_objetivo: Callable[[dict[str, Any]], list[str]] = field(default=lambda _a: [])
    # Comando completo que se ejecutará (solo herramientas de ejecución), para las reglas de comandos.
    comando: Callable[[dict[str, Any]], str | None] = field(default=lambda _a: None)
    # Lo que se muestra al pedir confirmación: diff, contenido o comando (spec §6.3).
    vista_previa: Callable[[dict[str, Any], Contexto], str] | None = None
    # Texto con el que se comparan las reglas denegar si no hay rutas ni comando (F5 §2.2): el rol en delegar.
    objetivo: Callable[[dict[str, Any]], str | None] = field(default=lambda _a: None)
    # Varias llamadas paralelas del mismo paso se ejecutan a la vez (F5 §2.5).
    paralela: bool = False
    # De dónde sale: "integrada", "cli" (herramientas declaradas en [herramientas_cli], F5.5 §2.4) o "mcp".
    origen: str = "integrada"
    # Servidor MCP del que viene (F5.6 §2.4): las reglas pueden nombrarlo como sujeto.
    grupo: str | None = None
    # Herramienta de red (F8 §2.2): devuelve los objetivos de la llamada, o lanza si no se pueden determinar.
    # None: no es de red. La política los compara con el alcance antes de cualquier otra regla.
    objetivos_red: Callable[[dict[str, Any]], list[str]] | None = None

    def esquema(self) -> dict[str, Any]:
        return {"nombre": self.nombre, "descripcion": self.descripcion, "parametros": self.parametros}


class Registro:
    def __init__(self, herramientas: list[Herramienta] | None = None) -> None:
        self._h: dict[str, Herramienta] = {}
        for h in herramientas or []:
            self.agregar(h)

    def agregar(self, h: Herramienta) -> None:
        if h.nombre in self._h:
            raise ValueError(f"herramienta duplicada: {h.nombre}")
        self._h[h.nombre] = h

    def quitar(self, nombre: str) -> None:
        """Quita una herramienta por nombre; sin ella no hace nada (F12 §7 Minor 6)."""
        self._h.pop(nombre, None)

    def quitar_grupo(self, grupo: str) -> None:
        """Quita las herramientas de un servidor MCP (F5.6 §2.5)."""
        self._h = {n: h for n, h in self._h.items() if h.grupo != grupo}

    def obtener(self, nombre: str) -> Herramienta | None:
        return self._h.get(nombre)

    def todas(self) -> list[Herramienta]:
        return list(self._h.values())

    def filtrar(self, categorias: tuple[str, ...]) -> Registro:
        return Registro([h for h in self._h.values() if h.categoria in categorias])

    def esquemas(self) -> list[dict[str, Any]]:
        return [h.esquema() for h in self._h.values()]


def registro_lectura() -> Registro:
    from panzuda.herramientas.lectura import BUSCAR, LEER_ARCHIVO, LISTAR

    return Registro([LEER_ARCHIVO, LISTAR, BUSCAR])


def registro_completo() -> Registro:
    from panzuda.herramientas.ejecucion import EJECUTAR_COMANDO
    from panzuda.herramientas.escritura import EDITAR, ESCRIBIR_ARCHIVO
    from panzuda.herramientas.git import GIT_DIFF, GIT_ESTADO, GIT_LOG

    registro = registro_lectura()
    for h in (EDITAR, ESCRIBIR_ARCHIVO, EJECUTAR_COMANDO, GIT_ESTADO, GIT_DIFF, GIT_LOG):
        registro.agregar(h)
    return registro
