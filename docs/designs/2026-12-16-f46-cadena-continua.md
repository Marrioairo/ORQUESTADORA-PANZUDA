# Spec F4.6: cadena con todos los proveedores y espera cuando fallan todos

- **Fecha:** 2026-12-16
- **Estado:** revisión 3, con las revisiones Goldfish de la spec (§5) y de la diff (§6).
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
- **`"*"` en `respaldo`:** se sustituye por todos los modelos declarados (`modelos = [...]`) de todos los perfiles, en el orden del archivo (perfil a perfil, modelo a modelo), salvo los que ya estén en la cadena (el principal incluido).
  - Los perfiles sin `modelos` solo entran si se nombran explícitamente (`"local:qwen2.5-coder:7b"`): panzuda no consulta la red para construir la cadena.
  - `"*"` puede aparecer como mucho una vez; si aparece dos veces es un error de configuración.
- **`espera_respaldo_max_s`** (entero ≥ 0, por defecto 1800): tiempo total máximo de espera dentro de un paso. `0` desactiva la espera.
- **Sin `respaldo`:** el comportamiento es el de F4 (ni cadena ni espera). Así no cambian los errores inmediatos que esperan las fases anteriores.

### 2.2 Cadena
- **`Config.cadena(principal) -> list[str]`:** devuelve `[principal]` seguido de `respaldo` con `"*"` expandido, sin duplicados.
- **Principal:** el modelo que eligió el usuario. `Estado.principal` lo guarda.
- **Dos caminos separados:**
  - `elegir_modelo(texto)` (`/model`, `--model`, `modelo_por_defecto`, reanudar) fija el principal **y** el activo.
  - `_cambiar_por_respaldo(etiqueta)` (solo el respaldo) mueve el activo (`Estado.perfil` y `Estado.modelo`) y lo registra en la sesión; el principal no cambia.
  - Al reanudar una sesión, el principal es el último modelo registrado en ella, que puede ser un respaldo. Se acepta: es el modelo con el que el usuario terminó.
- **Cadena persistente, construida en `proveedor_turno`:** `Estado` guarda el `ProveedorConRespaldo` con una clave `(principal, cadena, urls fijadas, espera)`. Si la clave cambia (`/model`, `/proveedor url`, `config.respaldo` modificado), se reconstruye **conservando como activo el eslabón de la etiqueta actual** si sigue en la cadena; si no, el principal. Así etiqueta, uso y proveedor real nunca se desincronizan.
- **Orden circular** (F4.5): activo, activo+1, …, último, principal (índice 0), 1, …, activo−1.

### 2.3 Espera cuando fallan todos
- **Vuelta:** recorrer una vez los candidatos del mismo modo de herramientas, empezando por el activo (F4.5).
- **Errores pasajeros:** `limite` y `sin_conexion`. Los demás errores que saltan (`sin_saldo`, `autenticacion`, `configuracion`, `modelo_no_existe`, `sin_herramientas`) no se arreglan esperando.
- **Constructor de `ProveedorConRespaldo`:** por defecto `espera_max_s=0` (sin espera), `dormir=asyncio.sleep` y `reloj=time.monotonic`. Solo `Estado` pasa `config.espera_respaldo_max_s`; así las pruebas de F4.5 no cambian de comportamiento.
- **Vueltas siguientes:** dentro de la misma petición, los eslabones que fallaron con un error permanente no se vuelven a llamar.
- **Tope con el reloj real:** el tiempo se mide con `reloj()` desde el primer fallo de todos (incluye timeouts y reintentos del SDK, no solo el sueño).
- **Regla:** si en una vuelta todos los eslabones llamados fallan, alguno con un error pasajero, y `transcurrido + siguiente espera ≤ espera_respaldo_max_s`:
  1. Se emite `EsperaProveedor(segundos, intento, error)`.
  2. Se espera (`asyncio.sleep`, cancelable).
  3. Se repite la vuelta desde el activo.
- **Espera creciente:** 10 s, 20 s, 40 s, … con un tope de 300 s por espera.
- **Si no se puede esperar más:** el error final es el **último error pasajero** (si lo hubo; si no, el último), con la lista de los intentados y, si hubo esperas, el total esperado. Así `-p` da el tipo y el código del motivo real.
- **Cadena de un solo eslabón** (p. ej. `respaldo = ["*"]` con un único modelo declarado): también espera.
- **Ctrl+C** durante la espera cancela el turno como cualquier otra cancelación (el historial se repara, F3/F4).
- **En `-p`:** el aviso va a stderr y `--timeout` sigue mandando.
- **Pintor** (también en `-p`, antes del filtro de texto): `Aviso: fallaron todos los modelos (<tipo>: <mensaje>). Reintento <n> en <s> s; Ctrl+C cancela.`
- **`Conversacion._recibir`:** trata `EsperaProveedor` como `CambioProveedor`: descarta lo recibido en el paso, también su uso (no se contabiliza el uso de intentos descartados, igual que en F4.5).
- **Pruebas:** `dormir` y `reloj` se inyectan para no esperar de verdad (`Estado.dormir` es un atributo de clase que las pruebas sustituyen).
- **Modos mezclados:** si el principal es `json`, `"*"` solo aporta los perfiles `json` (filtro de F4.5). Se documenta; no se avisa (fuera de alcance, §1.2).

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

## 5. Revisión Goldfish de la spec (revisión 1 → 2)
| # | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| M1 | Major | Un constructor con espera por defecto haría esperar de verdad a una prueba de F4.5. | Por defecto `espera_max_s=0`; solo `Estado` activa la espera (§2.3). |
| M2 | Major | No se separaba principal de activo: un salto habría cambiado el principal. | Dos caminos explícitos (§2.2), con pruebas. |
| M3 | Major | Reconstruir por `/proveedor url` volvía al índice 0 sin avisar: etiqueta y uso desincronizados. | Se reconstruye conservando el activo por etiqueta (§2.2). Prueba: salto → URL → turno. |
| M4 | Major | Esperas inútiles: se repetían eslabones permanentes y el tope solo medía el sueño. | Los permanentes no se repiten; tope con reloj real (§2.3). Pruebas. |
| m1 | Minor | El error final podía no ser el motivo real. | Último error pasajero. |
| m2 | Minor | Construir la cadena en `elegir_modelo` rompía "sin respaldo = F4". | Se construye en `proveedor_turno` con clave. |
| m3 | Minor | Reanudar convierte el último respaldo en principal. | Declarado y aceptado (§2.2). |
| m4 | Minor | Cadena de un solo eslabón. | También espera; prueba. |
| m5 | Minor | El aviso no saldría en `-p`. | Va antes del filtro; prueba con `-p`. |
| m6 | Minor | Modos mezclados con `"*"`. | Documentado (§2.3). |
| m7 | Minor | Espera tras un paso con herramientas y Ctrl+C. | Prueba: se conserva el paso 1 y el `user` no se duplica. |
| m8 | Minor | Uso de intentos descartados. | Declarado (§2.3). |
| Nits | Nit | Orden circular, principal duplicado, perfiles sin clave. | Redactados; los perfiles sin clave fallan como permanentes y no se repiten. |

## 6. Revisión Goldfish de la diff (sobre `a65dd20`)
| # | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| M1 | Major | Tras un salto, `/model <principal>` no cambiaba la clave de la cadena: la etiqueta decía A y respondía B. | `proveedor_turno` sincroniza el activo con la etiqueta (`fijar_activo`, sin `al_cambiar`). Prueba con turno real. |
| m1 | Minor | El aviso de espera citaba el último error aunque fuera permanente. | Cita el último error pasajero (el motivo de la espera). Prueba. |
| m2 | Minor | El tope empezaba al acabar la primera vuelta. | Se documenta (opción propuesta por el revisor): el tope cuenta desde el final de la primera vuelta fallida y se comprueba antes de cada espera, así que la primera y la última vuelta pueden excederlo en sus timeouts; `--timeout` de `-p` sigue cortando. Medirlo desde el primer fallo cambiaba el número de lecturas del reloj que fija una prueba ya commiteada (QA-02). |
| m3 | Minor | `Estado` no inyectaba el reloj. | `Estado.reloj` (atributo de clase); las pruebas lo sustituyen por el reloj simulado. |
| n1–n3 | Nit | `staticmethod` en el atributo de clase; texto parcial ya pintado antes de un salto o una espera (heredado de F4.5); tipo de `segundos`. | Sin cambios; el texto pintado se documenta como conocido. |
