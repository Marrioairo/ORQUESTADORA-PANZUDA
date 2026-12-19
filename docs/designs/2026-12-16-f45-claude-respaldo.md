# Spec F4.5: proveedor Claude (API de Anthropic) y respaldo automático entre proveedores

- **Fecha:** 2026-12-16
- **Estado:** revisión 3, con los hallazgos de la revisión Goldfish de la diff incorporados (§7).
- **Base:** F4 (`claude/f4-sesiones-contexto`, PR #4). Misión: RF-02 (varios proveedores) y la petición del usuario del 2026-12-16: "si se acaban los tokens de una cuenta, que tome créditos de otro proveedor para no quedarse colgado o a medio trabajo".
- **Rama:** `claude/f45-claude-respaldo`, sobre F4.
- **Método (pedido por el usuario):**
  - TDD: primero las pruebas en rojo, luego la implementación mínima y después el refactor.
  - Código limpio: funciones pequeñas con un solo propósito, nombres claros y sin duplicación.
  - Control de calidad: QA-01 a QA-05, ruff, pytest en 3.11 y 3.13, e2e y revisión Goldfish de la spec y de la diff.

## 1. Alcance

### 1.1 Qué entra
1. **Adaptador nativo `tipo = "anthropic"`**, con el SDK oficial `anthropic` (no la capa de compatibilidad con OpenAI). Incluye streaming, herramientas, razonamiento y uso.
2. **Error `sin_saldo`**, nuevo y común a todos los proveedores: créditos agotados o cuota de facturación.
3. **Respaldo automático:** una cadena ordenada de modelos. Si el modelo activo falla por saldo, clave, límite, conexión o modelo inexistente, el paso en curso se repite con el siguiente modelo de la cadena, sin perder la conversación.
4. Configuración, documentación y versión 0.5.0.

### 1.2 Qué no entra
- Usar la **suscripción de claude.ai** (Pro/Max). No está permitido en un harness propio. Solo se usan credenciales de Claude Console: `ant auth login` o una API key.
- Compactación del lado del servidor, hilos de mensajes y herramientas de servidor (búsqueda web, ejecución de código).
- Sub-agentes (F5) y chat en el navegador (fase nueva F7, que requiere actualizar la misión).

## 2. Proveedor Claude

### 2.1 Configuración del perfil
```toml
[proveedores.claude]
tipo = "anthropic"
# base_url por defecto: https://api.anthropic.com. Solo se admite https:// o loopback.
# clave_env es opcional. Si no se indica, el SDK usa ANTHROPIC_API_KEY o el perfil de `ant auth login`.
modelos = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
esfuerzo = "high"          # low | medium | high | xhigh | max (opcional; Opus 5.5 usa medium por defecto)
max_tokens = 64000         # opcional; por defecto 64000 (siempre en streaming)
reintentos = 2             # opcional; reintentos del SDK ante 429/5xx/conexión antes de devolver el error
contexto = 1000000
precio_entrada = 4.0
precio_salida = 20.0
```
- **Campos nuevos de `Perfil`:**
  - `esfuerzo` (validado contra los cinco niveles);
  - `max_tokens` (entero mayor que 0);
  - `pensamiento`: `"adaptativo"` (por defecto) u `"omitir"`, para modelos antiguos que no aceptan el pensamiento adaptativo.
  - `reintentos` (entero ≥ 0, por defecto 2): `max_retries` del SDK. Con respaldo conviene dejarlo bajo para saltar antes.
- **En un perfil `anthropic`:**
  - `herramientas` debe ser `"nativo"`;
  - `reenviar_razonamiento` no se usa (Claude tiene su propio mecanismo, §2.3);
  - `uso_en_stream` no se usa.
- **Seguridad:** la URL debe ser https o loopback **siempre**, porque el SDK puede adjuntar credenciales que el harness no ve, como las de `ant auth login`. Si `ANTHROPIC_API_KEY` o la clave del perfil existen, se registran en el redactor.

### 2.2 Petición
Se usa `client.beta.messages.stream(...)`, con streaming siempre:
- `model`, `max_tokens`, `system` (el prompt de sistema del harness, estable dentro de la sesión).
- `messages`: traducción del historial neutro (§2.3).
- `tools`: los esquemas de herramientas, con `eager_input_streaming: true`. El harness ya valida los argumentos contra el esquema y trata el JSON inválido (spec §2.2 de F2).
- `cache_control: {"type": "ephemeral"}` a nivel superior: caché de prompt automática.
- `output_config: {"effort": ...}` solo si el perfil declara `esfuerzo`.
- **Pensamiento** (si `pensamiento = "adaptativo"`):
  - `thinking: {"type": "adaptive", "display": "summarized"}`. El resumen se muestra como razonamiento atenuado.
  - En los modelos con pensamiento vinculado a la conversación (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-fable-5-1`/`5-2` y `claude-mythos-5-1`/`5-2`, por nombre exacto; Haiku 5.5 queda fuera hasta verificar que acepta `block_binding`) se añade `thinking.block_binding.prefix_mismatch_behavior = "drop_block"`, con la beta `thinking-binding-controls-2026-08-01`.
  - **Motivo:** panzuda edita el historial a propósito con `/compactar`, `/contexto recargar`, `/model`, el respaldo y las sesiones redactadas. Con `drop_block`, un bloque de razonamiento que deja de ser válido se descarta sin error, en vez de devolver un 400.
- **Respaldo ante rechazos:** en `claude-opus-5-5`, `claude-opus-5`, `claude-sonnet-5-5` y `claude-fable-5-1`/`5-2` se envía `fallbacks: "default"`, con la beta `server-side-fallback-2026-07-01`. Si el modelo rechaza la petición por política, la API la repite en un modelo de respaldo.

### 2.3 Traducción del historial
- **`user`:** bloque de texto. **`tool`:** bloques `tool_result` (`tool_use_id`, `content`). Los `tool` consecutivos van en **un solo** mensaje `user`.
- **`assistant`:**
  - Si el mensaje trae `extra["anthropic"]` (lo produjo Claude), se reenvía **esa lista de bloques tal cual**: razonamiento con firma, texto, `tool_use`, `fallback`, etc. Así se conservan el orden y las firmas.
  - Si no, se construye a partir de los campos neutros: el texto (si no está vacío) y un `tool_use` por llamada. Si la llamada tiene `argumentos_json` inválido, `input` vale `{"argumentos_invalidos": <texto>}`. Un asistente sin texto ni llamadas lleva `"(sin texto)"`, porque la API no admite contenido vacío.
- **Ids de llamada:** se sanean a `[A-Za-z0-9_-]` en `tool_use` y en `tool_result` con la misma función. Así las llamadas que vienen de otro proveedor (`call:abc`) siguen emparejadas.
- **`Mensaje.extra`:** campo nuevo, `dict[str, Any] | None`. Datos opacos por proveedor; los demás adaptadores lo ignoran.
- **Sesiones:**
  - Se persiste `extra`. Todo texto que contenga pasa por el redactor de forma recursiva, igual que los argumentos JSON.
  - Si la redacción cambia un bloque de razonamiento, su firma deja de valer y `drop_block` lo descarta. Es aceptable: nunca va un secreto al disco.

### 2.4 Respuesta
- **Durante el stream:**
  - `text_delta` → `TextoDelta`.
  - `thinking_delta` → `RazonamientoDelta`.
- **Al terminar:** `get_final_message()` da los bloques completos.
  - Una `LlamadaHerramienta` por `tool_use`, con `argumentos_json = json.dumps(input)`.
  - `Uso(entrada = input_tokens + cache_creation_input_tokens + cache_read_input_tokens, salida = output_tokens)`.
  - Un evento nuevo `BloquesProveedor("anthropic", [bloques como dict])` que `Conversacion` guarda en `Mensaje.extra` del asistente.
  - `Fin(stop_reason)`.
- **`stop_reason`:**
  - `refusal` → `ErrorProveedor("respuesta_invalida", ...)`, con la categoría de `stop_details` si la hay.
  - `max_tokens` con un `tool_use` → `respuesta_invalida` ("la respuesta se cortó por max_tokens").
- **`listar_modelos`:** `client.models.list()`.

### 2.5 Errores del SDK
| Excepción o tipo | `ErrorProveedor.tipo` |
|---|---|
| `AuthenticationError`, `PermissionDeniedError` | `autenticacion` |
| Estado 402 o tipo `billing_error` | `sin_saldo` |
| `NotFoundError` | `modelo_no_existe` |
| `RateLimitError` (tras los reintentos del SDK) | `limite` |
| Tipo `overloaded_error` (529, o a mitad del stream), 5xx, `APIConnectionError`, `APITimeoutError` | `sin_conexion` |
| `BadRequestError` y el resto | `respuesta_invalida` |

Los mensajes de error pasan por el redactor.

### 2.6 `sin_saldo` en los demás proveedores
En el adaptador compatible con OpenAI:
- el estado 402 (DeepSeek "Insufficient Balance") se convierte en `sin_saldo`;
- un 429 cuyo cuerpo diga `insufficient_quota` o `quota` también.

En `-p`, `sin_saldo` da el código 2.

## 3. Respaldo automático

### 3.1 Configuración
```toml
respaldo = ["claude:claude-opus-5-5", "deepseek:deepseek-chat", "kaggle:qwen2.5-coder:7b", "local:qwen2.5-coder:7b"]
```
- Es una lista de nivel superior.
- Cada entrada se valida como `perfil:modelo` de un perfil existente. Una entrada inválida es un error de configuración.

### 3.2 Comportamiento
- **Cadena de un turno:** el modelo activo, seguido de las entradas de `respaldo` en su orden, sin repetir el activo.
- **Errores que hacen saltar al siguiente modelo:** `sin_saldo`, `autenticacion`, `limite`, `sin_conexion`, `modelo_no_existe`, `configuracion` (por ejemplo, falta la clave de ese perfil) y `sin_herramientas`.
- **Errores que no saltan:** `respuesta_invalida`. El fallo es del contenido, no del proveedor.
- **Modo de herramientas:** dentro de un turno solo se salta a perfiles con el mismo modo (`nativo` o `json`) que el turno en curso, para no mezclar protocolos en el historial. Los demás se omiten.
- **Paso en curso:** si el error llega después de que se haya mostrado texto parcial, ese texto se descarta. El adaptador de respaldo emite `CambioProveedor(desde, hacia, motivo)`. `Conversacion._recibir` reinicia el texto, el razonamiento y las llamadas del paso, y descarta el uso del intento fallido (el uso de cada paso es el del modelo que lo terminó). El `Pintor` muestra: `Aviso: <desde> falló (<tipo>: <mensaje>); sigo con <hacia>.`
- **El cambio se queda:** el siguiente paso y los turnos siguientes empiezan por el modelo que funcionó.
  - Estado actualiza `perfil` y `modelo` y registra el evento `modelo` en la sesión.
  - El uso de cada paso se atribuye al modelo que lo produjo.
- **Orden circular:** dentro de un turno, la cadena se recorre desde el activo y, al llegar al final, sigue por el principio; cada eslabón se intenta una vez por paso.
- **Si toda la cadena falla:** se devuelve el error del **último** modelo, con la lista de los que se intentaron.
- **Sin `respaldo` configurado:** el comportamiento es idéntico a F4.
- **Cancelación:** Ctrl+C cancela la cadena entera; no se salta a otro modelo.

### 3.3 Diseño
- **`ProveedorConRespaldo`** (en `proveedores/respaldo.py`): implementa `Provider` sobre una lista de `Eslabon(etiqueta, proveedor, modelo, modo_herramientas)`.
  - `chat()` ignora el parámetro `modelo` y recorre la cadena desde `activo`.
  - Mientras cada proveedor no falle, reenvía sus eventos.
  - Ante un `ErrorProveedor` de la lista de §3.2, emite `CambioProveedor` y pasa al siguiente eslabón.
  - Expone `activo` y una retrollamada `al_cambiar(etiqueta)`.
  - El nuevo activo se fija **justo antes de entregar su `Fin`**: `Conversacion._recibir` deja de leer el generador al recibirlo, así que nada que esté después del bucle llega a ejecutarse.
  - Un `ErrorProveedor` que no salta se entrega y cierra el flujo (el simulado añade un `Fin` detrás que no debe llegar).
- **`Estado.proveedor_turno()`** devuelve el proveedor del perfil activo o, si hay `respaldo`, un `ProveedorConRespaldo` construido para ese turno. Lo usan `repl.turno` y `no_interactivo.ejecutar`.

## 4. Pruebas (se escriben antes que el código)
- **Traducción:**
  - De usuario, asistente con llamadas y tool, a bloques Anthropic.
  - Los `tool` consecutivos agrupados.
  - Los ids saneados y emparejados.
  - `extra` reenviado tal cual.
  - Argumentos inválidos.
  - Asistente vacío.
  - Historial procedente de otro proveedor.
- **Adaptador contra un servidor HTTP falso en loopback** (SSE de la Messages API) con el SDK real:
  - texto, razonamiento, `tool_use`, uso y bloques en `extra`;
  - petición con `system`, `tools`, `thinking`, `block_binding`, `fallbacks` y `cache_control`;
  - las cabeceras beta.
- **Errores:** 401, 402 (`sin_saldo`), 404, 429, 529, `overloaded_error` a mitad del stream, `refusal`, y `max_tokens` con `tool_use`.
- **Seguridad:**
  - Una URL http que no es loopback se rechaza aunque no haya `clave_env`.
  - La clave no aparece en los errores.
  - `extra` se redacta en la sesión.
- **OpenAI compatible:** 402 y 429 con `insufficient_quota` → `sin_saldo`.
- **Respaldo:**
  - salto por `sin_saldo` en el primer paso;
  - salto a mitad del turno, con el texto parcial descartado y el historial coherente;
  - el cambio se queda en el siguiente turno;
  - no salta con `respuesta_invalida`;
  - salta perfiles con otro modo de herramientas;
  - toda la cadena falla;
  - Ctrl+C no salta;
  - el uso se atribuye a cada modelo;
  - evento `modelo` en la sesión;
  - en `-p`, el código 0 tras un salto.
- **Configuración:** `respaldo` inválido; `esfuerzo` inválido; un perfil `anthropic` con `herramientas = "json"` se rechaza.

## 5. Criterios de aceptación
1. Con un perfil `claude` y credenciales de Console, panzuda completa en el REPL una tarea con herramientas (leer, editar, ejecutar). Se prueba en la máquina del usuario.
2. Con `respaldo` configurado, si el primer proveedor responde `sin_saldo` a mitad de una tarea, panzuda sigue con el siguiente sin perder el trabajo y avisa del cambio. Hay prueba automática; en la máquina del usuario se prueba con una clave sin saldo.
3. La CI está en verde en Windows y Linux, y la revisión Goldfish no deja Blocker ni Major.

## 6. Notas de implementación (revisión 2)
- **Cabecera de la clave:** el SDK `anthropic` 2.22 envía la clave como `Authorization: Bearer`, no como `x-api-key`. La prueba acepta cualquiera de las dos; lo que se exige es que la clave llegue solo en una cabecera de autenticación y nunca aparezca en los mensajes de error.
- **Dependencia:** `anthropic>=2.22,<3` (probado con 2.22.0 en Python 3.11 y 3.13). El SDK usa su propio cliente HTTP, así que el adaptador no admite el `transporte` de pruebas de httpx; sus pruebas usan un servidor local en 127.0.0.1.
- **Sin verificar:** llamadas reales a la API de Anthropic (no hay credenciales en el entorno de desarrollo), el formato exacto de `stop_details` en un rechazo real y el comportamiento de `drop_block` con historiales compactados.

## 7. Revisión Goldfish de la diff: hallazgos y resolución
| # | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| 1 | Major | Los bloques `fallback` se guardaban con `from_` (nombre Python) y el paso siguiente daba 400. | `to_dict()` (nombres de la API). Se reenvía desde el último bloque `fallback`, incluido, y solo se ejecutan las herramientas pedidas después. Prueba nueva. **Supuesto sin verificar:** la guía oficial ("continuing the conversation") no estaba disponible sin red; se eligió la opción conservadora. |
| 2 | Major | Tras un salto, el uso de los pasos de A se apuntaba a B. | `Estado._cambiar_por_respaldo` guarda lo pendiente (con la etiqueta de A) antes de cambiar de modelo. Prueba nueva con salto entre pasos. |
| 3 | Major (probable) | Anthropic puede responder sin crédito con 400 `invalid_request_error` ("credit balance is too low"). | 400 o 429 con texto de cuota o saldo → `sin_saldo`. Prueba nueva. |
| 4 | Minor | Sin ninguna credencial, el SDK lanza `TypeError` y salía como `respuesta_invalida`. | → `autenticacion` (salta) con un mensaje que explica cómo dar la credencial; otros `AnthropicError` → `configuracion`. Prueba nueva. |
| 5 | Minor | Sin `clave_env` no se redactaban `ANTHROPIC_API_KEY` ni `ANTHROPIC_AUTH_TOKEN`. | Se registran en el redactor. Prueba nueva. |
| 6 | Minor | La redacción de `extra` puede alterar un bloque firmado; sin `block_binding` (modelos no vinculados), reanudar podría dar 400. | Se documenta: solo afecta a sesiones donde el razonamiento contenía un secreto. Si pasa, el error es `respuesta_invalida` y `/compactar` o una sesión nueva lo resuelve. Sin verificar contra la API. |
| 7 | Minor | Tras un salto, el modelo original sale de la cadena si no está en `respaldo`. | Se documenta (README): para poder volver, inclúyelo también en `respaldo`. |
| 8 | Nit | Tras un error que no salta se podía fijar el eslabón que falló. | `return` explícito. Prueba nueva. |
| 9 | Nit | `id_seguro` podía dar el mismo id a dos ids distintos. | Si hay que sanear, se añade un resumen SHA-256 de 8 caracteres. Prueba nueva. |

### 7.1 Segunda revisión Goldfish (sobre `bafb639`)
Sin Blocker ni Major. El revisor rebaja el Major 2: en el REPL y en `-p` el uso ya se guardaba por paso (`al_paso`); el fallo solo se daba sin guardado por paso.

| # | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| 1 | Minor (regresión) | Guardar siempre antes del salto escribía el `user` de un turno que luego fallaba y se reparaba: la sesión dejaba de guardarse. | Solo se guarda si queda uso pendiente. Prueba nueva con el escenario reproducido. |
| 2 | Minor | El 400 → `sin_saldo` miraba el cuerpo entero e incluía "billing". | El 400 solo mira el mensaje extraído y frases específicas ("credit balance is too low", "insufficient balance", "insufficient_quota"). Prueba nueva con un 400 que cita "/billing". |
| 3 | Minor (sin verificar) | Con un salto a mitad del stream, `Mensaje.contenido` lleva el texto anterior al salto y `extra` no. | Se acepta y se documenta: a Claude se le reenvía `extra` (lo que la API espera); el texto completo es lo que vio el usuario y lo que reciben los demás proveedores. Pendiente de verificar contra la API real y la guía "continuing the conversation". |
| 4 | Nit | `APIResponseValidationError` salía como `configuracion` y hacía saltar. | → `respuesta_invalida`. |
