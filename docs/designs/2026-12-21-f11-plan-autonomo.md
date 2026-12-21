# F11: modo plan y modo autónomo

- **Estado:** rondas 1, 2 y 3 de Goldfish NO APTA, resueltas en §7, §7.1 y §7.2. **Cada sección posterior prevalece sobre las anteriores cuando se contradicen** (§7.2 > §7.1 > §7 > §1–§6).
- **Base:** F11.0 (`docs/designs/2026-12-21-f110-motor.md`): bus de eventos, `Estado.turnos`, registro de comandos.
- **Método:** TDD, código limpio, QA-01 a QA-05 y lista de comprobación de `docs/reglas-aprendidas.md` (§6).

## 1. Alcance

### 1.1 Dentro
1. **Modo plan** (`/plan`):
   - el agente investiga **solo con herramientas de lectura** y termina con un plan numerado;
   - el usuario lo aprueba, y entonces se ejecuta con las herramientas normales, o lo descarta.
2. **Modo autónomo** (`/auto [N] <objetivo>`):
   - encadena turnos hacia un objetivo sin que el usuario escriba entre ellos;
   - tiene límites de turnos y de tiempo, una señal de «objetivo cumplido» y una parada por falta de avances;
   - cada turno conserva el bucle de pruebas (F10) y el auto-commit (F10.1) si están activos.
3. **`-p --plan`:** en modo no interactivo, devuelve el plan por stdout sin cambiar nada.
4. **Eventos:** `PlanPropuesto`, `AutoIniciado` y `AutoTerminado` en el bus (para hooks en F12).

### 1.2 Fuera (y por qué)
- **`-p --auto`:** el turno de `-p` (`no_interactivo._turno`) no tiene el bucle de pruebas ni el auto-commit del REPL. Unificarlos es trabajo propio; se deja para una fase posterior.
- **Límite de coste en dinero:** depende de los precios configurados en cada perfil, que son opcionales. En F11 los límites son de turnos y de tiempo.
- **Elevar permisos:** el modo autónomo **nunca** cambia el modo de permisos ni añade reglas. Con `preguntar`, cada escritura o comando sigue preguntando; se avisa al empezar. Para que sea autónomo de verdad, el usuario elige `/permisos automatico` o reglas `permitir`.
- **Edición del plan antes de aprobarlo:** el usuario puede pedir cambios con otro turno en modo plan.

## 2. Diseño

### 2.1 Modo plan
- **Estado:**
  - `Estado.modo_plan: bool` (falso por defecto);
  - `Estado.plan_pendiente: str | None`, el texto del último plan propuesto, redactado al mostrarlo.
- **Comandos:**

  | Comando | Efecto |
  |---|---|
  | `/plan` | Activa el modo plan. Si ya está activo, muestra el estado y el plan pendiente. |
  | `/plan <tarea>` | Activa el modo plan y lanza un turno con esa tarea. |
  | `/plan aprobar` | Sale del modo plan y lanza un turno normal con «Ejecuta el plan aprobado (el último que propusiste). Si algo ha cambiado, adáptalo y dilo.» Sin plan pendiente, da un error y no lanza nada. |
  | `/plan salir` | Sale del modo plan. El plan pendiente se descarta. |

- **Turnos en modo plan** (los que escribe el usuario y los de `/plan <tarea>`):
  - **Herramientas:** `registro_activo()` devuelve solo la categoría `lectura`, **incluidas** las herramientas git de lectura y sin `delegar`. Es el mismo filtro que `solo_lectura`, sin `sin_git`, porque `git_diff` y `git_log` ayudan a planificar.
  - Las herramientas de escritura y ejecución **no se ofrecen**. Si el modelo las pide igualmente (protocolo JSON), la llamada falla como «herramienta desconocida», igual que en `solo_lectura`. La política de permisos no cambia: leer archivos sensibles sigue pidiendo permiso.
  - **Entrada:** se envía `PREFIJO_PLAN + entrada`. El prefijo pide: investigar solo leyendo, no intentar cambios y terminar con una sección `## Plan` con pasos numerados, archivos afectados y cómo se comprobará.
  - **Por qué en el mensaje y no en el prompt de sistema:** el historial muestra qué se pidió y el prompt de sistema sigue el mismo camino que en `solo_lectura` (se construye a partir del registro activo; ver §7, M1). No se promete conservar la caché del proveedor.
  - **Tras el turno:** si terminó bien, `plan_pendiente` = texto final del turno. Se emite `PlanPropuesto(id_turno, texto)` y se muestra «Plan listo: /plan aprobar para ejecutarlo, /plan salir para descartarlo, o escribe para ajustarlo».
  - **Sin efecto en modo plan:** el bucle de pruebas y el auto-commit. Sin cambios en el turno, `turno()` ya no los activa.
- **Prompt:** `[plan] [perfil:modelo] > ` cuando el modo plan está activo.
- **Interacción con `/permisos`:**
  - el modo plan restringe además del modo de permisos;
  - `/permisos automatico` en modo plan no da escritura hasta aprobar o salir;
  - con `solo_lectura`, `/plan aprobar` lanza el turno, pero las herramientas siguen siendo de solo lectura: se avisa.
- **Sesiones:** `modo_plan` y `plan_pendiente` no se guardan. Al reanudar, el modo es normal. Se declara así.

### 2.2 `-p --plan`
- Activa `modo_plan` antes del turno, usa `PREFIJO_PLAN` y escribe el texto final por stdout.
- Código 0 si el turno terminó bien, y los mismos códigos que `-p` en lo demás.
- No ejecuta nada después.

### 2.3 Modo autónomo
- **Comando:** `/auto [N] <objetivo>`.
  - `N` es un entero de 1 a 50 (por defecto `autonomo_max_turnos` de la config, 10).
  - Sin objetivo, muestra la ayuda y los límites.
  - Si el primer argumento no es un entero de 1 a 50, se toma como parte del objetivo.
- **Config** (nivel superior de `config.toml`, opcional):
  - `autonomo_max_turnos = 10` (1-50);
  - `autonomo_max_minutos = 60` (1-1440).

  Un valor fuera de rango es un `ErrorConfig` al cargar.
- **Precondiciones** (si falla alguna, no se lanza nada):
  - hay un modelo activo;
  - el modo plan no está activo («Sal del modo plan o aprueba el plan antes»);
  - el modo no es `solo_lectura`.
- **Aviso inicial** con `preguntar`: «Modo preguntar: te pediré permiso en cada escritura o comando. Para que avance solo, usa /permisos automatico o reglas permitir.»
- **Bucle:**
  1. Se emite `AutoIniciado(objetivo, max_turnos, max_minutos)` y se anota la hora de inicio con `estado.reloj()`.
  2. Turno 1: `turno(estado, PROMPT_AUTO_INICIO.format(objetivo=objetivo))`. El texto explica el modo y pide terminar la respuesta con la línea exacta `OBJETIVO CUMPLIDO` solo cuando el objetivo esté completo **y comprobado**.
  3. Después de cada turno, se evalúa **en este orden**:
     - `resultado is None` o `not resultado.ok` → para con «el turno no terminó bien»;
     - la última línea no vacía del texto final, sin espacios y sin `*`, `_`, `` ` `` ni `.` al principio o al final, es `OBJETIVO CUMPLIDO` (mayúsculas exactas; solo se miran los últimos 200 caracteres) → para con «objetivo cumplido»;
     - dos turnos seguidos sin cambios de archivos (`estado.cambios.rutas_desde(numero)` vacío, contando las rondas del bucle de pruebas) → para con «sin avances»;
     - se alcanzó `N` turnos → para con «límite de turnos»;
     - `estado.reloj() - inicio >= max_minutos * 60` → para con «límite de tiempo»;
     - en otro caso, nuevo turno con `PROMPT_AUTO_SEGUIR`: «Continúa hacia el objetivo. Recuerda: termina con OBJETIVO CUMPLIDO solo cuando esté completo y comprobado.»
  4. **Ctrl+C** durante un turno cancela el turno (`resultado is None`) y detiene el bucle. Ctrl+C entre turnos cancela el comando entero, porque `_leer_ordenes` envuelve `comando()` en `ejecutar_cancelable`.
  5. **Al terminar,** por cualquier motivo y también por excepción o cancelación (`finally`):
     - se emite `AutoTerminado(motivo, turnos)`, con motivo `"cumplido"`, `"fallo"`, `"sin_avances"`, `"limite_turnos"`, `"limite_tiempo"` o `"cancelado"`;
     - se imprime un resumen: motivo, turnos, minutos y archivos cambiados en total (`rutas_desde(numero_inicial)`).
- **El límite de tiempo** se comprueba entre turnos, no los interrumpe. Un turno largo puede pasarse; se declara así.
- **El bucle de pruebas** (`/pruebas auto`) y `/git auto on` funcionan dentro de cada turno a través de `turno()`.

### 2.4 Eventos nuevos (`eventos.py`, congelados)

| Evento | Campos |
|---|---|
| `PlanPropuesto` | `id: int`, `texto: str` |
| `AutoIniciado` | `objetivo: str`, `max_turnos: int`, `max_minutos: int` |
| `AutoTerminado` | `motivo: Literal[...]`, `turnos: int` |

### 2.5 Ayuda y README
- Hay entradas nuevas en `AYUDA` para `/plan` y `/auto`; la prueba de coherencia de F11.0 lo exige.
- El README gana una sección «Modo plan y modo autónomo» con los límites y el aviso de permisos.

## 3. Pruebas (TDD, `tests/test_f11_plan_autonomo.py`)

**Plan:**
1. En modo plan, las herramientas ofrecidas al proveedor no incluyen `editar`, `escribir_archivo`, `ejecutar_comando` ni `delegar`, e incluyen `git_diff`.
2. En modo plan, una llamada a `escribir_archivo` no crea el archivo.
3. Con `automatico`, el modo plan sigue restringiendo.
4. El prefijo va en el mensaje del usuario, y el prompt de sistema no contiene el prefijo y es el que `sistema()` construye para el registro de plan (el mismo que en `solo_lectura` con git).
5. Tras el turno: `plan_pendiente` es el texto final, se emite `PlanPropuesto` y se muestra el aviso.
6. `/plan aprobar` sale del modo, lanza un turno con todas las herramientas y escribe el archivo. Sin plan, da un error y no lanza nada.
7. `/plan salir` descarta el plan.
8. `/plan <tarea>` activa el modo y lanza el turno.
9. Un turno de plan con el bucle de pruebas y `/git auto on` activos no los dispara.
10. `-p --plan` escribe el plan por stdout y no ofrece escritura.

**Autónomo:**
11. Para con «objetivo cumplido» cuando el turno termina con `OBJETIVO CUMPLIDO`. Variantes: `**OBJETIVO CUMPLIDO**`, `OBJETIVO CUMPLIDO.` y con espacios. No para con `objetivo cumplido` en minúsculas, ni si la frase está en mitad del texto.
12. Para con «sin avances» tras 2 turnos seguidos sin cambios. No para si uno de los dos tiene cambios.
13. Para con «límite de turnos» con `N`.
14. Para con «límite de tiempo», con un `reloj` falso.
15. Para con «fallo» si un turno da error de proveedor.
16. Ctrl+C (turno cancelado) → `AutoTerminado("cancelado")`.
17. Una excepción dentro del bucle sigue emitiendo `AutoTerminado` en el `finally` y se propaga.
18. Se rechaza en `solo_lectura`, en modo plan y sin modelo, sin lanzar turnos.
19. Avisa en `preguntar`.
20. El análisis de `N`: `/auto 3 x` da 3 turnos como máximo; `/auto 0 x`, `/auto 51 x` y `/auto 2026 objetivo` toman el número como objetivo.
21. La config fuera de rango da `ErrorConfig`.
22. Con el bucle de pruebas activo, cada turno autónomo corre las pruebas (eventos `PruebasTerminadas`).
23. El resumen final cuenta los archivos cambiados de todos los turnos.

**Regresión y calidad:**
- La suite existente pasa sin cambios (QA-02) en 3.11 y 3.13, y `ruff` no da errores.
- Mutaciones en: el filtro del registro en modo plan, el orden de las paradas, la normalización del marcador, el contador de turnos sin cambios y el `finally`.

## 4. Criterios de aceptación
1. Todas las pruebas numeradas de §3, §7, §7.1 y §7.2 (lista completa en §7.2, Minor 4) pasan, junto con toda la suite, en 3.11 y 3.13. La CI está en verde.
2. Las mutaciones de §3 y de §7.2 mueren.
3. **E2E manual** con el servidor simulado y git real:
   - `/plan` con una tarea, `/plan aprobar` y comprobar el archivo;
   - `/auto 5 <objetivo>` con un guion que hace 2 turnos y termina con `OBJETIVO CUMPLIDO`;
   - se registra en §8.

## 5. Riesgos
- **El modelo dice «OBJETIVO CUMPLIDO» sin haber terminado:** se mitiga con el bucle de pruebas si está activo y con el resumen de cambios. El texto pide comprobarlo.
- **Bucle que no avanza pero cambia archivos sin sentido:** lo acotan el límite de turnos y el de tiempo.
- **Coste:** el usuario elige `N`, el máximo es 50 y el valor por defecto es 10.

## 6. Lista de comprobación (`docs/reglas-aprendidas.md` §0)
1. **Invariantes:**
   - en modo plan, el modelo no tiene ninguna herramienta que escriba o ejecute; se impone por el registro, en ejecución (pruebas 1-3);
   - el modo autónomo nunca eleva permisos (prueba 19 y revisión).
2. **Superficies de ejecución:** no se lanzan procesos nuevos. Los turnos autónomos usan las mismas herramientas y la misma política.
3. **Texto hostil:** solo se analiza el marcador, en los últimos 200 caracteres y por igualdad exacta tras normalizar. No hay regex ni coste cuadrático.
4. **Cancelación:**

   | Fase | Ctrl+C | Excepción |
   |---|---|---|
   | Turno de plan | igual que un turno normal | igual que un turno normal; `plan_pendiente` no cambia |
   | Turno autónomo | el turno se cancela y el bucle se detiene: `AutoTerminado("cancelado")` | `AutoTerminado("fallo")` en el `finally`, y se propaga |
   | Entre turnos autónomos | cancela el comando: `AutoTerminado("cancelado")` en el `finally` | ídem |

5. **Rutas de entrada:**
   - los turnos en modo plan nacen en `_leer_ordenes` (texto libre), en `/plan <tarea>` y en `-p --plan`;
   - la restricción vive en un solo punto, `registro_activo()`, que consultan todos;
   - los turnos autónomos nacen solo en `/auto`.

## 7. Revisión Goldfish de la spec, ronda 1 (NO APTA → cambios)

**Esta sección prevalece sobre las anteriores cuando se contradicen.**

### Major
- **M1. El prompt de sistema cambia en modo plan.**
  - `sistema()` se construye a partir de los nombres del registro activo (conversacion.py:161-178) y, en modo JSON, incluye los esquemas. Con el registro de plan cambia, y la caché del proveedor se invalida igualmente.
  - **Resolución:**
    - se quita el argumento de la caché;
    - el prefijo sigue en el mensaje del usuario, para que el historial muestre qué se pidió;
    - **prueba 4 (nueva):** el prefijo va en el mensaje del usuario, y el prompt de sistema es el que da `sistema()` con el registro de plan (sin los párrafos de escritura, ejecución ni delegación).
- **M2. `turno()` no distingue cancelación de fallo y oculta el resultado de las pruebas.**
  - **Resolución, campo nuevo en F11.0:**
    - `TurnoTerminado` gana el campo `cancelado: bool = False`. Tiene valor por defecto, así que es un cambio compatible y las pruebas de F11.0 no cambian;
    - `Estado.cancelado_en_turno` se pone a `False` al empezar `turno()`;
    - lo pone a `True`: `_turno` cuando `ejecutar_cancelable` devuelve `cancelado`, y `bucle_pruebas` cuando `_correr_pruebas` devuelve `(None, True)`;
    - si una `CancelledError` atraviesa `turno()`, el `finally` emite `cancelado=True`.
  - **Resolución, `/auto` escucha el bus:**
    - se suscribe durante su ejecución (y se desuscribe en el `finally`) y guarda por cada turno su `TurnoTerminado` y el último `PruebasTerminadas`;
    - no usa el valor de retorno de `turno()`.
  - **Orden de las paradas** (sustituye a §2.3, paso 3):
    1. `TurnoTerminado.cancelado` → «cancelado»;
    2. `not TurnoTerminado.ok` → «fallo». Incluye las rondas de corrección que no terminan bien;
    3. hay marcador, pero en ese turno hubo `PruebasTerminadas` con resultado `"fallan"` o `"paradas"` → **no cuenta como cumplido**: se sigue con `PROMPT_AUTO_PRUEBAS` («Las pruebas no pasan: el objetivo no está cumplido. Corrige los fallos y comprueba de nuevo.»). Cuenta para los límites;
    4. hay marcador, y las pruebas pasan o no hubo bucle de pruebas → «cumplido»;
    5. «sin avances», «límite de turnos» y «límite de tiempo», como en §2.3.
  - **Pruebas nuevas:**
    - 16b: Ctrl+C dentro de `bucle_pruebas` (con `_correr_pruebas` devolviendo `(None, True)`) → «cancelado»;
    - 11b: un marcador con `PruebasTerminadas("fallan")` sigue con `PROMPT_AUTO_PRUEBAS` y no para con «cumplido».
- **M3. La invariante del modo plan.**
  - **Reformulación:** en modo plan, el modelo solo recibe herramientas de categoría `lectura`:
    - las integradas de lectura;
    - las git de lectura (que lanzan git con el endurecimiento de F10.1);
    - las MCP que **el usuario** declaró de lectura.

    No recibe herramientas de escritura ni de ejecución, ni `delegar` ni `agente_externo`.
  - La restricción se apoya **solo en el registro** (`registro_activo()`), y la política no cambia. Una herramienta MCP que el usuario declara de lectura y que en realidad escribe es responsabilidad de esa declaración, igual que en `solo_lectura`.
  - **Prueba 1b:** una herramienta MCP declarada de ejecución y una herramienta CLI declarada (categoría `ejecucion`) no se ofrecen en modo plan.

### Minor
1. **`solo_lectura` manda.** En `registro_activo()` se evalúa primero `solo_lectura` (con `sin_git`) y después el modo plan: el resultado es la intersección. Prueba 1c.
2. **Comandos del usuario en modo plan:**
   - `/commit`, `/rama` y `/git` siguen funcionando: son acciones del usuario, no del modelo;
   - `/pruebas correr` también, y el mensaje de bloqueo de `_correr_pruebas` distingue el modo plan («El modo plan no ejecuta comandos: apruébalo con /plan aprobar o sal con /plan salir.»), porque se apoya en `registro_activo()`;
   - el auto-commit y el bucle de pruebas automático no se disparan en modo plan, porque no hay cambios.

   Prueba 9b.
3. **`/plan aprobar` lleva el plan en el mensaje:** «Ejecuta este plan aprobado; si algo ha cambiado, adáptalo y dilo:\n\n<plan>», con el plan recortado a 8000 caracteres (`truncar_extremos`). `/sesion nueva` y `/sesion reanudar` ponen `modo_plan = False` y `plan_pendiente = None`. Prueba 7b.
4. **Falso positivo aceptado:** «sin avances» solo ve los cambios hechos con `editar` y `escribir_archivo` (`RegistroCambios`). Un turno que solo cambia archivos con `ejecutar_comando` o con una herramienta MCP cuenta como «sin avances». Se declara en el README.
5. **Origen de los turnos:**
   - los turnos de `/auto` y de `/plan` se emiten con `origen="repl"`, y los de `-p --plan` con `"no_interactivo"`. El `Literal` de F11.0 no cambia;
   - los turnos de `/auto` quedan identificados por estar entre `AutoIniciado` y `AutoTerminado`, y los de plan por `PlanPropuesto`.
6. **Mensaje del auto-commit:** `turno(estado, entrada, *, titulo: str | None = None)`. `auto_commit_turno` usa `titulo or entrada`:
   - `/auto` pasa `titulo=objetivo` en todos sus turnos;
   - `/plan aprobar` pasa `titulo="plan aprobado"`.

   Prueba 23b.
7. **CLI:**
   - `--plan` sin `-p` es un error de uso (código 2) con «--plan solo funciona con -p»;
   - `--plan` se combina con `--timeout` (como cualquier `-p`) y con `--permisos`; en ese caso la restricción del modo plan se aplica además del modo.

### Nits
- **Prueba 13:** el guion cambia un archivo en cada turno, para que «sin avances» no se adelante.
- **Marcador:** se toman las líneas de los últimos 200 caracteres, se normaliza cada una (sin espacios y sin `*`, `_`, `` ` `` ni `.` en los extremos) y se descartan las que quedan vacías. Si la última que queda es `OBJETIVO CUMPLIDO`, hay marcador. Así, una valla de código al final no lo oculta.
- **`PlanPropuesto.texto`** va sin redactar, como el resto de los eventos (regla de F11.0 §2.1: redacta quien saque datos del proceso). En consola, el plan se muestra redactado.
- **`/tools`** indica `modo plan` en la cabecera cuando está activo.

## 7.1 Resolución de la revisión Goldfish, ronda 2

### Major
**R2-M1. Cancelación sin tocar `TurnoTerminado`.** Añadir un campo `cancelado` a `TurnoTerminado` rompería `tests/test_f110_motor.py:189`, que comparan el evento completo; QA-02 prohíbe cambiar esas pruebas. Se sustituye la propuesta M2 de §7:
- Nuevo evento `TurnoCancelado(id: int)`, congelado, en `eventos.py`. Se emite **justo antes** de `TurnoTerminado(id, ok=False)` del mismo turno. `TurnoTerminado` no cambia.
- **Origen en el REPL** (el `try`/`except CancelledError` nuevo de `turno()` empieza **después** de `emitir(TurnoIniciado)`, como ahora, para conservar `test_f110_motor.py:206-217`):
  - `Estado.cancelado_en_turno: bool` se pone a `False` al empezar `turno()`;
  - `_turno` lo pone a `True` cuando `ejecutar_cancelable` devuelve cancelado;
  - `bucle_pruebas` lo pone a `True` cuando `_correr_pruebas` devuelve `(None, True)`;
  - `turno()` captura `asyncio.CancelledError` antes del `finally`, marca la cancelación y vuelve a lanzar la excepción;
  - en el `finally`, si hubo cancelación, se emite `TurnoCancelado` y después `TurnoTerminado`.
- **Origen en `-p`:** solo una `asyncio.CancelledError` emite `TurnoCancelado`. El agotamiento de `--timeout` es un **fallo** (`TurnoTerminado(ok=False)`, sin `TurnoCancelado`). Se declara en el README.
- `/auto` se suscribe al bus durante su ejecución y para con `motivo="cancelado"` si ve `TurnoCancelado` de uno de sus turnos.
- **Pruebas:** 16b (Ctrl+C en un turno de `/auto` → `TurnoCancelado`, `TurnoTerminado(ok=False)`, `AutoTerminado("cancelado")`, en ese orden); 16c (timeout de `-p` → sin `TurnoCancelado`); 11b se mantiene.

**R2-M2. El marcador no vale si las pruebas fallaron antes.** `/auto` guarda el último `PruebasTerminadas` de **toda** la ejecución, no solo del turno actual (`ultimo_resultado`, inicialmente `None`). Al ver el marcador `OBJETIVO CUMPLIDO`:
- `ultimo_resultado in (None, "pasan")` → `motivo="cumplido"`;
- `"fallan"` → no cuenta: el siguiente turno usa `PROMPT_AUTO_PRUEBAS` («las pruebas siguen fallando; corrígelas antes de dar el objetivo por cumplido»);
- `"paradas"` → ver Minor 1.

Prueba 11c: el turno N deja pruebas fallando; el turno N+1 no cambia nada y escribe el marcador → no es `cumplido`, se lanza otro turno con `PROMPT_AUTO_PRUEBAS`.

### Minor
1. **Pruebas sin verificar:** si `ultimo_resultado == "paradas"` (no se ejecutaron o el usuario lo denegó) y hay marcador, `/auto` para con el nuevo motivo `"sin_verificar"` y explica: «El modelo da el objetivo por cumplido, pero las pruebas no se pudieron comprobar». Prueba 11d.
2. **Orden de comprobación tras cada turno:**
   1. cancelación o excepción;
   2. marcador (con R2-M2);
   3. sin avances, límite de turnos y límite de tiempo — **también** cuando el paso 2 decidió seguir con `PROMPT_AUTO_PRUEBAS`.

   Solo si ninguno para se lanza el siguiente turno. Prueba 13b: con `autonomo_max_turnos=2`, un marcador rechazado en el turno 2 termina con `"limite_turnos"`.
3. **Excepciones en `/auto`:** `except asyncio.CancelledError: motivo = "cancelado"; raise` y `except Exception: motivo = "fallo"; raise`; `AutoTerminado(motivo, turnos)` se emite en el `finally`. Prueba 16d (excepción del proveedor → `AutoTerminado("fallo")` y la excepción se propaga como en un turno normal).
4. **Qué emite `-p`:** `TurnoIniciado(origen="no_interactivo")`, `TurnoCancelado` (solo con `CancelledError`), `TurnoTerminado` y, con `--plan`, `PlanPropuesto` si el turno terminó bien. `-p` no emite `PruebasTerminadas` ni eventos de `/auto`.
5. **Un solo punto para el modo plan** (regla 5 de `docs/reglas-aprendidas.md`): módulo `panzuda/plan.py` con `PREFIJO_PLAN`, `entrada_plan(texto) -> str` y `proponer(estado, id_turno, texto)`, que fija `plan_pendiente` y emite `PlanPropuesto`. Lo usan el turno escrito en modo plan, `/plan <tarea>` y `-p --plan`. Prueba 5b: las tres rutas producen el mismo prefijo y el mismo evento.

### Nits
- §2.1 y prueba 4: corregidos en su sitio (sin promesa de caché; el prompt de sistema es el de `sistema()` para el registro de plan).
- `TurnoIniciado.entrada` lleva el texto realmente enviado (con `PREFIJO_PLAN` o `PROMPT_AUTO_*`), no `titulo`. `titulo` solo afecta al mensaje del auto-commit.

## 7.2 Resolución de la revisión Goldfish, ronda 3

### Major
**R3-M1. Fuente del texto en el que se busca el marcador.** Se mantiene que `/auto` no usa el retorno de `turno()`: es el del primer sub-turno (`repl.py:1023`), no el de la última ronda de corrección (`repl.py:1196`). La fuente es `ultimo_texto`.
- **Resolución:** `Estado.ultimo_texto: str`. `turno()` lo pone a `""` al empezar; `repl._turno` lo sobrescribe con `resultado.texto` cada vez que un sub-turno termina bien (el turno principal y cada ronda de corrección de `bucle_pruebas`). Es el único punto de escritura. `-p` (`no_interactivo._turno`) no mantiene `ultimo_texto`: no tiene `/auto` y `--plan` usa `resultado.texto` directamente.
- `/auto` busca el marcador en `estado.ultimo_texto` tras cada turno, es decir, en el texto del **último sub-turno que terminó bien**.
- **Pruebas:**
  - 11e: el turno principal no escribe el marcador; las pruebas fallan; la ronda de corrección arregla y escribe el marcador; las pruebas pasan → «cumplido»;
  - 11f: el turno principal escribe el marcador; las pruebas fallan; la ronda de corrección no lo escribe → no es «cumplido».

### Minor
1. **`"paradas"` no implica «no se ejecutaron».** `bucle_pruebas` también emite `"paradas"` cuando las pruebas fallan y la ronda de corrección no cambia archivos (`repl.py:1200-1202`). El motivo `"sin_verificar"` se mantiene, con un mensaje cierto en todos los casos: «El modelo da el objetivo por cumplido, pero el bucle de pruebas se detuvo sin confirmar que pasan.» Prueba 11d cubre `codigo is None`; prueba 11g, fallo sin cambios en la corrección.
2. **Orden único y definitivo de las paradas tras cada turno** (sustituye a §2.3 paso 3, §7 M2 «Orden» y §7.1 Minor 2):
   1. hubo `TurnoCancelado` del turno → `"cancelado"`;
   2. `TurnoTerminado.ok` es `False` → `"fallo"` (prueba 15);
   3. hay marcador en `estado.ultimo_texto`:
      - `ultimo_resultado in (None, "pasan")` → `"cumplido"`;
      - `"paradas"` → `"sin_verificar"`;
      - `"fallan"` → no para aquí; el siguiente turno, si lo hay, usa `PROMPT_AUTO_PRUEBAS`;
   4. «sin avances» → `"sin_avances"`;
   5. límite de turnos → `"limite_turnos"`;
   6. límite de tiempo → `"limite_tiempo"`;
   7. si nada para: nuevo turno con `PROMPT_AUTO_PRUEBAS` (si 3 lo pidió) o `PROMPT_AUTO_SEGUIR`.
3. **Texto único de `PROMPT_AUTO_PRUEBAS`:** «Las pruebas no pasan: el objetivo no está cumplido. Corrige los fallos y comprueba de nuevo antes de escribir OBJETIVO CUMPLIDO.» Sustituye a los de §7 M2 y §7.1.
4. **Lista completa de pruebas numeradas** (renombrado para no reutilizar números):
   - §3: 1–23;
   - §7: 1b, 1c, 4 (reescrita), 7b, 9b, 11b, 16b (Ctrl+C dentro de `bucle_pruebas` → `TurnoCancelado` y `"cancelado"`), 23b;
   - §7.1: 5b, 11c, 11d, 13b; la «16b» de §7.1 pasa a **16e**; 16c y 16d se mantienen;
   - §7.2, nuevas:
     - 11e, 11f, 11g (arriba);
     - 16f: un turno normal del REPL (fuera de `/auto`) cancelado emite `TurnoCancelado` antes de `TurnoTerminado(ok=False)`;
     - 16g: `CancelledError` en `-p` emite `TurnoCancelado`;
     - 24: `--plan` sin `-p` sale con código 2 y el mensaje «--plan solo funciona con -p»;
     - 25: el prompt muestra `[plan]` con el modo plan activo y no lo muestra sin él;
     - 26: `/plan aprobar` con `solo_lectura` activo avisa de que el plan no podrá escribir (texto de §2.1) y lanza el turno igualmente con el registro de `solo_lectura`;
     - 27: `/tools` muestra `modo plan` en la cabecera;
     - 28: los turnos de `/auto` y `/plan` emiten `TurnoIniciado(origen="repl")`, y los de `-p --plan`, `"no_interactivo"`.
5. **Mutaciones añadidas a §3:**
   - `ultimo_resultado` se reinicia en cada turno (debe matarla 11c);
   - `TurnoCancelado` se emite después de `TurnoTerminado` (16f);
   - `_turno` no actualiza `ultimo_texto` en las rondas de corrección (11e);
   - `"paradas"` con marcador se trata como `"cumplido"` (11d).
6. **`AutoTerminado.motivo`:** `Literal["cumplido", "fallo", "sin_avances", "limite_turnos", "limite_tiempo", "cancelado", "sin_verificar"]`.

### Nits
- La cita de la prueba de F11.0 pasa a `test_f110_motor.py:189`, y §7.1 fija el `try` de `turno()` después de `emitir(TurnoIniciado)`.
- **Prompt de sistema en modo plan:** como el registro incluye herramientas git, `sistema()` añade la frase «El usuario puede denegar cualquier escritura o comando» (`conversacion.py:178-179`). No es idéntico al de `solo_lectura` sin git; la prueba 4 compara con `sistema()` del registro de plan, no con un texto fijo.
- **README:** se declara que, con `ultimo_resultado == "fallan"` y turnos que no cambian archivos con `editar`/`escribir_archivo`, las pruebas no se vuelven a ejecutar y el marcador se rechaza hasta que salta «sin avances».

## 7.3 Revisión Goldfish de la spec, ronda 4: **APTA**

Sin Blocker ni Major. Se incorporan los Minor y Nits:
- **Pruebas nuevas:**
  - 16h: una `CancelledError` que atraviesa `turno()` (no la cancelación de `ejecutar_cancelable`) emite `TurnoCancelado` y después `TurnoTerminado(ok=False)`, y se propaga; 16f cubre la ruta de `ejecutar_cancelable`;
  - 16i: Ctrl+C entre turnos de `/auto` (fuera de un turno) termina con `AutoTerminado("cancelado")`;
  - 29: `/plan` sin argumentos con el modo ya activo informa y no cambia nada; `/auto` sin objetivo da el uso y no lanza turnos;
  - 30: `-p --plan --permisos automatico` sigue sin ofrecer herramientas de escritura;
  - 7b cubre de forma explícita el reinicio de `modo_plan` y `plan_pendiente` en `/sesion nueva` y `/sesion reanudar`.
- §7.2 corrige citas (`repl.py:1196`, `repl.py:1200-1202`), precisa `repl._turno` y declara que `-p` no mantiene `ultimo_texto`.
- **Riesgo declarado (§5):** `RegistroCambios` descarta turnos antiguos por número y tamaño (`cambios.py:138-141`). En una ejecución larga de `/auto`, el resumen de archivos cambiados (`rutas_desde(numero_inicial)`) puede quedarse corto; se indica en el resumen como «al menos N archivos». «Sin avances» no se ve afectado, porque solo mira los dos últimos turnos.

## 7.4 Excepción declarada a QA-02: inventario de comandos de F11.0

`tests/test_f110_motor.py::test_tabla_tiene_todos_los_comandos` compara la tabla de comandos con una lista **exacta** (`COMANDOS`). F11 añade `/plan` y `/auto` a propósito, y `test_ayuda_coherente_con_la_tabla` exige que estén en la tabla y en `AYUDA` a la vez, así que la lista no puede quedar igual.
- **Cambio:** se añaden `"/plan"` y `"/auto"` a `COMANDOS`. La comparación sigue siendo exacta: la prueba no se debilita ni se salta, solo se amplía el inventario con los dos comandos que esta spec introduce.
- No se toca ninguna otra prueba existente (`git diff main -- tests/` lo muestra).
- Lección para próximas specs: anunciar en la spec qué pruebas de inventario se amplían (regla nueva en `docs/reglas-aprendidas.md`).

## 8. Notas de implementación y verificación

### 8.1 Archivos
- `src/panzuda/plan.py` (nuevo): `PREFIJO_PLAN`, `entrada_plan`, `proponer`, `mensaje_aprobar` y `AVISO_PLAN`.
- `src/panzuda/autonomo.py` (nuevo): `tiene_marcador`, `analizar`, `cmd_auto`, `ejecutar` (bucle con el orden de §7.2 Minor 2) y el resumen.
- `src/panzuda/comandos/plan.py` (nuevo): `/plan`, `/plan <tarea>`, `/plan aprobar` y `/plan salir`.
- `repl.py`:
  - `Estado` gana `modo_plan`, `plan_pendiente`, `cancelado_en_turno`, `ultimo_texto` y `salir_plan()`, que llaman `nueva_sesion()` y `reanudar()`;
  - `registro_activo()` aplica el filtro de plan;
  - `turno()` acepta `titulo`, pone el prefijo y propone el plan, y emite `TurnoCancelado`;
  - `_turno` y `bucle_pruebas` marcan la cancelación, y `_turno` guarda `ultimo_texto`;
  - el mensaje de bloqueo de `_correr_pruebas` distingue el modo plan;
  - `texto_prompt()`, y entradas nuevas en `AYUDA`.
- `no_interactivo.py`: prefijo, `TurnoCancelado` solo con `CancelledError` y `proponer` con `--plan`.
- `cli.py`: `--plan` (código 2 sin `-p`).
- `config.py`: `autonomo_max_turnos` y `autonomo_max_minutos`, validados.
- `/tools` muestra `modo plan`.
- Versión 0.16.0, README y CHANGELOG.

### 8.2 Pruebas
- `tests/test_f11_plan_autonomo.py`: todas las numeradas de §7.2 Minor 4 y §7.3, más:
  - un turno de plan que falla no propone nada;
  - un turno normal no emite `TurnoCancelado`;
  - `/auto` deja el bus sin su oyente.
- La prueba 1b usa herramientas falsas con categoría `ejecucion` y origen `mcp:srv` o `cli`, y una `lectura` de origen MCP. Comprueba el filtro por categoría, no la carga real de MCP ni de CLI.
- Suite completa, tras los cambios de §9: 1590 pasan y 2 se saltan en 3.13 y en 3.11. `ruff check .` y `ruff format --check .` están limpios.

### 8.3 Mutaciones (17, todas mueren)
Cada mutación se aplicó en solitario y se ejecutaron `test_f11_plan_autonomo.py` y `test_f110_motor.py`:
- **Filtro y modo plan:** filtro del modo plan; prefijo en `turno()`; `salir_plan()` en `reanudar`.
- **Orden y marcador:** quitar la parada «fallo»; normalización del marcador; descarte de las líneas vacías.
- **Paradas del bucle:** contador «sin avances» sin reinicio; límite de tiempo; `"paradas"` con marcador contado como cumplido.
- **Estado entre turnos:** `AutoTerminado` fuera del `finally`; `ultimo_resultado` reiniciado en cada turno; `ultimo_texto` solo del primer sub-turno.
- **Cancelación:** `TurnoCancelado` después de `TurnoTerminado`; cancelación en el bucle de pruebas; `CancelledError` en `-p`.
- **Otros:** `proponer` en `-p`; `titulo` en el auto-commit.

### 8.4 E2E manual (servidor SSE simulado en 127.0.0.1, git real y CLI real)
- `/plan crea suma.py`:
  - el modelo pide `escribir_archivo` y recibe «herramienta desconocida … Disponibles: leer_archivo, listar, buscar, git_estado, git_diff, git_log»;
  - propone el plan y se muestra el aviso;
  - el servidor recibió solo esas 6 herramientas en las 3 peticiones de plan.
- `/tools` muestra `modo plan`; el prompt, `[plan] [loc:m] >`.
- `/plan aprobar`: la petición lleva el plan y las 11 herramientas, y `suma.py` se crea.
- `/auto 5 añade resta.py`, con el bucle de pruebas y `/git auto on`:
  - en cada turno las pruebas pasan;
  - el auto-commit `panzuda: añade resta.py` se hace en los dos turnos;
  - el segundo turno termina con `**OBJETIVO CUMPLIDO**`;
  - el resumen es «objetivo cumplido · 2 turno(s)».
- `panzuda -p "revisa" --plan --config …` escribe el plan por stdout y sale con código 0. La petición solo lleva las 6 herramientas de lectura.
- `panzuda --plan` (sin `-p`) sale con código 2 y «--plan solo funciona con -p».
- **No verificado:** Windows y macOS en local (lo cubre la CI de Windows); un modelo real.

## 9. Revisión Goldfish de la diff, ronda 1: **APTA**

Sin Blocker ni Major. Se resuelven antes del commit:
- **m1.** Con el modo plan activo, `/plan` muestra el plan pendiente redactado, con `visible()` y sin markup. Prueba `test_9_m1_…`.
- **m2.** `/plan aprobar` conserva el plan si el turno de aprobación no termina bien (fallo, Ctrl+C dentro del turno o sin modelo) y avisa de que se puede reintentar. Prueba `test_9_m2_…`.
  - **Límite declarado:** si una `CancelledError` atraviesa el comando (Ctrl+C fuera del turno), el plan se pierde.
- **n1.** El resumen de `/auto` va dentro de `contextlib.suppress(Exception)` para no sustituir a la excepción original; `AutoTerminado` ya se emitió antes.
- **n2.** Se quita el `escape()` innecesario.
- **Se aceptan sin cambios:**
  - **n3:** la prueba 9 no distingue «restricción» de «sin cambios»; la restricción la cubren las pruebas 1 y 2;
  - **n4:** la prueba 16d sustituye `repl.turno`, porque `_turno` captura las excepciones del proveedor y estas nunca llegan a `/auto`; la propagación y el `finally` sí quedan cubiertos;
  - **n5:** el encabezado «Fase F8» del README es anterior a F11.
