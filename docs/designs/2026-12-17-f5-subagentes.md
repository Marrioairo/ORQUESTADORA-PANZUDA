# F5: sub-agentes y orquestación

- **Fecha:** 2026-12-17
- **Rama:** `claude/f5-subagentes`, sobre `claude/f46-cadena-continua`
- **Versión objetivo:** 0.7.0
- **Misión:** RF "Sub-agentes y orquestación" de `docs/designs/2026-12-16-mision-harness-consola.json`
- **Estado:** revisión 3. Incorpora las rondas 1 y 2 de la revisión Goldfish de la spec (§6).

## 1. Alcance

### 1.1 Qué entra

1. **Herramienta `delegar(rol, brief[, modelo])`.** El modelo principal la usa para lanzar un sub-agente:
   - El sub-agente empieza con un contexto limpio. No ve el historial principal, solo su prompt de rol y el brief.
   - Tiene su propio modelo y sus propias herramientas.
   - Devuelve **solo su informe final**, como resultado de la herramienta.
2. **Tres roles predefinidos:**

   | Rol | Herramientas | Tarea |
   |---|---|---|
   | `planificador` | lectura | Escribe una spec o un plan. |
   | `trabajador` | lectura, escritura y ejecución | Implementa y prueba. |
   | `revisor` | lectura | Revisión Goldfish: revisa sin contexto previo y clasifica cada hallazgo como Blocker, Major, Minor o Nit, con `archivo:línea`. |

3. **Roles del usuario** en `config.toml`, con tablas `[agentes.<nombre>]`. Sirven para ajustar un rol predefinido o para crear uno nuevo.
4. **Ejecución en paralelo** de las llamadas a `delegar` que llegan en un mismo paso, con un tope de 4 sub-agentes simultáneos.
5. **Seguimiento en la consola:** los eventos de cada sub-agente salen con el prefijo de su rol. El uso de tokens se atribuye al modelo que lo consumió.
6. **Comando `/agentes`:** lista los roles con su modelo efectivo, sus herramientas y su límite de pasos.

### 1.2 Qué no entra

- **Delegación anidada:** la profundidad es 1. Un sub-agente no recibe `delegar`.
- **Transcripción completa de cada sub-agente** en la sesión. Solo se guarda su informe, porque es el resultado de la herramienta.
- **Roles definidos por el proyecto** (`.panzuda/`, `AGENTS.md`). Son contenido no confiable. El proyecto solo puede *restringir*, con reglas `denegar` (§3).
- **Cola de trabajo y workers persistentes** al estilo ARTEX. Se valorará en F8.
- **MCP, herramientas CLI y agentes en Go.** Se tratan en F5.5.

## 2. Diseño

### 2.1 Módulo `src/panzuda/subagentes.py`

```python
@dataclass(frozen=True)
class Rol:
    nombre: str
    descripcion: str  # la ve el modelo principal en el esquema de delegar
    prompt: str  # va al prompt de sistema del sub-agente
    categorias: tuple[str, ...]  # subconjunto de ("lectura", "escritura", "ejecucion")
    modelo: str | None = None  # "perfil:modelo"; None → modelo activo del principal
    max_pasos: int = 25
    respaldo: bool | None = None  # None → True si no fija modelo, False si lo fija (§2.3)


ROLES_PREDEFINIDOS: dict[str, Rol]
MAX_PARALELO = 4


def roles(config: Config) -> dict[str, Rol]: ...


@dataclass
class InicioSubagente:
    rol: str
    etiqueta: str


@dataclass
class EventoSubagente:
    rol: str
    etiqueta: str
    evento: object


@dataclass
class FinSubagente:
    rol: str
    etiqueta: str
    ok: bool
    pasos: int
    uso: Uso | None


class Delegador:
    def __init__(
        self, *, config, resolver, registro_base, politica, confirmar, redactar, instrucciones, registrar_uso
    ) -> None: ...
    def herramienta(self) -> Herramienta: ...
    async def ejecutar(self, args: dict, contexto: Contexto) -> str: ...
```

**Ubicación de los eventos.** Los eventos de sub-agente se definen en `subagentes.py`, no en `mensajes.py`, para evitar importaciones circulares. Por el mismo motivo, `Contexto.avisar` se tipa como `Callable[[object], None] | None`.

**Estado dinámico.** El `Delegador` no guarda el modo de permisos. Lo lee de `politica.modo` en cada llamada, para seguir los cambios de `/permisos`. La instrucción del proyecto la recibe como función, para seguir los cambios de `/contexto recargar`.

### 2.2 Herramienta `delegar`

**Parámetros:**

- `rol` (string, obligatorio): `enum` con los nombres de los roles.
- `brief` (string, obligatorio).
- `modelo` (string, opcional): **solo existe en el esquema si la config tiene `delegar_modelos`** (lista de nivel superior, vacía por defecto). Su valor debe estar en esa lista. Si no lo está, la llamada da `ErrorHerramienta`.
  - Motivo: un modelo manipulado por una inyección no puede elegir un modelo caro ni mandar a una API remota lo que se leyó en local. El usuario decide de antemano qué modelos se pueden elegir.

**Descripción.** Explica que el sub-agente no ve la conversación, así que el brief debe ser autocontenido: objetivo, archivos y criterios de aceptación. Incluye una línea por rol con el formato `nombre (herramientas): descripción`.

**Categoría `"lectura"`.** `delegar` no toca archivos ni ejecuta nada. Cada acción del sub-agente pasa por la misma `Politica` y el mismo confirmador que las del agente principal.

**Reglas sobre `delegar`.** Las reglas actuales solo coinciden con rutas o con comandos, y no reconocen el nombre `delegar`. Por eso:

- `Herramienta` gana el campo `objetivo: Callable[[dict], str | None]` (por defecto devuelve `None`). Es el texto con el que se compara el patrón de una regla cuando la herramienta no tiene rutas ni comando. Para `delegar`, el objetivo es el nombre del rol.
- `Politica._coincide` recibe ese objetivo. En `denegar`, compara con `fnmatch` sin distinguir mayúsculas. En `permitir` no se usa: `delegar` es de categoría `lectura` y se permite antes de mirar las reglas `permitir`.
- Como las reglas también coinciden por categoría, `denegar = ["lectura(*)"]` bloquea también `delegar`. Es lo esperado: quien prohíbe leer prohíbe que un sub-agente lea por él.
- `sujetos_validos()` añade `"delegar"`.
- Resultado:
  - `denegar = ["delegar(*)"]` desactiva la delegación.
  - `denegar = ["delegar(trabajador)"]` desactiva solo ese rol.
  - Ambas funcionan también en `.panzuda/permisos.toml` del proyecto.

**Campo nuevo de `Herramienta`:** `paralela: bool = False`. En `delegar` vale `True` (§2.5).

**Modelo del sub-agente.** El primero que exista, en este orden:

1. el argumento `modelo`;
2. `rol.modelo`;
3. el modelo **activo** del principal (`Estado.etiqueta`).

**Validación del modelo:**

- El perfil debe existir.
- Si el modelo sale del argumento o de `rol.modelo` y el perfil declara `modelos`, el modelo debe estar en esa lista.
- El modelo activo **no** se comprueba contra la lista: ya lo eligió el usuario con `/model`, que admite modelos no listados.
- Si falla cualquiera de las comprobaciones, da `ErrorHerramienta`.
- Al cargar la config, `rol.modelo` y `delegar_modelos` solo se validan con `separar_modelo`, como `respaldo`. Así un modelo no listado no invalida todo `config.toml`: falla la delegación, con un mensaje claro.

### 2.3 Resolución del proveedor y respaldo

`resolver(etiqueta, con_respaldo)` lo implementa `Estado` y devuelve `(proveedor, modelo, modo_herramientas)`:

- **Sin `config.respaldo`, o con `con_respaldo=False`:** devuelve el proveedor directo del perfil.
- **Con respaldo:** devuelve una **cadena nueva**, `ProveedorConRespaldo(config.cadena(etiqueta), espera_max_s=config.espera_respaldo_max_s, dormir=Estado.dormir, reloj=Estado.reloj)`. Espera como la del principal y las pruebas pueden sustituir el reloj.
  - `resolver` recibe también el `al_cambiar` local. El `Delegador` crea la `Conversacion` del sub-agente **antes** de resolver, para que ese callback pueda leer su uso pendiente.
  - No reutiliza la del principal y dura lo que dura la delegación.
  - Empieza por `etiqueta`. Como la cadena del principal, puede volver a probar más adelante un eslabón que falló en otra cadena: el estado de fallos no se comparte.
  - Su `al_cambiar` es **local**. Antes de cambiar, atribuye el uso pendiente del sub-agente al eslabón saliente (§2.6) y **nunca toca `Estado`**. El modelo del principal no cambia.

**Cuándo se usa el respaldo.** `con_respaldo` vale `rol.respaldo` si está fijado. Si no:

- `True` cuando el modelo sale del modelo activo;
- `False` cuando lo fija el rol o el argumento.

Así, un rol fijado a un modelo local no salta a una API remota salvo que el usuario ponga `respaldo = true` en ese rol.

### 2.4 Ejecución (`Delegador.ejecutar`)

**1. Resolver rol y modelo.** Resuelve el rol (si es desconocido, `ErrorHerramienta` con la lista de roles), el modelo (§2.2) y el proveedor (§2.3).

**2. Calcular las categorías efectivas.** Son `rol.categorias`, reducidas a `∩ ("lectura",)` si `politica.modo == "solo_lectura"`. Después:

- Si el rol tenía categorías y quedan vacías, da `ErrorHerramienta` ("el rol X no tiene herramientas disponibles en el modo solo_lectura").
- Si quedan categorías y el perfil tiene `herramientas = "ninguno"`, da `ErrorHerramienta`.
- Si no quedan categorías, el sub-agente corre en modo `"ninguno"`, solo chat.

**3. Construir el registro.** Es `registro_base.filtrar(categorias)`. `registro_base` es `registro_completo()`, que **no** incluye `delegar`, así que no hay recursión.

**4. Construir las opciones.**

```python
OpcionesAgente(registro, politica, replace(contexto, avisar=None), confirmar_serializado,
               modo, max_pasos=rol.max_pasos, redactar, instrucciones, prompt_rol=rol.prompt)
```

`prompt_rol` es un campo nuevo de `OpcionesAgente`. `sistema()` lo coloca como `Tu rol: …`:

- en la rama normal, tras el texto de herramientas y antes de las instrucciones del proyecto;
- en la rama `"ninguno"`, al principio, antes de las instrucciones del proyecto.

`replace(contexto, avisar=None)` evita que las herramientas del sub-agente emitan eventos al principal sin envoltorio: su propio `_ejecutar` lo vuelve a rellenar.

**5. Ejecutar el turno.** Emite `InicioSubagente`, crea una `Conversacion()` nueva y ejecuta `turno(proveedor, modelo, brief, avisar_envuelto, opciones)` dentro de `try/finally`. En el `finally`:

- registra el `uso_pendiente` que quede, con la etiqueta del eslabón activo (§2.6);
- emite `FinSubagente`.

Esto ocurre también si el turno se cancela o falla.

**6. Devolver el resultado.**

| Caso | Resultado |
|---|---|
| Éxito | Devuelve `"[<rol> · <etiqueta>] " + texto`. `_ejecutar` ya aplica la redacción y el truncado. |
| Error, incluido el límite de pasos | `ErrorHerramienta(f"el sub-agente {rol} ({etiqueta}) falló: {tipo}: {mensaje}")`. |
| Excepción inesperada | `_ejecutar` la convierte en "Error interno…", como con cualquier herramienta. |
| `CancelledError` | Se propaga (§2.5). |

**Concurrencia.** Un `asyncio.Semaphore(MAX_PARALELO)` limita los sub-agentes simultáneos.

### 2.5 Paralelismo en `Conversacion._bucle`

Se ejecutan en paralelo solo si **todas** las llamadas del paso son de herramientas con `paralela=True` y hay más de una. En cualquier otro caso, todo sigue igual que hoy, en secuencia.

**Ejecución:**

- Se crea una tarea por llamada. Cada tarea guarda su `(contenido, invalida)` en una **ranura por índice** nada más terminar.
- El bucle espera con `asyncio.wait(..., return_when=FIRST_COMPLETED)` hasta que terminan todas, o hasta que alguna termina cancelada o con una excepción.

**Si una tarea falla o se cancela,** o si se cancela la tarea externa del turno:

1. Se cancelan las tareas que siguen vivas.
2. Se **espera** a que terminen todas. Así ningún sub-agente sigue escribiendo después de que se repare el historial. La espera es un bucle `while pendientes: await asyncio.wait(pendientes)` que, si recibe otro `CancelledError` (un segundo Ctrl+C), vuelve a cancelar y sigue esperando, y al terminar relanza la cancelación.
3. Las ranuras ya llenas pasan al historial (o a `_resultados_json`, en modo json), en el orden de las llamadas, y salen de `_pendientes`.
4. Se relanza la causa: el `CancelledError` o la primera excepción. `_reparar` marca como "cancelado" solo las llamadas que siguen pendientes, que quedan después de las terminadas.

**Si todo termina bien,** los resultados se añaden en el orden de las llamadas.

**Llamadas inválidas.** `paso_invalido` se calcula igual que en secuencia: basta una llamada inválida.

### 2.6 Uso de tokens

**Registro del uso.** `registrar_uso(etiqueta, uso)` acumula en `Estado.uso_subagentes`. Se llama en dos momentos:

- desde el `al_cambiar` local, con el uso anterior al salto y la etiqueta saliente;
- en el `finally`, con el resto del uso y la etiqueta del eslabón activo.

Esto es correcto porque `Conversacion` suma el uso de un paso *después* de leer el Fin, y la cadena cambia de eslabón *antes* de entregarlo. Por tanto, al cambiar, el uso pendiente es solo de los pasos anteriores.

**Persistencia.** `Estado.persistir()` vuelca `uso_subagentes` con `sesion.registrar_uso` después de guardar el historial. Después lo **vacía siempre**, también cuando no hay sesión, cuando el guardado está desactivado o cuando falló el guardado. Así no crece sin límite. `/contexto` lo muestra porque lee `Sesion.uso`.

### 2.7 Consola

**Pintor.** Muestra con el prefijo `  [rol]` y en atenuado:

- el inicio y el fin de cada sub-agente;
- sus llamadas a herramientas y sus resultados;
- sus avisos de respaldo (`CambioProveedor` y `EsperaProveedor`).

**No** muestra el texto ni el razonamiento en streaming de los sub-agentes. Con varios en paralelo se mezclarían, y el informe ya llega como resultado de la herramienta.

**Confirmaciones.**

- Pasan por un `asyncio.Lock` del `Delegador`. El motivo lleva delante `"[rol] "`.
- Mientras alguien tiene el lock, los eventos de los demás sub-agentes se **retienen** y se emiten al soltarlo, para no ensuciar la pregunta.
- La cola se vacía en el `finally` de la sección con lock, también si la confirmación se cancela. Así no se pierde ningún evento retenido, como el `FinSubagente` de un hermano.

**Brief largo.** En la línea `→ delegar(...)` lo recorta `_args_cortos`, que deja 60 caracteres por argumento.

### 2.8 Configuración

```toml
delegar_modelos = ["claude:claude-sonnet-5-5", "local:qwen2.5-coder:7b"]   # opcional

[agentes.revisor]          # ajusta el rol predefinido
modelo = "local:qwen2.5-coder:7b"

[agentes.documentador]     # rol nuevo
descripcion = "Redacta documentación en español"
prompt = "Eres un redactor técnico…"
herramientas = ["lectura", "escritura"]
modelo = "claude:claude-sonnet-5-5"
max_pasos = 20
respaldo = true
```

Las reglas de validación, por campo:

| Campo | Regla |
|---|---|
| Claves de `[agentes.<rol>]` | Solo `descripcion`, `prompt`, `herramientas`, `modelo`, `max_pasos` y `respaldo`. Cualquier otra da `ErrorConfig`. |
| Rol nuevo | Exige `prompt` y `descripcion`. `herramientas` vale `[]` por defecto. |
| `herramientas` | Subconjunto sin duplicados de `lectura`, `escritura` y `ejecucion`. |
| `max_pasos` | Entero entre 1 y 100. |
| `respaldo` | Booleano. |
| `modelo` y cada entrada de `delegar_modelos` | Se validan con `separar_modelo`; la lista `modelos` del perfil se comprueba al delegar (§2.2). |
| Nombre del rol | `^[a-z][a-z0-9_-]{0,31}$`. |

`"agentes"` y `"delegar_modelos"` pasan a la lista de claves conocidas.

### 2.9 Integración en `Estado`

- `self.registro` es `registro_completo()` más `delegar`, que así sale en `/tools`.
- `registro_activo()` en `solo_lectura` ofrece solo `leer_archivo`, `listar` y `buscar`, **sin `delegar`**. Lo exige una prueba existente de F3 (`test_solo_lectura_no_ofrece_escritura`), que no se modifica (QA-02), y es coherente: el modo más restrictivo no gasta tokens en otros modelos. La reducción del paso 2 de §2.4 queda como defensa adicional.
- `Contexto.avisar` lo rellena `Conversacion._ejecutar` con `replace(opciones.contexto, avisar=avisar)`.
- El modo no interactivo (`-p`) usa el mismo `Estado`. Sin confirmador, se deniega todo lo que necesite confirmación, como hoy.

## 3. Seguridad

- **Misma política para todos.** Cada acción de un sub-agente pasa por la misma `Politica`: confinamiento, reglas `denegar` del usuario y del proyecto, archivos sensibles y modo. Delegar no da permisos nuevos.
- **Bloqueo de la delegación.** `delegar(*)` y `delegar(<rol>)` en `denegar` la bloquean, también desde el proyecto.
- **Elección de modelo.** Que el modelo elija su propio modelo requiere la lista `delegar_modelos` del usuario. Un rol con modelo fijo no usa respaldo salvo que el usuario ponga `respaldo = true`.
- **Opción "t".** Si el usuario responde "t" a una confirmación de un sub-agente, el permiso vale para toda la sesión, también para el principal y para los demás sub-agentes. Es un permiso exacto (ese comando o esa ruta) que el usuario concede a sabiendas. Se indica en el README.
- **Redacción.** La salida de los sub-agentes se redacta en el Pintor y en `_ejecutar`.
- **Origen de los roles.** Los roles solo vienen de la config del usuario.

## 4. Pruebas (TDD) en `tests/test_f5_subagentes.py`

**Proveedores.** Las pruebas usan `ProveedorSimulado`, con una instancia por perfil (cada una tiene un solo guion), o proveedores de prueba con puntos de sincronización.

**Aceptación**

1. Planificador, trabajador y revisor, cada uno con un modelo distinto, configurado por rol.
   - Cada sub-agente recibe solo `system` y el brief, y el `system` contiene su prompt de rol.
   - El trabajador escribe un archivo.
   - La petición del principal que sigue a cada delegación contiene el informe del sub-agente anterior, que es el que usa para el siguiente brief.

**Herramientas por rol**

2. El revisor y el planificador solo reciben herramientas de lectura. Una `escribir_archivo` sale como herramienta desconocida y no se escribe nada.
3. Ningún sub-agente recibe `delegar`.
4. En `solo_lectura` no se ofrece `delegar`, y si el modelo lo pide sale como herramienta desconocida. Llamado directamente, el `Delegador` reduce el trabajador a lectura, y un rol que solo escribe da error.

**Reglas `denegar`**

5. `denegar = ["delegar(*)"]` del usuario deniega la delegación.
6. `delegar(trabajador)` deniega solo ese rol.
7. `delegar(*)` en `.panzuda/permisos.toml` también deniega.

**Elección de modelo**

8. Precedencia argumento > rol > activo, con `delegar_modelos`.
9. Sin `delegar_modelos`, el esquema no tiene `modelo`. Con la lista, un modelo fuera de ella da error.
10. Un perfil inexistente da error. Si el perfil declara `modelos`, un `rol.modelo` que no está en la lista da error. El modelo activo fuera de la lista sí delega.
11. Un rol desconocido da error con la lista de roles.

**Fallos y modos**

12. Si el sub-agente falla (sin saldo, sin respaldo), el resultado es un error y el turno principal continúa.
13. Se respeta el límite de pasos del rol y su uso queda en la sesión.
14. Un rol sin herramientas con un perfil `ninguno` responde, y su `system` contiene el prompt de rol.
15. Un sub-agente con un perfil `json` recibe el protocolo json y ejecuta una herramienta.

**Paralelismo y cancelación**

16. Dos `delegar` en un paso arrancan a la vez y sus resultados quedan en el orden de las llamadas.
17. Un principal en modo json con dos `delegar` en un paso.
18. Si se cancela mientras uno ya terminó y el otro está colgado, el terminado conserva su informe, el otro queda "cancelado" y se propaga `CancelledError`, en modo nativo y en modo json.
19. Si un sub-agente lanza `CancelledError` desde la confirmación (el Ctrl+C de la consola) mientras el otro sigue colgado, el segundo se cancela y se espera, no escribe nada después y el turno se cancela.
20. Las confirmaciones en paralelo no se solapan, llevan el prefijo del rol y los eventos del otro se retienen mientras tanto.
21. Con `MAX_PARALELO` se ejecutan como mucho 4 a la vez.
21b. Un segundo `cancel()` durante la espera de las tareas no deja ninguna sin terminar.

**Respaldo y uso**

22. Respaldo en un sub-agente con `respaldo = true`: un paso con el eslabón A, después un salto a B. El uso se reparte entre A y B, y el principal no cambia.
23. Un rol con modelo fijo y sin `respaldo` no salta.
24. El uso de un sub-agente cancelado queda registrado.
25. Sin guardar la sesión, `uso_subagentes` se vacía.

**Consola, config y regresión**

26. El Pintor muestra los prefijos y no muestra el texto de los sub-agentes.
27. `/agentes` lista los roles y su modelo efectivo.
28. Config `[agentes]` y `delegar_modelos`: casos válidos e inválidos (§2.8).
29. Tras `/permisos solo_lectura` en mitad de la sesión, el turno siguiente ya no ofrece `delegar`.
30. Las pruebas existentes siguen verdes sin modificarlas (QA-02).

**e2e.** Un script en el scratchpad, sin versionar, como los de F3 a F4.6, con un servidor falso compatible con OpenAI en loopback. El principal delega en dos roles con modelos distintos y el script debe terminar con EXIT 0. En el informe se cita su salida.

## 5. Criterios de aceptación

- Se cumple el criterio de la misión: spec, implementación y revisión hechas por tres sub-agentes con modelos distintos (prueba 1 y e2e).
- `pytest` pasa en 3.11 y 3.13, y `ruff check` y `ruff format --check` salen limpios.
- No queda ningún Blocker ni Major abierto en las revisiones Goldfish de la spec y de la diff.
- README, CHANGELOG 0.7.0 y `config.ejemplo.toml` están actualizados.

## 6. Revisión Goldfish de la spec (ronda 1)

| Id | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| B1 | Blocker | `denegar=["delegar"]` es imposible: las reglas son `x(patrón)`, `delegar` no es un sujeto válido y sin rutas no coincide | §2.2: campo `objetivo`, sujeto `delegar` y pruebas 5–7 |
| B2 | Blocker | `gather` deja hermanos vivos si uno lanza (Ctrl+C en confirmar) | §2.5: tareas, `wait`, cancelar y esperar a todas, prueba 19 |
| M1 | Major | Se pierden resultados ya obtenidos al cancelar en paralelo | §2.5: ranuras por índice; prueba 18 en nativo y json |
| M2 | Major | Se pierde el uso de un sub-agente cancelado o fallido | §2.4 paso 5 (`finally`); pruebas 13 y 24 |
| M3 | Major | El uso se atribuye mal si hay un salto | §2.3 y §2.6: `al_cambiar` local; prueba 22 |
| M4 | Major | El argumento `modelo` y el respaldo permiten elegir un modelo caro o exfiltrar datos | §2.2 `delegar_modelos`; §2.3 respaldo por rol; pruebas 9 y 23 |
| M5 | Major | `prompt_rol` se perdía en el modo `ninguno` | §2.4 paso 4; prueba 14 |
| M6 | Major | Faltaban pruebas de casos críticos | §4: pruebas 13–25 y 29 |
| m1 | Minor | `modo_principal` obsoleto | Se lee de la política (§2.1) |
| m2 | Minor | Importaciones circulares | Eventos en `subagentes.py`; `avisar` es `Callable[[object], None]` |
| m3 | Minor | El sub-agente heredaba `avisar` | `replace(contexto, avisar=None)` |
| m4 | Minor | Afirmación falsa sobre el modelo que falló | Redactado de nuevo en §2.3 |
| m5 | Minor | "Modelo no configurado" no estaba definido | §2.2: el perfil y la lista `modelos` |
| m6 | Minor | Texto de herramientas sin herramientas; orden de comprobación | §2.4 paso 2: se reduce y después se comprueba; sin categorías corre en modo `ninguno` |
| m7 | Minor | Salida mezclada con la pregunta de confirmación | §2.7: se retienen los eventos |
| m8 | Minor | Sin tope de paralelo | `MAX_PARALELO = 4`; prueba 21 |
| m9 | Minor | `uso_subagentes` crecía sin sesión | §2.6: se vacía siempre; prueba 25 |
| m10 | Minor | El e2e no existe en el repositorio | §4: script en el scratchpad, sin versionar, citando su salida |
| m11 | Minor | La opción "t" de un sub-agente afecta a toda la sesión | Documentado en §3 |
| n1–n5 | Nit | Claves conocidas, instancias por perfil, `paso_invalido`, flujo en la prueba 1, brief truncado | §2.8, §4, §2.5, prueba 1 y §2.7 |

### 6.1 Ronda 2

La ronda 2 confirma resueltos B1, B2 y M1–M6.

| Id | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| N-M1 | Major | Comprobar la lista `modelos` contra el modelo activo rompe la delegación por defecto | §2.2: el activo queda exento; prueba 10 |
| m1 | Minor | Un segundo Ctrl+C durante la espera deja tareas vivas | §2.5: bucle de espera que se vuelve a cancelar; prueba 21b |
| m2 | Minor | Eventos retenidos sin emitir si se cancela la confirmación | §2.7: se vacían en `finally` |
| m3 | Minor | La cadena del sub-agente no definía espera ni reloj, y había un problema de orden de creación | §2.3 |
| m4 | Minor | Validar al cargar es más estricto que `/model` | §2.2: al cargar, solo `separar_modelo` |
| n1 | Nit | `lectura(*)` también bloquea `delegar` | Documentado en §2.2 |
| n2 | Nit | La rama `permitir` exacta es código muerto | Eliminada de §2.2 |
| n3 | Nit | Orden de cierre en modo nativo | Se mantiene: es válido |
| n4 | Nit | El e2e no se versiona | Se cita el comando y su salida literal |

### 6.2 Implementación

- **`delegar` en `solo_lectura`.** No se ofrece (§2.9). Lo exige una prueba existente de F3 que no se toca (QA-02). Las pruebas 4 y 29, escritas en rojo antes de este cambio, se adaptaron a la nueva decisión antes de llegar a pasar nunca.
- **Segunda cancelación.** Durante la espera, una segunda cancelación ya no vuelve a cancelar a las hijas. Ya tienen la cancelación pedida, y repetirla interrumpía su limpieza (lo detectó la prueba 21b). Solo se sigue esperando y la cancelación se relanza al terminar.
- **Margen de la prueba 24.** La prueba sondeaba con un número fijo de vueltas del bucle, y la E/S real de `listar` no siempre terminaba a tiempo. Ahora sondea con un tiempo máximo.
- **`sistema()` y objetos parciales.** Lee `prompt_rol` con `getattr`, para admitir objetos que imitan `OpcionesAgente` sin ese campo, como el de una prueba existente de F4.
- **Firmas reales.**
  - `resolver` devuelve `(proveedor, modelo)`; el modo de herramientas sale del perfil.
  - La comparación con el objetivo está en `Politica._denegado`, no en `_coincide`. El efecto es el descrito en §2.2.
  - `Delegador` recibe además `etiqueta_activa`, que es una función.

### 6.3 Revisión Goldfish de la diff

La revisión no encontró Blockers ni Majors.

| Id | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| m1 | Minor | Tras Ctrl+C en la pregunta de un sub-agente, se abría la del hermano | `_cancelando`: quien espera el lock no llega a preguntar. Se limpia al terminar todos los activos. Hay una prueba, y se verificó por mutación que falla sin el arreglo. |
| m2 | Minor | Los fallos tempranos se pintaban sobre una pregunta | Se valida y se resuelve antes del semáforo (`_preparar`). Un fallo interno del turno espera a la pregunta en curso. |
| m3 | Minor | Ninguna prueba cubría la lectura dinámica de `politica.modo` | La prueba 4b arranca en `automatico` y cambia con `/permisos`. |
| m4 | Minor | Un rol con modelo remoto envía archivos locales | Se avisa en el README, en `config.ejemplo.toml` y en `/agentes`. |
| n1 | Nit | Divergencias entre la spec y el código | Se alinean en §6.2 |
| n2 | Nit | `prompt_rol` se leía de dos formas | Se lee una vez con `getattr` |
| n3 | Nit | `type: ignore` en `_resolver_subagente` | Se anota `-> tuple[Provider, str]` |
| n4 | Nit | `/tools` muestra `delegar` como "(lectura)" | Se mantiene: es su categoría real, y el README lo explica |
| n5 | Nit | `/agentes` no mostraba el respaldo | Ahora muestra "con respaldo" o "sin respaldo" |
| n6 | Nit | Pruebas que faltaban | Mayúsculas en la regla, `lectura(*)` y redacción del informe |
| n7 | Nit | Posible doble escape en `/agentes` | Se escapa la cabecera; la línea de cada rol se escapa una sola vez |
