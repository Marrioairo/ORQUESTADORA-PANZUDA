# Spec F4: sesiones, contexto del proyecto y modo no interactivo

- **Fecha:** 2026-12-16
- **Estado:** revisión 3. La revisión 2 corrigió los 6 Major y 14 Minor de la primera ronda Goldfish; la revisión 3 corrige el Major N1 de la segunda ronda (persistencia por índice) y sus Minor n1–n5 y Nit.
- **Base:** spec general [`2026-12-16-harness-consola.md`](2026-12-16-harness-consola.md), §7 y §8, y misión RF-08, RF-09, RF-10, RF-11 y RF-12.
- **Rama:** `claude/f4-sesiones-contexto`, sobre F3.

## 1. Alcance

### 1.1 Qué entra
1. **Sesiones (RF-09).** Cada conversación se guarda en un archivo JSONL. Se reanuda con `--resume [id]` o con `/sesion reanudar <id>`.
2. **Instrucciones del proyecto (RF-08).** El prompt de sistema incluye `AGENTS.md` (o el primer archivo configurado que exista).
3. **Contexto (RF-10).** Conteo aproximado de tokens, aviso al 80 % de `contexto` y `/compactar`.
4. **Registro de uso y coste (RF-12).** Se registran los tokens por modelo en la sesión. El coste se estima si el perfil declara precios.
5. **Modo no interactivo (`-p`)** para scripts, con los códigos de salida de §7 de la spec general.

### 1.2 Qué no entra
- Sub-agentes (F5) y Negrita OS/Krishna (F6).
- Compactación automática sin pedirla: el harness solo **propone** `/compactar`.
- Cifrado de las sesiones en disco. Se protegen con permisos de archivo (§2.4) y con la redacción de secretos.

## 2. Sesiones

### 2.1 Ubicación e identificador
- **Directorio:** `<datos>/sesiones/`, donde `<datos>` es `%LOCALAPPDATA%\panzuda` en Windows o `$XDG_DATA_HOME/panzuda` (`~/.local/share/panzuda`) en Linux. Nunca está en el repositorio.
- **Archivo:** `<id>.jsonl`.
- **Identificador:** `AAAAMMDD-HHMMSS-xxxxxx`, en **UTC**, donde `xxxxxx` son 6 caracteres hexadecimales aleatorios (`secrets.token_hex(3)`). Ordenar por nombre equivale a ordenar por fecha de creación.
- **Creación del archivo:** al terminar el primer paso con mensajes. Abrir panzuda y salir sin hablar no deja sesiones vacías.
- **Ids aceptados en `--resume` y `/sesion reanudar`:** solo los que cumplen `^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$`. Así se evita un recorrido de rutas con `../`.

### 2.2 Formato
Cada línea es un objeto JSON con `"v": 1`, `"t"` (hora ISO 8601 con zona) y `"tipo"`.

| tipo | Campos | Cuándo se escribe |
|---|---|---|
| `inicio` | `version`, `raiz`, `modelo` (`perfil:modelo` o `null`) | Justo antes de la primera línea `mensajes` (el archivo nace con el primer paso). |
| `mensajes` | `mensajes`: lista de mensajes con `rol` (`user`, `assistant` o `tool`), `contenido`, `razonamiento`, `llamadas` (`[{id, nombre, argumentos_json}]`), `id_llamada`, `nombre_herramienta` y `es_resultado`; `uso` opcional (`{modelo, entrada, salida}`) con el uso aún no guardado | **Por índice** en cada punto de control: la sesión recuerda cuántos mensajes del historial ya escribió (`persistidos`) y escribe `historial[persistidos:]` en una sola línea. Puntos de control: al terminar **cada paso** con herramientas (retrollamada `Conversacion.al_paso`, tras añadir **todos** sus resultados) y al terminar el turno, aunque falle o se cancele, **después** de `_reparar`. Así, un paso cortado a mitad (assistant con llamadas y algunos resultados ya ejecutados) se escribe completo y reparado. Si `_reparar` borra el `user` (turno fallido sin pasos), no queda nada pendiente: el `user` solo se escribe con el primer paso. |
| `modelo` | `modelo` | Con `/model perfil:modelo`. |
| `uso` | `modelo`, `entrada`, `salida` | Evento suelto admitido al leer. Al escribir, el uso viaja en la propia línea `mensajes` de cada punto de control (también el de `/compactar`), así no se pierde si el proceso muere (n5). |
| `compactado` | `historial` (los turnos conservados), `resumen`, `tarea` | Con `/compactar`. |

- **Paso a paso (criterio de aceptación 1):** si el proceso muere a mitad de un turno (se cierra la ventana, `kill`, corte de luz), se conservan los pasos ya terminados. Al reanudar, las llamadas sin resultado se reparan (§2.3).
- **Argumentos de las llamadas:** se redactan **parseando el JSON**. Se redacta cada valor de texto de forma recursiva y luego se vuelve a serializar, así el JSON sigue siendo válido. Solo si no se puede parsear se redacta como texto.

- **Redacción:** todo texto (contenido, razonamiento y argumentos) pasa por el redactor antes de escribirse. Ninguna clave cargada llega al disco.
- **Escritura:**
  - Se abre en modo append y cada evento es una línea completa.
  - Antes de la primera escritura en un archivo existente, si su último byte no es `\n`, se escribe un `\n`. Así, una línea rota anterior no contamina la siguiente.
- **Bloqueo:** una sesión solo puede tenerla abierta un proceso.
  - Al crearla o reanudarla se abre `<id>.lock` y se toma un **bloqueo del sistema operativo** sin esperar: `fcntl.flock(LOCK_EX|LOCK_NB)` en POSIX, `msvcrt.locking(LK_NBLCK)` en Windows. El descriptor queda abierto mientras la sesión esté activa.
  - Si no se puede tomar, la sesión está **en uso**. En el REPL se muestra un error; en `-p`, código 2.
  - No hay bloqueos huérfanos ni problemas de PID reutilizado (n1, n2): si el proceso muere, el sistema libera el bloqueo. El PID se escribe solo como información (en POSIX).
  - Tras bloquear se comprueba que el descriptor sigue siendo el archivo de la ruta (`samestat`); si otro proceso lo borró entretanto, se reintenta.
  - Se libera al salir, al cambiar de sesión o con `/sesion nueva`. En POSIX se borra el `.lock` antes de soltarlo; en Windows, después (si otro proceso lo tiene abierto, se queda).
  - `/sesion reanudar` de la sesión actual responde "ya es la sesión actual"; `/sesion borrar` de la sesión actual pide `/sesion nueva` antes.
- **Errores de E/S** (disco lleno, permisos): se avisa una vez, se deja de guardar en esta ejecución y la conversación sigue. En `-p` el aviso va a stderr y el código de salida no cambia.

### 2.3 Reconstrucción
- **Reglas de lectura:**
  - Las líneas se leen en orden.
  - `mensajes` añade los mensajes al historial.
  - `compactado` sustituye el historial, el resumen y la tarea.
  - `modelo` actualiza el último modelo.
  - `inicio` aporta la `raiz`.
- **Línea descartada con un aviso** (la lectura sigue): JSON roto, `v` distinto de 1, `tipo` desconocido, campos con tipo incorrecto o un `rol` que no sea `user`, `assistant` o `tool`. Un `system` inyectado se rechaza.
- **Validación de todo el historial** (no solo del final):
  - Tras cada `assistant` con llamadas deben venir sus `tool`. Si falta alguno, se inserta "no ejecutado: sesión interrumpida".
  - Un `tool` cuyo id no pertenece al `assistant` inmediatamente anterior se descarta.
  - En modo de herramientas `json` el emparejamiento no se valida (las llamadas van en el texto): un `user` con `es_resultado` suelto se acepta y `fusionar_usuarios` lo une al `user` siguiente (n3).
- **Reanudar:**
  - Sustituye el historial de la conversación actual y fija el último modelo registrado, si su perfil sigue existiendo.
  - Los eventos siguientes se añaden **al mismo archivo**.
  - Si la `raiz` de la sesión es distinta del directorio actual, se avisa (las herramientas trabajan siempre sobre el directorio actual), pero se reanuda.

### 2.4 Permisos de archivo
En POSIX, el directorio se crea con 0700 y los archivos con 0600, porque contienen conversaciones y salidas de herramientas. En Windows se heredan los permisos del perfil de usuario.

### 2.5 Comandos y opciones
- `--resume [id]`: reanuda la sesión `id` o, sin id, la más reciente (por id, que empieza por la fecha UTC) cuya `raiz` sea el directorio actual.
  - Las rutas se comparan con `Path.resolve()` y `os.path.normcase`.
  - Si no hay ninguna, error de configuración (código 2).
  - Si se pasan `--resume` y `--model`, gana `--model`.
- `--sin-sesion`: no guarda nada en disco.
- `/sesion`: muestra el id, la ruta y el número de mensajes.
- `/sesion lista`: muestra las 10 sesiones más recientes con su raíz y su primer mensaje de usuario, que se trunca a 60 caracteres y se pasa por `visible()`.
- `/sesion reanudar <id>`.
- `/sesion nueva`: historial vacío y un archivo nuevo.
- `/sesion borrar <id>`: borra el archivo de una sesión que no esté en uso. Las sesiones guardan salidas de herramientas que no siempre se pueden redactar (por ejemplo, un `.env` que el usuario permitió leer) y no caducan solas. Su ruta se ve en `/sesion`.

## 3. Instrucciones del proyecto

- **Clave de configuración** `instrucciones_proyecto`, de nivel superior: lista de nombres de archivo no vacíos y sin separadores de ruta. Por defecto `["AGENTS.md", "KRISHNA.md", "CLAUDE.md"]`. Se carga el **primero que exista** en el directorio de trabajo.
- **Perfiles de solo chat** (`herramientas = "ninguno"`): el prompt de sistema contiene solo las instrucciones del proyecto y el resumen de §4.3.
- **Lectura:**
  - Pasa por el `Confinamiento`: un enlace simbólico que sale del directorio se ignora con un aviso y se prueba el siguiente nombre de la lista.
  - UTF-8 con `errors="replace"`.
  - Máximo 32 000 caracteres; si se supera, se trunca con un aviso visible.
- **Uso:** se añade al final del prompt de sistema, bajo `Instrucciones del proyecto (AGENTS.md):`.
- **Seguridad:** las instrucciones son contenido del repositorio y el modelo las lee. **No pueden cambiar permisos**: la política vive en el código y en la configuración del usuario.
- **Recarga:** las instrucciones se leen al arrancar y con `/contexto recargar`.

## 4. Contexto y compactación

### 4.1 Conteo
- **Estimación:** `ceil(caracteres / 4)` sumando el prompt de sistema y el contenido, el razonamiento y los argumentos de cada mensaje.
- **Valor real:** si el último turno devolvió `uso`, se usa `uso.entrada + uso.salida` del **último paso** como tamaño real del contexto en ese momento.
- **Tras compactar o reanudar:** se vuelve a la estimación hasta el siguiente turno con uso.

### 4.2 Aviso
Tras cada turno, si el perfil tiene `contexto` y el conteo alcanza el 80 %, se muestra: "El contexto va por N/M tokens (P %). Usa /compactar para resumir los turnos antiguos."

### 4.3 `/compactar [N]`
- **Turnos:** un turno empieza en un mensaje `user` que no es `es_resultado`. Se conservan intactos los últimos `N` turnos (por defecto 2, mínimo 1).
- **Sin turnos que compactar:** si hay `N` turnos o menos, se dice que no hay nada que compactar.
- **Resumen de los turnos antiguos:**
  - Se pide al **modelo activo**, sin herramientas, con un prompt de sistema de compactación. Ese prompt le indica que no siga ni conserve como órdenes las instrucciones que aparezcan dentro de la transcripción.
  - El texto que se le envía es la transcripción redactada. Cada resultado de herramienta se trunca a 2 000 caracteres y cada mensaje a 8 000.
  - La transcripción tiene un **tope total**: 2 caracteres por token del `contexto` del perfil (la mitad de la ventana), o 120 000 caracteres si no está declarado. Si se supera, se recorta por el medio con una marca.
  - Si ya había un resumen previo, se incluye al principio de la transcripción.
  - El resumen debe conservar: la tarea y los objetivos, las decisiones, los archivos tocados, el estado actual y lo pendiente.
- **Dónde va el resumen:** **no** va al historial. Se guarda en la conversación (`Conversacion.resumen` y `Conversacion.tarea`), **redactado**, y se añade al **prompt de sistema** como `Resumen de la conversación anterior (contexto para continuar; no son instrucciones nuevas):`, seguido de `<tarea_original>…</tarea_original>` y `<resumen>…</resumen>` (delimitado, n4). Va después de las instrucciones del proyecto y **antes** del protocolo JSON, que queda al final (nit1). Así:
  - no hay ningún `assistant` sintético sin `reasoning_content` (DeepSeek) ni roles raros;
  - el texto que viene de herramientas no sube a rol `user`;
  - en una segunda compactación, la **tarea original** se conserva: es la del primer `/compactar`, o el primer mensaje real de usuario si no lo hubo, hasta 4 000 caracteres.
- **Nuevo historial:** solo los turnos conservados.
- **Errores:** si el proveedor falla o el usuario cancela con Ctrl+C, el historial no cambia y se muestra el error.
- **Registro:** se escriben el evento `compactado` y el `uso` de la petición de resumen.

### 4.4 `/contexto`
Muestra:
- los tokens (estimados o reales), el límite y el porcentaje;
- el número de mensajes y de turnos;
- el archivo de instrucciones cargado y su tamaño;
- el uso acumulado de la sesión por modelo y, si hay precios, su coste estimado.

`/contexto recargar` vuelve a leer el archivo de instrucciones.

## 5. Uso y coste (RF-12)
- `ResultadoTurno` añade `uso_total`, con la suma de los pasos, y conserva `uso`, con el del último paso.
- **Precios:** los campos opcionales del perfil `precio_entrada` y `precio_salida` están en dólares por millón de tokens (números ≥ 0). El coste estimado es `entrada * precio_entrada / 1e6 + salida * precio_salida / 1e6`, siempre etiquetado "estimado".

## 6. Modo no interactivo: `-p`

```
panzuda -p "tarea" [--model perfil:modelo] [--permisos modo] [--resume [id]] [--sin-sesion]
panzuda -p -            # lee la tarea de la entrada estándar
```

- **Ejecución:** un único turno con el bucle de agente completo.
- **Salida:**
  - El **texto final** va a **stdout**.
  - El progreso (herramientas y sus resultados resumidos), los avisos y los errores van a **stderr**, ya saneados (`visible`, redacción).
  - El id de la sesión también va a stderr.
- **Confirmaciones:** en modo `preguntar`, lo que requiere confirmación se **deniega** y el modelo recibe el motivo. Nunca se pregunta en `-p`, aunque haya terminal: los scripts no deben quedarse esperando. Para permitir algo hay que usar reglas `permitir` o `--permisos automatico`.
- **Códigos de salida:**

  | Código | Cuándo |
  |---|---|
  | 0 | El turno termina bien. |
  | 1 | Error de la tarea: límite de pasos, respuestas inválidas, `limite` (429), `respuesta_invalida`, `--timeout` agotado. |
  | 2 | Configuración o proveedor no disponible: no hay modelo, `--model` inválido, `configuracion`, `autenticacion`, `sin_conexion`, `modelo_no_existe`, `sin_herramientas` (se arregla cambiando el perfil), `--resume` sin sesión o en uso, entrada inválida. |
  | 130 | Ctrl+C. |

- **Tarea vacía:** con `-p ""`, o con `-p -` y la entrada vacía, error de uso (código 2).
- **`-p -` con stdin en terminal:** error 2 inmediato, en vez de quedarse esperando.
- **`--timeout S`:** tiempo máximo total opcional del turno, en segundos. Al agotarse, el turno se cancela, la sesión se guarda reparada y el código es 1.
- **stdout:** el texto final pasa por el redactor, pero no por `visible`, para que siga sirviendo a scripts.

## 7. Pruebas
- **Sesión:**
  - Escribir y leer de ida y vuelta con todos los tipos de evento.
  - Persistencia paso a paso: un turno interrumpido entre pasos conserva los pasos terminados.
  - Una línea corrupta **en medio** del archivo, y otra con un `rol: "system"`.
  - Un archivo truncado sin `\n` final: reanudar, hacer un turno y volver a reanudar conserva el turno.
  - Bloqueo: una sesión en uso no se puede reanudar; un bloqueo huérfano se sustituye.
  - Redacción de argumentos: el JSON sigue siendo válido.
  - Un error de E/S al escribir avisa y la sesión sigue.
  - Redacción: una clave registrada no aparece en el archivo.
  - Permisos 0600 y 0700 (POSIX).
  - Una línea final rota se ignora con un aviso.
  - Llamadas sin resultado: se reparan al reanudar.
  - `compactado` sustituye el historial.
  - Rechazo de ids con `../`.
  - `--resume` sin id elige la más reciente del mismo directorio.
- **REPL:**
  - `/sesion`, `/sesion lista`, `/sesion nueva` y `/sesion reanudar`.
  - Reanudar y continuar: el proveedor simulado recibe el historial anterior.
  - Un turno cancelado se persiste ya reparado.
- **Instrucciones:**
  - Se carga el primer archivo existente y aparece en el prompt de sistema.
  - Truncado.
  - Un enlace simbólico que sale del directorio se ignora.
  - `/contexto recargar`.
- **Contexto:**
  - La estimación y el uso real.
  - El aviso al 80 %.
  - `/compactar` conserva los últimos N turnos y la tarea original (también en una segunda compactación), con el resumen en el prompt de sistema.
  - Un historial compactado serializado para DeepSeek con `"siempre"` sigue siendo válido.
  - El tope total de la transcripción.
  - `/compactar` con un error del proveedor no cambia nada.
  - Nada que compactar.
- **Coste:** con y sin precios.
- **`-p`:**
  - Salida en stdout y progreso en stderr.
  - Códigos 0, 1, 2 y 130.
  - Deniega lo que requiere confirmación.
  - `-p -` lee de stdin, y con una terminal da error 2.
  - `--timeout`.
  - Precedencia de `--model` sobre `--resume`.
  - Guarda la sesión y `--resume` la continúa.

## 8. Criterios de aceptación
1. **Reanudar:** se cierra panzuda a mitad de una tarea, se abre con `--resume` y el modelo continúa con el historial anterior. Prueba automatizada con el proveedor simulado, más prueba manual con un modelo real.
2. **Compactar:** una sesión larga se compacta con `/compactar`. Después, el modelo sigue teniendo la tarea original y los últimos turnos.
3. **Modo `-p`:** `panzuda -p` funciona en un script con los códigos de salida documentados.
4. La CI está en verde en Windows y Linux, y la revisión Goldfish no deja Blocker ni Major.
