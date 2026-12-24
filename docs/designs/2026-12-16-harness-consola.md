# Spec F0 — Harness de agentes para consola (ORQUESTADORA-PANZUDA)

- **Fecha:** 2026-12-16
- **Estado:** aprobada por el usuario el 2026-12-16 (revisada por Goldfish en 3 rondas, sin Blocker ni Major abiertos). La desviación del criterio F1 (puente en lugar de modelo local) y el nombre de comando `panzuda` también quedan aprobados.
- **Misión:** [`2026-12-16-mision-harness-consola.json`](2026-12-16-mision-harness-consola.json) (requisitos RF-01…RF-13, RNF-01…RNF-05, decisiones D1–D8)
- **Implementación:** F1 y F2 completadas. F3 implementada en la rama `claude/f3-escritura-ejecucion`; ver §6.2.1.
- **Fases que cubre:** arquitectura general (F1–F6) y diseño detallado de F1–F3. F4–F6 se detallarán en specs propias antes de implementarse.

## 1. Alcance

### 1.1 Qué entra
Un programa de consola (REPL) en Python 3.11+ donde el usuario conversa con un modelo que actúa como agente:
1. El modelo pide herramientas.
2. El harness valida cada llamada contra la política de permisos y la ejecuta.
3. El harness devuelve el resultado al modelo.
4. Se repite hasta que el modelo termina o se alcanza el límite de pasos.

Funciona con cualquier proveedor que el usuario configure en un archivo de usuario (D2): DeepSeek, OpenRouter, Gemini, OpenAI, abliteration.ai, el puente Kaggle/Colab, Ollama y llama-server para Bonsai (RF-13).

### 1.2 Qué no entra (no-objetivos)
- **Interfaces fuera de la consola:** ni dashboard web, ni menú Rich de un solo disparo, ni tubería fija de "agentes" sin modelo.
- **Respuestas inventadas:** si no hay modelo o falla, el harness lo dice y termina el turno con error (RNF-05).
- **Frameworks de agentes de terceros (D4):** LiteLLM solo podrá entrar como un adaptador más detrás de `Provider`, y no forma parte de F1–F3.
- **Descargas o arranques de modelos por iniciativa propia:** el harness no descarga modelos. Tampoco arranca servidores de modelos sin permiso explícito.
- **Interfaz TUI a pantalla completa:** el REPL es de línea, con streaming.

### 1.3 Nombre
- Paquete: `panzuda`.
- Comando: `panzuda`, aprobado por el usuario el 2026-12-16.

## 2. Arquitectura

```
cli.py ──► repl.py ──► agente/bucle.py ──► proveedores/base.py (Provider)
                           │                  ├─ openai_compat.py  (DeepSeek, OpenRouter, Gemini, OpenAI, puente, llama-server…)
                           │                  ├─ ollama.py         (API nativa /api/chat)
                           │                  └─ simulado.py       (respuestas guionizadas, solo pruebas)
                           ├──► herramientas/ (registro + leer_archivo, listar, buscar, editar, escribir_archivo, ejecutar_comando, delegar)
                           ├──► permisos.py    (modos, reglas, confinamiento al directorio de trabajo)
                           ├──► contexto.py    (conteo de tokens, compactación)   [F4]
                           └──► sesiones.py    (JSONL)                             [F4]
config.py  (perfiles de proveedor, rutas de usuario)
seguridad.py (is_secure_endpoint, redacción de secretos)
```

**Regla de frontera.** Solo `proveedores/` habla HTTP con modelos. El bucle, las herramientas, los permisos, las sesiones y los sub-agentes solo conocen la interfaz `Provider`. Así la decisión D4 queda aislada y es reversible.

### 2.1 Dependencias (RNF-03)
- **De ejecución:**
  - `httpx`: cliente HTTP con streaming y async.
  - `prompt_toolkit`: entrada con historial, multilínea y Ctrl+C.
  - `rich`: salida en color, diffs y tablas.
- **De biblioteca estándar:** `tomllib` para la configuración, `asyncio`, `json`, `pathlib`, `subprocess` y `fnmatch`.
- **De desarrollo:** `pytest`, `pytest-asyncio` y `ruff`.
- **Validación de esquemas:** un validador propio y mínimo, para el subconjunto de JSON Schema que usan nuestras herramientas (`type`, `properties`, `required`, `enum`, `items`). Así se evita añadir `jsonschema`.

### 2.2 Concurrencia
- Todo el núcleo es `asyncio`.
- El REPL usa `PromptSession.prompt_async`.
- Cada turno corre como una `asyncio.Task` (`tarea_turno`). Pulsar Ctrl+C durante un turno cancela esa tarea: se cierra el stream HTTP y se mata el subproceso en curso, pero la sesión sigue abierta (RF-01).
- **Mecanismo de Ctrl+C:**
  - Mientras corre un turno, se instala `signal.signal(SIGINT, manejador)`. Ese manejador hace `loop.call_soon_threadsafe(tarea_turno.cancel)`, y funciona en Windows y en Linux. No se usa `loop.add_signal_handler`, que no existe en Windows.
  - Al terminar el turno se restaura el manejador anterior, y prompt_toolkit vuelve a gestionar Ctrl+C en el prompt.
  - Ctrl+C durante una confirmación (§6.3) cuenta como "n" y además cancela el turno.
- **Coherencia del historial tras cancelar o fallar:**
  - Si el corte ocurre en mitad del stream, el mensaje parcial del asistente se descarta del historial; se muestra, pero no se guarda.
  - En F1, un turno que falla o se cancela deja el historial **exactamente como estaba**, también sin el mensaje del usuario. Así no quedan dos `user` seguidos, que algunas plantillas rechazan, y reintentar no duplica la pregunta.
  - Si el corte ocurre después de guardar un `assistant` con llamadas, se añade un resultado `tool` con "cancelado por el usuario" (o "no ejecutado: error del proveedor") por cada llamada sin resultado.
  - Así, la petición siguiente siempre es válida para las APIs de OpenAI y DeepSeek.
- Pulsar Ctrl+C con el prompt vacío no cierra la sesión. Para salir: `/salir` o Ctrl+D.

## 3. Proveedores (RF-03, RF-04, RF-13, D2, D7, D8)

### 3.1 Interfaz

```python
class Provider(Protocol):
    nombre: str

    async def listar_modelos(self) -> list[str]: ...
    def chat(
        self,
        mensajes: list[Mensaje],
        herramientas: list[EsquemaHerramienta],
        modelo: str,
    ) -> AsyncIterator[Evento]: ...
```

`Evento` puede ser:
- `TextoDelta(texto)`
- `RazonamientoDelta(texto)`
- `LlamadaHerramienta(id, nombre, argumentos_json)`
- `Uso(entrada, salida)`
- `Fin(motivo)`
- `ErrorProveedor(tipo, mensaje)`

Los tipos de error son `sin_conexion`, `autenticacion`, `limite`, `respuesta_invalida`, `modelo_no_existe`, `sin_herramientas` y `configuracion`. `configuracion` cubre una URL ausente o insegura (D7) y una redirección no seguida.

La cancelación se hace cancelando la tarea del turno, que cierra el stream HTTP. No hace falta un parámetro `cancelar` aparte.

Los mensajes internos usan un formato neutro, con roles `system`, `user`, `assistant` y `tool`; cada adaptador lo traduce al formato de su API.

### 3.2 Perfiles de proveedor (archivo de usuario)
La configuración se guarda fuera del repositorio:
- Windows: `%APPDATA%\panzuda\config.toml`
- Linux: `$XDG_CONFIG_HOME/panzuda/config.toml`, o `~/.config/panzuda/config.toml` si `XDG_CONFIG_HOME` no está definida.

```toml
modelo_por_defecto = "deepseek:deepseek-chat"
permisos = "preguntar"            # D6

[proveedores.deepseek]
tipo = "openai"                   # openai | ollama
base_url = "https://api.deepseek.com/v1"
clave_env = "DEEPSEEK_API_KEY"    # nombre de la variable, nunca el valor
herramientas = "nativo"           # nativo | json | ninguno
contexto = 64000
modelos = ["deepseek-chat", "deepseek-reasoner"]

[proveedores.kaggle]
tipo = "openai"
base_url_env = "PANZUDA_URL_KAGGLE"   # D8: URL variable del túnel; también /proveedor url kaggle <url>
clave_env = "KAGGLE_API_KEY"
herramientas = "json"
modelos = ["qwen2.5-coder:7b", "cyber-rabbit"]

[proveedores.bonsai]               # RF-13, preparado para el futuro
tipo = "openai"
base_url = "http://127.0.0.1:8080/v1"
herramientas = "json"
arranque = ["llama-server", "-m", "C:/modelos/Bonsai-8B-Q1_0.gguf", "--host", "127.0.0.1", "--port", "8080"]
```

- **Modelo activo.** Se identifica como `perfil:modelo`. `/model` sin argumentos lista los perfiles y sus modelos configurados. Si se pide, consulta también `listar_modelos()`, que usa `GET /models` o `GET /api/tags` y no gasta tokens.
- **Cambio en caliente.** `/model perfil:modelo` cambia de modelo en caliente: el historial se conserva y el siguiente turno usa el modelo nuevo.
- **Valores por defecto.** El archivo se valida al cargar. Si `modelo_por_defecto` falta o no existe, el harness arranca igualmente, avisa y obliga a elegir con `/model` antes del primer turno. Nunca simula un modelo.
- **`arranque`.**
  - El harness solo lo ejecuta con `/proveedor arrancar <perfil>`, previa confirmación, y únicamente si `base_url` es loopback.
  - Rechaza el perfil si los argumentos de `arranque` incluyen `--host` con un valor que no es loopback.
  - El proceso se termina al salir del harness.
  - El harness no comprueba la integridad del binario: es responsabilidad del usuario.

### 3.3 Reglas de seguridad de las claves (RNF-01, D7)
- **Origen de la clave.** Solo se lee de la variable de entorno que nombra `clave_env`. Además, opcionalmente, de un archivo `secrets.toml` en el mismo directorio de configuración del usuario, con permisos de solo el usuario en Linux. Nunca del repositorio.
- **`secrets.toml` y claves vacías.**
  - Si `secrets.toml` es legible por otros usuarios (Linux), el harness se niega a usarlo y explica cómo corregir los permisos.
  - Si `clave_env` está definida pero vacía o ausente, el resultado es un error `autenticacion` y la petición no se envía.
- **Destinos permitidos.** `is_secure_endpoint(url)`:
  - Parsea con `urllib.parse.urlsplit`.
  - Devuelve verdadero si el esquema es `https`, o si es `http` y el host es literalmente `localhost` o una IP (`ipaddress`) con `is_loopback`. Los nombres que apuntan a loopback, como `127.0.0.1.nip.io`, **no** cuentan.
  - Todas las peticiones usan `follow_redirects=False`.
- **Red local por HTTP (D7).** Se permite sin clave. Si el perfil declara `clave_env` y la URL es `http://` a un host que no es loopback, el harness se niega a usar el perfil con un error claro y no envía la petición.
- **Túneles.** `*.trycloudflare.com` es HTTPS, así que es válido.
- **Redacción de secretos.** Antes de escribir algo en pantalla, en la sesión o en el log se reemplazan por `<REDACTADO>` los valores de todas las claves cargadas y las cabeceras `Authorization`. Esto también se aplica a la salida de las herramientas, por ejemplo a un comando que imprima el entorno.

### 3.4 Tool calling (RF-04)
- **`herramientas = "nativo"`:**
  - Se envía `tools=[...]` en formato OpenAI, u Ollama `/api/chat` con `tools`.
  - **OpenAI-compatible:** las llamadas en streaming se acumulan por `index` hasta el cierre del mensaje.
  - **Ollama nativo (`/api/chat`):** entrega `tool_calls` completas, con `arguments` como objeto y a veces sin `id`. El adaptador sintetiza el id, serializa los argumentos y usa `tool_name` en el mensaje `tool`.
  - **Uso de tokens en streaming:** se pide con `stream_options.include_usage`, configurable por perfil (`uso_en_stream = true|false`), porque algunos servidores compatibles lo rechazan.
- **`herramientas = "json"`:** es el protocolo de respaldo.
  - Se añade al prompt de sistema la lista de herramientas y la instrucción de responder con un bloque:
    ````
    ```herramienta
    {"nombre": "leer_archivo", "argumentos": {"ruta": "README.md"}}
    ```
    ````
  - El harness extrae los bloques, valida el JSON y el esquema, y los trata igual que las llamadas nativas.
  - En este modo el historial no usa el rol `tool`, porque muchas plantillas no lo aceptan:
    - El asistente conserva su texto crudo.
    - Cada resultado vuelve como mensaje `user` con un bloque ```` ```resultado id=<n> nombre=<herramienta>``` ````.
- **Argumentos inválidos.** Si el JSON o el esquema no valen, se devuelve al modelo un resultado de error con el motivo. Tras **2 respuestas inválidas consecutivas** el turno termina con un error claro (RNF-05).
- **`herramientas = "ninguno"`:** solo chat. Las herramientas no se ofrecen, y el harness lo indica en `/tools`.
- **Detección del modo.** Si un perfil `nativo` recibe un error de la API que indica que no admite `tools`, el harness lo dice y sugiere `herramientas = "json"`. No cambia de modo en silencio.
- **Razonamiento.** El texto de `reasoning_content`, de `deepseek-reasoner` y de otros modelos que lo devuelvan, se muestra atenuado.
  - Si se reenvía o no se decide por perfil, con `reenviar_razonamiento = "nunca" | "dentro_del_turno" | "siempre"`; el valor por defecto es `"nunca"`.
  - `dentro_del_turno` conserva el razonamiento entre los pasos con herramientas de un mismo turno y lo elimina al empezar un turno nuevo.
  - `siempre` reenvía el `reasoning_content` de todos los mensajes del asistente en todas las peticiones siguientes.
  - **Verificado el 2026-12-16** en la guía "Thinking Mode" de DeepSeek (api-docs.deepseek.com/guides/thinking_mode): cuando la petición incluye `tools`, DeepSeek exige reenviar `reasoning_content` en todas las peticiones siguientes y, si falta, responde 400. Por eso el perfil de DeepSeek usa `"siempre"`.

### 3.5 Tiempos máximos
- Conexión: 10 s.
- Lectura entre fragmentos de stream: 300 s, configurable por perfil, porque los puentes en T4 son lentos.
- Sin límite total por turno; Ctrl+C lo corta.
- Los 12 s y 20 s de `llm_provider.py` no sirven para un agente.

## 4. Bucle del agente

```
turno(entrada):
  historial += user(entrada)
  for paso in 1..max_pasos (por defecto 25):
      respuesta = stream(provider.chat(historial, herramientas_permitidas, modelo))
      historial += assistant(respuesta.texto, respuesta.llamadas)
      if no respuesta.llamadas: return OK
      for llamada in respuesta.llamadas (en orden):
          decision = permisos.evaluar(llamada)        # permitir | preguntar | denegar
          if preguntar: decision = ui.confirmar(llamada)   # muestra diff o comando
          resultado = ejecutar(llamada) if permitida else error("denegado por …")
          historial += tool(llamada.id, truncar(redactar(resultado)))
  return ERROR("límite de pasos alcanzado")
```

- **Rechazos y fallos de herramientas.** Una herramienta denegada o que falla no termina el turno: el modelo recibe el motivo y decide qué hacer.
- **Errores del proveedor.** Un `ErrorProveedor` termina el turno, con un mensaje claro y el código de error para el modo `-p`.
- **Límite de resultados.** Cada resultado de herramienta se trunca a 20 000 caracteres, con un aviso `[… truncado N caracteres]`.

## 5. Herramientas (RF-05)

| Herramienta | Argumentos | Tipo | Notas |
|---|---|---|---|
| `leer_archivo` | `ruta`, `desde?`, `hasta?` | lectura | Numera las líneas. Si no se da rango, lee como máximo 2000 líneas. Rechaza binarios. |
| `listar` | `ruta?`, `patron?` | lectura | Glob. Ignora `.git`, `node_modules`, `.venv` y `__pycache__`. Máximo 500 entradas. Cada resultado se filtra por confinamiento, porque el glob puede seguir enlaces simbólicos. |
| `buscar` | `regex`, `ruta?`, `glob?` | lectura | Usa `rg` si existe; si no, una búsqueda en Python. Máximo 200 coincidencias. `rg` se invoca **sin shell** (`create_subprocess_exec` con lista de argumentos): `rg --no-config -n -e <regex> [--glob <glob>] -- <ruta>`. La ruta pasa por el confinamiento. Ningún argumento del modelo puede interpretarse como opción. |
| `editar` | `ruta`, `antiguo`, `nuevo` | escritura | `antiguo` debe aparecer exactamente una vez. Muestra un diff unificado antes de confirmar. |
| `escribir_archivo` | `ruta`, `contenido` | escritura | Si el archivo existe, muestra un diff; si no, el contenido completo (truncado en pantalla). |
| `ejecutar_comando` | `comando`, `timeout_s?` (máx. 600, por defecto 120) | ejecución | Windows: `powershell -NoProfile -NonInteractive -Command`. Linux: `bash -c`. Directorio de trabajo: el del proyecto. Salida truncada. `stdin=DEVNULL`. La salida se decodifica en UTF-8; si no es UTF-8 válido y no contiene ningún carácter UTF-8 multibyte, se usa la codificación local (`locale.getpreferredencoding(False)`), y si esta también falla, UTF-8 con `errors="replace"` (ver la spec de F5.5, §6.3); en PowerShell se fuerza `[Console]::OutputEncoding=[Text.Encoding]::UTF8`. **El entorno del subproceso excluye todas las variables nombradas en `clave_env` y `base_url_env` de cualquier perfil.** Además excluye las que coinciden con la lista configurable `entorno_excluir`, que por defecto es `*_KEY`, `*_TOKEN`, `*SECRET*`, `*_PASSWORD`, `*_PAT` y `*_CREDENTIALS`, sin distinguir mayúsculas. Árbol de procesos: en Windows, `CREATE_NEW_PROCESS_GROUP` y `taskkill /T /F /PID` al cancelar o agotar el tiempo; en Linux, `start_new_session=True` y `os.killpg`. |
| `delegar` | `rol`, `brief`, `modelo?`, `herramientas?` | orquestación | Disponible desde F5 (§8). |

**Confinamiento al directorio de trabajo (RF-06).**
- Toda ruta se resuelve con `Path.resolve()`, que sigue enlaces simbólicos, y debe quedar dentro del directorio de trabajo resuelto. Si no, se deniega.
- En Windows la comparación no distingue mayúsculas y rechaza rutas UNC.
- `ejecutar_comando` no puede confinarse así: queda protegido por la política de permisos (§6) y por la confirmación.

## 6. Permisos (RF-06, D6)

### 6.1 Modos
| Modo | Lectura | Escritura | Ejecución |
|---|---|---|---|
| `solo_lectura` | permitir | denegar | denegar |
| `preguntar` (por defecto, D6) | permitir* | preguntar | preguntar |
| `automatico` | permitir | permitir | permitir, salvo la lista de denegados |

\* **Archivos sensibles.** La lectura (`leer_archivo`, y `buscar` cuando la ruta los incluya) de archivos que coinciden con `**/.env*`, `**/*.pem`, `**/*.key`, `**/id_rsa*`, `**/id_ed25519*`, `**/secrets.*` o `**/*credentials*` exige **preguntar en todos los modos**, también en `automatico`. Además, `buscar` excluye esos archivos por defecto. Su contenido saldría hacia un proveedor remoto y la redacción no conoce esas claves.

**Límite de esta regla.** No cubre `ejecutar_comando`: `cat .env` o `Get-Content .env` en modo `automatico` no se detectan. El aviso que se muestra al pasar a `automatico` lo dice explícitamente.

**Rutas de Windows.** Se rechaza cualquier `:` fuera de la letra de unidad, porque son flujos de datos alternativos como `x.pem::$DATA`. Antes de comparar se quitan los puntos y espacios finales de cada segmento.

- `/permisos <modo>` cambia de modo durante la sesión.
- Pasar a `automatico` pide confirmación y muestra un aviso.
- La opción `--permisos` permite fijar el modo al arrancar.

### 6.2 Reglas
Las reglas se definen en el archivo de usuario y, si existe, en `.panzuda/permisos.toml` dentro del proyecto. Las reglas del proyecto solo pueden **restringir**, nunca ampliar.

```toml
permitir = ["ejecutar_comando(git status*)", "ejecutar_comando(pytest*)"]
denegar  = ["ejecutar_comando(*rm -rf*)", "ejecutar_comando(*Remove-Item*-Recurse*)", "escritura(**/.env*)", "escritura(.git/**)"]
```

- **Orden de evaluación:**
  1. Confinamiento de rutas.
  2. `denegar`, que siempre gana.
  3. `permitir`.
  4. El modo.
- **Patrones.** Siguen el formato `herramienta(patrón)` o `categoría(patrón)`, donde la categoría es `lectura`, `escritura` o `ejecucion`.
- **Patrones de comandos.** Se comparan con `fnmatch.fnmatchcase` sobre el comando completo.
- **Patrones de rutas.** Usan un comparador propio, `coincide_ruta(patron, ruta)`:
  - **Ruta comparada:** la ruta relativa al directorio de trabajo, obtenida **después** de `Path.resolve()` y normalizada con `/`. Así, `sub/../.env` se compara como `.env`.
  - **Segmentos:** el patrón se divide por `/`. `**` coincide con **cero o más** segmentos, de modo que `**/.env*` cubre `.env` en la raíz y `a/b/.env.local`. Cada segmento restante se compara con `fnmatchcase`.
  - **Mayúsculas:** en Windows se aplica `casefold()` al patrón y a la ruta, así que `.ENV` y `.GIT/config` coinciden. En Linux se distinguen mayúsculas.
  - **Uso:** el mismo comparador sirve para los archivos sensibles (§6.1), para `permitir`/`denegar` y para la exclusión de `buscar`.
  - No se usa `fnmatch` sin `case`, que en Windows altera las barras.
- **Lista blanca de caracteres para `permitir`.** Una regla `permitir` de comando solo se aplica si el comando completo cumple `^[A-Za-z0-9 _./:=@+,-]*$`, más el carácter `'` siempre que las comillas simples estén balanceadas. El contenido entre comillas sigue limitado a la misma lista blanca. Cualquier otro carácter obliga a preguntar, aunque el comando coincida con el patrón: salto de línea, `;`, `&`, `|`, `<`, `>`, `` ` ``, `$`, `(`, `"`, `%`, `^`, etc. Así se cubren `&&`, `&` simple, el operador `&` de PowerShell, `$(`, `${`, `<(` y las variables.
- **Opciones que siempre preguntan.** En PowerShell, cualquier argumento que sea un prefijo de `-EncodedCommand` (`-e`, `-ec`, `-en`, `-enc`…; sin distinguir mayúsculas, con `-` o `/`) obliga a preguntar siempre.
- **Lista de denegados por defecto:**
  - Borrados recursivos de la raíz o del perfil de usuario.
  - Formatear discos.
  - `git push --force`.
  - La categoría `escritura` sobre `**/.env*`.
  - La categoría `escritura` sobre `.git/**`, porque `core.fsmonitor` y los hooks ejecutan código.
- **Advertencia.** Las listas de denegados son una ayuda, no una barrera de seguridad. La garantía real es el modo `preguntar`.

### 6.2.1 Concreciones de la implementación de F3 (2026-12-16)
Estas precisiones no amplían ningún permiso; donde la spec dejaba margen, eligen la opción más restrictiva.
- **Orden efectivo:**
  1. Confinamiento: una escritura fuera del directorio se deniega en la política, sin preguntar.
  2. `denegar`: reglas del usuario, reglas del proyecto y lista por defecto.
  3. `solo_lectura`, que es absoluto: deniega la escritura y la ejecución aunque haya una regla `permitir`.
  4. Archivos sensibles: su lectura y su escritura siempre preguntan, en todos los modos (también en `automatico`). Ni `permitir` ni `t` los autorizan.
  5. `-EncodedCommand`, que siempre pregunta.
  6. `permitir`.
  7. Permisos de sesión (`t`).
  8. Tabla de modos.
- **Comparación de `denegar` con comandos:** sin distinguir mayúsculas y con los espacios normalizados, porque PowerShell no distingue mayúsculas. `permitir` sí las distingue, con `fnmatchcase` exacto.
- **`permitir` con rutas:** todas las rutas de la llamada deben coincidir. A `denegar` le basta con que coincida una.
- **`denegar` con rutas:** sin distinguir mayúsculas **también en Linux**. Así `.GIT/hooks` se deniega en sistemas de archivos que no distinguen mayúsculas, como WSL sobre `/mnt/c`, exFAT o ext4 con casefold. `permitir` sigue la regla de la plataforma.
- **Sujetos válidos:**
  - Una regla cuyo sujeto no es una herramienta conocida ni una categoría es un error de configuración en `config.toml`.
  - En `.panzuda/permisos.toml` solo se descarta esa regla, con un aviso, y las demás restricciones se siguen aplicando.
- **Archivos sensibles (§6.1):** se reconocen sin distinguir mayúsculas en todas las plataformas. `ID_RSA`, `server.PEM` y `.ENV` son sensibles también en Linux.
- **Lista blanca:** se aplica con `fullmatch`, así que un `\n` final también obliga a preguntar.
- **`-e`:** como es prefijo de `-EncodedCommand`, cualquier comando con `-e` (`pip install -e .`, `grep -e`, `sed -e`) siempre pregunta y no admite `t`. Es la opción restrictiva elegida a propósito.
- **Escritura denegada por defecto:** `**/.env*`, `**/.git/**` (incluye repositorios anidados) y `**/.panzuda/**`, para que el agente no pueda quitar las restricciones del proyecto.
- **Comandos denegados por defecto:** expresiones regulares en `permisos.COMANDOS_DENEGADOS`.
  - `rm` recursivo sobre `/`, `/*`, `~`, `$HOME`, `/home…` o `/root`.
  - `--no-preserve-root`.
  - `Remove-Item`, `rd`, `del` y similares recursivos sobre `C:\`, `$env:USERPROFILE` o `~`.
  - `mkfs`, `Format-Volume`, `format X:`, `diskpart`, `Clear-Disk`, y `dd of=/dev/…`.
  - `git push` con `--force*`, `-f` o `+refspec`, incluido `--force-with-lease`.
- **`-EncodedCommand`:** también `-EncodedArguments` y `-ea`, en cualquier plataforma, porque `pwsh` existe en Linux.
- **`.panzuda/permisos.toml`:**
  - Solo se lee `denegar`. Si aparece `permitir`, se ignora con un aviso.
  - Un archivo inválido se ignora con un aviso visible al arrancar.
- **`entorno_excluir` (config de usuario):** se **suma** a la lista por defecto, nunca la sustituye.
- **Lista por defecto ampliada** tras la revisión Goldfish, porque la de §5 dejaba pasar `PGPASSWORD`, `MYKEY` o `DATABASE_URL`: `*_KEY`, `*_KEY_*`, `*KEY`, `*APIKEY*`, `*API_KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*PASSWD*`, `*_PAT`, `*CREDENTIAL*`, `DATABASE_URL`, `*_DSN`, `*_URI`, `REDIS_URL`, `*JWT*`, `*_PASS`, `PGPASS*`, `*COOKIE*`, `*_AUTH`, `*__AUTH` y `*AUTH_CONFIG*`.
  - No se incluye `*AUTH*`, porque quitaría `SSH_AUTH_SOCK` y rompería git por ssh.
- **Caracteres de control:** todo texto ajeno que se pinta en la consola se muestra con los caracteres de control en forma visible (`\x1b`, `\u202e`…). Esto incluye la confirmación (argumentos, motivo, diff, comando), el stream, los resultados y los errores. Los caracteres afectados son C0 salvo `\n` y `\t`, DEL, C1, los de control bidireccional (incluidos LRM, RLM y ALM) y los de anchura cero (U+200B–U+200D, U+2060, U+FEFF). Así, una secuencia ANSI no puede ocultar parte de un comando que se va a confirmar. Además, la consola no interpreta los códigos de emoji: `:x:` se muestra tal cual, porque `emoji=False`.
- **En `solo_lectura`** el modelo ni siquiera recibe los esquemas de `editar`, `escribir_archivo` y `ejecutar_comando`.
- **`ejecutar_comando`:**
  - Devuelve el código de salida, los primeros 4 000 bytes y los últimos 14 000, donde pytest resume.
  - Tras salir el shell, espera 2 s a que se cierre la salida y después mata el grupo, para cubrir procesos en segundo plano.
  - En Linux siempre se mata el grupo al terminar.
  - **Límite en Windows:** si el shell termina normalmente, los procesos que dejó en segundo plano no se matan, porque `taskkill /T` necesita el PID vivo. Con timeout o cancelación sí se mata el árbol. Queda pendiente usar un Job Object con `KILL_ON_JOB_CLOSE`.
  - En PowerShell se propaga `$LASTEXITCODE` cuando el último comando falla, porque `-Command` solo devuelve 0 o 1.
- **Archivos nuevos:** se crean con `0666 & ~umask`, no con los 0600 del temporal. Un U+FEFF inicial en `contenido`, `antiguo` o `nuevo` se interpreta como BOM y no se duplica.
- **Escritura atómica:** archivo temporal en el mismo directorio y `os.replace`. Se conservan los permisos, el BOM UTF-8 y los saltos `\r\n`.
- **`/proveedor arrancar <perfil>`:**
  - Ejecuta `arranque` sin shell (`Popen` con lista), con `stdin` cerrado.
  - La salida va a `arranque-<perfil>.log` en el directorio de datos.
  - Al salir de panzuda se detiene el árbol de procesos.
  - Solo se ejecuta por este comando explícito del usuario.
- **`--permisos automatico`** en la línea de órdenes cuenta como la confirmación explícita, y muestra el mismo aviso que `/permisos automatico`. El aviso también aparece si el modo `automatico` viene de `config.toml`.
- **`/proveedor arrancar`:** al salir se envía SIGTERM al grupo de procesos y, después, siempre SIGKILL al grupo, también a los hijos que ignoren SIGTERM.

### 6.3 Confirmación
- La pregunta muestra la herramienta, los argumentos, y el diff o el comando.
- Opciones:
  - `s`: sí.
  - `n`: no. Se puede añadir un motivo, que se envía al modelo.
  - `t`: permitir durante la sesión **exactamente** este comando o esta ruta, sin comodines. No se guarda en disco, y nunca se aplica a archivos sensibles.

## 7. REPL y comandos (RF-01, RF-02, RF-11)

- **Entrada:**
  - El historial de entrada se guarda en el directorio de datos del usuario.
  - Multilínea con Alt+Enter, o pegando texto.
- **Salida:** texto en streaming. Las llamadas a herramientas aparecen como líneas compactas con su resultado resumido.
- **Comandos en F1:** `/model`, `/proveedor url <perfil> <url>`, `/ayuda`, `/salir`.
- **Comandos en F2:** `/tools`.
- **Comandos en F3:** `/permisos`, `/proveedor arrancar`.
- **Comandos en F4:** `/sesion`, `/contexto`, `/compactar`.
- **Comandos en F5:** `/agentes`, `/plan`.
- **Modo no interactivo (F4):** `panzuda -p "tarea" --model perfil:modelo [--permisos solo_lectura]`.
  - Imprime la respuesta final.
  - En modo `preguntar` sin terminal interactiva, lo que requiera confirmación se **deniega**.
  - Códigos de salida:

    | Código | Significado |
    |---|---|
    | 0 | OK |
    | 1 | Error de la tarea o límite de pasos |
    | 2 | Configuración o proveedor no disponible |
    | 130 | Cancelado |

## 8. F4–F6 (resumen; cada fase tendrá su propia spec)

- **Sesiones (RF-09).**
  - Una sesión es un archivo JSONL por sesión en el directorio de datos del usuario (`%LOCALAPPDATA%\panzuda\sesiones` o `~/.local/share/panzuda/sesiones`), nunca en el repositorio.
  - Cada línea es un evento: mensaje, llamada, resultado, cambio de modelo o uso, ya redactado.
  - `--resume [id]` o `/sesion reanudar` reconstruye el historial.
- **Contexto (RF-10).**
  - Conteo aproximado: 4 caracteres por token, salvo que la API devuelva `usage`.
  - Al llegar al 80 % de `contexto`, el harness propone `/compactar`: resume con el modelo activo los turnos antiguos y conserva la tarea en curso y los últimos N turnos.
- **Instrucciones del proyecto (RF-08).** El harness carga `AGENTS.md` (o el archivo configurado) del directorio de trabajo en el prompt de sistema.
- **Sub-agentes (RF-07).**
  - `delegar` crea un bucle nuevo, con historial vacío, el brief como único mensaje de usuario, el modelo y las herramientas que se indiquen (por defecto, las del padre) y la **misma política de permisos**.
  - Devuelve solo el texto final.
  - Los sub-agentes no pueden delegar a su vez: la profundidad máxima es 1.
  - Las confirmaciones de los sub-agentes se serializan en el REPL e indican qué sub-agente pregunta.
  - Roles predefinidos: planificador, trabajador y revisor Goldfish.
  - Ejecución en paralelo con `asyncio.gather` y un límite configurable.
- **Coste (RF-12).** Uso de tokens por modelo en el log de la sesión. El coste se estima solo si el perfil declara precios.
- **Integración con Negrita OS/Krishna (F6).** La auditoría, Negrita Shield y la bóveda se expondrán como herramientas.

## 9. Pruebas (RNF-04)

### 9.1 Proveedor simulado
`ProveedorSimulado(guion)` reproduce una lista de respuestas: texto, llamadas nativas, bloques JSON, JSON inválido y errores. Permite probar el bucle sin red. Las pruebas de adaptadores HTTP usan `httpx.MockTransport` con respuestas SSE grabadas, sin claves reales.

### 9.2 Casos mínimos por fase
- **F1:**
  - Parseo SSE de OpenAI y NDJSON de Ollama: texto y uso.
  - Errores 401, 404, 429, conexión rechazada y JSON roto, cada uno con el error tipificado que le corresponde.
  - `is_secure_endpoint`, con matriz de https, http a loopback, http a LAN y http a un host público.
  - Un perfil con clave y http a la LAN se rechaza sin enviar la petición.
  - La redacción de secretos.
  - Carga y validación de `config.toml`.
  - Que no haya modelo da un error de configuración tipificado y ninguna respuesta simulada; el código de salida 2 se prueba en F4.
  - `/model` cambia de modelo y conserva el historial.
  - Ctrl+C cancela el turno; lo simula una tarea cancelada.
- **F2:**
  - Bucle con 0, 1 y N llamadas.
  - Límite de pasos.
  - Fragmentos de llamada en streaming acumulados.
  - El protocolo JSON: un bloque válido, un bloque inválido seguido de corrección, y dos inválidos que dan error.
  - `reasoning_content` no se reenvía con `"nunca"`. Con `"dentro_del_turno"` se conserva entre pasos del mismo turno y se elimina al empezar un turno nuevo. Con `"siempre"` se reenvía en todas las peticiones.
  - Herramientas de lectura con rangos, binarios y truncado.
  - Escape del directorio de trabajo con `..`, enlace simbólico, ruta absoluta y UNC, todo denegado.
  - `solo_lectura` deniega la escritura.
  - `buscar` con `regex="--pre=calc"` y `ruta="--pre=x"` no ejecuta nada y no interpreta opciones.
  - Leer `.env` y `sub/.env` pregunta en todos los modos, incluido `automatico`.
  - `listar` no devuelve entradas fuera del directorio de trabajo a través de enlaces simbólicos.
  - Protocolo JSON: los resultados vuelven como `user` con bloque `resultado`.
  - Ollama nativo: se sintetiza el id de la llamada.
  - El historial sigue siendo válido tras cancelar entre `assistant(tool_calls)` y sus resultados.
- **F3:**
  - `editar`, con coincidencia única, cero y varias coincidencias, y el diff mostrado.
  - Orden de las reglas: denegar gana sobre permitir.
  - Encadenamiento de comandos, que obliga a preguntar. Casos: `;`, `&&`, `&`, `|`, salto de línea, `$(…)`, `${…}`, `<(…)`, `` ` `` y `-EncodedCommand`.
  - El subproceso no recibe las variables de `clave_env` ni de `base_url_env`.
  - `stdin` cerrado: un comando que pide entrada termina en lugar de colgarse.
  - Escribir en `.git/config` y en `sub/.env` queda denegado.
  - `coincide_ruta`: `**/.env*` coincide con `.env` en la raíz, con `a/b/.env.local` y con `sub/../.env`. En Windows, `.ENV` y `.GIT/config` coinciden con sus reglas.
  - `-ec` y `/EncodedCommand` en PowerShell obligan a preguntar.
  - En Windows, `x.pem::$DATA` se rechaza y `id.key.` se trata como `id.key`.
  - Una variable `OTRA_API_KEY` sin perfil tampoco llega al subproceso.
  - `arranque` con `--host 0.0.0.0` se rechaza.
  - SIGINT real en Linux (prueba de integración con `os.kill`) cancela el turno sin cerrar el REPL.
  - Las reglas del proyecto no amplían permisos.
  - Timeout y cancelación matan el proceso.
  - `-p` sin terminal interactiva deniega lo que requiere confirmación.

### 9.3 CI
- GitHub Actions con una matriz de `ubuntu-latest` y `windows-latest`, y Python 3.11 y 3.13.
- Pasos: `ruff check` y `pytest`.
- Sin secretos en la CI. Las pruebas con modelo real son manuales y se documentan en la PR.

## 10. Criterios de aceptación

- **F0:**
  - Esta spec no tiene hallazgos Blocker ni Major abiertos tras la revisión Goldfish.
  - El usuario la aprueba.
- **F1:**
  1. Conversación de varios turnos con streaming, en consola real, con DeepSeek API y con el puente de Kaggle o Colab.
   - **Desviación respecto a la misión, aprobada por el usuario el 2026-12-16:** la misión pide un modelo local. Se sustituye por el puente porque el equipo tiene ~1 GB de RAM libre y no tiene GPU.
   - El modelo local, cyber-rabbit en Ollama o Bonsai, se probará cuando haya RAM.
  2. `/model` cambia de modelo en caliente y conserva el historial.
  3. Sin modelo configurado, o con el puente caído, se muestra un error claro en el REPL y no hay respuesta simulada. El código de salida 2 se verifica en F4, con `-p`.
  4. Ctrl+C cancela el turno sin cerrar la sesión.
  5. La CI está en verde en Windows y Linux.
- **F2:** el modelo responde correctamente, leyendo y buscando archivos por sí mismo, estas tres preguntas sobre este repositorio:
  1. "¿Qué modo de permisos es el predeterminado y en qué archivo se decide?". Respuesta esperada: `preguntar`, en el JSON de la misión (D6) y en esta spec.
  2. "¿Qué dependencias de ejecución declara `pyproject.toml`?".
  3. "¿En qué función se decide si una URL puede recibir una API key?". Respuesta esperada: `is_secure_endpoint`.

  Debe funcionar con tool calling nativo (DeepSeek) y con el protocolo JSON (puente). Un intento de leer `../` queda denegado.
- **F3:** el agente corrige el fallo del fixture `ejemplos/fallo_prueba/`, que es un módulo con un error y una prueba `pytest` que falla. Muestra el diff, pide permiso, ejecuta las pruebas y confirma que pasan.

## 11. Riesgos

| Riesgo | Mitigación |
|---|---|
| Los modelos de 7B del puente hacen mal el tool calling | Protocolo JSON con validación y reintento limitado, y prompt de sistema con ejemplos. Para tareas exigentes se recomienda DeepSeek. |
| La URL del túnel caduca a mitad de sesión | Error `sin_conexion` claro, y `/proveedor url` para cambiarla sin perder el historial. |
| RAM local escasa (~1 GB libre) | Ningún modelo local en F1–F3. Bonsai por llama-server, opcional. |
| Fuga de claves por salida de herramientas | Redacción de los valores de claves en toda salida (§3.3). |
| `ejecutar_comando` no puede confinarse al directorio | Modo `preguntar` por defecto, lista de denegados, y no auto-permitir comandos encadenados. |
