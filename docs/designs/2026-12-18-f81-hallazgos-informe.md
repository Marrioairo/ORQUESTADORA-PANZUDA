# F8.1: hallazgos e informe

- **Fecha:** 2026-12-18
- **Rama:** `claude/f81-hallazgos`, sobre `claude/f8-alcance` (PR #11)
- **Versión objetivo:** 0.11.0
- **Estado:** implementada. La spec pasó dos rondas Goldfish (§6 y §6.1) y la diff una (§6.2); todas las rondas salvo la primera de la spec la dieron por apta.

## 1. Alcance

F8 dejó un registro de evidencias con cadena de hashes por cada llamada de red. F8.1 añade lo que se saca de esas llamadas: **hallazgos** que el modelo registra citando las evidencias que los respaldan, y un **informe** en Markdown que el usuario genera con `/informe`.

Principio rector (misión, "qué NO es"): **un hallazgo sin evidencia no existe.** El modelo no puede registrar un hallazgo sobre un objetivo que no probó en esta sesión con una herramienta de red, ni citar una llamada que no terminó.

**Dentro del alcance:**

1. **Referencia a la evidencia:** el resultado de cada herramienta de red que llega al modelo empieza por `[evidencia N]`, donde N es la línea `autorizada` de esa llamada.
2. **Herramienta `registrar_hallazgo`** (integrada, también para los sub-agentes): título, severidad, objetivo, descripción, recomendación opcional y las evidencias que lo respaldan. Se escribe como una línea `hallazgo` en la misma cadena de evidencias.
3. **`verificar`** comprueba también las líneas `hallazgo`.
4. **Comandos:**
   - `/hallazgos`: lista los hallazgos del alcance cargado;
   - `/informe [ruta]`: genera el informe en Markdown.

**Fuera del alcance:**

- Roles predefinidos de seguridad (recon, escaneo, validación, informe): fase posterior; con `delegar` y roles propios ya se pueden declarar.
- Editar, retirar o fusionar hallazgos. Un hallazgo equivocado se corrige registrando otro; el informe los muestra todos. Retirar hallazgos queda para una fase posterior.
- CVSS, CWE o plantillas de informe configurables.
- Informe en `-p` o como subcomando: solo desde el REPL.
- Exportar a PDF, HTML o formatos de herramientas (SARIF, DefectDojo).

## 2. Diseño

### 2.1 Referencia a la evidencia

En `Conversacion._ejecutar`, cuando la llamada es de red y se escribió su línea `autorizada` (número `n`), el contenido que vuelve al modelo es:

```
[evidencia n]
<salida redactada y truncada, como hasta ahora>
```

El prefijo va delante para que el truncado no lo corte. Se añade también si la herramienta falla (el modelo puede citar un error como evidencia de que algo no respondió). Solo se añade si la línea `resultado` se escribió: si falló (aviso `AvisoEvidencia`), la llamada no se puede citar y el contenido empieza por `[evidencia n sin resultado registrado: no se puede citar]`. Si se cancela, no hay contenido. Las herramientas que no son de red no cambian.

### 2.2 Índice en memoria de `Evidencias`

`Evidencias` guarda, para su propia cadena:

- `_llamadas: dict[int, tuple[str, list[str]]]`: por cada `autorizada`, la herramienta y los objetivos tal como se escribieron en la línea (ya redactados);
- `_completadas: set[int]`: las `autorizada` que ya tienen `resultado` y no se cancelaron (el modelo no vio la salida de una cancelada).

Método nuevo `llamada(n) -> tuple[str, list[str]] | None`: la herramienta y los objetivos de la autorizada `n` si ya tiene resultado; si no, `None`.

Solo se pueden citar llamadas de la cadena actual (este proceso y esta carga de alcance). Lo que hay en otros archivos no se puede citar: el modelo no lo ha visto.

### 2.3 `registrar_hallazgo`

Parámetros (JSON Schema con `additionalProperties: false`):

| Parámetro | Tipo | Reglas |
|---|---|---|
| `titulo` | string | 1–200 caracteres tras quitar espacios; sin saltos de línea |
| `severidad` | string | `critica`, `alta`, `media`, `baja` o `informativa` |
| `objetivo` | string | 1–255 caracteres; ver regla 4 |
| `descripcion` | string | 1–8000 caracteres tras quitar espacios |
| `evidencias` | array de integer | 1–20 números distintos (los repetidos se unen) |
| `recomendacion` | string (opcional) | hasta 4000 caracteres |

Al ejecutarse, en este orden (cualquier fallo es `ErrorHerramienta` con un mensaje para el modelo y no escribe nada):

1. Debe haber alcance cargado con registro de evidencias. Si no: "no hay alcance cargado: un hallazgo necesita evidencias de herramientas de red".
2. Se comprueban las longitudes y las reglas de la tabla. Los números de `evidencias` se convierten a `int` antes de quitar repetidos y guardarlos (el esquema admite `3.0` como entero).
3. Cada número de `evidencias` debe ser una `autorizada` de la cadena actual con resultado (`llamada(n)` no es `None`). Si no: "la evidencia n no es una llamada de red terminada de esta sesión".
4. El objetivo debe estar **cubierto** por las evidencias citadas: `objetivo_cubierto(redactar(forma_normalizada(objetivo)), objetivos)` en `evidencias.py`, donde `objetivos` son los de todas las evidencias citadas, tal como están en sus líneas `autorizada` (forma normalizada y redactada). Cubierto significa:
   - es igual a uno de ellos (texto exacto), o
   - es una IP (v4 o v6) contenida en uno de ellos que es una red CIDR (`10.20.0.7` con la evidencia `10.20.0.0/24`: el escaneo de un rango es el caso habitual).

   Además, el objetivo debe estar dentro del alcance cargado ahora (`politica.alcance.comprobar`), como defensa por si el redactor iguala dos objetivos distintos. Si no: "el objetivo X no aparece en las evidencias citadas" o el motivo del alcance. Así no se puede registrar un hallazgo sobre un objetivo que no se probó; y como esas llamadas pasaron el alcance, el objetivo está dentro. Un nombre no queda cubierto por otro (`api.ejemplo.com` no lo cubre `ejemplo.com`) ni por una IP.
5. Se escribe la línea `hallazgo` (§2.4). Un `OSError` es `ErrorHerramienta` ("no se pudo registrar el hallazgo: …").
6. Devuelve `Hallazgo registrado en la línea m (severidad).`

Categoría **`escritura`**:

- en modo `preguntar`, cada hallazgo se confirma (es la validación humana de lo que el modelo afirma);
- en modo `automatico` se registra sin confirmar (§3);
- en `solo_lectura` el modelo no la ve;
- la vista previa de la confirmación muestra severidad, objetivo, título, evidencias y la descripción (recortada a 2000 caracteres), saneados para la terminal (§2.9).

**Reglas.** `registrar_hallazgo` se añade al conjunto fijo de `sujetos_validos` (como `delegar`). Su `objetivo` (para las reglas, `Herramienta.objetivo`) es la severidad. Ejemplos:

- `permitir = ["registrar_hallazgo(*)"]`: no pregunta nunca;
- `permitir = ["registrar_hallazgo(informativa)"]`: solo los informativos sin preguntar;
- `denegar = ["registrar_hallazgo(*)"]`: el modelo no puede registrar hallazgos.

No es una herramienta de red: no pasa por el alcance ni deja líneas `autorizada`. No es paralela. `registrar_hallazgo` se añade a `RESERVADOS` (`herramientas/cli.py`): ninguna CLI puede llamarse así.

Efectos que se derivan del código y se aceptan:
- `denegar = ["escritura(*)"]` también bloquea los hallazgos, pero `permitir = ["escritura(*)"]` no los permite (no hay rutas): hay que nombrar `registrar_hallazgo(...)`;
- la confirmación se pide antes de ejecutar, así que el usuario puede aprobar un hallazgo que luego se rechaza por sus evidencias (el modelo recibe el error);
- la opción `t` funciona, pero solo para esa llamada exacta, así que no sirve de mucho.

La herramienta se construye en `Estado._registro_base` con un cierre sobre `self.politica` (lee `politica.evidencias` en cada llamada), así que la ven el principal y los sub-agentes cuyo rol incluye la categoría `escritura` (los roles de solo lectura no la reciben).

### 2.4 Línea `hallazgo`

```json
{"tipo": "hallazgo", "alcance": "...", "huella_alcance": "...", "titulo": "...", "severidad": "alta",
 "objetivo": "app.ejemplo.com", "objetivo_pedido": "https://app.ejemplo.com/login", "descripcion": "...",
 "recomendacion": "...", "evidencias": [3, 7], "n": 9, "ts": "...", "previo": "..."}
```

- `objetivo` es la forma normalizada; `objetivo_pedido`, el texto tal como llegó.
- Los textos pasan por el redactor de secretos, como el resto de la cadena. `titulo` se guarda sin los espacios de los extremos.
- `recomendacion` solo aparece si se dio.
- `evidencias` va ordenada.

### 2.5 `verificar`

Para cada línea `hallazgo`, además de `n` y `previo`:

- `severidad` debe ser una de las cinco;
- `titulo`, `objetivo` y `descripcion` deben ser texto no vacío;
- `evidencias` debe ser una lista no vacía de enteros (no booleanos), y cada uno una `autorizada` anterior **con resultado anterior al hallazgo**. Si no: "línea i: el hallazgo cita la evidencia n, que no es una llamada terminada anterior".
- `objetivo` debe estar cubierto (§2.3, regla 4) por los objetivos de las evidencias citadas. Si no: "línea i: el objetivo del hallazgo no aparece en sus evidencias".

### 2.6 Lectura de las cadenas del alcance (`informe.py`)

Módulo nuevo `panzuda/informe.py`:

- `leer_cadenas(directorio) -> Lectura` (las cadenas y cuántas se omitieron): cada `*.jsonl` del directorio del alcance (`dir_datos()/evidencias/<nombre>/`), ordenados por nombre (empiezan por la fecha). Cada `Cadena` lleva la ruta, los registros que son objetos JSON, los errores de `verificar` y las huellas de alcance que aparecen. Un archivo que no se puede leer aparece con su error y sin registros. Máximo los 200 archivos más recientes y 64 MiB de `.jsonl` en total: los más antiguos que pasen se omiten y el informe lo avisa. `verificar` lee además las salidas de cada cadena para comprobar su hash (§3).
- `hallazgos(cadenas) -> list[Hallazgo]`: los registros `hallazgo` con su cadena, ordenados por severidad (de crítica a informativa) y después por fecha.

### 2.7 `/hallazgos`

Sin alcance: "No hay alcance cargado.". Con alcance, una línea por hallazgo (textos saneados para la terminal, §2.9) de todas las cadenas del alcance: `[severidad] título · objetivo · archivo:línea`, con `⚠` si su cadena tiene errores. Si no hay ninguno: "Sin hallazgos registrados en este alcance.".

### 2.8 `/informe [ruta]`

Sin alcance: "No hay alcance cargado.". Con alcance:

- Sin `ruta`, escribe `dir_datos()/evidencias/<nombre>/informe-<AAAAMMDD-HHMMSS>-<4 hex aleatorios>.md`.
- Con `ruta`, escribe ahí (relativa al directorio actual). Debe no existir.
- Siempre con `O_CREAT | O_EXCL` y permisos 0600: nunca sobrescribe. Si existe, muestra el error. Si la escritura falla después de crearlo, lo borra y muestra el error: no queda un informe a medias.
- Imprime la ruta, el número de hallazgos y cuántas cadenas tienen errores.

Contenido, en este orden:

1. **Cabecera:** `# Informe de seguridad: <nombre>`, fecha de generación (UTC), autorización (redactada), ventana, `incluir`, `excluir`, archivo y huella del alcance cargado.
2. **Resumen:** tabla con el número de hallazgos por severidad y el total.
3. **Hallazgos:** tabla `ID | Severidad | Título | Objetivo | Origen`. El ID es `H-1`, `H-2`… en el orden de §2.6 y puede cambiar entre informes; el origen (`archivo:línea`) es estable.
4. **Detalle** de cada hallazgo (`## H-k · título`): severidad, objetivo, fecha, origen (`archivo:línea`), aviso si su cadena tiene errores o si es de otra versión del alcance (también en la tabla), descripción, recomendación y la lista de evidencias citadas. Para cada evidencia: línea, herramienta, objetivos, `ok`/`error`/`cancelada` y, si hay salida, archivo y SHA-256. Una evidencia que no está en la cadena se marca "no encontrada".
5. **Actividad:** por herramienta, llamadas autorizadas y denegadas (por tipo) en todas las cadenas.
6. **Integridad:** por cadena, archivo, número de líneas, huellas de alcance (marca "otra versión del alcance" si no coincide con la cargada) y "verificada" o los errores (como mucho 10 por cadena, con el total).
7. **Límites:** texto fijo. Los hallazgos los redacta el modelo y hay que revisarlos. La cadena detecta cambios sueltos, no una reescritura completa; y una cadena de otra sesión no tiene ancla, así que un archivo fabricado entero sale como verificado. El alcance controla las herramientas de panzuda, no la red.

**Saneado del Markdown** (los textos vienen del modelo y de archivos que se pueden manipular):

- **Todo** texto interpolado en el informe pasa por el saneado: los del modelo y también los que salen de archivos (autorización, `incluir`/`excluir`, rutas, huellas, nombres de herramienta, SHA-256, errores).
- Primero se quitan los caracteres de control (Cc) salvo `\n` y `\t`, y los de formato (Cf: bidi como U+202E, anchura cero); **después** se insertan los U+2060 del corte de enlaces.
- **Textos en línea** (títulos, objetivos, celdas, nombres de herramienta, errores):
  - se escapan `&`, `<` y `>` como entidades HTML: no puede llevar HTML activo;
  - los saltos de línea pasan a espacio;
  - se escapan con `\` los signos de Markdown `` \ ` * _ [ ] ( ) # | ! ~ ``: no puede formar enlaces, imágenes ni romper tablas;
  - se cortan los enlaces automáticos de GFM, sin distinguir mayúsculas: se inserta U+2060 (unión de palabras) entre `:` y `//`, después de `www`, delante de cada `@` y entre `mailto`/`xmpp` y `:`. Así el texto no contiene `://`, `www.`, `x@y` ni `mailto:` seguidos;
  - los textos multilínea en línea (la autorización) se escriben como un párrafo en una sola línea.
- **Descripción y recomendación:** dentro de un bloque de código cercado **en la columna 0** (nunca dentro de una lista ni de una cita), con una valla de acentos graves más larga que la racha más larga del texto (mínimo 3). Ahí no se escapan entidades (un bloque de código no interpreta HTML ni enlaces): se conserva el texto tal cual, salvo los caracteres quitados.

### 2.9 Salida a la terminal

Se reutiliza lo que ya usa el REPL para textos ajenos:
- la vista previa de la confirmación pasa por `_pintar_vista` (`visible` + `escape`, `emoji=False`);
- `/hallazgos` usa `_seguro` (redactor + `visible` + `escape`) e imprime con `emoji=False`.

Los caracteres de control y de formato se **muestran escapados** (`\x1b`, `\u202e`), no se quitan. El título y el objetivo van en una sola línea.

## 3. Seguridad y límites (declarados)

- **Lo que el modelo afirma no queda verificado.** La regla de evidencias garantiza que el hallazgo se refiere a un objetivo probado y cita llamadas reales, no que la vulnerabilidad exista. Por eso es `escritura` (confirmación en `preguntar`) y el informe lo advierte.
- **En modo `automatico` no hay validación humana:** los hallazgos se registran sin confirmar. Quien quiera revisarlos uno a uno usa `preguntar`.
- **Cobertura del objetivo:** solo por texto exacto o por IP dentro de una red citada. Un subdominio descubierto en la salida de una herramienta no se puede registrar hasta probarlo directamente.
- **`verificar` y el informe leen todas las salidas** de las cadenas del alcance para comprobar su hash: con muchas salidas grandes, `/informe` tarda en proporción. Solo se acota el número y el tamaño de los `.jsonl`.
- **Solo se citan llamadas de la sesión actual.** Un hallazgo que necesite evidencias de otra sesión no se puede registrar; hay que repetir la prueba.
- **Una línea `hallazgo` no se puede borrar** sin romper la cadena: un hallazgo equivocado se corrige con otro.
- El informe se escribe fuera del proyecto por defecto. Con `ruta` puede escribirse dentro: es una orden del usuario, no del modelo.
- Los archivos de informe no entran en la cadena (no son `*.jsonl`).
- El prefijo `[evidencia N]` cambia el texto que ve el modelo en las herramientas de red; las demás no cambian.

## 4. Pruebas (TDD; primero en rojo)

Archivo nuevo `tests/test_f81_hallazgos.py`:

1. Una herramienta de red ejecutada con alcance devuelve al modelo `[evidencia n]` con el `n` de su `autorizada`; con error de la herramienta, también. Si falla la escritura del `resultado`, el prefijo dice que no se puede citar y `llamada(n)` es `None`. Una herramienta que no es de red no lleva prefijo.
2. `registrar_hallazgo` sin alcance → error y nada escrito.
3. Hallazgo válido (evidencias `[3.0, 3]` se guardan como `[3]`) → línea `hallazgo` con todos los campos, `objetivo` normalizado y `objetivo_pedido`, `evidencias` ordenada, textos redactados (una clave de API en la descripción no llega al archivo). Devuelve el número de línea.
4. Evidencias inválidas → error: número inexistente, una línea `denegada_*`, una `resultado`, una `autorizada` sin resultado (llamada en curso), vacía, más de 20 distintas.
5. Objetivo que no está en las evidencias citadas → error. Objetivo como URL (`https://10.20.0.7/x`) cuya forma normalizada sí está → válido. IP dentro de una red citada (`10.20.0.7` con evidencia `10.20.0.0/24`, y lo mismo en IPv6; `::ffff:10.20.0.7` se normaliza antes) → válido; evidencia cancelada → error; objetivo cubierto pero fuera del alcance actual (excluido) → error; IP fuera de esa red, un subdominio de un nombre citado o un nombre con una IP citada → error. Con un redactor que oculta un objetivo, la comparación usa las dos formas redactadas.
6. Longitudes: título vacío, con salto de línea o de 201 caracteres; descripción vacía o de 8001; recomendación de 4001; objetivo de 256 → error.
7. Severidad fuera de la lista → error (por el esquema).
8. Modo `preguntar` → pide confirmación con la vista previa (saneada: un título con `[bold]`, `:warning:`, ESC y U+202E se muestra literal y con ESC y U+202E escapados); `permitir = ["registrar_hallazgo(*)"]` → no pregunta; `permitir = ["registrar_hallazgo(informativa)"]` → no pregunta por uno informativo y sí por uno alto; `denegar = ["registrar_hallazgo(*)"]` → denegado; la config acepta las tres reglas; `solo_lectura` → no está en el registro activo; `automatico` → se registra sin preguntar.
9. Un sub-agente con un rol que incluye `escritura` tiene `registrar_hallazgo`; uno de solo lectura, no. Una CLI llamada `registrar_hallazgo` se rechaza al cargar.
10. `verificar`: cadena con hallazgos válida → sin errores. Errores para: hallazgo que cita una evidencia inexistente, una posterior, una sin resultado o un booleano; severidad inválida; título vacío; objetivo que no está en sus evidencias (con la cadena recalculada). Sin error para una IP cubierta por una red citada.
11. `leer_cadenas` y `hallazgos`: varias cadenas, orden por severidad y fecha, archivo ilegible, cadena manipulada (sus hallazgos llevan el aviso), otra huella, más de 200 archivos (se omiten los más antiguos y se avisa).
12. Informe: secciones en orden, resumen por severidad, IDs, detalle con evidencias (herramienta, objetivos, SHA-256 de la salida), actividad, integridad y límites.
13. Saneado: `<script>`, `&lt;` (debe salir `&amp;lt;`), `<http://x>`, `[x]: http://evil`, `[x](javascript:alert(1))`, `![i](http://x)`, `https://evil.example`, `HTTPS://EVIL.EXAMPLE`, `www.evil.example`, `a@evil.example` y `mailto:a@b` sueltos, también en la autorización del alcance, `|` en el título, saltos de línea en el título, una racha de seis acentos graves en la descripción, caracteres de control y U+202E → ningún `<script` ni `://` ni `www.` en los textos en línea, la tabla conserva sus columnas, el bloque de la descripción no se cierra antes y dentro conserva `<b>` literal (sin entidades).
14. `/informe` sin alcance → mensaje; con ruta que ya existe → error y el archivo intacto; sin ruta → archivo en el directorio del alcance con permisos 0600 (no Windows); si falla la escritura tras crearlo → no queda el archivo. La descripción está en un bloque en la columna 0.
15. `/hallazgos` sin alcance, sin hallazgos y con hallazgos (con aviso de cadena con errores).

**Mutaciones** (cada una debe matar al menos una prueba):

- sin regla de objetivo (paso 4);
- aceptar autorizadas sin resultado;
- sin prefijo `[evidencia N]`;
- `verificar` sin comprobar las evidencias del hallazgo;
- sin escapar `<`;
- sin escapar `[`;
- valla de longitud fija;
- categoría `lectura`;
- escritura del informe sin `O_EXCL`;
- sin cobertura por red CIDR;
- `verificar` sin comprobar el objetivo;
- sin cortar enlaces automáticos;
- sin escapar `&`;
- `int` sin convertir en `evidencias`;
- sin `registrar_hallazgo` en `sujetos_validos`.

**e2e** (script en el scratchpad, como en F8): el modelo falso ejecuta el escáner contra 10.20.0.7, registra un hallazgo que cita esa evidencia (con confirmación `s`) y otro sobre 10.20.0.9, que se rechaza porque no está en las evidencias. Después `/hallazgos`, `/informe` y `/evidencias`. El informe debe tener un hallazgo, la evidencia con su SHA-256 y la cadena verificada.

## 5. Criterios de aceptación

- No se puede registrar un hallazgo sin alcance, sin evidencias de la sesión o sobre un objetivo que no aparece en ellas (pruebas 2, 4 y 5).
- Los hallazgos quedan en la cadena y `verificar` detecta los que citan evidencias falsas (pruebas 3 y 10).
- `/informe` genera un Markdown completo y sin HTML ni enlaces activos que vengan del modelo (pruebas 12 y 13), sin sobrescribir nada (prueba 14).
- Suite completa en verde en 3.11 y 3.13, `ruff` limpio, mutaciones muertas y e2e correcto.

## 6. Revisión Goldfish de la spec, ronda 1

Veredicto: **NO APTA** (2 Major, 10 Minor y 5 Nits).

| Hallazgo | Resolución |
|---|---|
| **M1:** `permitir = ["registrar_hallazgo"]` no es una regla válida (falta el patrón, no es un sujeto válido y sin `objetivo` la regla no aplica) | `registrar_hallazgo` entra en `sujetos_validos`; su `objetivo` es la severidad; reglas `registrar_hallazgo(*)` o por severidad (§2.3) |
| **M2:** un hallazgo sobre una IP escaneada dentro de un rango CIDR se rechazaba | Cobertura: texto exacto o IP dentro de una red citada (§2.3, regla 4) |
| m1: enlaces automáticos de GFM | Se cortan `://` y `www.` con U+2060 (§2.8) |
| m2: entidades dentro del bloque cercado | Dentro del bloque no se escapan (§2.8) |
| m3: terminal sin saneado; bidi | §2.9: sin Cc ni Cf y con `escape` |
| m4: prefijo de una llamada sin resultado | Prefijo distinto que dice que no se puede citar (§2.1) |
| m5: objetivos redactados frente a no redactados | Se comparan las dos formas redactadas (§2.3) |
| m6: sub-agentes de solo lectura | Declarado (§2.3) y en la prueba 9 |
| m7: modo `automatico` | Declarado en §3 y probado (prueba 8) |
| m8: informe a medias | Se borra si falla la escritura (§2.8, prueba 14) |
| m9: `verificar` no comprobaba el objetivo | Lo comprueba (§2.5) |
| m10: coste de leer las salidas | Declarado en §3 |
| Nits | Los 200 más recientes; título sin espacios en los extremos; ID cambiante con origen estable; sufijo aleatorio en el nombre; autorización redactada |

## 6.1 Revisión Goldfish de la spec, ronda 2

Veredicto: **APTA** (sin Blocker ni Major; 11 Minor y 4 Nits). Comprobó contra el código que M1 funciona en `permitir` y en `denegar`, y que la cobertura CIDR no abre hueco: una red solo llega a evidencia si pasó el alcance (subred de `incluir`, sin solapar `excluir`, como mucho /16 o /48).

| Hallazgo | Resolución |
|---|---|
| m1: §2.9 no usaba `visible` ni `emoji=False` | Se reutilizan `_pintar_vista` y `_seguro` (§2.9) |
| m2: `3.0` en `evidencias` | Se convierte a `int` (§2.3) |
| m3: nombre reservado | En `RESERVADOS` (§2.3) |
| m4: correos, `mailto:`, mayúsculas | Ampliado el corte (§2.8) |
| m5: orden Cf / U+2060 | Fijado (§2.8) |
| m6: valla en columna 0 | Fijado (§2.8) |
| m7: todos los textos interpolados | Fijado (§2.8) |
| m8: colisión por redacción | También `alcance.comprobar` (§2.3) |
| m9: otra versión del alcance | Aviso en la tabla y el detalle (§2.8) |
| m10: cadena fabricada entera | En Límites (§2.8) |
| m11: pruebas que faltaban | Añadidas a las pruebas 3, 5, 10 y 13 y a las mutaciones |
| Nits | Canceladas no se pueden citar; efectos de `escritura(*)`, confirmación previa y `t` declarados (§2.3) |

## 6.2 Revisión Goldfish de la diff, ronda 1

Veredicto: **APTA** (sin Blocker ni Major; 5 Minor y 4 Nits). Comprobó que no se puede registrar un hallazgo sin evidencia real. También renderizó el informe con markdown-it: ningún texto malicioso produce `<a>`, `<img>` ni `<script>`, y las tablas y los bloques aguantan. Las correcciones se hicieron antes del commit, con su prueba en rojo y su mutación.

| Hallazgo | Resolución |
|---|---|
| m1: `verificar` no comprobaba el objetivo si las evidencias citadas no tenían objetivos | Con citas válidas, el objetivo siempre debe estar cubierto; sin objetivos no lo está |
| m2: `verificar` aceptaba una llamada cancelada como evidencia | Solo las terminadas sin cancelar, como en el registro en vivo |
| m3: una `severidad` lista o dict hacía fallar `/informe` | Se cuenta como texto |
| m4: el informe era cuadrático (22 s con 3 MB) | Índice por cadena (`_Indice`); prueba con 2000 llamadas y 300 hallazgos por debajo de 2 s |
| m5: la vista previa admitía saltos de línea en el título y el objetivo | Se unen en una línea (§2.9) |
| Nits | `/informe` usa `visible` y `emoji=False` y dice "cadenas"; `leer_cadenas` abre con `O_NONBLOCK` y solo lee archivos normales (FIFO, `/dev/zero`). `~` sin expandir y una ruta `.jsonl` en el directorio del alcance quedan a cargo del usuario |
