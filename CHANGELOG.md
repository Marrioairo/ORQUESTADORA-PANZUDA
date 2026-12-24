# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).

## [Sin publicar] · F6.1: Krishna
### Añadido
- `ejemplos/krishna-windows.toml` y `ejemplos/krishna-linux.toml`: cuatro herramientas de solo lectura que consultan la auditoría, el Shield y la bóveda de Krishna Security. No cambia el código de panzuda.

### Cambiado
- La documentación usa el nombre actual del sistema: Negrita OS.

## [0.18.0] - 2026-12-22 · F12.1: hooks
Spec: `docs/designs/2026-12-22-f121-hooks.md`.

### Añadido
- `[[hooks]]` en `config.toml`: programas tuyos que se ejecutan antes de una herramienta (y pueden bloquearla), después (y pueden añadir texto al resultado) y al terminar un turno. Valen también para los sub-agentes, `/auto`, `-p` y `/pruebas correr`.
- `/hooks` los lista y avisa de los que no van a funcionar. `/privacidad` los incluye.
- `/deshacer` sigue funcionando si un hook formatea lo que escribió panzuda.

### Cambiado
- git se ejecuta también sin `BASH_ENV`, `ENV`, `NODE_OPTIONS`, `PERL5OPT` ni `RUBYOPT`, y sin `PYTHONPATH` y similares si apuntan al proyecto.

## [0.17.1] - 2026-12-22 · Auditoría del repositorio
Spec: `docs/designs/2026-12-22-auditoria.md`.

### Seguridad
- Una regla `denegar` de lectura vale ahora para todo lo que muestra archivos: `buscar`, `listar`, `git_diff`, `git_estado`, `skill`, el diff que devuelven `editar` y `escribir_archivo` y el que se envía al pedir un mensaje a `/commit`. Antes solo se respetaba al pedir esa ruta por su nombre.
- El modelo no puede escribir en la configuración ni en los datos de panzuda, aunque arranques en una carpeta que los contenga. En modo `automatico`, un comando aún puede hacerlo.
- Más archivos sensibles: otras claves SSH, almacenes de claves, `.netrc`, `.npmrc`, `.pypirc`, `.kube/config`, `*.tfstate`, `*.tfvars`, `.git/config`…
- También se deniega `rm -rf /home/`.

### Corregido
- Un comando, una ruta o un patrón hostil ya no cuelga la política, `listar` ni `buscar`.
- Sin `rg`, `buscar` aplica la regex en un proceso aparte: una expresión catastrófica agota el tiempo en vez de congelar panzuda, y Ctrl+C funciona. Si tanto `rg` como Python están dentro de la carpeta donde arrancas (p. ej. tu carpeta personal), `buscar` da un error claro: instala uno fuera o arranca en el proyecto.
- `--resume` y el stream ya no pierden texto con separadores de línea Unicode (U+2028, U+0085).
- Un carácter Unicode incompleto o un nombre de archivo que no es UTF-8 ya no impide guardar la sesión ni seguir hablando con el modelo.
- Argumentos muy anidados, enteros enormes, `NaN` y esquemas MCP con `"type": ["string", "null"]` ya no terminan el turno.
- El `pattern` de las herramientas MCP busca, como manda JSON Schema.
- Un bucle de enlaces simbólicos ya no termina el turno en Python 3.11.
- Declarar una herramienta CLI llamada `git_estado`, `git_diff` o `git_log` da un error claro.

## [0.17.0] - 2026-12-21 · F12: skills

### Añadido
- **Skills:** carpetas con un `SKILL.md` (encabezado `name` y `description`) en `<carpeta de config.toml>/skills/` (usuario) o en `.panzuda/skills/` (proyecto). El modelo ve un catálogo corto en el prompt de sistema y carga el contenido, o un archivo de apoyo, con la nueva herramienta de lectura `skill` solo cuando lo necesita.
- **`/skills`** lista las skills cargadas; **`/skills recargar`** (y `/contexto recargar`) las vuelve a leer.
- Reglas por nombre: `denegar = ["skill(audit*)"]` o `["skill(*)"]`. En las skills de proyecto se aplican además las reglas de ruta (`lectura(.panzuda/**)`).
- Evento `SkillCargada`.

### Seguridad
- `skill` lee solo archivos regulares, de texto, no ocultos y no sensibles dentro de la carpeta real de la skill. Una carpeta o un `SKILL.md` que sea un enlace se ignora, y la carpeta se vuelve a comprobar en cada llamada.
- Una skill de usuario gana a una de proyecto con el mismo nombre. Si la carpeta de configuración está dentro del proyecto, sus skills cuentan como de proyecto.
- `skill` pasa a ser un nombre reservado: ninguna herramienta CLI ni servidor MCP puede llamarse así.

## [0.16.0] - 2026-12-21 · F11: modo plan y modo autónomo

### Añadido
- **Modo plan:** `/plan`, `/plan <tarea>`, `/plan aprobar` y `/plan salir`. En modo plan el modelo solo recibe herramientas de lectura (incluidas las de git) y termina con un plan; al aprobarlo, se ejecuta con todas las herramientas. El prompt muestra `[plan]` y `/tools` lo indica.
- **`-p --plan`:** devuelve el plan por stdout sin cambiar nada.
- **Modo autónomo:** `/auto [N] <objetivo>` encadena turnos hasta que el modelo escribe `OBJETIVO CUMPLIDO` con las pruebas en verde, o hasta una parada: fallo, Ctrl+C, 2 turnos sin avances, límite de turnos o de tiempo, o pruebas sin verificar. Nunca eleva permisos.
- Configuración `autonomo_max_turnos` (10 por defecto) y `autonomo_max_minutos` (60 por defecto).
- Eventos `TurnoCancelado`, `PlanPropuesto`, `AutoIniciado` y `AutoTerminado`.

## [0.15.0] - 2026-12-21 · F11.0: bus de eventos y registro de comandos

Refactor interno sin cambios visibles: prepara el modo plan, el modo autónomo, los hooks y otras interfaces.

### Añadido
- **Bus de eventos de la sesión** (`panzuda.eventos`):
  - eventos `TurnoIniciado`/`TurnoTerminado` (siempre emparejados, también con error o Ctrl+C), `PruebasTerminadas` y `CommitHecho`, además de los eventos de herramientas;
  - los suscriptores reciben copias, así que no pueden alterar lo que se ejecuta;
  - el fallo de un suscriptor no interrumpe el turno.

### Cambiado
- **Comandos `/…`:** se despachan desde un registro (`panzuda.comandos`) y sus manejadores viven en módulos temáticos. `repl.py` pasa de 1913 a 1349 líneas.

## [0.14.0] - 2026-12-20 · F10.1: integración con git

### Añadido
- Herramientas de lectura para el modelo: `git_estado`, `git_diff` (sin archivos sensibles) y `git_log`.
- **`/commit [mensaje]`:** commit solo de los archivos que cambió panzuda en la sesión, con `commit --only`, de modo que lo que tenías preparado no entra. Sin mensaje, el modelo propone uno en formato Conventional Commits.
- **`/git auto on|off`:** commit automático tras cada turno con cambios, incluidas las rondas del bucle de pruebas, y tras `/deshacer`.
- **`/rama <nombre>`** y **`/git`**.

### Seguridad
- git se busca fuera del proyecto y se ejecuta con un PATH y un `LD_LIBRARY_PATH` sin directorios del proyecto, sin variables `GIT_*` heredadas ni `LD_PRELOAD`.
- Se anulan siempre hooks, fsmonitor, pager, diff externo, textconv, gpg (los commits van sin firmar), submódulos y **todos los filtros**, venga de donde venga la configuración.
- Se rechaza la configuración que ejecuta programas en `.git/config` y cualquier archivo de configuración incluido que esté dentro del proyecto.
- Una instantánea tomada antes del primer turno detecta si el repositorio cambia de ubicación (`gitdir:`, alternates).
- No se usa git si el proyecto contiene tu carpeta personal.

## [0.13.0] - 2026-12-19 · F10: registro de cambios, /deshacer y bucle de pruebas

### Añadido
- **Registro de cambios:** `editar` y `escribir_archivo` guardan el contenido previo de cada archivo, agrupado por turno (también los sub-agentes). Sin git.
- **`/deshacer`** restaura los bytes exactos (BOM y CRLF incluidos) del último turno con cambios y borra los archivos creados; repetirlo retrocede. La siguiente petición avisa al modelo de qué se deshizo.
- **`/diff`** y **`/diff todo`**: cambios del último turno o de la sesión.
- **Comando de pruebas** en `.panzuda/pruebas.toml` (`comando`, `timeout_s`) o con `/pruebas comando`; se anuncia al modelo en el prompt de sistema.
- **`/pruebas auto [N]`:** bucle que ejecuta las pruebas tras un turno con cambios y devuelve los fallos al modelo hasta N correcciones, probando tras cada una. `/pruebas correr` las ejecuta a mano.

### Seguridad
- Un comando de pruebas que viene en el repositorio queda **propuesto** hasta que el usuario lo acepta (`/pruebas aceptar`); la aceptación se recuerda por la huella del comando y un cambio obliga a aceptarlo de nuevo. Un registro de aceptaciones ilegible no acepta nada.
- Las pruebas se ejecutan siempre a través de `ejecutar_comando` y la política de permisos (reglas `denegar`, programas de red, modo `solo_lectura`, confirmación), y Ctrl+C las cancela.
- `/deshacer` vuelve a comprobar el confinamiento y el contenido: no escribe fuera del directorio ni a través de un enlace cambiado, y no pisa un archivo que cambió después.

## [0.12.0] - 2026-12-19 · F9: modo privado por proyecto

### Añadido
- **Modo privado:** niveles `abierta`, `propia` y `local`, en `privacidad` de `config.toml`, `.panzuda/privacidad.toml` del proyecto, `--privacidad` y `/privacidad`. Manda el más restrictivo, y `/privacidad` nunca baja del suelo que fijen la config o el proyecto.
- `ubicacion` en los perfiles (`"propia"` o `"nube"`), en los agentes externos y en los servidores MCP (`"local"`, `"propia"` o `"nube"`, por defecto `"nube"`).
- `/privacidad` muestra el nivel y qué destinos se permiten; `/model` marca los bloqueados; aviso al arrancar.

### Seguridad
- Un único punto de control antes de cualquier petición a un modelo (activo, respaldo, sub-agentes, `/compactar`, `/model <perfil>`): si el nivel no lo permite, no se lee la clave ni se toca la red. El respaldo salta al siguiente permitido sin esperar.
- Lo local solo se demuestra con la URL: IP literales de loopback o red privada, o `localhost`. Formas raras (`127.1`, `0x7f.1`, `2130706433`, userinfo, caracteres no ASCII) cuentan como nube.
- El cliente de Anthropic ya no sigue redirecciones y, con nivel distinto de `abierta`, desactiva su telemetría OpenTelemetry. Hacia destinos locales, con nivel distinto de `abierta`, se ignoran los proxies del entorno.
- Agentes externos y MCP no permitidos no se lanzan; un MCP en marcha se desconecta al subir el nivel.
- Las sesiones registran su nivel (evento `privacidad`, repetido en los mensajes): reanudar desde otro directorio no lo baja. Un `.panzuda/privacidad.toml` inválido impide arrancar o reanudar.

## [0.11.0] - 2026-12-18 · F8.1: hallazgos e informe

### Añadido
- **`registrar_hallazgo`:** el modelo registra hallazgos (título, severidad, objetivo, descripción, recomendación) citando las evidencias que los respaldan. Quedan como líneas `hallazgo` en la cadena de evidencias. Categoría `escritura`; reglas por severidad (`registrar_hallazgo(informativa)`).
- Los resultados de las herramientas de red llegan al modelo con `[evidencia N]` delante, para poder citarlos.
- **`/hallazgos`** y **`/informe [ruta]`**: listado e informe en Markdown (resumen, detalle con SHA-256 de las salidas, actividad e integridad) de todas las cadenas del alcance cargado.

### Seguridad
- Un hallazgo solo se registra si cita llamadas de red terminadas en la sesión y su objetivo aparece en ellas (o es una IP dentro de una red escaneada) y sigue dentro del alcance. `verificar` comprueba lo mismo en el registro.
- El informe sanea todo lo que interpola: sin HTML, sin enlaces (tampoco automáticos), sin caracteres de control ni bidi, y la descripción va en un bloque de código que no se puede cerrar desde dentro.
- `/informe` crea el archivo con `O_EXCL` y permisos 0600, y lo borra si la escritura falla a medias.

## [0.10.0] - 2026-12-18 · F8: alcance obligatorio y evidencias

### Añadido
- **Alcance autorizado** (`--alcance`, `alcance = "RUTA"`, `/alcance cargar|quitar`): nombre, autorización, ventana de hasta 90 días, `incluir` y `excluir` (IP, CIDR, nombres y `*.dominio`). El archivo se lee una vez, desde fuera del proyecto, y su huella se recuerda: si cambia, el REPL pide confirmación y `-p` termina con el código 2.
- **Herramientas de red:** `red = true` y `objetivo = true` en las herramientas CLI (con `exentos` para elementos fijos); `red`, `objetivos` y `cuerpo` (peticiones HTTP enteras) en los servidores MCP. `/tools` las marca con `[red]`; `/mcp` y `/alcance` avisan de los servidores sin marca de red.
- **Evidencias** en `dir_datos()/evidencias/<alcance>/`: JSONL con cadena de hashes, una línea antes de cada llamada de red (`autorizada` o `denegada_*`) y otra al terminar (`resultado`, con el hash de la salida, también si se cancela). `/evidencias` verifica la cadena.

### Seguridad
- Ninguna herramienta de red se ejecuta sin alcance, fuera de la ventana o con un objetivo fuera de `incluir`, en `excluir` o no reconocible, en ningún modo de permisos, con reglas `permitir` ni con `t`. La comprobación se repite justo antes de ejecutar.
- Si la evidencia previa no se puede escribir, la herramienta no se ejecuta.
- Se rechazan las formas de IPv4 no canónicas (`0x08080808`, `10.1`, decimales), los prefijos de traducción IPv6 y las redes que se solapan con una exclusión.
- En las CLI de red, los parámetros que no son objetivo deben tener listas cerradas (se comprueban con sondas al cargar) y además se revisan en ejecución.
- En una CLI de red, un parámetro con `guion = true` que no es objetivo solo admite una lista de literales, para que no se cuele `-iL archivo`.
- En una CLI de red, el nombre de una opción (`-…` antes de `=`) no puede llevar letras que vengan de un parámetro, salvo que sea una lista de literales. Se comprueba en cada llamada, y así no se cuelan `-iL`, `-iR`, `--config` ni `-K`. Un objetivo no admite `guion = true`.
- En una CLI de red, ningún valor de texto puede llegar vacío (desplazaría los argumentos) ni con caracteres que no sean ASCII, y ningún valor puede pasar de 4096 caracteres.
- Los parámetros que no son objetivo tampoco pueden llevar `0` (0.0.0.0), nombres con `_` ni IPv6 con zona, y los enteros negativos se deniegan. En texto libre MCP, `Chrome/131.0.0.0` (User-Agent) ya no se toma por una IP.
- `ejecutar_comando` no lanza programas de red conocidos (`nmap`, `sqlmap`, `nuclei`…), y un agente externo no puede ser uno de ellos.

## [0.9.0] - 2026-12-17 · F5.6: cliente MCP por stdio

### Añadido
- **Servidores MCP** en `[mcp.<servidor>]`: panzuda los lanza por stdio, hace el handshake (`initialize`, versiones 2024-11-05 a 2025-11-25) y registra sus herramientas como `<servidor>__<herramienta>`, también para los sub-agentes. Pensado para **Burp Suite** a través del proxy stdio de la extensión oficial de PortSwigger.
- Opciones `timeout_s`, `arranque_s`, `auto`, `entorno_pasar`, `incluir`, `excluir`, `lectura` y `directorio`.
- `/mcp` (estado, programa, herramientas y últimos errores) y `/mcp conectar <servidor>`.
- Reglas por servidor: `permitir = ["burp(get_*)"]`, `denegar = ["burp(*)"]`.
- La opción `t` admite herramientas MCP: permite esa llamada exacta, con esos argumentos.

### Seguridad
- `resolver_programa` también rechaza un programa cuyo **directorio** real está dentro del proyecto, aunque el programa sea un enlace a otro sitio (por ejemplo `proyecto/.venv/bin/python` en el `PATH`). Antes, ese intérprete pasaba el filtro y leía `pyvenv.cfg` y `site-packages` del proyecto. Afecta también a las herramientas CLI y a los agentes externos de F5.5.
- Los servidores MCP nunca arrancan en el proyecto: su directorio es `directorio` o el del programa. Ningún argumento puede apuntar al proyecto. Con el proyecto en tu carpeta personal, no se conectan solos.
- El entorno de un servidor MCP no lleva rastro del proyecto: se quitan del `PATH` las entradas relativas o dentro del proyecto (un venv activado, por ejemplo), y `VIRTUAL_ENV`, `PYTHONPATH` o `NODE_PATH` si apuntan a él. Así el servidor, que arranca sin confirmación, no puede lanzar un `node` o un `python` escrito por el modelo.
- Sin capacidades de cliente (sin sampling, roots ni elicitation); entorno filtrado como en F5.5; líneas de hasta 16 MiB, 100 herramientas y esquemas de 16 KB por servidor; procesos cerrados al salir, también con Ctrl+C y en `-p`.

### Cambiado
- `/permisos` recorta y redacta las claves de sesión largas.

## [0.8.1] - 2026-12-17 · Programas del sistema por ruta absoluta

### Seguridad
- Ningún programa que panzuda lanza por su cuenta puede sustituirse por un ejecutable plantado en el proyecto, ni en Windows (que busca primero en el directorio actual) ni en Linux con un `PATH` que tenga entradas vacías o relativas. Afecta a:
  - `buscar` (`rg`), que es de lectura y no pide confirmación;
  - el shell de `ejecutar_comando` (`powershell.exe` y `bash`);
  - `taskkill`, al cancelar o al salir;
  - `/proveedor arrancar`.
- PowerShell y `taskkill` se lanzan desde `%SystemRoot%\System32`. `rg`, `bash` y el programa de `arranque` se buscan solo en directorios absolutos del `PATH` y fuera del proyecto.

### Cambiado
- `buscar` usa el motor de Python (más lento) si el único `rg` disponible está dentro del directorio de trabajo, por ejemplo al arrancar panzuda en tu carpeta personal.
- `/proveedor arrancar` rechaza un `arranque` con una ruta relativa o un `.bat`/`.cmd`, o cuyo programa solo esté dentro del directorio de trabajo, y explica por qué. Si arrancas panzuda en una carpeta amplia (tu carpeta personal o `/`), los programas que haya dentro de ella, como `~/.local/bin/llama-server`, también se rechazan: arráncalo en el proyecto.

## [0.8.0] - 2026-12-17 · F5.5: agentes externos y herramientas CLI

### Añadido
- **Agentes externos por CLI.** Un rol `[agentes.<rol>]` con `externo = [...]` ejecuta un programa en lugar de consultar un modelo.
  - El brief llega por stdin o en `{brief}`, y el stdout es el informe.
  - Un código distinto de 0 o un tiempo agotado (`timeout_s`, 600 s por defecto) se informa con stdout y stderr.
  - Va en paralelo con los demás sub-agentes y Ctrl+C mata el proceso.
- **Herramientas CLI declarativas** en `[herramientas_cli.<nombre>]`, con parámetros de texto con `patron` obligatorio o enteros con rango y valor por defecto.
- **`entorno_pasar`:** variables que se pasan al programa. Nunca pueden ser las claves de panzuda, y sus valores se redactan.
- **Reglas `agente_externo(<rol>)`** en `permitir` y `denegar`, y reglas con el nombre de cada herramienta CLI.

### Seguridad
- Los programas se ejecutan sin shell y se resuelven solo en directorios absolutos del `PATH`, nunca dentro del proyecto.
- En Windows no se ejecutan `.bat` ni `.cmd`.

### Cambiado
- `ejecutar_comando` usa el nuevo ejecutor común `ejecutar_proceso`, sin cambios de comportamiento.

### Corregido
- La salida de los procesos que no es UTF-8 (por ejemplo, el stderr de Python en cp1252 en Windows) se decodifica con la codificación local en lugar de salir con `\ufffd`. Si la salida ya contiene caracteres UTF-8 multibyte válidos, los bytes sueltos se siguen reemplazando, sin convertir el resto del texto en mojibake.

## [0.7.0] - 2026-12-17 · F5: sub-agentes

### Añadido
- **Herramienta `delegar(rol, brief)`.** Lanza un sub-agente con contexto limpio, su propio modelo y sus propias herramientas, y devuelve solo su informe final.
  - **Roles predefinidos:** `planificador` (lectura), `trabajador` (lectura, escritura y ejecución) y `revisor` Goldfish (lectura).
  - **Roles propios:** se ajustan o se crean en `[agentes.<rol>]`.
  - **Sin delegación anidada:** un sub-agente no puede delegar.
- **Paralelo.** Varias delegaciones del mismo paso se ejecutan a la vez, como mucho 4.
  - Ctrl+C las cancela y espera a que terminen todas.
  - Los informes ya terminados se conservan en el historial.
- **Permisos compartidos.** Las acciones de los sub-agentes pasan por la misma política, y las confirmaciones salen de una en una, con el rol delante.
  - Reglas `delegar(*)` y `delegar(<rol>)` en `denegar`, también desde `.panzuda/permisos.toml`.
  - En `solo_lectura` no se ofrece `delegar`.
- **Modelos.** `delegar_modelos` es la lista de modelos que el agente puede elegir para un sub-agente.
  - Un rol con modelo fijo no usa el respaldo salvo que tenga `respaldo = true`.
  - Si un sub-agente salta a otro modelo, el modelo del principal no cambia.
- **Uso de tokens por modelo.** El uso de cada sub-agente se registra en la sesión a nombre del modelo que lo consumió, aunque haya habido un salto o se haya cancelado. `/contexto` lo muestra.
- **Comando `/agentes`.**

## [0.6.0] - 2026-12-16 · F4.6: cadena continua

### Añadido
- **`"*"` en `respaldo`:** entran en la cadena todos los modelos declarados de todos los perfiles, en el orden del archivo, después de los que nombres.
- **El modelo elegido no sale de la cadena:** la cadena se conserva entre turnos y, tras un salto, se puede volver al modelo que elegiste. `/model` lo cambia.
- **Espera cuando fallan todos:** si en una vuelta fallan todos y alguno por límite o caída, se espera (10 s, 20 s, 40 s… hasta 300 s por espera) y se reintenta, sin volver a llamar a los que fallaron por saldo o clave. Tope de tiempo real `espera_respaldo_max_s` (1800 s por defecto; 0 lo desactiva). Ctrl+C cancela.

## [0.5.0] - 2026-12-16 · F4.5: Claude y respaldo entre proveedores

### Añadido
- **Proveedor `tipo = "anthropic"`** con el SDK oficial (`anthropic`):
  - Streaming de texto y de razonamiento (resumido), herramientas con `eager_input_streaming`, caché automática.
  - Pensamiento adaptativo y `esfuerzo`; los bloques de pensamiento firmados se guardan en la sesión y se reenvían sin cambios.
  - En los modelos que lo admiten: respaldo del servidor ante rechazos (`fallbacks: "default"`) y descarte de bloques que ya no encajan (`drop_block`).
  - Credencial por `clave_env` o, sin ella, la del SDK (`ANTHROPIC_API_KEY` o `ant auth login`). Siempre por HTTPS salvo a loopback.
  - Campos del perfil: `esfuerzo`, `max_tokens`, `pensamiento`, `reintentos`.
- **Respaldo automático** (`respaldo = ["perfil:modelo", ...]`): si el modelo activo falla por `sin_saldo`, clave, límite, caída, modelo inexistente o configuración, el mismo paso se repite con el siguiente de la lista (mismo modo de herramientas). Se avisa en la consola, el cambio se queda y se registra en la sesión. `respuesta_invalida` y Ctrl+C no saltan.
- **Error `sin_saldo`:** 402 o 429 por cuota agotada (también en APIs compatibles con OpenAI, como DeepSeek). En `-p` sale con código 2.

## [0.4.0] - 2026-12-16 · F4: sesiones, contexto y modo no interactivo

### Añadido
- **Sesiones JSONL** en `%LOCALAPPDATA%\panzuda\sesiones` o `~/.local/share/panzuda/sesiones`:
  - Se guardan **paso a paso**: si el proceso muere a mitad de una tarea, se conservan los pasos terminados.
  - Todo texto se redacta antes de llegar al disco (los argumentos, conservando el JSON). Permisos 0600/0700 en POSIX.
  - Lectura tolerante: las líneas rotas o manipuladas se descartan con aviso y el historial se repara entero.
  - Bloqueo del sistema operativo: una sesión solo la escribe un proceso.
  - `--resume [id]` (sin id: la más reciente de este directorio), `--sin-sesion`, `/sesion [lista | nueva | reanudar <id> | borrar <id>]`.
- **Instrucciones del proyecto:** se carga el primero que exista de `AGENTS.md`, `KRISHNA.md` o `CLAUDE.md` (configurable con `instrucciones_proyecto`), hasta 32 000 caracteres.
- **Contexto:** conteo de tokens (estimado o real), aviso al 80 % de `contexto`, `/contexto [recargar]`.
- **`/compactar [N]`:** resume los turnos antiguos con el modelo activo y conserva los últimos N. El resumen y la tarea original van al prompt de sistema, no al historial.
- **Uso y coste:** uso acumulado por modelo en la sesión; `precio_entrada` y `precio_salida` ($/Mtok) en el perfil para un coste estimado.
- **Modo no interactivo `-p "tarea"`** (o `-p -` para stdin): texto final a stdout, progreso a stderr, nunca pregunta (lo que requiere confirmación se deniega), `--timeout S`, códigos 0/1/2/130.

## [0.3.0] - 2026-12-16 · F3: edición y ejecución con permisos

### Añadido
- **Herramientas:**
  - `editar`: sustituye un fragmento que aparece exactamente una vez y devuelve el diff. Conserva `\r\n`, el BOM y los permisos.
  - `escribir_archivo`: crea o reescribe un archivo, con diff si ya existía.
  - `ejecutar_comando`: bash o PowerShell en el directorio de trabajo.
    - Sin `stdin`.
    - El entorno no incluye las variables de clave ni las de URL de los perfiles, ni `*_KEY`, `*_TOKEN`, `*SECRET*`…
    - Tiempo máximo de 120 s por defecto, hasta 600.
    - Al agotar el tiempo o al pulsar Ctrl+C se mata el árbol de procesos.
- **Reglas `permitir`/`denegar`:** en `config.toml` y en `.panzuda/permisos.toml`, donde el proyecto solo puede restringir.
  - Lista blanca de caracteres para autopermitir comandos.
  - `-EncodedCommand` siempre pregunta.
  - Denegados por defecto: borrados recursivos de la raíz o del perfil, formatear discos, `git push --force`, y escribir en `.env*`, `.git/` y `.panzuda/`.
- **Confirmación con vista previa:** diff coloreado, contenido o comando. Opciones:
  - `s`: sí.
  - `n [motivo]`: no, con un motivo opcional para el modelo.
  - `t`: permitir este comando o esta ruta exactos durante la sesión.
- **Comandos y opciones:** `/permisos [modo]` (pasar a `automatico` pide confirmación y avisa de lo que no se detecta) y `--permisos`.
- **`/proveedor arrancar <perfil>`:** arranca el servidor local del perfil (por ejemplo, llama-server de Bonsai) sin shell y lo detiene al salir.
- **Fixture `ejemplos/fallo_prueba/`** para el criterio de aceptación de F3.

### Cambiado
- En `solo_lectura` el modelo solo recibe las herramientas de lectura.
- El prompt de sistema explica cómo editar y ejecutar cuando esas herramientas están disponibles.

## [0.2.0] - 2026-12-16 · F2: bucle de agente y herramientas de solo lectura

### Añadido
- **Bucle de agente:** el modelo pide herramientas y el harness las ejecuta según los permisos y le devuelve el resultado, hasta 25 pasos.
  - Tras 2 respuestas inválidas seguidas, el turno termina con un error claro.
- **Tool calling:**
  - Nativo, en el formato de OpenAI y de Ollama.
  - Protocolo JSON de respaldo (`herramientas = "json"`) para modelos sin herramientas nativas, como los de 7B del puente Kaggle/Colab.
- **Herramientas:**
  - `leer_archivo`, con rango y números de línea.
  - `listar`, por glob.
  - `buscar`, con `rg` sin shell y una búsqueda en Python si `rg` no está instalado.
- **Confinamiento al directorio de trabajo:**
  - Se deniegan `..`, los enlaces simbólicos que salen fuera, las rutas absolutas externas, las rutas UNC y los flujos de datos alternativos de Windows.
- **Permisos (F2):**
  - Modos `solo_lectura`, `preguntar` y `automatico`.
  - Leer archivos con secretos pide confirmación en todos los modos, y `buscar` los excluye.
- **Resultados de herramientas:** se redactan y se truncan a 20 000 caracteres.
- **Comando `/tools`.**
- **Historial válido tras cancelar a mitad de un paso:** las llamadas pendientes reciben "cancelado por el usuario".

### Cambiado
- Cada petición lleva un prompt de sistema con el directorio de trabajo. Tres pruebas de F1 que comprobaban la lista exacta de mensajes, o un texto que mencionaba F1, se adaptaron a este requisito nuevo sin perder lo que comprueban.
- Los adaptadores fusionan los mensajes `user` consecutivos.

## [0.1.0] - 2026-12-16 · F1: proveedores y chat en streaming

### Añadido
- **Comando `panzuda`:** un REPL con historial de entrada, entrada multilínea (Alt+Enter) y salida en streaming. El razonamiento del modelo se muestra atenuado.
- **Interfaz `Provider`** con estos adaptadores:
  - API compatible con OpenAI: DeepSeek, OpenRouter, Gemini, OpenAI, el puente Kaggle/Colab y llama-server.
  - Ollama nativo.
  - Un proveedor simulado, solo para pruebas.
- **Perfiles de proveedor** en `config.toml`, guardado fuera del repo. Ver `config.ejemplo.toml`.
- **Comandos:**
  - `/model`: lista, consulta los modelos del servidor y cambia de modelo en caliente conservando el historial.
  - `/proveedor url`: fija la URL de un túnel.
  - `/ayuda` y `/salir`.
- **Ctrl+C** cancela el turno sin cerrar la sesión. Un turno cancelado o fallido no deja rastro en el historial.
- **Seguridad:**
  - Las claves solo se leen de variables de entorno o del `secrets.toml` del usuario.
  - Solo se envían por HTTPS o a loopback (D7).
  - No se siguen redirecciones.
  - Las claves se redactan en pantalla y en los errores.
- **Errores tipificados**, sin respuestas simuladas cuando no hay modelo (RNF-05).
- **CI** en Ubuntu y Windows con Python 3.11 y 3.13 (ruff y pytest).

### Pendiente de verificar
- Ctrl+C en una consola real de Windows. La prueba de integración con SIGINT solo corre en Linux.
- Conversación real con DeepSeek API y con el puente Kaggle/Colab (criterio de aceptación F1.1). Necesita las claves y los modelos del usuario.
