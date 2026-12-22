"""Herramientas CLI declarativas y programas externos (F5.5 §2.2-§2.4).

Sin shell: el argv se construye elemento a elemento y cada valor queda dentro de su elemento. El
programa se resuelve solo en directorios absolutos del PATH y nunca dentro del proyecto, para que el
modelo no pueda plantar un ejecutable que sustituya al real.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from panzuda.alcance import (
    LIMITE_DECIMAL,
    NoReconocible,
    es_lista_literal,
    extraer_estricto,
    menciona_programa_red,
    parece_objetivo,
    patron_admite_objetivo,
    sin_prefijo_opcion,
)
from panzuda.herramientas import Contexto, ErrorHerramienta, Herramienta
from panzuda.herramientas.ejecucion import (
    ENTORNO_EXCLUIR_DEFECTO,
    ejecutar_proceso,
    entorno_filtrado,
    formatear_resultado,
)
from panzuda.herramientas.rutas import ES_WINDOWS, Confinamiento

# Variables que hacen que un programa cargue código o bibliotecas (F10.1 §6.2, F5.6 §3, F12.1 §2.2).
VARIABLES_QUITADAS = frozenset(
    {
        "LD_PRELOAD",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "GCONV_PATH",
        "BASH_ENV",
        "ENV",
        "NODE_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
    }
)
LISTAS_BIBLIOTECAS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH")
VARIABLES_DE_CARGA = ("VIRTUAL_ENV", "PYTHONPATH", "NODE_PATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE")

NOMBRE_MARCADOR = re.compile(r"[a-z_][a-z0-9_]*")
NOMBRE_HERRAMIENTA = re.compile(r"[a-z][a-z0-9_]{0,39}")
NOMBRE_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXTENSIONES_WINDOWS = (".exe", ".com")
TIMEOUT_CLI_DEFECTO = 120
TIMEOUT_MAX = 3600
# Nombres que no puede tomar una herramienta CLI: las integradas, la sintética de los agentes
# externos y las categorías (las reglas casan por nombre o por categoría).
RESERVADOS = frozenset(
    {
        "leer_archivo",
        "listar",
        "buscar",
        "editar",
        "escribir_archivo",
        "ejecutar_comando",
        "git_estado",
        "git_diff",
        "git_log",
        "delegar",
        "agente_externo",
        "registrar_hallazgo",
        "skill",  # F12 §7 M2
        "lectura",
        "escritura",
        "ejecucion",
    }
)


MAX_VALOR_RED = 4096  # caracteres por valor en una CLI de red


class ErrorPlantilla(ValueError):
    """Declaración inválida; la config la convierte en ErrorConfig."""


# --- Plantillas (§2.3) ---------------------------------------------------------------------


def _trozos(texto: str) -> list[tuple[bool, str]]:
    """Divide ``texto`` en literales y marcadores. ``{{`` y ``}}`` son llaves literales."""
    trozos: list[tuple[bool, str]] = []
    literal: list[str] = []
    i = 0
    while i < len(texto):
        c = texto[i]
        if c in "{}" and texto[i : i + 2] in ("{{", "}}"):
            literal.append(c)
            i += 2
        elif c == "}":
            raise ErrorPlantilla(f"llave '}}' suelta en {texto!r} (escribe '}}}}' para una literal).")
        elif c == "{":
            fin = texto.find("}", i)
            nombre = texto[i + 1 : fin] if fin != -1 else ""
            if fin == -1 or not NOMBRE_MARCADOR.fullmatch(nombre):
                raise ErrorPlantilla(
                    f"marcador inválido en {texto!r}: usa {{nombre}} con minúsculas, cifras y '_' "
                    "(o '{{' para una llave literal)."
                )
            if literal:
                trozos.append((False, "".join(literal)))
                literal = []
            trozos.append((True, nombre))
            i = fin + 1
        else:
            literal.append(c)
            i += 1
    if literal:
        trozos.append((False, "".join(literal)))
    return trozos


def marcadores(texto: str) -> list[str]:
    return [valor for es_marcador, valor in _trozos(texto) if es_marcador]


def sustituir(texto: str, valores: dict[str, str]) -> str:
    """Sustituye los marcadores dentro del propio elemento; los valores no se vuelven a expandir."""
    return "".join(valores[valor] if es_marcador else valor for es_marcador, valor in _trozos(texto))


# --- Resolución del programa (§2.2 y §6.1 m-C, m-E) -------------------------------------------


def es_absoluta(ruta: str) -> bool:
    return _es_absoluta(ruta, ES_WINDOWS)


def _es_absoluta(ruta: str, windows: bool) -> bool:
    return PureWindowsPath(ruta).is_absolute() if windows else PurePosixPath(ruta).is_absolute()


def validar_programa(programa: str, windows: bool = ES_WINDOWS) -> None:
    """``argv[0]`` declarado: un nombre sin separadores o una ruta absoluta; nunca .bat ni .cmd."""
    if not programa.strip():
        raise ErrorPlantilla("el programa está vacío.")
    if "{" in programa or "}" in programa:
        raise ErrorPlantilla(f"el programa {programa!r} no puede llevar marcadores.")
    if programa.rstrip(". ").lower().endswith((".bat", ".cmd")):
        raise ErrorPlantilla(
            f"{programa!r}: no se admiten .bat ni .cmd (Windows los pasa por cmd.exe); declara el intérprete "
            "y el script como argumentos."
        )
    con_separador = "/" in programa or "\\" in programa
    if con_separador and not _es_absoluta(programa, windows):
        raise ErrorPlantilla(f"{programa!r}: usa un nombre sin separadores o una ruta absoluta.")
    if not windows:
        return
    if programa.endswith((".", " ")):
        raise ErrorPlantilla(f"{programa!r}: no puede terminar en punto ni en espacio.")
    if programa.startswith(("\\\\", "//")):
        raise ErrorPlantilla(f"{programa!r}: no se admiten rutas UNC.")
    sin_unidad = programa[2:] if con_separador and len(programa) >= 2 and programa[1] == ":" else programa
    if ":" in sin_unidad:
        raise ErrorPlantilla(f"{programa!r}: ':' solo se admite tras la letra de unidad de una ruta absoluta.")
    if con_separador and not programa.lower().endswith(EXTENSIONES_WINDOWS):
        raise ErrorPlantilla(f"{programa!r}: en Windows una ruta absoluta debe terminar en .exe o .com.")


def candidatos(nombre: str, windows: bool = ES_WINDOWS) -> list[str]:
    """Nombres de archivo que se prueban en cada directorio del PATH. En Windows solo .exe y .com."""
    if not windows or nombre.lower().endswith(EXTENSIONES_WINDOWS):
        return [nombre]
    return [nombre + ext for ext in EXTENSIONES_WINDOWS]


def _ejecutable(ruta: Path, windows: bool) -> bool:
    return ruta.is_file() and (windows or os.access(ruta, os.X_OK))


def _dentro(confinamiento: Confinamiento, ruta: Path) -> bool:
    """El programa o su directorio (con enlaces resueltos) están en la raíz (F5.6 MA-1bis).

    Un ``proyecto/.venv/bin/python`` enlazado a un intérprete de fuera leería ``pyvenv.cfg`` y
    ``site-packages`` del proyecto: se mira también la ruta real del directorio que lo contiene.
    """
    return confinamiento.contiene(ruta.resolve()) or confinamiento.contiene(ruta.parent.resolve())


def resolver_programa(programa: str, *, path: str, raiz: Path, windows: bool = ES_WINDOWS) -> str:
    """Ruta del programa que se ejecutará. Nunca dentro de ``raiz`` (comparando la ruta real)."""
    confinamiento = Confinamiento(raiz, windows)
    if _es_absoluta(programa, windows):
        ruta = Path(programa)
        if not _ejecutable(ruta, windows):
            raise ErrorHerramienta(f"no se encontró el programa '{programa}' (o no es ejecutable).")
        if _dentro(confinamiento, ruta):
            raise ErrorHerramienta(
                f"el programa '{programa}' está dentro del directorio de trabajo, donde el modelo puede escribir; "
                "instálalo fuera del proyecto."
            )
        return str(ruta)
    saltados = []
    for entrada in path.split(";" if windows else ":"):
        if not entrada or not _es_absoluta(entrada, windows):
            continue  # ni el directorio actual ni entradas relativas (B1)
        for nombre in candidatos(programa, windows):
            ruta = Path(entrada) / nombre
            if not _ejecutable(ruta, windows):
                continue
            if _dentro(confinamiento, ruta):
                saltados.append(str(ruta))  # dentro del directorio de trabajo: se salta y se sigue (m-C)
                continue
            return str(ruta)
    detalle = (
        f"; se ignoró {', '.join(saltados)} porque está dentro del directorio de trabajo, donde el modelo puede "
        "escribir (arranca panzuda en el proyecto o instala el programa fuera)"
        if saltados
        else ""
    )
    raise ErrorHerramienta(
        f"no se encontró el programa '{programa}' en el PATH (solo directorios absolutos, fuera del proyecto)"
        + detalle
        + "."
    )


def ruta_path() -> str:
    return os.environ.get("PATH", "")


def path_seguro(valor: str, raiz: Path, windows: bool = ES_WINDOWS) -> str:
    """Lista de directorios sin entradas vacías, relativas ni dentro de ``raiz`` (F10.1 §6.1 BN1, §6.2 MN3).

    Sirve para ``PATH`` y para ``LD_LIBRARY_PATH``: un programa que busque ahí ejecutables o bibliotecas
    nunca encuentra nada que el modelo haya podido escribir.
    """
    confinamiento = Confinamiento(raiz, windows)
    separador = ";" if windows else ":"
    seguras = []
    for entrada in valor.split(separador):
        if not entrada or not _es_absoluta(entrada, windows):
            continue
        try:
            real = Path(entrada).resolve()
        except (OSError, RuntimeError):
            continue
        if not confinamiento.contiene(real):
            seguras.append(entrada)
    return separador.join(seguras)


def entorno_saneado(ctx: Contexto) -> dict[str, str]:
    """Entorno sin secretos ni nada que cargue código del proyecto (F12.1 §2.2). Lo usan git y los hooks."""
    raiz = ctx.confinamiento.raiz
    entorno = entorno_filtrado(os.environ, ctx.entorno_nombres, (*ENTORNO_EXCLUIR_DEFECTO, *ctx.entorno_patrones))
    for clave in list(entorno):
        mayus = clave.upper()
        valor = entorno[clave]
        if mayus in VARIABLES_QUITADAS or mayus == "PATH":
            del entorno[clave]
        elif mayus in LISTAS_BIBLIOTECAS:
            entorno[clave] = "" if ES_WINDOWS else path_seguro(valor, raiz)
            if not entorno[clave]:
                del entorno[clave]
        elif mayus in VARIABLES_DE_CARGA and path_seguro(valor, raiz) != valor:
            del entorno[clave]
    entorno["PATH"] = path_seguro(ruta_path(), raiz)
    if ES_WINDOWS:
        entorno["NoDefaultCurrentDirectoryInExePath"] = "1"
    return entorno


def valor_de_opcion(arg: str) -> str:
    """El valor de ``--x=<valor>``, o el propio argumento."""
    return arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg


def argumento_en_raiz(args: Iterable[str], raiz: Path) -> str | None:
    """Primer argumento absoluto que cae en la raíz, exista o no (F5.6 n-2). Si no se puede saber, cae dentro."""
    confinamiento = Confinamiento(raiz)
    for arg in args:
        valor = valor_de_opcion(arg)
        # En Windows, "\\proyecto\\x" no es absoluta, pero sale de la raíz de la unidad.
        if not es_absoluta(valor) and not Path(valor).root:
            continue
        try:
            if confinamiento.contiene((raiz / valor).resolve()):
                return arg
        except (OSError, RuntimeError, ValueError):
            return arg
    return None


def entorno_pasado(nombres: tuple[str, ...]) -> dict[str, str]:
    return {n: os.environ[n] for n in nombres if n in os.environ}


# --- Herramientas CLI declarativas (§2.4) -----------------------------------------------------


@dataclass(frozen=True)
class ParametroCli:
    nombre: str
    descripcion: str = ""
    tipo: str = "texto"  # "texto" | "entero"
    patron: str | None = None
    minimo: int | None = None
    maximo: int | None = None
    defecto: str | int | None = None
    guion: bool = False
    objetivo: bool = False  # F8 §2.2: el valor es un objetivo de red

    def esquema(self) -> dict[str, Any]:
        e: dict[str, Any] = {"type": "string" if self.tipo == "texto" else "integer"}
        if self.descripcion:
            e["description"] = self.descripcion
        if self.patron is not None:
            # En JSON Schema, pattern busca; anclado equivale a fullmatch. Sin guion, el valor no puede
            # empezar por '-': así validar lo rechaza antes de la política y no se pregunta (m1).
            inicio = "^" if self.guion else "^(?!-)"
            e["pattern"] = f"{inicio}(?:{self.patron})$"
        if self.minimo is not None:
            e["minimum"] = self.minimo
        if self.maximo is not None:
            e["maximum"] = self.maximo
        return e

    def normalizar(self, valor: object) -> str:
        """Comprueba el valor como defensa (validar ya lo hizo) y lo convierte en texto."""
        if self.tipo == "entero":
            entero_float = isinstance(valor, float) and valor.is_integer()
            if isinstance(valor, bool) or not (isinstance(valor, int) or entero_float):
                raise ErrorHerramienta(f"'{self.nombre}' debe ser un entero.")
            n = int(valor)  # type: ignore[arg-type]
            if (self.minimo is not None and n < self.minimo) or (self.maximo is not None and n > self.maximo):
                raise ErrorHerramienta(f"'{self.nombre}' está fuera de rango.")
            return str(n)
        if not isinstance(valor, str):
            raise ErrorHerramienta(f"'{self.nombre}' debe ser un texto.")
        if self.patron is None or not re.fullmatch(self.patron, valor):
            raise ErrorHerramienta(f"'{self.nombre}' no cumple el patrón permitido.")
        if valor.startswith("-") and not self.guion:
            raise ErrorHerramienta(f"'{self.nombre}' no puede empezar por guion (evita inyectar opciones).")
        if "\0" in valor:
            raise ErrorHerramienta(f"'{self.nombre}' contiene un carácter nulo.")
        return valor


@dataclass(frozen=True)
class DeclaracionCli:
    nombre: str
    descripcion: str
    comando: tuple[str, ...]
    timeout_s: int = TIMEOUT_CLI_DEFECTO
    parametros: dict[str, ParametroCli] = field(default_factory=dict)
    entorno_pasar: tuple[str, ...] = ()
    red: bool = False  # F8 §2.2
    exentos: frozenset[int] = frozenset()  # índices de elementos fijos que no pasan por la extracción

    def _valores(self, args: dict[str, Any]) -> dict[str, str]:
        valores: dict[str, str] = {}
        for nombre, p in self.parametros.items():
            if nombre in args:
                valores[nombre] = p.normalizar(args[nombre])
            elif p.defecto is not None:
                valores[nombre] = p.normalizar(p.defecto)
            else:
                raise ErrorHerramienta(f"falta el parámetro '{nombre}'.")
        return valores

    def construir_argv(self, args: dict[str, Any]) -> list[str]:
        """Única función que arma el argv: alimenta comando, vista previa y ejecución (§2.3)."""
        valores = self._valores(args)
        return [self.comando[0], *(sustituir(e, valores) for e in self.comando[1:])]

    def _nombre_de_opcion_abierto(self, plantilla: str, valores: dict[str, str]) -> str | None:
        """Parámetro que pone letras en el nombre de una opción (§6.6), o None.

        Sobre el elemento ya construido: si empieza por '-', lo que va antes del primer '=' es el nombre de la
        opción. Ahí solo valen el texto fijo, los parámetros con lista de literales y valores sin letras; si no,
        el modelo podría elegir -iL, -iR, --config o -K y leer objetivos que el alcance no ve.
        """
        trozos = [(es_marcador, valores[v] if es_marcador else v, v) for es_marcador, v in _trozos(plantilla)]
        elemento = "".join(texto for _, texto, _ in trozos)
        if not elemento.startswith("-"):
            return None
        fin_nombre = elemento.find("=")
        fin_nombre = len(elemento) if fin_nombre < 0 else fin_nombre
        posicion = 0
        for es_marcador, texto, nombre in trozos:
            if posicion >= fin_nombre:
                break
            if es_marcador:
                p = self.parametros[nombre]
                tramo = texto[: fin_nombre - posicion]
                literal = p.tipo == "texto" and p.patron is not None and es_lista_literal(p.patron)
                if not literal and re.search(r"[^\W\d_]", tramo):
                    return nombre
            posicion += len(texto)
        return None

    def objetivos(self, args: dict[str, Any]) -> list[str]:
        """Objetivos de red de una llamada (F8 §2.2). Lanza ErrorHerramienta si algo no cuadra."""
        valores = self._valores(args)
        for nombre, valor in valores.items():
            if len(valor) > MAX_VALOR_RED:
                # Cota antes de las comprobaciones por trozo, que con 200 KB tardarían segundos (§6.12).
                raise ErrorHerramienta(
                    f"'{nombre}' es demasiado largo para una herramienta de red (máx. {MAX_VALOR_RED})"
                )
        argv = [self.comando[0], *(sustituir(e, valores) for e in self.comando[1:])]
        for plantilla in self.comando[1:]:
            abierto = self._nombre_de_opcion_abierto(plantilla, valores)
            if abierto:
                raise ErrorHerramienta(
                    f"'{abierto}' pondría letras en el nombre de una opción (como -iL o --config, que leen objetivos "
                    "de un archivo): declara su patrón como lista de literales"
                )
        for nombre in {n for e in self.comando[1:] for n in marcadores(e)}:
            if self.parametros[nombre].tipo == "entero" and valores[nombre].startswith("-"):
                raise ErrorHerramienta(f"'{nombre}' es negativo: en una herramienta de red se tomaría por una opción")
        usados_texto = {n for e in self.comando[1:] for n in marcadores(e) if self.parametros[n].tipo == "texto"}
        for nombre in sorted(usados_texto):
            if valores[nombre] == "":
                # '-r{rg}' con rg = "" deja '-r' solo y el programa toma el elemento siguiente como su valor: el argv
                # se desplaza y un exento o un nombre de archivo pasaría a ser un objetivo (§6.7).
                raise ErrorHerramienta(f"'{nombre}' está vacío: en una herramienta de red desplazaría los argumentos")
            if not valores[nombre].isascii():
                # En Windows, '－' (U+FF0D) puede llegar al programa como '-' (WorstFit).
                raise ErrorHerramienta(f"'{nombre}' lleva caracteres que no son ASCII")
        de_objetivo = {n for n, p in self.parametros.items() if p.objetivo}
        salida: list[str] = []
        for i, plantilla in enumerate(self.comando[1:], start=1):
            elemento = argv[i]
            usados = set(marcadores(plantilla))
            if usados & de_objetivo:
                salida.append(sin_prefijo_opcion(elemento))
            elif usados and (parece_objetivo(elemento) or any(self._valor_parece_objetivo(n, args) for n in usados)):
                nombres = ", ".join(sorted(usados))
                raise ErrorHerramienta(f"'{nombres}' parece un objetivo de red: márcalo objetivo = true")
            if i in self.exentos:
                continue
            try:
                salida.extend(extraer_estricto(elemento))
            except NoReconocible as e:
                raise ErrorHerramienta(str(e)) from None
        return list(dict.fromkeys(salida))

    def _valor_parece_objetivo(self, nombre: str, args: dict[str, Any]) -> bool:
        """El valor sustituido, por sí solo: '-x{proxy}' no puede esconder un host pegado a la opción."""
        p = self.parametros.get(nombre)
        if p is None or p.tipo != "texto":
            return False
        valor = args.get(nombre, p.defecto)
        return isinstance(valor, str) and parece_objetivo(valor)

    def esquema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {n: p.esquema() for n, p in self.parametros.items()},
            "required": [n for n, p in self.parametros.items() if p.defecto is None],
            "additionalProperties": False,
        }


_CLAVES_CLI = {"descripcion", "comando", "timeout_s", "parametros", "entorno_pasar", "red", "exentos"}
_CLAVES_PARAMETRO = {"descripcion", "tipo", "patron", "minimo", "maximo", "defecto", "guion", "objetivo"}


def _entero(valor: object) -> bool:
    return isinstance(valor, int) and not isinstance(valor, bool)


def leer_timeout(tabla: dict[str, Any], defecto: int) -> int:
    valor = tabla.get("timeout_s", defecto)
    if not _entero(valor) or not 1 <= valor <= TIMEOUT_MAX:
        raise ErrorPlantilla(f"'timeout_s' debe ser un entero entre 1 y {TIMEOUT_MAX}.")
    return int(valor)


def leer_entorno_pasar(tabla: dict[str, Any], protegidas: frozenset[str]) -> tuple[str, ...]:
    """Nombres exactos; nunca los protegidos de panzuda, comparando sin mayúsculas (§2.5, m-F)."""
    valor = tabla.get("entorno_pasar", [])
    if not isinstance(valor, list) or not all(isinstance(n, str) and NOMBRE_VARIABLE.fullmatch(n) for n in valor):
        raise ErrorPlantilla("'entorno_pasar' debe ser una lista de nombres exactos de variables (sin comodines).")
    prohibidas = {p.casefold() for p in protegidas}
    for nombre in valor:
        if nombre.casefold() in prohibidas:
            raise ErrorPlantilla(f"'entorno_pasar' no puede incluir {nombre!r}: es una clave o URL de panzuda.")
    return tuple(valor)


def leer_argv(valor: object, clave: str) -> tuple[str, ...]:
    if not isinstance(valor, list) or not valor or not all(isinstance(e, str) for e in valor):
        raise ErrorPlantilla(f"'{clave}' debe ser una lista no vacía de textos.")
    validar_programa(valor[0])
    for elemento in valor[1:]:
        marcadores(elemento)  # valida la sintaxis
    return tuple(valor)


def _parametro(nombre: str, tabla: object) -> ParametroCli:
    if not NOMBRE_MARCADOR.fullmatch(nombre):
        raise ErrorPlantilla(f"parámetro {nombre!r}: usa minúsculas, cifras y '_'.")
    if not isinstance(tabla, dict):
        raise ErrorPlantilla(f"parámetro {nombre!r}: debe ser una tabla.")
    desconocidas = set(tabla) - _CLAVES_PARAMETRO
    if desconocidas:
        raise ErrorPlantilla(f"parámetro {nombre!r}: claves desconocidas {sorted(desconocidas)}.")
    tipo = tabla.get("tipo", "texto")
    objetivo = tabla.get("objetivo", False)
    if not isinstance(objetivo, bool):
        raise ErrorPlantilla(f"parámetro {nombre!r}: 'objetivo' debe ser true o false.")
    descripcion = tabla.get("descripcion", "")
    if not isinstance(descripcion, str):
        raise ErrorPlantilla(f"parámetro {nombre!r}: 'descripcion' debe ser un texto.")
    if tipo == "texto":
        if "minimo" in tabla or "maximo" in tabla:
            raise ErrorPlantilla(f"parámetro {nombre!r}: 'minimo' y 'maximo' son para enteros.")
        patron = tabla.get("patron")
        if not isinstance(patron, str) or not patron:
            raise ErrorPlantilla(f"parámetro {nombre!r}: un texto necesita 'patron' (lista blanca).")
        try:
            re.compile(patron)
        except re.error as e:
            raise ErrorPlantilla(f"parámetro {nombre!r}: patrón inválido ({e}).") from None
        guion = tabla.get("guion", False)
        if not isinstance(guion, bool):
            raise ErrorPlantilla(f"parámetro {nombre!r}: 'guion' debe ser true o false.")
        p = ParametroCli(
            nombre, descripcion, "texto", patron=patron, guion=guion, defecto=tabla.get("defecto"), objetivo=objetivo
        )
    elif tipo == "entero":
        if "patron" in tabla or "guion" in tabla:
            raise ErrorPlantilla(f"parámetro {nombre!r}: 'patron' y 'guion' son para textos.")
        if objetivo:
            raise ErrorPlantilla(f"parámetro {nombre!r}: 'objetivo' solo vale para parámetros de texto.")
        for clave in ("minimo", "maximo"):
            if clave in tabla and not _entero(tabla[clave]):
                raise ErrorPlantilla(f"parámetro {nombre!r}: '{clave}' debe ser un entero.")
        p = ParametroCli(
            nombre,
            descripcion,
            "entero",
            minimo=tabla.get("minimo"),
            maximo=tabla.get("maximo"),
            defecto=tabla.get("defecto"),
        )
    else:
        raise ErrorPlantilla(f'parámetro {nombre!r}: \'tipo\' debe ser "texto" o "entero".')
    if p.defecto is not None:
        try:
            p.normalizar(p.defecto)
        except ErrorHerramienta as e:
            raise ErrorPlantilla(f"parámetro {nombre!r}: 'defecto' no es válido: {e}") from None
    return p


def leer_declaracion(nombre: str, tabla: object, protegidas: frozenset[str]) -> DeclaracionCli:
    """Valida ``[herramientas_cli.<nombre>]``. Lanza ErrorPlantilla con un mensaje para el usuario."""
    if not NOMBRE_HERRAMIENTA.fullmatch(nombre):
        raise ErrorPlantilla("el nombre debe empezar por minúscula y usar minúsculas, cifras y '_' (máx. 40).")
    if nombre in RESERVADOS:
        raise ErrorPlantilla(f"{nombre!r} es un nombre reservado (herramienta integrada o categoría).")
    if not isinstance(tabla, dict):
        raise ErrorPlantilla("debe ser una tabla.")
    desconocidas = set(tabla) - _CLAVES_CLI
    if desconocidas:
        raise ErrorPlantilla(f"claves desconocidas {sorted(desconocidas)}.")
    descripcion = tabla.get("descripcion")
    if not isinstance(descripcion, str) or not descripcion.strip():
        raise ErrorPlantilla("'descripcion' es obligatoria.")
    comando = leer_argv(tabla.get("comando"), "comando")
    crudos = tabla.get("parametros", {})
    if not isinstance(crudos, dict):
        raise ErrorPlantilla("'parametros' debe ser una tabla.")
    parametros = {n: _parametro(n, t) for n, t in crudos.items()}
    usados = {m for e in comando[1:] for m in marcadores(e)}
    if usados - set(parametros):
        raise ErrorPlantilla(f"marcadores sin parámetro declarado: {sorted(usados - set(parametros))}.")
    if set(parametros) - usados:
        raise ErrorPlantilla(f"parámetros que no usa el comando: {sorted(set(parametros) - usados)}.")
    red = tabla.get("red", False)
    if not isinstance(red, bool):
        raise ErrorPlantilla("'red' debe ser true o false.")
    return DeclaracionCli(
        nombre=nombre,
        descripcion=descripcion,
        comando=comando,
        timeout_s=leer_timeout(tabla, TIMEOUT_CLI_DEFECTO),
        parametros=parametros,
        entorno_pasar=leer_entorno_pasar(tabla, protegidas),
        red=red,
        exentos=_validar_red(comando, parametros, red, tabla.get("exentos")),
    )


def programa_red_fijo(argv: tuple[str, ...] | list[str]) -> str | None:
    """Programa de PROGRAMAS_RED en algún elemento fijo de un argv (F8 §2.5); los marcadores no cuentan."""
    for elemento in argv:
        programa = menciona_programa_red(re.sub(r"\{[a-z_][a-z0-9_]*\}", " ", elemento))
        if programa:
            return programa
    return None


def _validar_red(
    comando: tuple[str, ...], parametros: dict[str, ParametroCli], red: bool, exentos: object
) -> frozenset[int]:
    """Reglas de F8 §2.2 para la marca de red; devuelve los índices exentos."""
    if not red:
        programa = programa_red_fijo(comando)
        if programa:
            raise ErrorPlantilla(
                f"{programa} es una herramienta de red: declara red = true y marca qué parámetros son objetivos."
            )
        if any(p.objetivo for p in parametros.values()):
            raise ErrorPlantilla("'objetivo' solo se admite con red = true.")
        if exentos is not None:
            raise ErrorPlantilla("'exentos' solo se admite con red = true.")
        return frozenset()
    if not any(p.objetivo for p in parametros.values()):
        raise ErrorPlantilla("con red = true, al menos un parámetro debe tener objetivo = true.")
    for p in parametros.values():
        if p.objetivo and p.guion:
            raise ErrorPlantilla(
                f"parámetro {p.nombre!r}: en una herramienta de red, un objetivo no admite guion = true "
                "(un valor como '-iL=host' haría pasar una opción por objetivo)."
            )
    for p in parametros.values():
        if p.tipo == "entero" and (p.maximo is None or p.maximo >= LIMITE_DECIMAL):
            raise ErrorPlantilla(
                f"parámetro {p.nombre!r}: en una herramienta de red, un entero necesita 'maximo' menor que "
                f"{LIMITE_DECIMAL} (un decimal grande sirve como IPv4)."
            )
        if p.tipo == "texto" and not p.objetivo and p.guion and not es_lista_literal(p.patron or ""):
            raise ErrorPlantilla(
                f"parámetro {p.nombre!r}: con guion = true en una herramienta de red, el patrón debe ser una lista de "
                "literales (por ejemplo '-sS|-sT'): un patrón abierto deja pasar opciones como -iL, que leen "
                "objetivos de un archivo."
            )
        if p.tipo == "texto" and not p.objetivo and p.patron is not None and patron_admite_objetivo(p.patron):
            raise ErrorPlantilla(
                f"el patrón de {p.nombre!r} admite un nombre de host o una IP: márcalo objetivo = true o restríngelo."
            )
    if exentos is None:
        return frozenset()
    if not isinstance(exentos, list) or not all(isinstance(e, str) for e in exentos):
        raise ErrorPlantilla("'exentos' debe ser una lista de textos.")
    indices: set[int] = set()
    for texto in exentos:
        encontrados = [i for i, e in enumerate(comando[1:], start=1) if e == texto and not marcadores(e)]
        if not encontrados:
            raise ErrorPlantilla(f"'exentos': {texto!r} no es un elemento fijo del comando.")
        indices.update(encontrados)
    return frozenset(indices)


def herramienta_cli(decl: DeclaracionCli) -> Herramienta:
    def comando(args: dict[str, Any]) -> str | None:
        try:
            return shlex.join(decl.construir_argv(args))
        except ErrorHerramienta:
            return shlex.join(decl.comando)  # validar ya lo rechazó; defensa: la plantilla

    # La vista previa y la ejecución resuelven el programa por separado. Las dos excluyen el proyecto, así
    # que solo podría cambiar si alguien escribe fuera de él entre ambas (TOCTOU aceptado, spec §6.1 m-D).
    def vista_previa(args: dict[str, Any], ctx: Contexto) -> str:
        try:
            ruta = resolver_programa(decl.comando[0], path=ruta_path(), raiz=ctx.confinamiento.raiz)
        except ErrorHerramienta as e:
            ruta = f"(no disponible: {e})"
        return f"$ {comando(args)}\nprograma: {ruta}"

    async def ejecutar(args: dict[str, Any], ctx: Contexto) -> str:
        argv = decl.construir_argv(args)
        argv[0] = resolver_programa(argv[0], path=ruta_path(), raiz=ctx.confinamiento.raiz)
        r = await ejecutar_proceso(argv, ctx, decl.timeout_s, entorno_extra=entorno_pasado(decl.entorno_pasar))
        return formatear_resultado(r, decl.timeout_s)

    return Herramienta(
        nombre=decl.nombre,
        descripcion=decl.descripcion,
        parametros=decl.esquema(),
        categoria="ejecucion",
        ejecutar=ejecutar,
        comando=comando,
        vista_previa=vista_previa,
        origen="cli",
        objetivos_red=decl.objetivos if decl.red else None,
    )
