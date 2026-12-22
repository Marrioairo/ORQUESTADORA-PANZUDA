"""Carga y validación de la configuración del usuario (spec §3.2, §3.3).

La configuración vive FUERA del repositorio:
- Windows: %APPDATA%\\panzuda\\config.toml
- Linux:   $XDG_CONFIG_HOME/panzuda/config.toml o ~/.config/panzuda/config.toml
``PANZUDA_CONFIG`` permite apuntar a otro archivo (útil en pruebas).
"""

from __future__ import annotations

import os
import re
import stat
import sys
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from panzuda.seguridad import es_loopback, host_de, is_secure_endpoint

if TYPE_CHECKING:
    from panzuda.privacidad import Privacidad

TIPOS = ("openai", "ollama", "anthropic")
TODOS = "*"  # en respaldo: todos los modelos declarados (F4.6 §2.1)
URL_ANTHROPIC = "https://api.anthropic.com"
NIVELES_ESFUERZO = ("low", "medium", "high", "xhigh", "max")
MODOS_PENSAMIENTO = ("adaptativo", "omitir")
MODOS_HERRAMIENTAS = ("nativo", "json", "ninguno")
MODOS_RAZONAMIENTO = ("nunca", "dentro_del_turno", "siempre")
MODOS_PERMISOS = ("solo_lectura", "preguntar", "automatico")

EJEMPLO = """\
modelo_por_defecto = "deepseek:deepseek-chat"

[proveedores.deepseek]
tipo = "openai"
base_url = "https://api.deepseek.com/v1"
clave_env = "DEEPSEEK_API_KEY"
herramientas = "nativo"
reenviar_razonamiento = "siempre"
modelos = ["deepseek-chat", "deepseek-reasoner"]
"""


class ErrorConfig(Exception):
    """Configuración ausente o inválida. El mensaje está pensado para el usuario."""


class ErrorClaveAusente(ErrorConfig):
    """El perfil declara clave_env pero la clave está vacía o no existe (error ``autenticacion``)."""


def dir_config() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "panzuda"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "panzuda"


def ruta_config() -> Path:
    explicita = os.environ.get("PANZUDA_CONFIG")
    return Path(explicita) if explicita else dir_config() / "config.toml"


@dataclass
class Perfil:
    nombre: str
    tipo: str
    base_url: str | None = None
    base_url_env: str | None = None
    clave_env: str | None = None
    herramientas: str = "nativo"
    contexto: int | None = None
    modelos: list[str] = field(default_factory=list)
    timeout_lectura_s: float = 300.0
    uso_en_stream: bool = True
    reenviar_razonamiento: str = "nunca"
    arranque: list[str] | None = None
    # Precios en dólares por millón de tokens (opcionales): coste estimado en /contexto (F4 §5).
    precio_entrada: float | None = None
    precio_salida: float | None = None
    # Solo tipo "anthropic" (F4.5 §2.1).
    esfuerzo: str | None = None
    max_tokens: int = 64000
    pensamiento: str = "adaptativo"
    reintentos: int = 2
    # Modo privado (F9 §2.1): "propia" (servidor tuyo que no es local) o "nube". "local" solo se deriva de la URL.
    ubicacion: str | None = None

    def resolver_url(self, sobrescrita: str | None = None, entorno: Mapping[str, str] | None = None) -> str:
        """URL efectiva: /proveedor url > variable base_url_env > base_url (D8)."""
        entorno = os.environ if entorno is None else entorno
        url = sobrescrita
        if not url and self.base_url_env:
            url = entorno.get(self.base_url_env, "").strip() or None
        if not url:
            url = self.base_url
        if not url and self.tipo == "anthropic":
            url = URL_ANTHROPIC
        if not url:
            pista = f" o define la variable {self.base_url_env}" if self.base_url_env else ""
            raise ErrorConfig(f"El perfil '{self.nombre}' no tiene URL: usa /proveedor url {self.nombre} <url>{pista}.")
        validar_url(url, f"perfil '{self.nombre}'")
        return url.rstrip("/")


@dataclass
class Config:
    ruta: Path
    perfiles: dict[str, Perfil]
    modelo_por_defecto: str | None = None
    permisos: str = "preguntar"
    secretos: dict[str, str] = field(default_factory=dict)
    avisos: list[str] = field(default_factory=list)
    permitir: list[str] = field(default_factory=list)
    denegar: list[str] = field(default_factory=list)
    entorno_excluir: list[str] = field(default_factory=list)  # se suma a la lista por defecto
    instrucciones_proyecto: list[str] = field(default_factory=lambda: ["AGENTS.md", "KRISHNA.md", "CLAUDE.md"])
    # Cadena de respaldo "perfil:modelo" si el modelo activo se queda sin saldo o falla (F4.5 §3).
    respaldo: list[str] = field(default_factory=list)
    # Tope de tiempo real esperando cuando fallan todos los de la cadena; 0 = sin espera (F4.6 §2.3).
    espera_respaldo_max_s: int = 1800
    # Límites por defecto de /auto (F11 §2.3).
    autonomo_max_turnos: int = 10
    autonomo_max_minutos: int = 60
    # Roles de sub-agente del usuario, ya validados: {rol: {clave: valor}} (F5 §2.8).
    agentes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Modelos que el agente puede pedir con el argumento ``modelo`` de delegar (F5 §2.2).
    delegar_modelos: list[str] = field(default_factory=list)
    # Herramientas CLI declarativas ya validadas: {nombre: DeclaracionCli} (F5.5 §2.4).
    herramientas_cli: dict[str, Any] = field(default_factory=dict)
    mcp: dict[str, Any] = field(default_factory=dict)  # [mcp.<servidor>] (F5.6)
    hooks: list[Any] = field(default_factory=list)  # [[hooks]]: DeclaracionHook (F12.1 §2.1)
    # Archivo de alcance que se carga al arrancar (F8 §2.8); relativo al directorio de config.toml.
    alcance: Path | None = None
    # Nivel de privacidad compartido por todos los proveedores (F9 §2.4).
    privacidad: Privacidad = field(default_factory=lambda: _privacidad_nueva())

    def cadena(self, principal: str) -> list[str]:
        """El principal y después ``respaldo`` con ``"*"`` expandido, sin duplicados (F4.6 §2.2)."""
        if not self.respaldo:
            return [principal]
        salida = [principal]
        for entrada in self.respaldo:
            candidatos = self._declarados() if entrada == TODOS else [_normalizar(entrada, self.perfiles)]
            salida.extend(c for c in candidatos if c not in salida)
        return salida

    def _declarados(self) -> list[str]:
        return [f"{nombre}:{modelo}" for nombre, perfil in self.perfiles.items() for modelo in perfil.modelos]

    def variables_protegidas(self) -> frozenset[str]:
        """clave_env y base_url_env de todos los perfiles: nunca llegan a ejecutar_comando (spec §5)."""
        return _protegidas(self.perfiles)

    def clave(self, perfil: Perfil, entorno: Mapping[str, str] | None = None) -> str | None:
        """Valor de la clave del perfil: variable de entorno o secrets.toml. ``None`` si no usa clave.

        Lanza ErrorConfig si el perfil declara ``clave_env`` pero la clave está vacía o ausente.
        """
        if not perfil.clave_env:
            return None
        entorno = os.environ if entorno is None else entorno
        valor = (entorno.get(perfil.clave_env) or self.secretos.get(perfil.clave_env) or "").strip()
        if not valor:
            raise ErrorClaveAusente(
                f"El perfil '{perfil.nombre}' necesita la variable {perfil.clave_env}, que está vacía o no existe."
            )
        return valor


def _privacidad_nueva(nivel: str = "abierta", origen: str = "configuración") -> Privacidad:
    from panzuda.privacidad import Privacidad

    return Privacidad(nivel, origen)


def validar_url(url: str, donde: str) -> None:
    try:
        partes = urlsplit(url)
    except ValueError as e:
        raise ErrorConfig(f"URL inválida en {donde}: {e}") from None
    if partes.scheme not in ("http", "https") or not partes.hostname:
        raise ErrorConfig(f"URL inválida en {donde}: debe empezar por http:// o https:// e incluir un host.")


def comprobar_envio_clave(perfil: Perfil, url: str, tiene_clave: bool) -> None:
    """Regla D7: nunca se envía una clave por HTTP salvo a loopback."""
    if tiene_clave and not is_secure_endpoint(url):
        raise ErrorConfig(
            f"El perfil '{perfil.nombre}' usa clave y su URL es HTTP a un host que no es loopback "
            f"({host_de(url)}). La clave solo se envía por HTTPS: usa https:// o quita clave_env "
            "si ese servidor no la necesita."
        )


def _validar_arranque(nombre: str, perfil: Perfil) -> None:
    if perfil.arranque is None:
        return
    if not perfil.base_url or not es_loopback(host_de(perfil.base_url)):
        raise ErrorConfig(f"Perfil '{nombre}': 'arranque' solo se permite si base_url es loopback.")
    args = perfil.arranque
    for i, arg in enumerate(args):
        valor = None
        if arg == "--host" and i + 1 < len(args):
            valor = args[i + 1]
        elif arg.startswith("--host="):
            valor = arg.split("=", 1)[1]
        if valor is not None and not es_loopback(valor):
            raise ErrorConfig(f"Perfil '{nombre}': 'arranque' enlaza a {valor}; solo se permite loopback.")


def _perfil_desde(nombre: str, datos: object) -> Perfil:
    if not isinstance(datos, dict):
        raise ErrorConfig(f"[proveedores.{nombre}] debe ser una tabla.")
    conocidos = set(Perfil.__dataclass_fields__) - {"nombre"}
    desconocidos = set(datos) - conocidos
    if desconocidos:
        raise ErrorConfig(f"Perfil '{nombre}': claves desconocidas {sorted(desconocidos)}.")
    try:
        perfil = Perfil(nombre=nombre, **datos)
    except TypeError as e:
        raise ErrorConfig(f"Perfil '{nombre}': {e}") from None

    def debe(cond: bool, msg: str) -> None:
        if not cond:
            raise ErrorConfig(f"Perfil '{nombre}': {msg}")

    debe(perfil.tipo in TIPOS, f"tipo debe ser uno de {TIPOS}.")
    debe(perfil.herramientas in MODOS_HERRAMIENTAS, f"herramientas debe ser uno de {MODOS_HERRAMIENTAS}.")
    debe(
        perfil.reenviar_razonamiento in MODOS_RAZONAMIENTO,
        f"reenviar_razonamiento debe ser uno de {MODOS_RAZONAMIENTO}.",
    )
    debe(bool(perfil.base_url or perfil.base_url_env) or perfil.tipo == "anthropic", "falta base_url o base_url_env.")
    debe(
        perfil.ubicacion in (None, "propia", "nube"),
        'ubicacion debe ser "propia" o "nube" (lo local se deduce de la URL: no se puede declarar).',
    )
    if perfil.tipo == "anthropic":
        _validar_anthropic(perfil, debe)
    debe(
        isinstance(perfil.modelos, list) and all(isinstance(m, str) for m in perfil.modelos),
        "modelos debe ser una lista de textos.",
    )
    debe(
        isinstance(perfil.timeout_lectura_s, int | float) and perfil.timeout_lectura_s > 0,
        "timeout_lectura_s debe ser un número positivo.",
    )
    debe(
        perfil.arranque is None
        or (isinstance(perfil.arranque, list) and all(isinstance(a, str) for a in perfil.arranque)),
        "arranque debe ser una lista de textos.",
    )
    debe(
        perfil.contexto is None or (isinstance(perfil.contexto, int) and perfil.contexto > 0),
        "contexto debe ser un entero positivo (tokens).",
    )
    for campo in ("precio_entrada", "precio_salida"):
        valor = getattr(perfil, campo)
        debe(
            valor is None or (isinstance(valor, int | float) and not isinstance(valor, bool) and valor >= 0),
            f"{campo} debe ser un número >= 0 (dólares por millón de tokens).",
        )
    if perfil.base_url:
        validar_url(perfil.base_url, f"perfil '{nombre}'")
    _validar_arranque(nombre, perfil)
    return perfil


def _validar_anthropic(perfil: Perfil, debe: Callable[[bool, str], None]) -> None:
    debe(perfil.herramientas == "nativo", 'un perfil anthropic usa herramientas = "nativo".')
    debe(
        perfil.esfuerzo is None or perfil.esfuerzo in NIVELES_ESFUERZO, f"esfuerzo debe ser uno de {NIVELES_ESFUERZO}."
    )
    debe(_entero_positivo(perfil.max_tokens), "max_tokens debe ser un entero positivo.")
    debe(perfil.pensamiento in MODOS_PENSAMIENTO, f"pensamiento debe ser uno de {MODOS_PENSAMIENTO}.")
    debe(
        isinstance(perfil.reintentos, int) and 0 <= perfil.reintentos <= 10, "reintentos debe ser un entero de 0 a 10."
    )


def _entero_positivo(valor: object) -> bool:
    return isinstance(valor, int) and not isinstance(valor, bool) and valor > 0


def _cargar_secretos(ruta: Path) -> dict[str, str]:
    """Lee secrets.toml SOLO del directorio de configuración del usuario, nunca de junto a un
    --config arbitrario (que podría estar dentro de un repositorio)."""
    if not ruta.exists():
        return {}
    if sys.platform != "win32":
        modo = ruta.stat().st_mode
        if modo & (stat.S_IRWXG | stat.S_IRWXO):
            raise ErrorConfig(f"{ruta} es accesible por otros usuarios; no se usará. Corrígelo con: chmod 600 {ruta}")
    try:
        datos = tomllib.loads(ruta.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ErrorConfig(f"{ruta} no es TOML válido: {e}") from None
    return {k: v for k, v in datos.items() if isinstance(v, str)}


def _protegidas(perfiles: Mapping[str, Perfil]) -> frozenset[str]:
    nombres = set()
    for perfil in perfiles.values():
        nombres.update(n for n in (perfil.clave_env, perfil.base_url_env) if n)
    return frozenset(nombres)


def cargar(ruta: Path | None = None) -> Config:
    """Carga la configuración. Si el archivo no existe devuelve una Config vacía con un aviso."""
    ruta = ruta or ruta_config()
    if not ruta.exists():
        return Config(
            ruta=ruta,
            perfiles={},
            avisos=[f"No existe {ruta}. Crea ese archivo con tus perfiles de proveedor, por ejemplo:\n{EJEMPLO}"],
        )
    try:
        datos = tomllib.loads(ruta.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ErrorConfig(f"{ruta} no es TOML válido: {e}") from None

    conocidas = {
        "modelo_por_defecto",
        "permisos",
        "proveedores",
        "permitir",
        "denegar",
        "entorno_excluir",
        "instrucciones_proyecto",
        "respaldo",
        "espera_respaldo_max_s",
        "autonomo_max_turnos",
        "autonomo_max_minutos",
        "agentes",
        "delegar_modelos",
        "herramientas_cli",
        "mcp",
        "hooks",
        "alcance",
        "privacidad",
    }
    desconocidas = set(datos) - conocidas
    if desconocidas:
        raise ErrorConfig(f"{ruta}: claves desconocidas {sorted(desconocidas)}.")
    proveedores = datos.get("proveedores", {})
    if not isinstance(proveedores, dict):
        raise ErrorConfig(f"{ruta}: [proveedores] debe ser una tabla.")
    perfiles = {n: _perfil_desde(n, d) for n, d in proveedores.items()}

    permisos = datos.get("permisos", "preguntar")
    if permisos not in MODOS_PERMISOS:
        raise ErrorConfig(f"{ruta}: permisos debe ser uno de {MODOS_PERMISOS}.")

    listas: dict[str, list[str]] = {}
    for clave in ("permitir", "denegar", "entorno_excluir", "instrucciones_proyecto", "respaldo", "delegar_modelos"):
        valor = datos.get(clave, [])
        if not isinstance(valor, list) or not all(isinstance(x, str) and x.strip() for x in valor):
            raise ErrorConfig(f"{ruta}: '{clave}' debe ser una lista de textos no vacíos.")
        listas[clave] = valor
    from panzuda.permisos import ErrorReglas, parsear_reglas

    # Antes que las reglas: sus nombres son sujetos válidos (F5.5 §2.4).
    herramientas_cli = _herramientas_cli(datos.get("herramientas_cli", {}), perfiles, ruta)
    mcp = _mcp(datos.get("mcp", {}), perfiles, frozenset(herramientas_cli), ruta)  # servidores: sujetos (F5.6 §2.4)
    try:
        parsear_reglas(listas["permitir"] + listas["denegar"], frozenset(herramientas_cli) | frozenset(mcp))
    except ErrorReglas as e:
        raise ErrorConfig(f"{ruta}: {e}.") from None

    config = Config(
        ruta=ruta,
        perfiles=perfiles,
        permisos=permisos,
        secretos=_cargar_secretos(dir_config() / "secrets.toml"),
        permitir=listas["permitir"],
        denegar=listas["denegar"],
        entorno_excluir=listas["entorno_excluir"],
        herramientas_cli=herramientas_cli,
        mcp=mcp,
        hooks=_hooks(datos.get("hooks", []), ruta),
    )
    if "privacidad" in datos:
        from panzuda.privacidad import NIVELES

        if datos["privacidad"] not in NIVELES:
            raise ErrorConfig(f"{ruta}: 'privacidad' debe ser uno de {', '.join(NIVELES)}.")
        config.privacidad = _privacidad_nueva(datos["privacidad"], ruta.name)
    if "instrucciones_proyecto" in datos:
        if any("/" in n or "\\" in n or n in (".", "..") for n in listas["instrucciones_proyecto"]):
            raise ErrorConfig(f"{ruta}: 'instrucciones_proyecto' solo admite nombres de archivo, sin rutas.")
        config.instrucciones_proyecto = listas["instrucciones_proyecto"]
    if listas["respaldo"].count(TODOS) > 1:
        raise ErrorConfig(f"{ruta}: respaldo: {TODOS!r} solo puede aparecer una vez.")
    for entrada in listas["respaldo"]:
        if entrada == TODOS:
            continue
        try:
            separar_modelo(entrada, perfiles)
        except ErrorConfig as e:
            raise ErrorConfig(f"{ruta}: respaldo {entrada!r}: {e}") from None
    config.respaldo = listas["respaldo"]
    espera = datos.get("espera_respaldo_max_s", config.espera_respaldo_max_s)
    if isinstance(espera, bool) or not isinstance(espera, int) or espera < 0:
        raise ErrorConfig(f"{ruta}: 'espera_respaldo_max_s' debe ser un entero ≥ 0 (segundos).")
    config.espera_respaldo_max_s = espera
    for clave, maximo in (("autonomo_max_turnos", 50), ("autonomo_max_minutos", 1440)):
        valor = datos.get(clave, getattr(config, clave))
        if isinstance(valor, bool) or not isinstance(valor, int) or not 1 <= valor <= maximo:
            raise ErrorConfig(f"{ruta}: '{clave}' debe ser un entero de 1 a {maximo}.")
        setattr(config, clave, valor)
    for entrada in listas["delegar_modelos"]:
        try:
            separar_modelo(entrada, perfiles)
        except ErrorConfig as e:
            raise ErrorConfig(f"{ruta}: delegar_modelos {entrada!r}: {e}") from None
    config.delegar_modelos = listas["delegar_modelos"]
    config.agentes = _agentes(datos.get("agentes", {}), perfiles, ruta)
    if "alcance" in datos:
        alcance = datos["alcance"]
        if not isinstance(alcance, str) or not alcance.strip():
            raise ErrorConfig(f"{ruta}: 'alcance' debe ser la ruta de un archivo de alcance.")
        config.alcance = ruta.parent / Path(alcance).expanduser()
    defecto = datos.get("modelo_por_defecto")
    if defecto is None:
        config.avisos.append("No hay modelo_por_defecto: elige uno con /model perfil:modelo.")
    else:
        try:
            separar_modelo(defecto, perfiles)
            config.modelo_por_defecto = defecto
        except ErrorConfig as e:
            config.avisos.append(f"modelo_por_defecto no es válido ({e}). Elige uno con /model.")
    if not perfiles:
        config.avisos.append(f"{ruta} no define ningún perfil en [proveedores].")
    return config


_NOMBRE_ROL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_CLAVES_ROL = {"descripcion", "prompt", "herramientas", "modelo", "max_pasos", "respaldo"}
_CLAVES_EXTERNO = {"descripcion", "externo", "entrada", "timeout_s", "entorno_pasar", "ubicacion"}
UBICACIONES_PROCESO = ("local", "propia", "nube")  # agentes externos y MCP (F9 §2.1)
TIMEOUT_EXTERNO_DEFECTO = 600


def _herramientas_cli(datos: object, perfiles: Mapping[str, Perfil], ruta: Path) -> dict[str, Any]:
    """Valida ``[herramientas_cli.<nombre>]`` (F5.5 §2.4)."""
    from panzuda.herramientas.cli import ErrorPlantilla, leer_declaracion

    if not isinstance(datos, dict):
        raise ErrorConfig(f"{ruta}: [herramientas_cli] debe ser una tabla de herramientas.")
    salida: dict[str, Any] = {}
    for nombre, tabla in datos.items():
        try:
            salida[nombre] = leer_declaracion(nombre, tabla, _protegidas(perfiles))
        except ErrorPlantilla as e:
            raise ErrorConfig(f"{ruta}: [herramientas_cli.{nombre}]: {e}") from None
    return salida


def _mcp(datos: object, perfiles: Mapping[str, Perfil], cli: frozenset[str], ruta: Path) -> dict[str, Any]:
    """Valida ``[mcp.<servidor>]`` (F5.6 §2.1)."""
    from panzuda.herramientas.cli import ErrorPlantilla
    from panzuda.mcp import leer_declaracion_mcp

    if not isinstance(datos, dict):
        raise ErrorConfig(f"{ruta}: [mcp] debe ser una tabla de servidores.")
    salida: dict[str, Any] = {}
    for nombre, tabla in datos.items():
        try:
            salida[nombre] = leer_declaracion_mcp(nombre, tabla, _protegidas(perfiles), cli)
        except ErrorPlantilla as e:
            raise ErrorConfig(f"{ruta}: [mcp.{nombre}]: {e}") from None
    return salida


def _hooks(datos: object, ruta: Path) -> list[Any]:
    """Valida ``[[hooks]]`` (F12.1 §2.1)."""
    from panzuda.herramientas.cli import ErrorPlantilla
    from panzuda.hooks import leer_hooks

    try:
        return list(leer_hooks(datos))
    except ErrorPlantilla as e:
        raise ErrorConfig(f"{ruta}: {e}") from None


def _agente_externo(nombre: str, tabla: dict[str, Any], perfiles: Mapping[str, Perfil], donde: str) -> dict[str, Any]:
    """Rol con ``externo`` (F5.5 §2.6): un programa en lugar de un modelo."""
    from panzuda.herramientas.cli import ErrorPlantilla, leer_argv, leer_entorno_pasar, leer_timeout, marcadores
    from panzuda.subagentes import ROLES_PREDEFINIDOS

    if nombre in ROLES_PREDEFINIDOS:
        raise ErrorConfig(f"{donde}: un rol predefinido no puede ser externo.")
    desconocidas = set(tabla) - _CLAVES_EXTERNO
    if desconocidas:
        raise ErrorConfig(f"{donde}: un rol externo no admite {sorted(desconocidas)}.")
    if not (isinstance(tabla.get("descripcion"), str) and tabla["descripcion"].strip()):
        raise ErrorConfig(f"{donde}: un rol externo necesita 'descripcion'.")
    entrada = tabla.get("entrada", "stdin")
    if entrada not in ("stdin", "argumento"):
        raise ErrorConfig(f'{donde}: \'entrada\' debe ser "stdin" o "argumento".')
    try:
        argv = leer_argv(tabla.get("externo"), "externo")
        usados = [m for e in argv[1:] for m in marcadores(e)]
        timeout = leer_timeout(tabla, TIMEOUT_EXTERNO_DEFECTO)
        entorno = leer_entorno_pasar(tabla, _protegidas(perfiles))
    except ErrorPlantilla as e:
        raise ErrorConfig(f"{donde}: {e}") from None
    if any(m != "brief" for m in usados):
        raise ErrorConfig(f"{donde}: el único marcador admitido es {{brief}}.")
    from panzuda.herramientas.cli import programa_red_fijo

    programa = programa_red_fijo(argv)
    if programa:
        raise ErrorConfig(
            f"{donde}: un agente externo no puede ser una herramienta de red ({programa}): "
            "decláralo en [herramientas_cli] con red = true."
        )
    ubicacion = tabla.get("ubicacion", "nube")
    if ubicacion not in UBICACIONES_PROCESO:
        raise ErrorConfig(f'{donde}: \'ubicacion\' debe ser "local", "propia" o "nube".')
    esperado = 1 if entrada == "argumento" else 0
    if len(usados) != esperado:
        raise ErrorConfig(
            f'{donde}: con entrada = "argumento", {{brief}} debe aparecer una vez'
            if entrada == "argumento"
            else f'{donde}: con entrada = "stdin" no se usa {{brief}}'
        )
    return {
        "descripcion": tabla["descripcion"],
        "externo": list(argv),
        "entrada": entrada,
        "timeout_s": timeout,
        "entorno_pasar": list(entorno),
        "ubicacion": ubicacion,
    }


def _agentes(datos: object, perfiles: Mapping[str, Perfil], ruta: Path) -> dict[str, dict[str, Any]]:
    """Valida ``[agentes.<rol>]`` (F5 §2.8). El modelo solo se valida con separar_modelo, como respaldo."""
    from panzuda.subagentes import CATEGORIAS_ROL, ROLES_PREDEFINIDOS

    if not isinstance(datos, dict):
        raise ErrorConfig(f"{ruta}: [agentes] debe ser una tabla de roles.")
    salida: dict[str, dict[str, Any]] = {}
    for nombre, tabla in datos.items():
        donde = f"{ruta}: [agentes.{nombre}]"
        if not _NOMBRE_ROL.fullmatch(nombre):
            raise ErrorConfig(f"{donde}: el nombre debe ser minúsculas, cifras, '_' o '-' (máx. 32).")
        if not isinstance(tabla, dict):
            raise ErrorConfig(f"{donde} debe ser una tabla.")
        if "externo" in tabla:
            salida[nombre] = _agente_externo(nombre, tabla, perfiles, donde)
            continue
        desconocidas = set(tabla) - _CLAVES_ROL
        if desconocidas:
            raise ErrorConfig(f"{donde}: claves desconocidas {sorted(desconocidas)}.")
        for clave in ("descripcion", "prompt", "modelo"):
            if clave in tabla and not (isinstance(tabla[clave], str) and tabla[clave].strip()):
                raise ErrorConfig(f"{donde}: '{clave}' debe ser un texto no vacío.")
        if nombre not in ROLES_PREDEFINIDOS and not ("prompt" in tabla and "descripcion" in tabla):
            raise ErrorConfig(f"{donde}: un rol nuevo necesita 'prompt' y 'descripcion'.")
        herramientas = tabla.get("herramientas", [])
        if (
            not isinstance(herramientas, list)
            or not all(h in CATEGORIAS_ROL for h in herramientas)
            or len(set(herramientas)) != len(herramientas)
        ):
            raise ErrorConfig(f"{donde}: 'herramientas' debe ser una lista sin repetir de {list(CATEGORIAS_ROL)}.")
        pasos = tabla.get("max_pasos", 25)
        if isinstance(pasos, bool) or not isinstance(pasos, int) or not 1 <= pasos <= 100:
            raise ErrorConfig(f"{donde}: 'max_pasos' debe ser un entero entre 1 y 100.")
        if "respaldo" in tabla and not isinstance(tabla["respaldo"], bool):
            raise ErrorConfig(f"{donde}: 'respaldo' debe ser true o false.")
        if "modelo" in tabla:
            try:
                separar_modelo(tabla["modelo"], perfiles)
            except ErrorConfig as e:
                raise ErrorConfig(f"{donde}: modelo: {e}") from None
        salida[nombre] = dict(tabla)
    return salida


def _normalizar(texto: str, perfiles: Mapping[str, Perfil]) -> str:
    perfil, modelo = separar_modelo(texto, perfiles)
    return f"{perfil}:{modelo}"


def separar_modelo(texto: str, perfiles: Mapping[str, Perfil]) -> tuple[str, str]:
    """Convierte 'perfil:modelo' en (perfil, modelo). El modelo puede contener ':' (p. ej. qwen2.5-coder:7b)."""
    perfil, sep, modelo = texto.partition(":")
    if not sep or not perfil or not modelo:
        raise ErrorConfig(f"'{texto}' no tiene la forma perfil:modelo.")
    if perfil not in perfiles:
        raise ErrorConfig(f"no existe el perfil '{perfil}'. Perfiles: {', '.join(sorted(perfiles)) or 'ninguno'}.")
    return perfil, modelo
