# Spec F4.6: cadena con todos los proveedores y espera cuando fallan todos

- **Fecha:** 2026-12-16
- **Estado:** revisión 1, pendiente de la revisión Goldfish.
- **Base:** F4.5 (`claude/f45-claude-respaldo`, PR #5).
- **Petición del usuario:** "nos debe dejar agregar los proveedores que queramos para que las acciones o tareas nunca se interrumpan". Eligió dos cambios: **cadena con todos** y **esperar si todos fallan**.
- **Método:** TDD, código limpio, QA-01 a QA-05 y revisiones Goldfish de la spec y de la diff.

## 1. Alcance

### 1.1 Qué entra
1. **Cadena con todos:** la cadena de respaldo puede incluir todos los modelos de todos los perfiles que el usuario declare, sin nombrarlos uno a uno, en el orden que elija.
2. **El principal no sale de la cadena:** tras un salto, el modelo que eligió el usuario sigue en la cadena y se puede volver a él.
3. **Espera:** si en una vuelta completa fallan todos y al menos un fallo es pasajero, la tarea espera y reintenta, con espera creciente, en vez de terminar con error.

### 1.2 Qué no entra
- Saltar entre perfiles con distinto modo de herramientas (`nativo` ↔ `json`): sigue igual que en F4.5 (se omiten).
- Un comando para agregar proveedores desde el REPL: se siguen agregando en `config.toml`, con cualquier `base_url` compatible con OpenAI, Ollama o Anthropic.
- Volver solo al principal cuando se recupere: el cambio sigue quedándose hasta que el usuario elige otro modelo.

### 1.3 Lo que ya era genérico (aclaración)
Panzuda nunca estuvo limitado a los proveedores del ejemplo. Admite cualquier número de perfiles con cualquier nombre, de tipo `openai` (cualquier API compatible: DeepSeek, OpenRouter, Groq, Mistral, Together, xAI, Gemini en su endpoint compatible, vLLM, LM Studio, llama-server…), `ollama` o `anthropic`. F4.6 hace que **todos** puedan entrar en la cadena sin tener que listarlos.

## 2. Diseño

### 2.1 Configuración
```toml
respaldo = ["claude:claude-opus-5-5", "*"]
espera_respaldo_max_s = 1800
```
- **`"*"` en `respaldo`:** se sustituye por todos los modelos declarados (`modelos = [...]`) de todos los perfiles, en el orden del archivo (perfil a perfil, modelo a modelo), salvo los que ya estén en la cadena.
  - Los perfiles sin `modelos` solo entran si se nombran explícitamente (`"local:qwen2.5-coder:7b"`): panzuda no consulta la red para construir la cadena.
  - `"*"` puede aparecer como mucho una vez; si aparece dos veces es un error de configuración.
- **`espera_respaldo_max_s`** (entero ≥ 0, por defecto 1800): tiempo total máximo de espera dentro de un paso. `0` desactiva la espera.
- **Sin `respaldo`:** el comportamiento es el de F4 (ni cadena ni espera). Así no cambian los errores inmediatos que esperan las fases anteriores.

### 2.2 Cadena
- **`Config.cadena(principal) -> list[str]`:** devuelve `[principal]` seguido de `respaldo` con `"*"` expandido, sin duplicados.
- **Principal:** el modelo que eligió el usuario (`modelo_por_defecto`, `--model`, `/model`, o el último modelo de una sesión reanudada). `Estado.principal` lo guarda.
- **Cadena persistente:** `Estado` conserva un `ProveedorConRespaldo` entre turnos y lo reconstruye solo cuando cambia el principal o la URL de un perfil (`/proveedor url`).
  - Un salto mueve el eslabón activo y la etiqueta visible (`Estado.perfil` y `Estado.modelo`), pero **no** el principal.
  - El orden circular de F4.5 hace que, desde el activo, se pruebe el resto y después el principal.
- **`/model X`:** X pasa a ser el principal y el activo; la cadena se reconstruye.

### 2.3 Espera cuando fallan todos
- **Vuelta:** recorrer una vez los candidatos del mismo modo de herramientas, empezando por el activo (F4.5).
- **Errores pasajeros:** `limite` y `sin_conexion`. Los demás errores que saltan (`sin_saldo`, `autenticacion`, `configuracion`, `modelo_no_existe`, `sin_herramientas`) no se arreglan esperando.
- **Regla:** si en una vuelta todos fallan y alguno con un error pasajero, y la espera acumulada más la siguiente no supera `espera_respaldo_max_s`:
  1. Se emite `EsperaProveedor(segundos, intento, error)`.
  2. Se espera (`asyncio.sleep`, cancelable).
  3. Se repite la vuelta desde el activo.
- **Espera creciente:** 10 s, 20 s, 40 s, … con un tope de 300 s por espera.
- **Si no se puede esperar más:** el error final es el del último eslabón, con la lista de los intentados y, si hubo esperas, el total esperado.
- **Ctrl+C** durante la espera cancela el turno como cualquier otra cancelación (el historial se repara, F3/F4).
- **En `-p`:** el aviso va a stderr y `--timeout` sigue mandando.
- **Pintor:** `Aviso: fallaron todos los modelos (<tipo>: <mensaje>). Reintento <n> en <s> s; Ctrl+C cancela.`
- **`Conversacion._recibir`:** trata `EsperaProveedor` como `CambioProveedor`: descarta lo recibido en el paso.
- **Pruebas:** la función de espera se inyecta (`dormir`) para no esperar de verdad.

## 3. Pruebas (antes que el código)
- **Config:**
  - Expansión de `"*"` con perfiles con y sin `modelos`, sin duplicados y con el principal primero.
  - `"*"` repetido da error.
  - `espera_respaldo_max_s` negativo o no entero da error; por defecto vale 1800.
- **Estado:**
  - Turno 1: A falla con `sin_saldo` y se salta a B. Turno 2: B falla con `sin_saldo` y se vuelve a A (el principal sigue en la cadena).
  - `/model` cambia el principal y reconstruye la cadena.
  - Con `"*"`, un modelo no nombrado en `respaldo` recibe el salto.
- **Espera:**
  - Todos fallan con `limite` y en la vuelta siguiente A responde: hay un evento `EsperaProveedor` y `dormir` recibe `[10]`.
  - Espera creciente y tope total (con un máximo de 35: esperas `[10, 20]` y luego error con el total).
  - Solo errores permanentes: error inmediato, sin esperar.
  - `espera_respaldo_max_s = 0`: sin espera.
  - El texto parcial anterior a la espera se descarta.
  - Ctrl+C durante la espera da `CancelledError` y no hace más peticiones.
  - El aviso del Pintor aparece en el REPL.

## 4. Criterios de aceptación
1. Con `respaldo = ["*"]` y varios perfiles declarados, una tarea sigue con cualquiera de ellos si el activo falla, y puede volver al principal.
2. Si todos fallan con un límite o una caída, la tarea espera y sigue sola cuando uno vuelve, dentro de `espera_respaldo_max_s`; Ctrl+C la cancela.
3. Sin `respaldo`, todo se comporta como en F4 (no se cambia ninguna prueba existente).
4. 3.11 y 3.13 en verde, ruff limpio, e2e en verde, CI en verde y Goldfish sin Blocker ni Major.
