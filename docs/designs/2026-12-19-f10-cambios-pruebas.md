# F10: registro de cambios, `/deshacer` y bucle de pruebas

Estado: APTA en la ronda 3 de Goldfish (§6.2); también se corrigieron sus Minor.

## 1. Objetivo y alcance

Que programar con panzuda sea seguro y verificable. Es el criterio de aceptación de la misión para F2: «el agente corrige un fallo de prueba en un proyecto de ejemplo: muestra el diff, pide permiso, ejecuta las pruebas y confirma que pasan».

**Dentro:**
1. **Registro de cambios.** `editar` y `escribir_archivo` guardan el contenido previo de cada archivo antes de tocarlo, agrupado por turno. No hace falta git.
2. **`/deshacer`:** restaura los archivos del último turno con cambios. Repetirlo retrocede un turno más.
3. **`/diff`:** muestra los cambios del último turno (`/diff`) o de toda la sesión (`/diff todo`).
4. **Comando de pruebas del proyecto** en `.panzuda/pruebas.toml`, o fijado para la sesión con `/pruebas comando`. Se anuncia al modelo en el prompt de sistema.
5. **Bucle de pruebas** (`/pruebas auto`). Tras un turno que cambió archivos, panzuda ejecuta las pruebas. Si fallan, devuelve la salida al modelo para que corrija, hasta N rondas.

**Fuera (fases siguientes):**
- **F10.1:** herramientas de git para el modelo (estado, diff, log), `/commit` con mensaje sugerido, commits automáticos opcionales y rama por tarea.
- **Después:** mapa del repositorio.
- El bucle en modo `-p`.
- Cambios hechos por `ejecutar_comando`: no se registran ni se deshacen (§2.7).
- Persistir el registro entre procesos: el registro vive en memoria.

## 2. Diseño

### 2.1 `RegistroCambios` (módulo nuevo `cambios.py`)

```
@dataclass
class CambioArchivo:
    rel: str               # ruta relativa a la raíz, tal como la devuelve el confinamiento (para mostrar)
    clave: str             # os.path.normcase(rel): en Windows, A.py y a.py son el mismo archivo
    original: bytes | None # bytes exactos antes del primer cambio del turno; None = no existía
    final: str | None      # sha256 de los bytes escritos por panzuda en el último confirmar; None = aún ninguno
    en_curso: int          # marcas vivas (escrituras empezadas y ni confirmadas ni anuladas)

class Marca:               # devuelta por antes_de_escribir: el turno y el archivo concretos
    turno: _Turno; clave: str; creada: bool   # creada = esta marca añadió la entrada

class RegistroCambios:
    __init__(normcase=os.path.normcase, max_turnos=50, max_bytes=100 MiB)  # inyectables para las pruebas (m-e)
    nuevo_turno() -> None
    antes_de_escribir(rel: str, actual: bytes | None) -> Marca
    confirmar(marca: Marca, escritos: bytes) -> None   # final = sha256(escritos); en_curso -= 1
    anular(marca: Marca) -> None                        # falló o no cambió nada: en_curso -= 1 (ver abajo)
    hubo_cambios_en_turno() -> bool                     # el turno actual (no el último con cambios) cambió algo
    ultimo() -> list[CambioArchivo] | None              # el turno más reciente con cambios
    sesion() -> list[CambioArchivo]                     # por clave: el original más antiguo y el final más reciente
    deshacer(confinamiento) -> InformeDeshacer          # saca el último turno con cambios y restaura
    vaciar() -> None
```

- **Dónde vive (m8):** el registro vive en `Estado.cambios`, y `Estado.contexto()` lo pasa como `Contexto.cambios: RegistroCambios | None = None`. `replace(contexto, avisar=...)` copia la referencia, así que los sub-agentes registran en el mismo objeto.
- **Turno:** `Estado` llama a `nuevo_turno()` antes de cada `Conversacion.turno` del REPL, de `-p` y de cada ronda del bucle. Un turno sin cambios no deja una entrada vacía.
- **Hilos y turnos huérfanos (M3):**
  - Las escrituras se hacen en `asyncio.to_thread`, así que un `threading.Lock` protege la estructura.
  - La `Marca` guarda una referencia al objeto del turno en el que empezó la escritura. Si se cancela un turno y su hilo termina después de un `nuevo_turno()`, `confirmar` anota en el turno correcto, nunca en el actual.
- **Sin releer (M3, m5):**
  - `_leer_texto` añade a `_Texto` el campo `crudo: bytes`, con los bytes ya leídos para preparar el cambio, y esos son los que se pasan como `actual`. No se relee el archivo, así que lo registrado es exactamente lo que se leyó para preparar el cambio. La ventana entre leer y escribir ya existía y no cambia.
  - `_escribir_atomico` devuelve los bytes que escribió, y `confirmar` calcula el hash sobre ellos.
- **Integración en las herramientas:**
  - En `escritura.py`, `_editar` y `_escribir_archivo` llaman a `antes_de_escribir` justo antes de `_escribir_atomico`, en el mismo hilo.
  - Si la escritura lanza una excepción, se llama a `anular` y se relanza.
  - Si los bytes escritos son iguales a `actual`, también se anula: escribir lo mismo no cuenta como cambio.
  - Con `ctx.cambios is None`, como en las pruebas existentes, todo sigue igual.
- **Contador de escrituras en curso (M5):**
  - `antes_de_escribir` crea la entrada si no existe (`creada=True`, `final=None`) y en ambos casos hace `en_curso += 1`.
  - `anular` hace `en_curso -= 1` y **no toca `final`**. `_escribir_atomico` sustituye el archivo con `os.replace`: si falla, el archivo no cambió, y si los bytes son idénticos, tampoco. El `final` previo sigue siendo válido.
  - La entrada se quita cuando `en_curso == 0` y `final is None`, sea cual sea la marca que anula: nadie llegó a confirmar. Así, si un sub-agente paralelo B confirmó sobre una entrada que creó A y luego A anula, la entrada y el cambio de B se conservan.
- **Qué cuenta como cambio:** solo las entradas con `final is not None`. Lo usan `hubo_cambios_en_turno()`, `ultimo()`, `sesion()` y la parada del bucle.
- **Escrituras en curso al deshacer:** si el último turno con cambios tiene alguna marca viva (`en_curso > 0`), `/deshacer` no hace nada y avisa: «hay escrituras en curso de ese turno; espera un momento y repite». Esto cubre el hilo huérfano de un turno cancelado que todavía escribe, y así ningún `confirmar` acaba en un turno ya sacado de la pila.
- **Límites y marcas vivas:** un turno con marcas vivas nunca se descarta.
- **Escrituras paralelas al mismo archivo:** las confirmaciones se serializan con el `Lock`, pero el orden de los `os.replace` puede no coincidir. Si el hash final no coincide con el disco, `/deshacer` lo salta como conflicto. Falla de forma segura y se documenta.
- **Límites (M4, m14):**
  - Cada original pesa como mucho 5 MiB, porque `_leer_texto` ya rechaza los archivos mayores, los binarios y los que no son UTF-8, y entonces la herramienta no escribe. No hay caso «escrito sin poder deshacer».
  - Se guardan los últimos 50 turnos con cambios.
  - Si el total de originales pasa de 100 MiB, se descartan los turnos más antiguos, nunca el actual: un único turno grande se conserva entero.

### 2.2 `/deshacer`

Toma el último turno con cambios. Para cada archivo, en orden inverso al de su primer cambio:
1. **Re-resuelve la ruta** con `confinamiento.resolver(rel)`. Se salta el archivo y se informa en dos casos (m4):
   - si ahora sale fuera de la raíz, por ejemplo porque un enlace sustituyó un directorio;
   - si `normcase(confinamiento.relativa(real)) != clave`, con el `normcase` inyectado en el registro, por ejemplo porque el último componente es ahora un enlace a otro archivo de la raíz.
2. **Comprueba el contenido actual:** lee los bytes actuales y compara su sha256 con `final`. Si no coincide o el archivo no existe, alguien lo cambió después: se salta ese archivo, se informa y **no se toca**. Las entradas sin confirmar no llegan aquí: no cuentan como cambio y las marcas vivas se comprueban antes.
3. **Restaura:**
   - si `original` tiene bytes, se escriben los bytes exactos con una función nueva, `escribir_bytes_atomico(real, datos)`, que comparte con `_escribir_atomico` el archivo temporal, los permisos y `os.replace` (m5);
   - si `original is None`, se borra el archivo con `os.remove`; los directorios creados se quedan.
4. **Errores de E/S (m-d):** cada archivo captura su `OSError`, por ejemplo un `PermissionError` en Windows si el archivo está abierto o es de solo lectura. Se informa como saltado y se sigue con el resto. La ventana entre comprobar el hash y escribir es la misma que ya tienen las herramientas de escritura, y se documenta en §2.7.

**Resultado:**
- Se muestra la lista de restaurados y la de saltados, con su motivo.
- El turno sale de la pila aunque haya saltados, para no repetir lo mismo en bucle.
- **Nota para el modelo (m9):** si se restauró algo, la siguiente entrada del usuario lleva delante `[panzuda: el usuario deshizo tus cambios del último turno en: a.py, b.py; esos archivos vuelven a su contenido anterior.]`. Así el modelo no trabaja con una idea vieja del archivo.
  - La nota no se añade como un mensaje aparte, porque habría dos `user` seguidos.
  - Queda en `Estado.nota_pendiente`, y varios `/deshacer` seguidos acumulan sus listas en una sola nota.
  - Se consume al construir la entrada del siguiente turno. Si ese turno falla o se cancela, vuelve a quedar pendiente: puede repetirse si el turno ya había dado pasos, lo que es inofensivo.
  - Se guarda en la sesión como parte del mensaje `user`, porque es parte de la entrada.
  - `/sesion nueva` y `/sesion reanudar` la descartan.

`/sesion nueva` y `/sesion reanudar` vacían el registro.

### 2.3 `/diff`

- `/diff`: el diff unificado (`diff_unificado`) entre el original y el contenido actual de cada archivo del último turno con cambios.
- `/diff todo`: lo mismo, con el original más antiguo de la sesión.
- Si el archivo ya no existe, se muestra como borrado. Si no es UTF-8, se muestra «(binario o no UTF-8)».
- Si los bytes difieren pero el diff de texto sale vacío, se muestra «(solo cambian los saltos de línea o el BOM)».
- Pasa por el redactor y por `_pintar_vista`, como las confirmaciones.

### 2.4 Comando de pruebas

**Origen, de mayor a menor precedencia:**
1. `/pruebas comando <cmd>` (solo para la sesión).
2. `.panzuda/pruebas.toml`:
   ```toml
   comando = "pytest -q"   # obligatorio, no vacío
   timeout_s = 600         # opcional, de 1 a TIMEOUT_MAX de ejecutar_comando
   ```

**Lectura del archivo:**
- Se lee en `Estado.__init__` desde la raíz del confinamiento.
- Usa las mismas comprobaciones que `.panzuda/privacidad.toml`. Se factoriza un `leer_toml_proyecto(raiz, nombre) -> dict | None` común en `privacidad.py`, que:
  - devuelve `None` si el archivo no existe;
  - lanza `ErrorConfig` si `.panzuda` no es un directorio, si el archivo no es regular o si el TOML es inválido;
  - **no valida las claves**: eso lo hace cada llamador.
- **Privacidad no cambia (m10):** `cargar_nivel_proyecto` sigue exigiendo exactamente `{"nivel"}` y sigue fallando cerrado; sus pruebas de F9 lo cubren.
- **Pruebas:**
  - solo admite las claves `comando` y `timeout_s`;
  - `comando` debe ser una cadena no vacía, sin saltos de línea ni caracteres de control (m11), para que el `$ <cmd>` que ve el usuario sea todo el comando;
  - si el archivo es inválido, se avisa y se ignora: no hay comando. Un archivo inválido no se ejecuta, así que no hace falta fallar cerrado.

**Seguridad: el comando del archivo no se confía hasta que el usuario lo acepta (M1).**
- Un repositorio clonado puede traer un `.panzuda/pruebas.toml` malicioso. En el modo `automatico`, la política permite toda la ejecución (`permisos.py:93`), y anunciar el comando al modelo como instrucción de panzuda equivaldría a ejecutarlo sin preguntar.
- **Mientras no se acepte, el comando del archivo queda como _propuesto_:**
  - no se anuncia al modelo;
  - `/pruebas correr` y `/pruebas auto` no lo usan;
  - al arrancar se avisa: `El proyecto propone el comando de pruebas: <cmd> (.panzuda/pruebas.toml). Revísalo y acéptalo con /pruebas aceptar.`
- **`/pruebas aceptar`:**
  - acepta **el comando leído en `Estado.__init__`**, el mismo que mostró el aviso, y lo vuelve a mostrar al aceptarlo; **no relee el archivo** (m-a). Si un comando cambió el TOML durante la sesión, el usuario no acepta algo que no vio; el cambio se detectará en el siguiente arranque;
  - guarda la aceptación en `dir_datos()/pruebas_aceptadas.json`, el mismo directorio que el registro de huellas del alcance, con el formato `{normcase(ruta resuelta del archivo): sha256(comando)}`, escrito de forma atómica;
  - en arranques posteriores, si la ruta y el hash coinciden, el comando está aceptado;
  - si el comando cambia, vuelve a quedar propuesto y el aviso dice que cambió;
  - si el JSON no se puede leer, nada está aceptado (falla cerrado) y se avisa.
- En `-p` nunca se pregunta: solo se usa un comando ya aceptado.
- **Qué cubre la aceptación (m-b):** cubre la cadena del comando, no el código que esa cadena ejecuta. `pytest` carga el `conftest.py` del repositorio y `python x.py` ejecuta un script que puede cambiar; tampoco cubre `timeout_s`. Esto se documenta en §2.7 y §5.
- Dos procesos de panzuda que escriban a la vez el JSON de aceptaciones pueden perder una. Falla cerrado (el comando vuelve a quedar propuesto), y se documenta.
- **Lo que el usuario escribe es suyo:** `/pruebas comando <cmd>` no necesita aceptación.
- **Aun aceptado, el comando se ejecuta siempre a través de `ejecutar_comando` y de la política de permisos:** reglas `denegar`, `-EncodedCommand`, programas de red de F8 y el modo. En el modo `preguntar`, el usuario ve `$ <cmd>` y decide. La opción `t` se aplica igual que siempre.
- El archivo **no puede activar** el bucle automático: no admite `auto`.

**Prompt de sistema:** con un comando activo (aceptado o de la sesión), `sistema()` añade: `Comando de pruebas aceptado por el usuario: <cmd>. Ejecútalo con ejecutar_comando para comprobar tus cambios.` Va en `OpcionesAgente.pruebas: str | None`.

### 2.5 `/pruebas`

| Uso | Efecto |
|---|---|
| `/pruebas` | Muestra el comando, su origen, si está aceptado o solo propuesto, el timeout y si el modo automático está activo (con su número de rondas). |
| `/pruebas aceptar` | Acepta el comando propuesto por `.panzuda/pruebas.toml` (§2.4). |
| `/pruebas correr` | Ejecuta las pruebas ahora, con permiso, y muestra el resultado. No entra en el historial. |
| `/pruebas comando <cmd>` | Fija el comando para la sesión. |
| `/pruebas auto [N]` | Activa el bucle con N rondas (por defecto 3, de 1 a 10). |
| `/pruebas auto off` | Lo desactiva. |

Sin un comando activo, `correr` y `auto` dan un error que explica cómo definirlo o aceptarlo.

### 2.6 Bucle de pruebas

Tras un turno del REPL con `ok` y con cambios registrados en ese turno, si el modo automático está activo:

```
ronda = 0
repetir:
    r = ejecutar las pruebas (ejecutar_comando, con política y confirmación), dentro de ejecutar_cancelable
    si se canceló                        → «Pruebas canceladas.» y se para
    si not r.ejecutada (denegada)        → se para (el motivo ya se mostró)
    si r.codigo == 0                     → «✓ Las pruebas pasan.» y se para
    si r.codigo is None (Error: …, Tiempo agotado …) → «No se pudieron ejecutar las pruebas: …» y se para (no va al modelo)
    si ronda == N                        → «Las pruebas siguen fallando tras N rondas.» y se para
    ronda += 1
    nuevo_turno(); turno(estado, mensaje_de_fallo(ronda, N, cmd, r.contenido))
    si el turno falló, se canceló o not hubo_cambios_en_turno() → se avisa y se para
```

N es el número de **correcciones**. Las pruebas se ejecutan otra vez tras cada una, incluida la última, así que hay como mucho N + 1 ejecuciones. Si no, la última corrección quedaría sin probar.

- **Ejecución con permiso (m1):**
  - Un método nuevo y público, `Conversacion.ejecutar_herramienta(nombre, args, opciones, avisar, recortar) -> ResultadoEjecucion(ejecutada: bool, codigo: int | None, contenido: str)`, construye un `LlamadaHerramienta(id="pruebas-<n>", nombre, argumentos_json)` y llama al `_ejecutar` existente: validación, alcance, política, confirmación, ejecución y redacción. No se duplica la lógica de permisos.
  - **Cambio en `_ejecutar` (m-c):** devuelve un `_Ejecutada(contenido, invalida, ejecutada, salida)` en vez de la tupla. Se actualizan sus dos llamadores internos (`_bucle` y `_ejecutar_paralelo`). `salida` es el texto en bruto de la herramienta, antes de redactarlo, truncarlo o añadirle la marca de evidencia.
  - `ejecutada` es `False` si la llamada fue inválida o denegada (por la política, el usuario o la falta de confirmador), y `True` si la herramienta llegó a ejecutarse.
  - `codigo` se obtiene de `salida` con `^Código de salida: (-?\d+)\.`, una cabecera que genera `formatear_resultado`; es `None` si no está (error o tiempo agotado). El bucle decide con `codigo`, no con prefijos del texto redactado.
  - **Modo `solo_lectura` (m-f):** `registro_activo()` no incluye `ejecutar_comando`. `/pruebas correr` y el bucle lo comprueban antes y avisan: «el modo solo_lectura no ejecuta comandos; cambia el modo con /permisos».
  - `_ejecutar` recibe `recortar` (por defecto `truncar`), así que su comportamiento actual no cambia.
- **Truncado del fallo (m12):** para las pruebas se usa `truncar_extremos`, que conserva el principio y el **final** de la salida, donde está el resumen de pytest, y marca lo omitido en medio.
- **Mensaje de fallo:**
  > Las pruebas del proyecto fallan tras tus cambios (`<cmd>`, ronda i de N):
  >
  > <salida ya redactada; principio y final>
  >
  > Corrige el código para que pasen. No modifiques, debilites ni saltes las pruebas.
- **Ctrl+C (M2):** fuera de un turno, el REPL ignora SIGINT (`_ignorar_sigint`). Por eso cada ejecución de las pruebas, tanto en `/pruebas correr` como en cada ronda, va dentro de `ejecutar_cancelable`, como los turnos. Una cancelación en las pruebas o en el turno de corrección para el bucle entero.
- **Cada ronda es un turno (m6):** `/deshacer` revierte una ronda cada vez, y hay que repetirlo para volver al estado anterior al bucle.
- La salida de cada ejecución se muestra con el `Pintor`, como cualquier herramienta.

### 2.7 Lo que no cubre (se documenta tal cual)

- **`ejecutar_comando`, `agente_externo`, herramientas CLI declaradas y herramientas MCP (m7):** lo que cambien (`sed -i`, un formateador, `git checkout`, un agente en Go, un servidor MCP que escribe) no se registra. `/deshacer` solo deshace `editar` y `escribir_archivo`. Si otro proceso cambió después un archivo registrado, ese archivo se salta por la comprobación del hash.
- **Directorios:** los creados no se borran al deshacer.
- **Memoria:** el registro se pierde al cerrar panzuda.
- **Ventana entre comprobar y restaurar:** otro proceso puede cambiar el archivo entre la comprobación del hash y la escritura. Es la misma ventana que ya tienen `editar` y `escribir_archivo`.
- **La aceptación del comando de pruebas cubre la cadena, no el código que ejecuta** (`conftest.py`, scripts del repositorio) ni `timeout_s`.
- **Cachés de bytecode:** si una corrección deja el archivo del mismo tamaño y llega en el mismo segundo que la anterior, Python puede reutilizar un `.pyc` viejo. Pasó en la prueba de extremo a extremo con un servidor falso instantáneo, no con un modelo real. Para un bucle muy rápido, conviene `python -B` o `PYTHONDONTWRITEBYTECODE=1` en el comando.
- **El bucle confía en el código de salida:** un comando de pruebas que siempre devuelve 0 «pasa».

### 2.8 Versión

0.13.0. Se actualizan README (sección y tabla de comandos), CHANGELOG y `config.ejemplo.toml` (comentario sobre `.panzuda/pruebas.toml`).

## 3. Pruebas (TDD: primero en rojo)

Archivo nuevo: `tests/test_f10_cambios_pruebas.py`. Las pruebas existentes no se tocan (QA-02).

1. **Registro:**
   - `editar` dos veces el mismo archivo en un turno guarda un solo original (el primero) y el hash final del segundo;
   - escribir el mismo contenido no registra nada;
   - con `normcase=ntpath.normcase` inyectado, `A.py` y `a.py` comparten entrada (m-e);
   - un archivo nuevo guarda `original=None`;
   - dos turnos dan dos entradas;
   - un turno sin cambios no crea entrada.
2. **Escritura fallida y turnos huérfanos:**
   - si `_escribir_atomico` lanza una excepción, la entrada se anula;
   - una segunda escritura fallida o idéntica sobre una entrada ya confirmada conserva su `final`, y `/deshacer` restaura el original (M5);
   - si A crea la entrada, B confirma y A anula, la entrada se conserva con el `final` de B;
   - con una marca viva en el último turno, `/deshacer` no hace nada y avisa, y el turno sigue en la pila;
   - si A crea la entrada, B marca, A anula y B anula, la entrada desaparece y el turno no cuenta como turno con cambios;
   - un turno con marcas vivas no se descarta por los límites;
   - un `confirmar` que llega después de `nuevo_turno()` anota en el turno de su marca;
   - una entrada sin confirmar se salta al deshacer.
3. **`ctx.cambios = None`:** el comportamiento es idéntico al actual.
4. **`/deshacer`:**
   - restaura los bytes exactos, incluidos BOM y CRLF;
   - borra los archivos creados;
   - repetirlo retrocede al turno anterior;
   - sin cambios, dice que no hay nada que deshacer.
5. **Conflicto:** si el archivo cambió después (por ejemplo, con escritura directa), se salta, se informa y queda intacto; los demás archivos del turno sí se restauran.
6. **Confinamiento:**
   - si un directorio del camino se sustituye por un enlace hacia fuera, se salta y no se escribe fuera;
   - si el archivo se sustituye por un enlace a otro archivo de la raíz, se salta;
   - un `PermissionError` al restaurar un archivo lo salta y los demás se restauran (m-d);
   - se omite donde no se puedan crear enlaces.
7. **Nota al modelo:**
   - tras `/deshacer`, la siguiente petición al proveedor lleva la nota delante de la entrada, y solo una vez;
   - si ese turno falla, la nota sigue pendiente;
   - `/sesion nueva` la descarta.
8. **Sub-agentes:** una edición hecha por `delegar` queda en el turno actual y `/deshacer` la revierte.
9. **Límites:**
   - más de 50 turnos descarta el más antiguo;
   - superar el límite total de bytes (parametrizable en la prueba) descarta los turnos antiguos, pero nunca el actual.
10. **`/diff` y `/diff todo`:**
    - muestran el diff correcto;
    - un archivo borrado se muestra como borrado;
    - un secreto en el diff sale redactado;
    - un cambio solo de CRLF muestra su aviso.
11. **`/sesion nueva`** vacía el registro.
12. **`pruebas.toml`:**
    - uno válido define comando y timeout;
    - claves desconocidas, `comando` vacío, timeout fuera de rango, `.panzuda` como archivo o el TOML como directorio dan un aviso y no hay comando;
    - `auto` no se admite;
    - un `comando` con salto de línea se rechaza.
12b. **Aceptación:**
    - un comando propuesto no se anuncia al modelo ni lo usan `correr` o `auto`;
    - `/pruebas aceptar` lo activa y lo recuerda entre arranques;
    - si el TOML cambia tras arrancar, `/pruebas aceptar` acepta el comando mostrado al arrancar, no el nuevo (m-a);
    - si el comando cambia, vuelve a quedar propuesto;
    - un JSON ilegible significa que nada está aceptado;
    - en `-p`, uno no aceptado no se anuncia.
13. **Precedencia:** `/pruebas comando` gana al archivo.
14. **Prompt de sistema:** incluye el comando cuando está activo, y no aparece cuando no lo hay o solo está propuesto.
15. **`/pruebas correr`:**
    - pasa por la política: con una regla `denegar(ejecutar_comando(pytest*))` no se ejecuta;
    - en el modo `preguntar` se llama al confirmador con `$ <cmd>`;
    - el resultado no entra en el historial.
16. **Bucle, caso feliz:** con el proveedor simulado guionizado, el turno 1 edita, las pruebas fallan, el turno 2 corrige y las pruebas pasan. Hay 2 ejecuciones del comando y el mensaje de fallo llega al modelo con la salida.
17. **Paradas del bucle:**
    - N rondas agotadas;
    - el turno de corrección no cambia nada;
    - el usuario deniega la ejecución;
    - el turno da error;
    - un turno inicial sin cambios no ejecuta nada;
    - el modo automático apagado no ejecuta nada.
18. **Cancelación:**
    - un SIGINT real (`signal.raise_signal`) durante un comando de pruebas lento lo cancela y para el bucle sin ejecutar más turnos;
    - en `/pruebas correr`, el REPL sigue vivo.
18b. **Errores de ejecución:** si el shell no existe o se agota el tiempo, el bucle se para, avisa y no envía nada al modelo.
18d. **`solo_lectura`:** `/pruebas correr` y el bucle avisan de forma clara y no ejecutan nada (m-f).
18c. **Truncado:** con una salida enorme, el mensaje de fallo conserva la última línea, el resumen.
19. **`/pruebas auto`:** valida N (0, 11 o texto no numérico dan error) y `off` lo apaga.
20. **Seguridad:** un comando del archivo con un programa de red de F8 (`nmap …`) se deniega por la regla existente.

Las pruebas usan scripts `.py` ejecutados con el intérprete actual. El comando lo construye un ayudante (m13): en Windows, `& "<sys.executable>" "<script>"` para PowerShell, y en Linux, con `shlex.quote`.

## 4. Criterios de aceptación

- Todas las pruebas pasan en 3.11 y 3.13, ruff está limpio y la CI está en verde en ubuntu y windows.
- Sin `pruebas.toml` y sin usar los comandos nuevos, el comportamiento es idéntico: la suite previa pasa sin cambios.
- **Prueba de extremo a extremo** en el contenedor, con un proyecto de ejemplo con un fallo de prueba y un servidor falso compatible con OpenAI que guioniza la corrección: `/pruebas auto` corrige en dos rondas y confirma «✓ Las pruebas pasan.»; `/diff todo` muestra el cambio acumulado, y dos `/deshacer` dejan el proyecto como estaba al empezar (m6).
- **Mutaciones:** cada condición del hash, del confinamiento al restaurar, del orden de precedencia, de las paradas del bucle y del criterio «pasa» tiene una prueba que la mata (lista manual aplicada por script).

## 5. Riesgos

- **Un comando de pruebas malicioso en un repositorio clonado.** Se mitiga con la aceptación explícita y la huella del comando, la política de permisos y el aviso al arrancar, y sin bucle automático desde el archivo.
- **Bucle caro (tokens):** como mucho N rondas, por defecto 3.
- **El modelo «arregla» las pruebas en vez del código.** La instrucción lo prohíbe y `/diff` permite verlo, pero no se impide técnicamente.

## 6. Revisión Goldfish de la spec: ronda 1 (NO APTA)

| Hallazgo | Gravedad | Corrección |
|---|---|---|
| M1: en `automatico`, el comando de un repositorio se ejecutaba sin preguntar | Major | Comando propuesto, aceptación con huella y sin anunciarlo al modelo hasta aceptarlo (§2.4). |
| M2: Ctrl+C no paraba las pruebas fuera de un turno | Major | `ejecutar_cancelable` en cada ejecución (§2.6). Prueba 18 con un SIGINT real. |
| M3: registros huérfanos y turnos equivocados | Major | `Marca` atada al turno, `confirmar` con los bytes escritos y `anular` (§2.1). |
| M4: límite de 5 MiB inalcanzable y contradictorio | Major | Eliminado; el límite lo pone `_leer_texto` (§2.1). |
| m1–m14 | Minor | `ResultadoEjecucion`, `hubo_cambios_en_turno`, `normcase`, comprobación de ruta al deshacer, `escribir_bytes_atomico`, un `/deshacer` por ronda, §2.7 ampliado, `Estado.cambios`, reglas de la nota, privacidad sin cambios, validación del comando, `truncar_extremos`, ayudante para Windows y el límite total. |
| Nits | Nit | Aviso de solo CRLF o BOM, no registrar escrituras idénticas, frase sobre «borrado» quitada. |

### 6.1 Ronda 2 (NO APTA)

Los Major M1, M2 y M4 quedaron resueltos; M3, a medias.

| Hallazgo | Gravedad | Corrección |
|---|---|---|
| M5: `anular` no estaba definido sobre una entrada que ya existía, ni con escrituras paralelas | Major | `en_curso` por entrada; `anular` no toca `final`; la entrada solo se quita si nadie confirmó; al deshacer, una escritura en curso cuenta como conflicto (§2.1). Tres pruebas nuevas. |
| m-a: qué comando acepta `/pruebas aceptar` | Minor | El leído al arrancar, sin releer. Prueba. |
| m-b: alcance de la aceptación | Minor | Documentado en §2.4 y §2.7. |
| m-c: `ejecutada` no se podía derivar de `_ejecutar` | Minor | `_Ejecutada` con `salida` en bruto; `codigo` estructurado. |
| m-d: errores de E/S al restaurar | Minor | Se captura cada archivo y se sigue. Prueba. |
| m-e: `normcase` no se podía probar en Linux | Minor | `normcase` inyectable. |
| m-f: modo `solo_lectura` | Minor | Aviso claro. Prueba. |
| Nits | Nit | `dir_datos()`, `normcase` en la clave del JSON, la carrera entre procesos documentada y `codigo` estructurado en lugar de prefijos. |

### 6.2 Ronda 3 (APTA)

Sin Blocker ni Major. Se corrigieron estos Minor y Nit:

| Hallazgo | Corrección |
|---|---|
| 1: entrada huérfana cuando anula una marca con `creada=False` | Se quita con `en_curso == 0` y `final is None`, sea cual sea la marca. Prueba. |
| 2: un `confirmar` sobre un turno ya sacado de la pila | `/deshacer` no actúa si hay marcas vivas, y esos turnos no se descartan. Pruebas. |
| 3: qué cuenta como cambio con marcas vivas | Solo `final is not None`. |
| Nits | Motivos de conflicto unificados, frase sobre la carrera matizada, `normcase` inyectado en el paso 1 y `dir_datos` sale de `panzuda.sesiones`. |

## 7. Revisión Goldfish de la diff (APTA)

Sin Blocker ni Major. Correcciones:

| Hallazgo | Corrección |
|---|---|
| Minor 1: un turno posterior con una escritura huérfana podía pisar lo deshecho | `/deshacer` no actúa si cualquier turno de la pila tiene marcas vivas. Prueba. |
| Minor 2: el comando de pruebas iba sin redactar al modelo | Se redacta en el prompt de sistema y en el mensaje de fallo. Prueba. |
| Minor 3: comando camuflado con espacios | Se rechazan tres o más espacios seguidos. Prueba. |
| Minor 4: faltaba la prueba de `-p` | `no_interactivo` no anuncia un comando propuesto. Prueba. |
| Minor 5: la prueba de Ctrl+C discriminaba poco | Ahora exige «Pruebas canceladas». |
| Nits | Se aceptan: `pruebas_timeout` es un gancho para las pruebas, `/diff` solo lee dentro de la raíz con salida redactada, el JSON corrupto falla cerrado. |
