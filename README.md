# ORQUESTADORA-PANZUDA

Harness de agentes para la consola, que trabaja con tus propios modelos: Ollama local, APIs compatibles con OpenAI, como DeepSeek, y Claude (API de Anthropic).

Escribes una tarea y el modelo la resuelve como agente:
1. Pide herramientas (leer, buscar, editar, ejecutar comandos).
2. El harness las ejecuta según tus permisos y le devuelve los resultados.
3. El ciclo se repite hasta terminar la tarea.

El modelo también puede delegar en sub-agentes, cada uno con su propio modelo.

## Estado
**Versión 0.18: fases F0–F12.1.** El modelo puede leer, buscar, editar y escribir archivos del directorio donde arrancas `panzuda`, nunca fuera de él, y ejecutar comandos allí. Cada escritura o comando pide tu permiso, salvo que lo cambies con `/permisos`. Las conversaciones se guardan paso a paso y se reanudan con `--resume`; `panzuda -p "tarea"` sirve para scripts. Desde F4.5 habla también con Claude y, si un proveedor se queda sin saldo o se cae, sigue con el siguiente de `respaldo` sin perder la tarea. Desde F5 puede **delegar** partes de una tarea en sub-agentes (planificador, trabajador y revisor Goldfish), cada uno con su modelo y sus herramientas. Desde F5.5 también delega en **tus propios agentes por CLI** (por ejemplo, los escritos en Go) y usa **herramientas de consola** que declaras en `config.toml` sin escribir código. Desde F5.6 se conecta a **servidores MCP** por stdio, por ejemplo Burp Suite, y sus herramientas pasan a ser herramientas de panzuda. Desde F8, las herramientas de **red** (escáneres, Burp) solo actúan contra un **alcance autorizado** que cargas tú, y cada llamada deja una **evidencia** encadenada. Desde F9, el **modo privado** impide que el código de un cliente salga hacia la nube. Desde F10 puedes ver y **deshacer** lo que cambió el agente, y un **bucle de pruebas** le devuelve los fallos para que los corrija. Desde F10.1, el modelo consulta **git** (estado, diff, log) y tú confirmas sus cambios con `/commit`, en una rama por tarea si quieres, o de forma automática con `/git auto on`. Desde F11, el **modo plan** investiga sin tocar nada y te propone un plan que apruebas, y el **modo autónomo** encadena turnos hacia un objetivo con límites de turnos y de tiempo. Desde F12, las **skills** le dan instrucciones para tipos de tarea concretos sin gastar tokens hasta que las necesita. Desde F12.1, los **hooks** ejecutan tus programas antes o después de cada herramienta y al terminar un turno.

| Fase | Contenido |
|---|---|
| F0 | Decisiones y spec |
| F1 | Proveedores de modelos y chat en streaming |
| F2 | Bucle de agente y herramientas de solo lectura |
| F3 | Edición y ejecución con permisos |
| F4 | Sesiones, contexto del proyecto y modo no interactivo |
| F4.5 | Claude (API de Anthropic) y respaldo automático entre proveedores |
| F4.6 | Cadena con todos los proveedores y espera cuando fallan todos |
| F5 | Orquestador de sub-agentes (planificador, trabajador y revisor Goldfish) |
| F5.5 | Agentes externos por CLI y herramientas CLI declarativas |
| F5.6 | Cliente MCP por stdio (Burp Suite vía el proxy stdio de PortSwigger) |
| F8 | Alcance obligatorio para las herramientas de red y registro de evidencias |
| F9 | Modo privado por proyecto |
| F10 | Registro de cambios, `/deshacer`, `/diff` y bucle de pruebas |
| F10.1 | Integración con git: herramientas de lectura, `/commit`, auto-commit y `/rama` |
| F11.0 | Bus de eventos y registro de comandos (interno) |
| F11 | Modo plan (`/plan`, `-p --plan`) y modo autónomo (`/auto`) |
| F12 | Skills: catálogo en el prompt y herramienta `skill` (`/skills`) |
| F12.1 | Hooks: programas del usuario antes y después de una herramienta y al terminar un turno (`/hooks`) |
| F6 | Integración con Negrita OS / Krishna Security |

## Documentos
- [`docs/designs/2026-12-16-mision-harness-consola.json`](docs/designs/2026-12-16-mision-harness-consola.json): misión, requisitos, ruta y decisiones D1–D8.
- [`docs/designs/2026-12-16-harness-consola.md`](docs/designs/2026-12-16-harness-consola.md): spec aprobada (arquitectura, seguridad, pruebas y criterios de aceptación).
- [`AGENTS.md`](AGENTS.md): instrucciones y protocolo obligatorio (Spec-First + Elephant-Goldfish) para cualquier agente que trabaje aquí.

## Instalación
Requiere Python 3.11 o superior.

```powershell
git clone https://github.com/Marrioairo/ORQUESTADORA-PANZUDA
cd ORQUESTADORA-PANZUDA
python -m venv .venv
.venv\Scripts\Activate.ps1        # Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## Configuración
Copia [`config.ejemplo.toml`](config.ejemplo.toml) a tu carpeta de usuario y deja solo los perfiles que uses:
- Windows: `%APPDATA%\panzuda\config.toml`
- Linux: `~/.config/panzuda/config.toml`

Las claves **nunca** van en ese archivo. `clave_env` es el *nombre* de una variable de entorno:

```powershell
$env:DEEPSEEK_API_KEY = "..."      # o setx DEEPSEEK_API_KEY "..." para que persista
```

Reglas de seguridad:
- Una clave solo se envía por HTTPS, o por HTTP a `127.0.0.1` o `localhost`.
- Un Ollama de tu red local por `http://` se puede usar, pero sin clave.

### Claude y respaldo
- El perfil `tipo = "anthropic"` necesita créditos de **Claude Console**; la suscripción de claude.ai no sirve para la API. Para la credencial, usa `ant auth login` (y quita `clave_env`) o define `ANTHROPIC_API_KEY`.
- `respaldo = ["claude:claude-opus-5-5", ...]` en el nivel superior: si el modelo activo se queda sin saldo, rechaza la clave, aplica un límite o se cae, panzuda repite el paso con el siguiente de la lista, te avisa y se queda con él.
- Puedes agregar **todos los proveedores que quieras**: cualquier API compatible con OpenAI (DeepSeek, OpenRouter, Groq, Mistral, Together, xAI, Gemini, vLLM, LM Studio…), Ollama o Anthropic. Con `"*"` en `respaldo` entran en la cadena todos los modelos que declares en `modelos`, sin nombrarlos uno a uno.
- Tu modelo elegido (con `/model` o `modelo_por_defecto`) sigue siempre en la cadena: tras un salto se puede volver a él.
- Si fallan todos a la vez por un límite o una caída, la tarea espera y reintenta sola (hasta `espera_respaldo_max_s`, 30 min por defecto). Si el fallo es de los que esperar no arregla (saldo, clave), avisa enseguida.

### Sub-agentes
- El modelo usa la herramienta `delegar(rol, brief)`. El sub-agente empieza con el contexto limpio (no ve la conversación, solo el brief), trabaja con su propio modelo y devuelve solo su informe final.
- **Roles predefinidos:**
  - `planificador`: solo lee y escribe una spec.
  - `trabajador`: lee, escribe y ejecuta.
  - `revisor`: revisión Goldfish, solo lee y clasifica hallazgos Blocker, Major, Minor o Nit.
- **Roles propios:** se ajustan o se crean en `[agentes.<rol>]` de `config.toml` (ver `config.ejemplo.toml`). `/agentes` los lista.
- **Paralelo:** varias delegaciones en la misma respuesta se ejecutan a la vez, como mucho 4. En la consola ves su progreso con el prefijo `[rol]`, y el uso de tokens de cada una se suma a su modelo en `/contexto`.
- **Permisos:** cada acción de un sub-agente pasa por tus mismos permisos y confirmaciones, que salen de una en una y con el rol delante.
  - Si respondes `t`, el permiso vale para toda la sesión, también para el agente principal.
  - En `solo_lectura` no se ofrece `delegar`.
  - `denegar = ["delegar(*)"]` la prohíbe y `denegar = ["delegar(trabajador)"]` prohíbe solo ese rol, también desde `.panzuda/permisos.toml`. Una regla `lectura(*)` también la bloquea.
- **Privacidad:** el modelo de un rol recibe todo lo que lee el sub-agente. Un rol con un modelo remoto envía a esa API los archivos locales que lea, aunque el agente principal sea local.
- **Modelos:** el modelo solo puede elegir un modelo distinto para el sub-agente si lo pones en `delegar_modelos`. Un rol con modelo fijo no salta al `respaldo` salvo que pongas `respaldo = true` en ese rol, para que un modelo local no acabe mandando datos a una API remota sin que lo decidas.

### Agentes externos y herramientas CLI
- **Agente externo:** un rol `[agentes.<rol>]` con `externo = ["programa", ...]` no consulta ningún modelo: ejecuta ese programa. El brief le llega por la entrada estándar (`entrada = "stdin"`, por defecto) o en el argumento `{brief}` (`entrada = "argumento"`), y lo que escribe en **stdout** es su informe. Lo que escribe en stderr solo aparece si termina con error. Sirve para tus agentes en Go o en cualquier lenguaje.
- **Herramienta CLI:** `[herramientas_cli.<nombre>]` declara un programa con argumentos `{parametro}` y parámetros tipados. Los de texto necesitan un `patron` (lista blanca), y un valor que empiece por `-` se rechaza salvo con `guion = true`. El modelo la llama como cualquier otra herramienta. `/tools` la muestra con `(ejecucion, cli)`.
- **Sin shell:** cada valor va dentro de su argumento y nunca se interpreta. Si declaras `bash`, `cmd.exe` o `powershell.exe` como programa, vuelves a meter un shell, y entonces la única defensa es el `patron`.
- **Programa:** un nombre (se busca solo en directorios absolutos del `PATH`) o una ruta absoluta. Nunca se ejecuta un programa que esté dentro del directorio de trabajo, porque el modelo puede escribir ahí; si arrancas panzuda en tu carpeta personal, los programas de `~/go/bin` quedan dentro, así que arráncalo en el proyecto. En Windows solo `.exe` y `.com`: para un script, declara el intérprete y el script como argumentos.
- **Permisos:** las dos cosas son de la categoría `ejecucion`, así que preguntan en `preguntar` y no están disponibles en `solo_lectura`. La confirmación muestra el comando, la ruta del programa y, en los agentes, el principio del brief.
  - `t` en un agente externo permite ese agente con cualquier brief durante la sesión.
  - `denegar = ["agente_externo(recon)"]` prohíbe ese agente y `permitir = ["agente_externo(recon)"]` lo deja sin preguntar. `delegar(recon)` en `denegar` también lo bloquea.
  - Una regla con el nombre de una herramienta CLI, como `escaneo_puertos(*)`, se compara con el comando completo.
- **Claves:** los programas no reciben las claves de panzuda. Si un agente necesita la suya, ponla en una variable de entorno y nómbrala en `entorno_pasar = ["RECON_API_KEY"]`. Nunca la pongas en `externo` ni en `comando`. Los valores que se pasan se ocultan en la consola y en las sesiones.
- **Uso responsable:** declarar una herramienta de seguridad (por ejemplo `nmap`) no autoriza a usarla contra cualquier sistema. Úsala solo contra sistemas que tengas permiso para probar, y declárala con `red = true` para que pase por el alcance (ver **Alcance y evidencias**).

### Servidores MCP (y Burp Suite)
- **Qué es:** `[mcp.<servidor>]` declara un servidor MCP que panzuda lanza por **stdio** al arrancar. Sus herramientas aparecen como `<servidor>__<herramienta>` (por ejemplo `burp__send_http1_request`), con la etiqueta `(ejecucion, mcp)` en `/tools`. Solo se usan sus herramientas; los recursos, prompts y transportes HTTP llegarán más adelante.
- **Burp Suite:** instala la extensión **MCP Server** de PortSwigger desde la BApp Store. Sirve MCP en `http://127.0.0.1:9876` y trae un proxy stdio, `mcp-proxy-all.jar`, que la extensión extrae con su opción de instalador. Configura:

  ```toml
  [mcp.burp]
  comando = ["java", "-jar", "C:/Burp/mcp-proxy-all.jar", "--sse-url", "http://127.0.0.1:9876"]
  excluir = ["set_*"]        # oculta, por si acaso, las que cambian la configuración
  red = ["send_http*", "create_repeater_tab", "send_to_intruder"]   # pasan por el alcance (F8)
  objetivos = ["targetHostname", "url", "host"]                       # claves que son objetivos
  cuerpo = ["content", "requestBody", "headers"]   # peticiones HTTP: solo cuentan Host y el destino, no las URL del cuerpo
  ```

  Los nombres de herramientas y de claves de este ejemplo no se han comprobado con la extensión real: míralos con `/mcp` y ajústalos.

  Burp debe estar abierto con la extensión activa antes de arrancar panzuda; si no, queda un aviso y se reintenta con `/mcp conectar burp`. Con la JVM de Windows, si ves caracteres raros, añade `"-Dstdout.encoding=UTF-8"` tras `java` (no comprobado con el proxy real). Deja desactivadas en la extensión las herramientas que editan la configuración de Burp.
- **Programa y directorio:** el programa se resuelve como en las herramientas CLI (nunca dentro del proyecto, ni a través de un enlace como `.venv/bin/python` del proyecto). Ningún argumento puede apuntar al proyecto. El servidor arranca en `directorio`, si lo das (ruta absoluta), o en el directorio del programa, **nunca en el proyecto**: así un repositorio no puede cambiar lo que hace `npx`, `uv` o `python -m`. Tampoco hereda del `PATH` los directorios del proyecto (por ejemplo, un `.venv` activado) ni `VIRTUAL_ENV`, `PYTHONPATH` o `NODE_PATH` que apunten a él. Si el servidor necesita el proyecto, pásaselo por argumento. Si arrancas panzuda en tu carpeta personal, los servidores no se conectan solos: usa `/mcp conectar <servidor>`.
- **Opciones:** `timeout_s` (por llamada, 120 por defecto), `arranque_s` (30), `auto = false` (solo con `/mcp conectar`), `entorno_pasar`, `incluir` y `excluir` (patrones), `lectura` y `directorio`. `/mcp` muestra el estado, el programa, las herramientas y los últimos errores del servidor.
- **Permisos:** por defecto todas son de `ejecucion`, así que preguntan. `t` permite **esa llamada con esos argumentos** durante la sesión, no la herramienta con cualquier argumento. Las reglas usan el **servidor** como sujeto y el nombre remoto como patrón: `permitir = ["burp(get_proxy_*)"]`, `denegar = ["burp(send_*)"]`, o `denegar = ["burp(*)"]` en `.panzuda/permisos.toml` del proyecto. `denegar = ["ejecucion(...)"]` también las alcanza; `permitir = ["ejecucion(...)"]`, no.
- **Cuidado con `lectura`:** una herramienta en `lectura = [...]` no pregunta nunca, ni en `solo_lectura`. El historial del proxy de Burp contiene cookies, tokens y credenciales del sitio que pruebas: marcarlo como `lectura` lo envía al proveedor del modelo sin preguntarte.
- **Contenido ajeno:** las descripciones, esquemas y resultados vienen del servidor. Se recortan, se limpian de caracteres de control y las descripciones llevan delante `[MCP <servidor>]`, pero pueden intentar darle instrucciones al modelo. Revisa lo que confirmas.
- **Límites:** 100 herramientas por servidor y esquemas de hasta 16 KB; con más de 128 herramientas en total, algunos proveedores (OpenAI) fallan, así que filtra con `incluir`/`excluir`. En `-p` se conectan los servidores con `auto = true` y se cierran al terminar.

### Modo privado (F9)
Para trabajar con código o datos de clientes sin que salgan hacia una API en la nube.

- **Niveles:**

  | Nivel | Se permite | Para qué |
  |---|---|---|
  | `abierta` (por defecto) | todo | Como siempre. |
  | `propia` | local y servidores tuyos | Tu Qwen en Kaggle o Colab. Ojo: Google y Cloudflare ven el tráfico. |
  | `local` | solo tu equipo y tu red | Lo más estricto. |

- **Dónde se fija** (manda el más restrictivo):
  - `privacidad = "local"` en `config.toml`;
  - `.panzuda/privacidad.toml` en el proyecto, con `nivel = "local"`. Viaja con el repositorio del cliente. Si existe y está mal escrito, panzuda no arranca;
  - `--privacidad local` al arrancar (REPL y `-p`);
  - `/privacidad local` en el REPL. Se puede bajar, pero nunca por debajo de lo que fijen la config o el proyecto.
- **Qué es local:** solo lo que demuestra la URL: `localhost`, `127.x`, `::1` y las IP de red privada (`10.x`, `172.16–31.x`, `192.168.x`, `169.254.x`, `fc00::/7`, `fe80::/10`). Un nombre como `mipc.lan` cuenta como nube, porque no se resuelve DNS. Para tu notebook de Kaggle o Colab, o un servidor tuyo, pon `ubicacion = "propia"` en su perfil. `ubicacion = "nube"` fuerza nube aunque la URL sea local (por ejemplo, un proxy local hacia una API).
- **Qué se bloquea:** cualquier petición a un modelo no permitido. Esto incluye el modelo activo, los eslabones del respaldo (se salta al primero permitido, sin esperar), los sub-agentes, `/compactar` y `/model <perfil>`. No se envía nada: ni la conversación, ni la clave.
- **Agentes externos y MCP:** son procesos que pueden hablar con quien quieran, así que por defecto cuentan como nube. Declara `ubicacion = "local"` (o `"propia"`) en `[agentes.<rol>]` o `[mcp.<servidor>]` si de verdad no salen de tu red, como Burp en tu equipo o tus agentes en Go. En modo privado, un MCP no permitido no se arranca, y si subes el nivel se desconecta.
- **Sesiones:** la sesión recuerda su nivel. Si la reanudas desde otro directorio, sigue con el nivel del proyecto donde se creó. Solo `/sesion nueva` lo baja.
- **`/privacidad`** muestra el nivel, quién lo fija y qué perfiles, agentes y MCP están permitidos o bloqueados. `/model` marca los bloqueados.
- **Límites (léelos):**
  - `ejecutar_comando` puede enviar datos fuera (`curl`, `git push`). Con datos de clientes, usa `preguntar` y reglas `denegar`.
  - Las herramientas CLI que declaras son tuyas: el modo privado no las filtra.
  - Si un MCP o un agente declarado `local` habla con la nube, panzuda no lo ve.
  - Una red privada no siempre es tuya: una VM en la nube con `10.x` o una VPN cuentan como local.
  - En nivel distinto de `abierta`, las conexiones a destinos locales ignoran `HTTP(S)_PROXY` y también `SSL_CERT_FILE`/`SSL_CERT_DIR`.
  - El nivel del proyecto se lee al arrancar. Si un comando borra `.panzuda/privacidad.toml`, la sesión en curso no baja, pero la siguiente sí.

### Cambios, `/deshacer` y bucle de pruebas (F10)
- **`/diff`** muestra lo que cambiaron `editar` y `escribir_archivo` en el último turno; **`/diff todo`**, en toda la sesión.
- **`/deshacer`** devuelve esos archivos a como estaban antes del último turno con cambios. Repítelo para retroceder más. No necesita git.
  - Si un archivo cambió después por otra vía (un comando, tu editor), se salta y no se toca.
  - Lo que cambian `ejecutar_comando`, los agentes externos, las herramientas CLI o MCP no se registra.
  - El registro vive en memoria: se pierde al cerrar panzuda y con `/sesion nueva`.
- **Comando de pruebas** del proyecto en `.panzuda/pruebas.toml`:
  ```toml
  comando = "pytest -q"
  timeout_s = 600   # opcional
  ```
  - Por seguridad, un comando que viene en el repositorio **no se usa hasta que lo aceptas** con `/pruebas aceptar`. Si el comando cambia, hay que volver a aceptarlo. Aceptar la cadena no revisa el código que ejecuta (`conftest.py`, scripts).
  - Siempre pasa por los permisos de `ejecutar_comando`: en `preguntar` ves `$ comando` y decides.
  - `/pruebas comando <cmd>` fija uno para la sesión, sin aceptación.
- **`/pruebas auto [N]`** activa el bucle: tras un turno que cambió archivos, panzuda ejecuta las pruebas; si fallan, le pasa la salida al modelo para que corrija, hasta N rondas (3 por defecto), y vuelve a probar. Para si pasan, si el modelo no cambia nada, si deniegas la ejecución o con Ctrl+C. Cada ronda es un turno: `/deshacer` las revierte de una en una.

### Git (F10.1)
- **Herramientas del modelo:** `git_estado`, `git_diff` y `git_log`. Solo leen: no piden permiso, salvo una ruta sensible en `git_diff`. Los archivos sensibles (`.env`, claves…) no salen en el diff. No se ofrecen en `solo_lectura` ni a sub-agentes de solo lectura.
- **`/commit [mensaje]`:** confirma **solo los archivos que cambió panzuda** (con `editar` o `escribir_archivo`) y que git ve modificados.
  - Lo que tú tenías preparado no entra.
  - Los archivos sensibles se omiten con aviso.
  - Sin mensaje, el modelo propone uno (Conventional Commits en español) y eliges: `s`í, `e`ditar o `N`o.
- **`/git auto on|off`:** tras cada turno con cambios, commit `panzuda: <tu petición>`, después del bucle de pruebas. En `main`, `master` o `trunk` ofrece crear `panzuda/AAAAMMDD-HHMMSS`. Un error lo desactiva.
- **`/rama <nombre>`** crea una rama y cambia a ella. **`/git`** muestra la rama, el auto-commit y los pendientes.
- **Qué no hace panzuda con git, por seguridad** (el modelo puede escribir dentro de `.git/` y del proyecto):
  - **No ejecuta hooks** (tampoco `pre-commit`), ni fsmonitor, ni filtros (Git LFS, nbstripout…), ni textconv o diff externos, ni gpg.
  - Sus commits **van sin firmar**. Fírmalos luego con `git commit --amend -S`.
  - `/commit` se niega con archivos que usan un filtro: confírmalos a mano. Esos archivos pueden aparecer como modificados en `git_estado` sin estarlo.
  - No usa git si `.git/config` (o un archivo incluido que esté dentro del proyecto) tiene claves que ejecutan programas.
  - Tampoco si el repositorio cambió de ubicación durante la sesión (`.git` → `gitdir:`), ni si arrancas panzuda en una carpeta que contiene tu carpeta personal.
  - Busca git y sus programas solo en directorios del PATH de fuera del proyecto. Necesita git 2.26 o posterior.
- **Límites:**
  - Solo conoce los archivos que cambió en esta sesión: ni los de `ejecutar_comando` ni los de antes de `/sesion nueva`.
  - Un archivo editado también a mano entra entero, con aviso.
  - Riesgo residual: un sub-agente con un comando aprobado podría cambiar `.git/config` entre la comprobación y la llamada a git.
  - En Windows no se ha verificado que Git for Windows deje de buscar programas y DLL en el directorio actual.

### Modo plan y modo autónomo (F11)
- **`/plan`** activa el modo plan: el modelo solo recibe herramientas de lectura (también `git_diff` y `git_log`) y termina con una sección `## Plan`. **`/plan <tarea>`** lo activa y lanza el turno a la vez. El prompt muestra `[plan]`.
  - **`/plan aprobar`** sale del modo y ejecuta el plan con todas las herramientas; **`/plan salir`** lo descarta. Para ajustar el plan, escribe otra petición sin salir.
  - Las herramientas se restringen además del modo de permisos: `/permisos automatico` no da escritura dentro del modo plan, y `solo_lectura` sigue mandando después de aprobar.
  - `/commit`, `/rama` y `/git` siguen funcionando, porque son tuyos; `/pruebas correr` no, porque ejecuta un comando.
  - El modo plan no se guarda en la sesión: al reanudar o con `/sesion nueva`, vuelves al modo normal.
- **`panzuda -p "tarea" --plan`** escribe el plan por stdout sin cambiar nada (`--plan` sin `-p` es un error).
- **`/auto [N] <objetivo>`** encadena hasta N turnos (1-50) sin que escribas entre ellos. Cada turno conserva el bucle de pruebas y `/git auto on` (el commit lleva el objetivo como mensaje). Para:
  - cuando el modelo termina con la línea `OBJETIVO CUMPLIDO` y las últimas pruebas pasan, o no hay bucle de pruebas;
  - si un turno falla o lo cancelas con Ctrl+C;
  - tras 2 turnos seguidos sin cambiar archivos, al llegar a N turnos o al pasar el tiempo máximo (se comprueba entre turnos: un turno largo puede pasarse).
  - Si el modelo dice `OBJETIVO CUMPLIDO` con las pruebas fallando, no se acepta y se le pide que las arregle. Si el bucle de pruebas se paró sin confirmar que pasan, termina como «sin verificar».
  - Límites por defecto en `config.toml`: `autonomo_max_turnos = 10` (1-50) y `autonomo_max_minutos = 60` (1-1440).
  - **Nunca eleva permisos:** con `preguntar`, cada escritura o comando te sigue preguntando (te avisa al empezar). Para que avance solo, usa `/permisos automatico` o reglas `permitir`. No funciona en `solo_lectura` ni dentro del modo plan.
  - **Límites conocidos:** «sin avances» solo ve los cambios de `editar` y `escribir_archivo`, así que un turno que solo cambia archivos con comandos o herramientas MCP cuenta como sin avances. Si las pruebas quedaron fallando y los turnos siguientes no cambian archivos, las pruebas no se repiten y el bucle acaba por «sin avances». El resumen final dice «al menos N archivos» porque el registro de cambios descarta los turnos más antiguos en sesiones largas.
- En `-p`, agotar `--timeout` cuenta como fallo del turno, no como cancelación.

### Skills (F12)
- **Qué son:** carpetas con instrucciones para un tipo de tarea, por ejemplo «auditoría de cabeceras HTTP» o «informe para el cliente». Cada una tiene un `SKILL.md`:

  ```text
  ---
  name: auditoria-cabeceras
  description: Revisa cabeceras de seguridad HTTP de un objetivo del alcance y redacta hallazgos.
  ---
  Instrucciones en Markdown…
  ```
  - `name` usa minúsculas, cifras y `-`, y debe coincidir con el nombre de la carpeta. `description` va en una línea, de 1 a 300 caracteres.
  - Junto a `SKILL.md` puedes dejar archivos de apoyo de texto (plantillas, listas de comprobación).
- **Dónde:**
  - **tuyas:** `<carpeta de config.toml>/skills/<nombre>/`;
  - **del proyecto:** `.panzuda/skills/<nombre>/`.
  - Si las dos se llaman igual, gana la tuya.
- **Cómo las usa el modelo:** ve un catálogo con el nombre y la descripción de cada skill y carga el contenido con la herramienta `skill` solo cuando la tarea encaja. Así el cuerpo no gasta tokens en cada petición.
- **`/skills`** las lista; **`/skills recargar`** las vuelve a leer tras crear o cambiar una.
- **Seguridad:**
  - una skill no ejecuta nada: si pide un comando, pasa por tus permisos de siempre;
  - `skill` solo lee archivos de texto de la carpeta de la skill, nunca ocultos ni secretos (`.env`, claves). Una carpeta o un `SKILL.md` que sea un enlace se ignora;
  - las skills de un repositorio son texto del repositorio, como su `AGENTS.md`: revisa las de un repositorio ajeno con `/skills` antes de trabajar;
  - para desactivarlas: `denegar = ["skill(*)"]`, o por nombre (`skill(audit*)`). El catálogo las sigue anunciando, pero la herramienta las deniega; para que no aparezcan, borra o mueve su carpeta.
- **Límites:** 50 skills, cuerpos de hasta 20 000 caracteres y catálogo de hasta 6000. Los sub-agentes no reciben `skill`.

### Hooks (F12.1)
- **Qué son:** programas tuyos que panzuda ejecuta en momentos fijos. Se declaran **solo** en tu `config.toml`; un repositorio no puede declararlos.

  | Evento | Cuándo | Qué puede hacer |
  |---|---|---|
  | `antes_herramienta` | la llamada ya está permitida y va a ejecutarse | bloquearla |
  | `despues_herramienta` | la herramienta terminó, bien o mal | añadir texto a lo que ve el modelo |
  | `turno_terminado` | acabó un turno que no cancelaste | avisarte |

  ```toml
  [[hooks]]
  evento = "despues_herramienta"
  herramientas = ["editar", "escribir_archivo"]   # patrones; por defecto, todas
  comando = ["ruff", "format", "--quiet", "."]    # sin shell; siempre estos argumentos
  timeout_s = 30                                  # 1-600
  nombre = "formatear"
  ubicacion = "local"                             # local | propia | nube (por defecto)
  ```
- **Qué recibe:** un JSON por la entrada estándar con `evento`, `raiz` y, según el evento, `herramienta`, `argumentos`, `rutas`, `ok` y `resultado`. Para decidir por ruta usa `rutas`, que viene normalizada, y no `argumentos.ruta`, que está como la escribió el modelo. En Windows, compara sin distinguir mayúsculas.
- **Qué responde:** su código de salida.
  - **0:** todo bien.
  - **2:** en `antes_herramienta` bloquea, y en `despues_herramienta` añade su texto al resultado; en los dos casos el modelo lee lo que el hook escriba en stderr (hasta 2000 caracteres). En `turno_terminado`, el texto te lo muestra a ti.
  - **Cualquier otra cosa** (otro código, tiempo agotado, programa que no existe): `antes_herramienta` **bloquea**; los demás solo avisan.

  Ejemplo de bloqueo (`C:/hooks/intocable.py`, con `comando = ["python", "C:/hooks/intocable.py"]`):

  ```python
  import json
  import sys

  datos = json.load(sys.stdin)
  if any(f"{r.lower()}/".startswith("contratos/") for r in datos["rutas"]):  # la carpeta y su contenido
      print("contratos/ no se toca", file=sys.stderr)
      sys.exit(2)
  ```
- **Un hook no sustituye a `denegar`.** Solo ve las llamadas del modelo a las herramientas que indicas, no sus efectos:
  - uno de `editar` no impide escribir con `escribir_archivo`, con un comando o con una herramienta MCP;
  - `buscar` y `git_diff` pueden mostrar archivos que no están en `rutas`: para proteger lecturas usa `denegar`;
  - no ve lo que hace por dentro un agente externo, ni tus órdenes (`/commit`, `/deshacer`…).
- **Hooks que cambian archivos:** si un formateador cambia un archivo que panzuda acaba de escribir, `/deshacer` lo sigue devolviendo a como estaba antes de la edición, y el modelo recibe el aviso de volver a leerlo.
  - Los archivos que solo cambió el hook no entran en `/deshacer` ni en el auto-commit.
  - Si tú u otro agente cambiáis el mismo archivo mientras corre el hook, ese cambio cuenta como del hook, y `/deshacer` lo borra.
  - `turno_terminado` corre después del auto-commit: para formatear usa `despues_herramienta`.
- **Seguridad:**
  - el programa no puede estar en el proyecto, ni tampoco un argumento con ruta absoluta. Corre con el entorno sin secretos ni variables que carguen código (`LD_PRELOAD`, `NODE_OPTIONS`, `BASH_ENV`…);
  - **corre sin pedir permiso y en la carpeta del proyecto.** Si carga código o configuración de ahí (`npx`, `make`, `python -m`, `python -c`, plugins de `prettier`, un script con ruta relativa), ejecuta lo que el modelo haya podido escribir;
  - `antes_herramienta` recibe la llamada exacta. Si contiene el valor de una clave o de una variable de `entorno_pasar`, se bloquea: con `entorno_pasar = ["HOME"]` se bloquearía cualquier ruta absoluta de tu carpeta personal;
  - en modo privado, un hook sin `ubicacion = "local"` (o `"propia"`, si el nivel la admite) no se ejecuta, y si es `antes_herramienta`, bloquea.
- **Detalles:**
  - `ok` es cierto aunque las pruebas del bucle sigan en rojo o un comando salga con error: el código del comando está en `resultado`;
  - `-p --timeout` no incluye los hooks de `turno_terminado`, que tienen su propio `timeout_s`;
  - los programas de npm en Windows son `.cmd` y se rechazan: declara `node.exe` y la ruta absoluta del script;
  - un proceso que el hook deje en segundo plano se mata al terminar (en Windows puede sobrevivir).
- **`/hooks`** los lista y avisa de los que no van a funcionar: un programa que no existe o un nombre de herramienta mal escrito.

### Alcance, evidencias y hallazgos (F8 y F8.1)
- **Qué es:** un archivo TOML que describe **qué puedes probar y cuándo**. Sin él, ninguna herramienta de red se ejecuta, en ningún modo de permisos, ni con reglas `permitir` ni con `t`.

  ```toml
  nombre = "cliente-x"
  autorizacion = "Contrato 2026-117, anexo B"
  inicio = 2026-12-18T08:00:00Z      # con zona horaria; máximo 90 días
  fin = 2027-01-15T20:00:00Z
  incluir = ["10.20.0.0/24", "app.ejemplo.com", "*.api.ejemplo.com", "2001:db8:10::/64"]
  excluir = ["10.20.0.1", "pagos.api.ejemplo.com"]   # excluir siempre gana
  ```

- **Cargarlo:** `panzuda --alcance RUTA`, `alcance = "RUTA"` en `config.toml` o `/alcance cargar RUTA`. El archivo debe estar **fuera del proyecto**. Cada carga muestra el resumen y su huella; si la huella cambió desde la última vez, el REPL pide confirmación y `-p` termina con el código 2. `/alcance` muestra el vigente y `/alcance quitar` lo descarga. Protege el archivo (solo lectura): el modelo podría modificarlo con `ejecutar_comando` entre dos arranques.
- **Herramientas de red:**
  - **CLI:** `red = true` y `objetivo = true` en los parámetros que son objetivos. Los demás parámetros de texto deben tener listas cerradas (`syn|connect`, `[0-9,-]{1,50}`): un patrón que admita un host o una IP se rechaza al cargar. Los elementos fijos del comando con forma de IP o de host (un resolver DNS, por ejemplo) van en `exentos`. Declarar `nmap`, `sqlmap` y similares sin `red = true` es un error.
  - **MCP:** `red = [patrones de herramientas remotas]` y `objetivos = [claves de argumentos]`. En los demás argumentos se buscan URL, IP y cabeceras `Host:`, y cualquier objetivo fuera del alcance deniega la llamada. Con `cuerpo = [claves]`, en las claves que llevan peticiones HTTP enteras solo cuentan `Host:`/`:authority` y el destino de la línea de petición; las URL de terceros del cuerpo (`xmlns` de SOAP, `Referer`, enlaces) no deniegan la llamada. Vale también para cabeceras en forma de objeto (`headers` de `send_http2_request`): ahí solo cuentan `host`, `authority` y `:authority`. Los nombres de `cuerpo` distinguen mayúsculas y se aplican también a claves anidadas. Un servidor sin `red` se marca como "sin marca de red" en `/mcp` y `/alcance`: sus herramientas no pasan por el alcance.
  - `/tools` marca con `[red]` las herramientas de red.
- **Evidencias:** cada llamada de red deja en `dir_datos()/evidencias/<alcance>/` una línea JSONL **antes** de ejecutarse (`autorizada`, o `denegada_*` con el motivo) y otra al terminar (`resultado`, con el hash de la salida), también si se cancela. Si la línea previa no se puede escribir, la herramienta no se ejecuta. Las líneas forman una cadena de hashes; `/evidencias` la verifica.
- **Hallazgos (F8.1):** cada resultado de una herramienta de red llega al modelo con `[evidencia N]` delante. El modelo registra un hallazgo con `registrar_hallazgo` (título, severidad `critica|alta|media|baja|informativa`, objetivo, descripción, recomendación opcional y las evidencias `N` que lo respaldan):
  - **un hallazgo sin evidencia no existe:** solo se pueden citar llamadas de red terminadas en esta sesión, y el objetivo debe aparecer en ellas (o ser una IP dentro de una red CIDR escaneada);
  - queda como una línea `hallazgo` en la misma cadena, así que `/evidencias` también lo verifica;
  - es de categoría `escritura`: en modo `preguntar` confirmas cada uno. Reglas por severidad: `permitir = ["registrar_hallazgo(informativa)"]`, `denegar = ["registrar_hallazgo(*)"]`. En `automatico` se registran sin preguntar;
  - un hallazgo equivocado no se borra (rompería la cadena): se registra otro que lo corrija.
- **Informe:** `/hallazgos` lista los hallazgos del alcance cargado (de todas sus sesiones) y `/informe [ruta]` escribe un Markdown con cabecera del alcance, resumen por severidad, tabla, detalle con las evidencias (herramienta, objetivos y SHA-256 de la salida), actividad, integridad de cada cadena y límites. Sin ruta va a `dir_datos()/evidencias/<alcance>/informe-<fecha>.md`. Nunca sobrescribe un archivo. Los textos del modelo se sanean: el informe no lleva HTML ni enlaces activos.
- **Límites (léelos):**
  - Los hallazgos los redacta el modelo: la regla de evidencias garantiza que hablan de un objetivo probado, no que la vulnerabilidad exista. Revísalos.
  - El alcance controla **las herramientas de panzuda**, no la red: `ejecutar_comando` con `curl` o un script, o un agente externo, pueden conectarse a cualquier sitio. Se bloquean los programas de red obvios en `ejecutar_comando`, y el modo `preguntar` te enseña cada comando. Para un control duro, usa aislamiento de red.
  - Se comprueba lo que se **pide**, no lo que la herramienta descubre: crawlers, enumeradores de subdominios o redirecciones (`-L`) pueden ir más allá. Decláralas sin seguir enlaces.
  - No se resuelve DNS: que los nombres autorizados sean del cliente es cosa del documento de autorización.
  - La ventana se comprueba al empezar cada llamada, no durante ella.
  - La cadena detecta ediciones parciales del archivo actual, no una reescritura completa de la cadena.
  - En una CLI de red, si un elemento empieza por `-`, su nombre de opción (lo que va antes de `=`) no puede llevar letras que vengan de un parámetro, salvo que ese parámetro sea una lista de literales (`sS|sT`). Así no se cuelan `-iL`, `-iR`, `--config` ni `-K`. Se comprueba en cada llamada. Un objetivo no admite `guion = true`. Ningún valor puede llegar vacío, con caracteres que no sean ASCII ni con más de 4096 caracteres. Si un parámetro puede acabar usándose como host (`dc01`), márcalo como objetivo. Para un valor con letras detrás de una opción fija, usa elementos separados: `"-oA", "/tmp/{nombre}"`.
  - Un parámetro con `guion = true` en una CLI de red solo admite una lista de literales (`-sS|-sT`). No pongas en ella opciones que lean objetivos de otro sitio, como `-iL` o `-iR`: el alcance no los vería.
  - En MCP se deniegan, por prudencia: un destino raro en la línea de petición (`GET ?a=1 HTTP/1.1`); una línea del cuerpo con una palabra en mayúsculas y una URL fuera del alcance (`API https://…`); una URL sin ruta seguida de una comilla y `@` (`http://a.com'@b.com`, también tras un enlace HTML con `">usuario@`); y las versiones de cuatro grupos en texto libre (`X-Version: 2.4.1.0`). Si las cabeceras llegan como lista de pares en una clave `cuerpo`, su `Host` no se extrae: con Burp la conexión va a `targetHostname`.
  - Falsos positivos aceptados: en una CLI de red, un valor como `salida.txt` o `0.5` en un parámetro que no es objetivo se deniega.

## Uso
```
panzuda                                  # usa modelo_por_defecto
panzuda --model kaggle:qwen2.5-coder:7b
panzuda --resume                         # continúa la última sesión de este directorio
panzuda -p "ejecuta las pruebas y resume los fallos" --model deepseek:deepseek-chat
git diff | panzuda -p - --permisos solo_lectura
panzuda --privacidad local               # nada sale de tu equipo ni de tu red
```

Con `-p` el texto final va a stdout y el progreso a stderr. Nunca pregunta: lo que necesitaría tu permiso se deniega (usa reglas `permitir` o `--permisos automatico` si lo quieres). Códigos de salida: `0` bien, `1` fallo de la tarea (límite de pasos, 429, `--timeout`), `2` configuración o proveedor (sin modelo, clave, conexión, `--resume` sin sesión), `130` Ctrl+C. `--sin-sesion` no guarda nada.

| Comando | Qué hace |
|---|---|
| `/model` | Lista los perfiles y sus modelos. |
| `/model kaggle` | Pregunta al servidor qué modelos tiene. No gasta tokens. |
| `/model deepseek:deepseek-chat` | Cambia de modelo sin perder la conversación. |
| `/proveedor url kaggle https://xxxx.trycloudflare.com/v1` | Fija la URL del túnel de Kaggle o Colab, que cambia en cada sesión. |
| `/proveedor arrancar bonsai` | Arranca el servidor local del perfil (su `arranque`, por ejemplo llama-server). Se detiene al salir. |
| `/tools` | Herramientas disponibles, modo de permisos y directorio de trabajo. |
| `/permisos` | Muestra el modo y las reglas. `/permisos solo_lectura\|preguntar\|automatico` lo cambia. |
| `/sesion` | Sesión actual. `/sesion lista`, `/sesion nueva`, `/sesion reanudar <id>`, `/sesion borrar <id>`. |
| `/privacidad` | Modo privado: nivel, suelo y destinos permitidos. `/privacidad abierta\|propia\|local` lo cambia. |
| `/contexto` | Tokens usados frente al `contexto` del perfil, instrucciones cargadas, uso y coste estimado. `/contexto recargar` relee `AGENTS.md`. |
| `/agentes` | Roles de sub-agente: modelo, herramientas y límite de pasos. |
| `/alcance` | Alcance vigente. `/alcance cargar RUTA`, `/alcance quitar`. |
| `/evidencias` | Registro de evidencias de esta carga del alcance y verificación de su cadena. |
| `/hallazgos` | Hallazgos registrados en el alcance cargado, con aviso si su cadena tiene errores. |
| `/informe [ruta]` | Informe en Markdown del alcance cargado. Nunca sobrescribe. |
| `/diff [todo]` | Cambios de panzuda del último turno o de toda la sesión. |
| `/deshacer` | Revierte los archivos del último turno con cambios. |
| `/pruebas` | Comando de pruebas y bucle. `/pruebas correr\|aceptar\|comando <cmd>\|auto [N\|off]`. |
| `/git` | Repositorio: rama, auto-commit y pendientes. `/git auto on\|off`. |
| `/commit [mensaje]` | Commit de los archivos que cambió panzuda; sin mensaje, lo propone el modelo. |
| `/rama <nombre>` | Crea una rama de git y cambia a ella. |
| `/compactar [N]` | Resume los turnos antiguos con el modelo activo y conserva los últimos N (2 por defecto). Avisa al 80 % del contexto. |
| `/ayuda`, `/salir` | Ayuda y salida. |

### Permisos
- **Por defecto (`preguntar`):** leer es libre; `editar`, `escribir_archivo` y `ejecutar_comando` piden permiso y muestran el diff o el comando. Respuestas:
  - `s`: sí.
  - `n <motivo>`: no, y el motivo se le explica al modelo.
  - `t`: permite **exactamente** ese comando o esa ruta durante la sesión.
- **Archivos con secretos** (`.env`, `*.key`, `*.pem`, `id_rsa`…): leerlos siempre pide permiso, en cualquier modo.
- **Escritura siempre denegada** en `.env*`, `.git/` y `.panzuda/`.
- **Reglas `permitir`/`denegar`:** en `config.toml` (ver `config.ejemplo.toml`). Un proyecto puede añadir restricciones en `.panzuda/permisos.toml`, con `denegar = [...]`.
- **`--permisos solo_lectura`** al arrancar, para trabajar sin riesgo.
- **`ejecutar_comando`** no recibe tus claves: se quitan del entorno las variables de los perfiles y las que acaban en `_KEY`, `_TOKEN`, etc.

### Sesiones e instrucciones
- Las sesiones se guardan en `%LOCALAPPDATA%\panzuda\sesiones` (Windows) o `~/.local/share/panzuda/sesiones` (Linux), sin tus claves. Pueden contener salidas de herramientas (por ejemplo, un `.env` que permitiste leer): bórralas con `/sesion borrar <id>`.
- Si el directorio tiene `AGENTS.md`, `KRISHNA.md` o `CLAUDE.md` (el primero que exista), el modelo lo recibe como instrucciones del proyecto. No pueden cambiar los permisos.

En el prompt:
- **Ctrl+C** cancela la respuesta en curso sin cerrar la sesión.
- **Alt+Enter** inserta un salto de línea.
- **Ctrl+D** sale.

## Desarrollo
```
pytest -q
ruff check . && ruff format --check .
```
Sigue el protocolo de [`AGENTS.md`](AGENTS.md): Spec-First, revisión Goldfish y QA gates.
