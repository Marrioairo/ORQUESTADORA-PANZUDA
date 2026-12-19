# F9: modo privado por proyecto

Estado: APTA en la ronda 3 de Goldfish (§6.2); se corrigieron también sus Minor.
Rama: `claude/f9-modo-privado`, desde `main` (`066f044`, F0–F8.1 ya fusionadas).

## 1. Objetivo y alcance

El usuario trabaja con código y datos de clientes. Hoy panzuda redacta las claves, pero no impide que el contenido de un proyecto salga hacia una API en la nube: basta con que el modelo activo, un eslabón del respaldo, un sub-agente o un agente externo sea de la nube.

F9 añade un **nivel de privacidad**. Con él, panzuda se niega a enviar nada a un destino que el nivel no permite, aunque se agoten los demás.

**Dentro del alcance:**
- Clasificar cada destino de datos como `local`, `propia` o `nube` (§2.1).
- Tres niveles: `abierta`, `propia` y `local` (§2.2), que se fijan en la configuración del usuario, el proyecto, la línea de órdenes o el REPL (§2.3).
- Un punto de control único para **toda** petición HTTP a un modelo (§2.4). Cubre:
  - el modelo activo;
  - la cadena de respaldo;
  - los sub-agentes y sus modelos;
  - `/compactar`;
  - `/model <perfil>` (listado).
- Agentes externos (F5.5) y servidores MCP (F5.6): se declaran con `ubicacion`. Por defecto cuentan como `nube` (§2.6).
- `/privacidad`, `--privacidad`, el aviso al arrancar y la marca en `/model` (§2.7).

**Fuera del alcance:** ver §2.9. En resumen:
- `ejecutar_comando`;
- las herramientas CLI;
- el tráfico que generen por su cuenta los procesos MCP o externos declarados como `local`.

## 2. Diseño

### 2.1 Clase de un destino

**URL de un perfil de modelo.** La clase se **deriva siempre de la URL ya resuelta**, en cada petición. Así se cubren `base_url_env` y `/proveedor url`, que cambian en caliente:

| Host de la URL resuelta | Clase derivada |
|---|---|
| `localhost` (sin distinguir mayúsculas, con o sin punto final) | `local` |
| IP literal de loopback: `127.0.0.0/8` o `::1` | `local` |
| IP literal de red privada: `10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `fc00::/7` o `fe80::/10` | `local` |
| IPv6 que mapea una IPv4 (`::ffff:a.b.c.d`) | La de la IPv4 |
| Cualquier otra cosa: nombres DNS, IPs públicas, `0.0.0.0`, `100.64/10`… | `nube` |

- Se parte de `httpx.URL(url).host`, el host al que httpx conecta de verdad, y se compara con `urlsplit(url).hostname` en minúsculas, sin la zona IPv6 (lo que sigue a `%` o `%25`) y, si ambos son IP, normalizados con `ipaddress`. Así `[FE80::1]` coincide. Si no coinciden, si el host no es ASCII o si no se puede interpretar, la clase es `nube`. Las formas raras (`2130706433`, `0x7f.1`, `127.1`, `127。0。0。1`, userinfo como `127.0.0.1@evil.com`) son `nube`.
- Una IPv6 con zona (`fe80::1%eth0`) se clasifica sin la zona.
- Nunca se consulta DNS. Un nombre como `mipc.lan` o `127.0.0.1.nip.io` es `nube`, porque no se puede verificar sin resolver el nombre, y resolverlo abre la puerta al DNS rebinding.
- Se usa una lista explícita de redes, **no** `ipaddress.is_private`. Esa propiedad incluye rangos de documentación y reservados que no son una red del usuario.

**Declaración opcional en `[proveedores.<p>]`:** `ubicacion = "propia" | "nube"`.
- `"propia"` es un servidor bajo control del usuario que no es local: un notebook de Kaggle o Colab, un VPS propio, un nombre de la red local.
  - Si la URL deriva `nube`, la clase pasa a `propia`.
  - Si deriva `local`, sigue siendo `local`.
- `"nube"` fuerza `nube` aunque la URL sea local. Sirve, por ejemplo, para un LM Studio o un proxy local que reenvía a una API externa.
- **`"local"` no se puede declarar:** es un error de configuración. Lo local solo se demuestra con la URL. Así, ni un error de escritura ni una URL cambiada en caliente pueden hacer pasar la nube por local.

**Agente externo** (`[agentes.<rol>]` con `externo`) y **servidor MCP** (`[mcp.<s>]`, siempre stdio):
- No tienen URL: son procesos locales que pueden hablar con quien quieran.
- Su clase es la que declare el usuario: `ubicacion = "local" | "propia" | "nube"`.
- **Por defecto, `"nube"`.** Un `claude -p`, un `gemini` o un MCP de GitHub envían datos fuera, y panzuda no puede saberlo, así que el valor por defecto es el seguro.
- Burp por MCP o tus agentes en Go se declaran `ubicacion = "local"`.

Esta declaración solo vale en el `config.toml` del usuario. El proyecto no puede declarar ubicaciones (§2.3).

### 2.2 Niveles

| Nivel | Destinos permitidos | Uso |
|---|---|---|
| `abierta` (por defecto) | `local`, `propia` y `nube` | Comportamiento actual, sin cambios. |
| `propia` | `local` y `propia` | Datos de clientes con tu Qwen en Kaggle o Colab. Ojo: Google y Cloudflare ven el tráfico. |
| `local` | Solo `local` | Lo más estricto: nada sale de tu equipo ni de tu red. |

Orden de restricción: `abierta` < `propia` < `local`.

### 2.3 Dónde se fija y precedencia

1. **`privacidad = "..."`** en el `config.toml` del usuario, en el nivel superior.
2. **`.panzuda/privacidad.toml`** del proyecto (directorio de trabajo), con `nivel = "..."` como única clave.
   - Va en el repositorio del cliente, así que el nivel viaja con el proyecto.
   - Las herramientas de escritura nunca pueden escribir en `.panzuda/` (`DENEGAR_POR_DEFECTO`). `ejecutar_comando` sí podría borrarlo: ver §2.9.
3. **`--privacidad NIVEL`**, para el REPL y para `-p`.
4. **`/privacidad NIVEL`**, en el REPL.

**Reglas:**
- **Suelo** = el más restrictivo de 1 y 2.
- **Nivel inicial** = el más restrictivo del suelo y de 3. `--privacidad` nunca baja del suelo; si lo pide, se usa el suelo y se avisa.
- `/privacidad` puede subir el nivel y puede bajarlo **hasta el suelo, nunca por debajo**. Si se pide bajar más, se rechaza y se dice qué archivo lo fija.
- Al bajar el nivel se avisa de que lo ya conversado se enviará a los nuevos destinos permitidos en la siguiente petición.
- **Archivo del proyecto falla cerrado:**
  - Si existe pero no se puede leer, no es TOML válido, tiene claves desconocidas o un nivel inválido, panzuda **no arranca**. Es un error de configuración: código 2 en `-p` y mensaje con la ruta.
  - Esto es distinto de `permisos.toml`, que solo avisa. Aquí ignorar el archivo significaría bajar la protección en silencio.
  - Un `.panzuda/privacidad.toml` que sea un directorio u otra cosa que no sea un archivo regular también es un error.
- **Dónde se lee:** en `Estado.__init__`, justo después de crear `Confinamiento` y desde su misma raíz (por defecto, `Path.cwd()`). `cli.main` captura el `ErrorConfig` y sale con código 2. Así lo comparten el REPL, `-p` y las pruebas que crean `Estado` directamente. Se lee aunque no exista `config.toml`. `Config.privacidad` tiene un `default_factory` con nivel `abierta`, así que las pruebas que construyen `Config(...)` no cambian.
- **Cómo se detecta el archivo:** primero `os.lstat(".panzuda")`. Si existe y no es un directorio (un archivo, un enlace simbólico), es un error en Linux y en Windows. Después, `os.lstat` del archivo. Solo `FileNotFoundError` (de `.panzuda/` o del archivo) cuenta como "no existe". Cualquier otro `OSError` (permisos, ELOOP), un enlace simbólico o algo que no sea `S_ISREG` es un error de configuración.
- **Reanudar sesiones (`--resume ID`, `--resume`, `/sesion reanudar ID`):**
  - Nuevo evento de sesión: `{"tipo": "privacidad", "suelo": S, "nivel": N}`. Se escribe:
    - al crear la sesión: queda pendiente junto a `inicio` y se escribe con el primer paso, porque una sesión sin pasos no deja archivo (prueba existente de F4);
    - al reanudarla (`Sesion.continuar`), con el suelo ya combinado;
    - cada vez que sube el suelo o el nivel máximo usado.
  - Además, cada evento `mensajes` y `compactado` lleva `"suelo": S` si el suelo no es `abierta`. Así, perder la línea del evento `privacidad` (un proceso que muere escribiendo) no borra el suelo.
  - `_aplicar` acumula el **más restrictivo** de todos los eventos en `DatosSesion.suelo` y `DatosSesion.nivel_max`. Un evento `privacidad` con una clave ausente o un valor que no sea un nivel válido cuenta como `local` y nunca lanza excepción (fallo cerrado). Las sesiones anteriores a F9, sin el evento, cuentan como `abierta`.
  - `Sesion.crear` y `Sesion.continuar` reciben el suelo y el nivel como parámetros **por palabra clave** con valor por defecto. Con `None`, no se escribe ningún evento, y las llamadas posicionales de las pruebas de F4 no cambian (QA-02).
  - Si en `continuar` falla la escritura del evento, se suelta el bloqueo y se lanza `ErrorSesion`: no se reanuda (fallo cerrado).
  - Al reanudar, el suelo pasa a ser el más restrictivo de:
    - el suelo actual;
    - `DatosSesion.suelo`;
    - el `.panzuda/privacidad.toml` de la `raiz` de la sesión, si es otra raíz. Se lee con las mismas reglas de fallo cerrado.
  - Esta comprobación es **el primer paso** de `Estado.reanudar`, antes de `Sesion.continuar` y de `cerrar_sesion`. Si falla, se lanza `sesiones.ErrorSesion` con el motivo. `cli.py` y el REPL ya la capturan, y la sesión actual sigue intacta.
  - El suelo se recombina con los datos releídos bajo el bloqueo (`continuar` los devuelve). La subida del nivel se aplica solo cuando `continuar` ha funcionado.
  - Si el nivel actual queda por debajo del nuevo suelo, sube a él y se avisa. El origen pasa a ser `sesión <id>`, y el rechazo de `/privacidad` lo dice ("solo /sesion nueva lo baja").
  - Si `DatosSesion.nivel_max` es más restrictivo que el nivel resultante, se avisa (no se impone): `Esta sesión usó el nivel «local»; ahora estás en «abierta»: /privacidad local para recuperarlo.`
  - Así quedan cubiertos dos casos:
    - una sesión del proyecto A (en `local`) reanudada desde B sigue en `local`;
    - una sesión de B que se reanudó en A y vuelve a B también, porque el evento escrito en A lo recuerda.
- **`/sesion nueva`:** el suelo vuelve al **suelo base** (configuración y proyecto con los que se arrancó, guardado aparte en `Privacidad.suelo_base`). El nivel no cambia (sigue siendo ≥ ese suelo).

### 2.4 Punto de control de los modelos

- Nuevo módulo `panzuda/privacidad.py`, con:
  - `NIVELES`;
  - `clase_url(url) -> "local" | "nube"`;
  - `clase_perfil(perfil, url)`;
  - `permite(nivel, clase)`;
  - la clase `Privacidad`, mutable, con `suelo_base`, `suelo`, `nivel`, `nivel_max` (el más restrictivo usado en la sesión), `origen` (texto para los mensajes), `fijar(nivel)`, `subir_suelo(nivel, origen)`, `restablecer()` (para `/sesion nueva`) y `comprobar_perfil(perfil, url)`.
- `Config.privacidad: Privacidad` es **un objeto compartido**. Todos los proveedores lo reciben ya a través de `config`: los de la cadena, los de los sub-agentes y el de compactar. Por eso, cambiar el nivel afecta a la siguiente petición de todos.
- `ProveedorHTTP.error_de_excepcion` comprueba `ErrorPrivacidad` **antes** que `ErrorConfig`. El orden importa porque es subclase suya, y lo mismo vale en `ProveedorAnthropic._error`.
- `ProveedorHTTP` gana `_resolver_url()`, que resuelve la URL y llama a `config.privacidad.comprobar_perfil(perfil, url)` **antes de tocar la clave o la red**. Su uso:
  - `_preparar()`, usado por OpenAI y Ollama en `chat` y `listar_modelos`;
  - `ProveedorAnthropic._cliente_sdk()`.
- Si el destino no está permitido:
  - se lanza `ErrorPrivacidad`, subclase de `ErrorConfig`;
  - se convierte en `ErrorProveedor("privacidad", …)`;
  - no se lee la clave, no se crea ningún cliente y no se hace ninguna petición.
- Mensaje, sin host ni URL, porque la URL del túnel es sensible: `Modo privado «local» (origen): el perfil 'deepseek' es de la nube; no se le envía nada. Usa /model con un modelo local o cambia el nivel con /privacidad.`
- **Endurecimiento:**
  - Si el nivel no es `abierta` y la clase derivada de la URL es `local`, el cliente se crea con `trust_env=False`. httpx envía por `HTTP(S)_PROXY` incluso `127.0.0.1` cuando no hay `NO_PROXY`, y así una variable de proxy no puede desviar a un proxy externo el tráfico destinado a la red local.
  - Con `abierta`, o con destinos `propia`/`nube`, se mantiene el comportamiento actual: un proxy corporativo puede hacer falta para llegar al túnel.
  - **Anthropic:** el SDK (≥ 2.22) usa el paquete `httpx2`, no `httpx`, y rechaza un `httpx.AsyncClient`. `_cliente_sdk` le pasa `http_client=anthropic.DefaultAsyncHttpxClient(follow_redirects=False, trust_env=…)`, que conserva los límites y el keepalive del SDK. Así:
    - por defecto el SDK sigue redirecciones, y una 307/308 desde una URL local reenviaría la conversación a otro host; con esto, ningún proveedor las sigue y el punto de control vale para la única petición que se hace;
    - `chat` y `listar_modelos` capturan cualquier excepción al construir el cliente (no solo `ErrorConfig`). Si `_error` la reconoce, la convierte; si no (por ejemplo, `FileNotFoundError` por un `SSL_CERT_FILE` inexistente), devuelven `ErrorProveedor("configuracion", "'<perfil>': no se pudo preparar el cliente (<Tipo>)")`. Si `AsyncAnthropic(...)` falla, se cierra el `http_client` ya creado.
    - Con un nivel distinto de `abierta`, `AsyncAnthropic(..., open_telemetry=False)`. El SDK trae trazas OpenTelemetry activas que, con un *tracer provider* configurado en el entorno, exportan la URL (y, en modo `content`, el contenido) a un colector que puede estar en la nube.
  - El `transporte` de pruebas no se pasa al SDK: las pruebas de Anthropic usan servidores HTTP reales en loopback, como ya hace `tests/test_f45_anthropic.py`.
  - Nota: `trust_env=False` también ignora `SSL_CERT_FILE` y `SSL_CERT_DIR`. Un servidor local HTTPS con CA propia necesita, en nivel `local`, HTTP a loopback (que no lleva clave por la red) o una CA instalada en el sistema. Se documenta.

### 2.5 Respaldo, sub-agentes y compactación

- `"privacidad"` se añade a:
  - `TiposError`;
  - `TIPOS_QUE_SALTAN`: permanente, no pasajero. El eslabón se descarta en esa petición y se sigue con el siguiente.
  - `ERRORES_CONFIG`: código 2 en `-p`.
- Con `respaldo = ["*"]` y nivel `local`:
  - los eslabones de la nube fallan sin red y la cadena llega al primero local **con el mismo modo de herramientas** que el activo. El respaldo ya filtra así (`_candidatos`, F4.6). Si el único local usa otro modo, hay bloqueo total, y el mensaje sugiere `/model <perfil local>`;
  - si no hay ninguno, el error final es de tipo `privacidad` y la tarea **no espera**, porque el error no es pasajero.
- Los sub-agentes, `delegar(modelo=…)` y `/compactar` usan proveedores creados con la misma `config`, así que pasan por el mismo punto de control. No hace falta código específico, pero sí pruebas (§3).

### 2.6 Agentes externos y MCP

- `ubicacion` es una clave nueva y opcional en `_CLAVES_EXTERNO` y en las claves de `[mcp.<s>]`. Se valida al cargar y su valor por defecto es `"nube"`.
- **Agente externo:**
  - Antes de lanzar el proceso, `subagentes` comprueba `privacidad.permite(nivel, ubicacion)`.
  - Si no está permitido, la herramienta devuelve un error al modelo (`bloqueado por el modo privado «local»: el agente externo 'x' es de la nube`) sin lanzar el proceso ni pedir confirmación.
  - Se repite la comprobación justo antes de `_lanzar_externo`, porque el nivel puede cambiar mientras se espera la confirmación del usuario.
- **Servidor MCP:**
  - La comprobación va dentro de `conectar()` en `Estado.conectar_mcp`, antes de crear `ClienteMcp`. Cubre el arranque automático (REPL y `-p`) y `/mcp conectar <servidor>`.
  - Si no está permitido, **no se inicia**: no se lanza el proceso, sus herramientas no se registran y se avisa.
  - Si el servidor ya está en marcha y ahora está bloqueado, `/mcp conectar` comprueba primero y no toca el que corre (ver el punto siguiente: al subir el nivel ya se cerró).
  - **Al subir el nivel**, ya sea con `/privacidad` o porque `/sesion reanudar` subió el suelo, un único método asíncrono, `Estado.aplicar_nivel()`, cierra los servidores MCP en marcha que dejan de estar permitidos **se cierran** (`_desconectar_mcp`) y se avisa. Un proceso vivo con `cwd` en el proyecto podría seguir leyéndolo por su cuenta.
  - `herramientas_mcp` y `_herramienta` reciben la `Privacidad` compartida como parámetro por palabra clave, `privacidad: Privacidad | None = None` (`None` = sin comprobación, solo para las pruebas existentes de F5.6, que así no cambian: QA-02). El código de producción siempre la pasa, y `ejecutar` comprueba el nivel en cada llamada. Así, si se sube el nivel en mitad de la sesión, la llamada a un servidor ya iniciado que deja de estar permitido devuelve el error al modelo sin escribir en el proceso. Esto vale también para los sub-agentes, que comparten el registro.
  - Si se baja el nivel, un servidor que no se inició se conecta con `/mcp conectar <servidor>`.

### 2.7 REPL, CLI e interfaz

- **`/privacidad`** muestra:
  - el nivel, el suelo y su origen;
  - la clase de cada perfil, con solo el **host** de la URL resuelta (`sin URL` si no la hay). Se muestra en la consola y no se guarda en la sesión;
  - la clase de cada agente externo y de cada MCP, cada uno marcado como permitido o bloqueado.
- **`/privacidad abierta|propia|local`** cambia el nivel según §2.3.
- **Al arrancar**, si el nivel no es `abierta`, se muestra una línea: `Modo privado: local (por .panzuda/privacidad.toml)`.
- **`/model`**, en el listado de perfiles, marca con `(bloqueado por privacidad)` los que no están permitidos.
- **`-p`:** se acepta `--privacidad`. Un bloqueo total da el código 2.
- La ayuda, el README, el CHANGELOG y `config.ejemplo.toml` se actualizan. El ejemplo de Kaggle gana `ubicacion = "propia"`.

### 2.8 Versión

0.12.0.

### 2.9 Lo que el modo privado NO cubre (se documenta tal cual)

- **`ejecutar_comando`:** un comando puede enviar datos fuera (`curl`, `git push`, `Invoke-WebRequest`). Lo controlan los permisos (F3): con datos de clientes, usa `preguntar` y reglas `denegar`. El modo privado no intenta adivinar comandos de red.
- **Herramientas CLI declaradas (F5.5):** son programas fijos que eliges tú. Las de red (`red = true`) contactan con el objetivo autorizado (F8), que es su función.
- **Procesos declarados `local`:** si un MCP o un agente externo declarado `local` habla con la nube, el modo privado no lo ve. La declaración es responsabilidad del usuario.
- **Kaggle y Colab (`propia`):** el tráfico pasa por Google y Cloudflare.
- **`ubicacion = "propia"` confía en el usuario:** cualquier URL que se ponga en ese perfil con `/proveedor url`, incluida una API pública por error, cuenta como `propia`.
- **`169.254/16`** cuenta como `local`, e incluye el servicio de metadatos de las VM en la nube (`169.254.169.254`). Un modelo nunca debería apuntar ahí.
- **Las redes privadas no siempre son tu red:** una VM en la nube con IP `10.x`, un túnel WireGuard en `10.x` hacia un VPS o las IPv6 de Tailscale (`fd7a:115c:a1e0::/48`, dentro de `fc00::/7`) cuentan como `local`. Las IPv4 de Tailscale (`100.64/10`) cuentan como `nube`: declara `ubicacion = "propia"`. Para un destino así, mejor `propia` o loopback.
- **Credenciales implícitas del SDK de Anthropic:** si un perfil `anthropic` no tiene clave y el entorno trae federación de identidad (`ANTHROPIC_IDENTITY_TOKEN*` o un perfil de `ant auth login` con federación), el SDK canjea el token con un cliente HTTP propio que respeta los proxies del entorno. Sale un token, no contenido del proyecto. Con modo privado, pon la clave explícita en el perfil.
- **Cambios del archivo del proyecto durante la sesión:** el nivel se lee al arrancar. Si un comando permitido borra `.panzuda/privacidad.toml`, la sesión en curso no baja, pero la siguiente sí. Es la misma limitación que tiene `permisos.toml`.

## 3. Pruebas (TDD: se escriben primero y en rojo)

Archivo `tests/test_f9_privacidad.py`:

1. **`clase_url`:**
   - `local`:
     - `127.0.0.1`, `127.5.5.5`, `[::1]`, `[::ffff:127.0.0.1]`;
     - `localhost`, `LOCALHOST.`;
     - `10.0.0.1`, `172.16.0.1`, `172.31.255.255`, `192.168.1.10`, `169.254.1.1`;
     - `[fc00::1]`, `[fe80::1]`.
   - `nube`:
     - `172.32.0.1`, `8.8.8.8`, `100.64.0.1`, `0.0.0.0`;
     - `api.deepseek.com`, `x.trycloudflare.com`;
     - `localhost.evil.com`, `127.0.0.1.nip.io`, `[::ffff:8.8.8.8]`;
     - `2130706433`, `0x7f.1`, `127.1`, `127.0.0.1@evil.com`, `127。0。0。1`, `[::127.0.0.1]`.
   - `local` también: `[fe80::1%25eth0]`, `[FE80::1]`, `[::FFFF:7f00:1]`.
2. **`clase_perfil`:**
   - `propia` con URL de la nube da `propia`;
   - `propia` con URL local da `local`;
   - `nube` con URL local da `nube`;
   - sin declarar, gana la derivada.
3. **Carga de la configuración:**
   - `ubicacion = "local"` en un perfil es un error;
   - un valor desconocido es un error;
   - `privacidad` inválida es un error;
   - `ubicacion` inválida en un externo o un MCP es un error;
   - sin declarar, un externo o un MCP vale `nube`.
4. **`permite`:** la matriz completa de 3 niveles × 3 clases.
5. **Precedencia (§2.3):**
   - el suelo es el máximo entre config y proyecto;
   - `--privacidad` menor que el suelo da el suelo y un aviso;
   - `fijar` por debajo del suelo se rechaza;
   - `fijar` hasta el suelo funciona.
6. **Archivo del proyecto falla cerrado:**
   - TOML inválido, clave desconocida, nivel inválido o un directorio en su lugar dan `ErrorConfig`;
   - un archivo válido sube el nivel;
   - un archivo con nivel menor que la config deja la config;
   - un enlace simbólico (también roto) da error; si no existe, cuenta como ausente;
   - `.panzuda` como archivo regular da error;
   - se lee aunque no haya `config.toml`.
7. **OpenAI con `httpx.MockTransport`:**
   - con nivel `local` y URL de la nube, `chat` da `ErrorProveedor("privacidad")` y `listar_modelos` da `ErrorListado` de privacidad, ambos con **0 peticiones** y sin leer la clave (la variable no definida no da error de clave);
   - con `127.0.0.1` se hace la petición.
8. **Ollama:** lo mismo que la prueba 7.
9. **Anthropic:**
   - con nivel `local`, `chat` y `listar_modelos` dan `privacidad` y **no se construye** `AsyncAnthropic` (un monkeypatch falla si se construye);
   - con URL local permitida, un servidor en loopback que responde 307 hacia un segundo servidor en loopback: el segundo recibe 0 peticiones;
   - con nivel `local`, el `http_client` del SDK tiene `trust_env=False` y `follow_redirects=False`;
   - un fallo inesperado al construir el cliente (`FileNotFoundError`) se convierte en `ErrorProveedor("configuracion")` y no escapa del generador ni de `listar_modelos`;
   - con un nivel distinto de `abierta`, `open_telemetry=False`.
10. **URL en caliente:**
    - perfil `kaggle` con `ubicacion="propia"` y `base_url_env`:
      - con nivel `propia`, una URL de trycloudflare se permite;
      - con nivel `local`, se bloquea;
      - si la variable pasa a `http://127.0.0.1:11434`, se permite con nivel `local`.
    - `url_sobrescrita` (es decir, `/proveedor url`) se evalúa igual.
11. **Cambio de nivel en caliente:** el mismo objeto proveedor funciona con `abierta` y, tras `fijar("local")`, la siguiente petición queda bloqueada sin red.
12. **Respaldo:**
    - con la cadena [nube, local] y nivel `local`, se responde con el local y el transporte de la nube recibe 0 peticiones;
    - con una cadena solo de nube, hay error final de tipo `privacidad` y no hay `EsperaProveedor`.
12. (bis) **Modos distintos:** con un activo de la nube en modo `nativo` y un local en modo `json`, hay bloqueo total y el mensaje sugiere `/model`.
13. **`-p`:** con un bloqueo total, el código de salida es 2.
14. **Sub-agente:** `delegar` con un modelo de la nube y nivel `local` da un informe de error y 0 peticiones a la nube.
15. **`/compactar`:** con el modelo activo de la nube y nivel `local`, da error y 0 peticiones.
16. **Agente externo:**
    - `nube` con nivel `local` se bloquea sin lanzar el proceso (el ejecutor falso no se llama);
    - `local` se ejecuta.
17. **MCP:**
    - un servidor `nube` con nivel `local` no se inicia (no se crea `ClienteMcp`) y sus herramientas no están en el registro, tanto al arrancar como con `/mcp conectar`;
    - con un servidor `local` iniciado y el nivel subido, la llamada desde un sub-agente también se bloquea;
    - con un servidor `local` iniciado y el nivel subido a una clase que no lo permite, la llamada da error sin escribir en el proceso.
18. **REPL `/privacidad`:**
    - muestra el nivel, el suelo y las clases;
    - sube el nivel;
    - baja hasta el suelo con aviso;
    - por debajo del suelo se rechaza;
    - un argumento inválido da su mensaje.
19. **Aviso al arrancar y `/model`:** aparecen la línea de arranque y la marca `(bloqueado por privacidad)`.
20. **`trust_env`:**
    - con nivel `local` o `propia` y URL local, el cliente httpx tiene `trust_env=False`;
    - con `abierta`, o con `propia` y URL `propia`, el valor por defecto.
21. **Reanudar:**
    - una sesión creada en la raíz A, con `privacidad.toml` en `local`, reanudada desde B sin archivo, con `--resume ID` y con `/sesion reanudar ID`: el nivel queda `local` y hay 0 peticiones a la nube;
    - se escribe el evento `privacidad` al crear (con el primer paso, no antes) y al continuar;
    - una sesión sin evento `privacidad` reanuda con el suelo actual;
    - si se pierde la línea del evento `privacidad`, el `"suelo"` de los eventos `mensajes` lo conserva;
    - si falla la escritura del evento en `continuar`, se lanza `ErrorSesion` y se suelta el bloqueo;
    - un `privacidad.toml` inválido en la raíz A impide reanudar con `ErrorSesion` (código 2 en `--resume`, mensaje en el REPL) y la sesión actual sigue abierta;
    - **B→A→B:** una sesión creada en B (abierta), reanudada en A (`local`) y otra vez en B queda en `local`;
    - un evento `privacidad` con un valor inválido cuenta como `local`;
    - con `nivel_max` más restrictivo, aparece el aviso;
    - `/sesion nueva` devuelve el suelo al de la raíz.
22. **Agente externo:** si el nivel sube mientras se espera la confirmación, el proceso no se lanza.

23. **Subir el nivel cierra los MCP no permitidos:** con `/privacidad` y con `/sesion reanudar`, el servidor falso recibe el cierre y sus herramientas salen del registro.

Las pruebas 7, 8, 10–15 y 21 usan `crear_proveedor` real con `httpx.MockTransport`, un transporte por perfil, y cuentan las peticiones. No usan proveedores simulados, que se saltarían el punto de control.

Las pruebas existentes no se tocan (QA-02).

Añadidas durante la implementación, para matar mutantes supervivientes:
- `clase_url` compara el host de `httpx.URL` con el de `urlsplit` (si divergen, `nube`);
- `.panzuda` como archivo se rechaza aunque `lstat` falle de otra forma (estilo Windows);
- `Sesion.continuar` combina el suelo con lo releído del disco, no con lo que tenía en memoria.

## 4. Criterios de aceptación

- Todas las pruebas pasan en 3.11 y 3.13, ruff está limpio y la CI está en verde en ubuntu y windows.
- Con `privacidad = "abierta"` y sin archivo de proyecto, el comportamiento es idéntico al actual: la suite previa pasa sin cambios.
- **Mutaciones:** cada condición de `clase_url`, `permite`, la precedencia, el punto de control, el bloqueo de MCP o externos y el suelo al reanudar tiene una prueba que la mata. Se comprueba con una lista manual de mutaciones aplicada por script, como en F8 y F8.1: cada una se aplica, se ejecuta `tests/test_f9_privacidad.py` y se exige que falle.
- **e2e en el contenedor:**
  1. servidor falso compatible con OpenAI en `127.0.0.1`, más un perfil «de la nube» que apunta a un puerto que registra conexiones;
  2. con `--privacidad local`, `panzuda -p` responde con el local y el registro de conexiones de la nube queda vacío;
  3. `.panzuda/privacidad.toml` inválido impide arrancar con código 2.
- Goldfish declara APTAS la spec y la diff, sin Blocker ni Major abiertos.

## 5. Riesgos

| Riesgo | Mitigación |
|---|---|
| Un camino nuevo de red que no pase por `_resolver_url` | Todo el HTTP a modelos vive en `proveedores/` (spec F1 §2). La prueba 9 cubre el SDK. Goldfish revisa con `rg "AsyncClient\|AsyncAnthropic"` que no haya otros. |
| Bloquear MCP o externos por defecto molesta | El mensaje dice exactamente qué declarar (`ubicacion = "local"`). Con `abierta` no cambia nada. |
| Un nombre de la red local (`mipc.lan`) cuenta como nube | Es deliberado, por el DNS rebinding. Se declara `ubicacion = "propia"` o se usa la IP literal. |

## 6. Revisión Goldfish de la spec: ronda 1 (NO APTA)

| Hallazgo | Severidad | Corrección |
|---|---|---|
| Reanudar desde otra raíz baja el nivel | Major | §2.3: suelo guardado en `inicio` y `privacidad.toml` de la raíz de la sesión. Prueba 21. |
| `/mcp conectar` se salta el bloqueo | Major | §2.6: comprobación en `conectar()`. Prueba 17. |
| El SDK de Anthropic sigue redirecciones y usa proxies del entorno | Major | §2.4: `http_client` propio. Prueba 9. |
| `exists()` con enlace roto | Minor | §2.3: `os.lstat`. Prueba 6. |
| Dónde y cuándo se lee el archivo | Minor | §2.3: `cli.main`, misma raíz que `Confinamiento`. |
| Orden de `ErrorPrivacidad` frente a `ErrorConfig` | Minor | §2.4. |
| El respaldo filtra por modo de herramientas | Minor | §2.5. Prueba 12b. |
| Enganche del bloqueo de MCP | Minor | §2.6. Prueba 17. |
| Carrera entre confirmación y lanzamiento del externo | Minor | §2.6. Prueba 22. |
| Pruebas con proveedores simulados | Minor | §3, nota final. |
| Faltaban casos de URL | Minor | §2.1 y prueba 1. |
| Las redes privadas no son siempre tu red | Minor | §2.9. |
| `trust_env` y `SSL_CERT_*` | Nit | §2.4, nota. |
| Frase redundante sobre Anthropic | Nit | Quitada. |
| El criterio de mutaciones no se podía verificar | Nit | §4: lista manual por script. |

### 6.1 Ronda 2 (NO APTA)

| Hallazgo | Severidad | Corrección |
|---|---|---|
| El SDK de Anthropic usa `httpx2` y rechaza `httpx.AsyncClient` | Major | §2.4: `DefaultAsyncHttpxClient`, captura amplia; pruebas con servidores en loopback. Prueba 9. |
| No había forma de guardar el suelo al continuar una sesión (fuga B→A→B) | Major | §2.3: evento `privacidad` acumulativo; un valor inválido cuenta como `local`. Prueba 21. |
| Comparación de hosts sensible a mayúsculas e IPv6 | Minor | §2.1. Prueba 1. |
| `.panzuda` como archivo en Windows | Minor | §2.3. Prueba 6. |
| Tipo de error y orden al reanudar | Minor | §2.3: `ErrorSesion` como primer paso. Prueba 21. |
| Proxy del entorno con `propia` y destino local | Minor | §2.4: `trust_env=False` si el nivel no es `abierta` y la URL es local. Prueba 20. |
| MCP no permitido sigue vivo | Minor | §2.6: se cierra al subir el nivel. Prueba 23. |
| Firma de `herramientas_mcp` | Minor | §2.6: parámetro por palabra clave con valor por defecto. |
| El nivel elegido a mano se perdía sin aviso | Minor | §2.3: `nivel_max` y aviso. |
| Nits N1–N5 | Nit | §2.3 (redacción, `/sesion nueva`), §2.6 (`/mcp conectar`), §2.7 (solo el host), §2.9 (metadatos). |

### 6.2 Ronda 3 (APTA)

No hay Blocker ni Major. Se corrigieron estos Minor y Nit:

| Hallazgo | Corrección |
|---|---|
| m1: la prueba 21 hablaba de `inicio` | Prueba 21 reescrita. |
| m2: el evento al crear chocaba con la prueba de F4 | Queda pendiente con `inicio`; parámetros por palabra clave. |
| m3: fallo al escribir el evento en `continuar` | `ErrorSesion` y se suelta el bloqueo. |
| m4: excepciones no reconocidas al construir el cliente de Anthropic | `ErrorProveedor("configuracion")` y cierre del `http_client`. |
| m5: una línea perdida borraba el suelo | `"suelo"` repetido en `mensajes` y `compactado`; evento incompleto → `local`. |
| m6: telemetría OpenTelemetry del SDK | `open_telemetry=False` si el nivel no es `abierta`. |
| m7: `/sesion reanudar` no cerraba los MCP | `Estado.aplicar_nivel()` común. Prueba 23. |
| n1–n6 | Numeración, firma `None`, origen `sesión <id>`, `suelo_base` y `nivel_max` en `Privacidad`, orden de `reanudar`, línea en §2.9. |

### 6.3 Resultado de mutaciones

44 mutaciones aplicadas por script. Todas fallan salvo una, que es **equivalente**: quitar la exigencia de host ASCII en `clase_url`. Un host no ASCII nunca es igual a `localhost` ni se interpreta como IP, así que el resultado ya es `nube`. Se mantiene como defensa en profundidad.

## 7. Revisión Goldfish de la diff (APTA)

Sin Blocker ni Major. Correcciones:

| Hallazgo | Corrección |
|---|---|
| Minor 1: el aviso y el bloqueo atribuían el nivel al origen del suelo | `Privacidad.origen_nivel` (`--privacidad`, `/privacidad`, archivo o sesión). Dos pruebas nuevas. |
| Minor 2: canje de credenciales implícito del SDK de Anthropic | Documentado en §2.9. |
| Minor 3: una `raiz` malformada (NUL) en la sesión lanzaba `ValueError` sin capturar | `ErrorSesion` en `_suelo_al_reanudar` y `ErrorConfig` en `_lstat`. Prueba nueva. |
| Nit 5: frase repetida en §2.6 | Quitada. |
| Nit 7: la prueba del cliente de Anthropic no lo cerraba | Ahora lo cierra. |
| Nit 4 (evento `privacidad` doble al reanudar) y Nit 6 (TOCTOU de quien ya escribe en el proyecto) | Se aceptan: inofensivos. |
