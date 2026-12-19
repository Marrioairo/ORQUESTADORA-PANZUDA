# F5.5: agentes externos por CLI y herramientas CLI declarativas

- **Fecha:** 2026-12-17
- **Rama:** `claude/f55-cli-externos`, sobre `claude/f5-subagentes`
- **Versión objetivo:** 0.8.0
- **Estado:** revisión 3. Incorpora las rondas 1 y 2 de la revisión Goldfish de la spec (§6 y §6.1).

## 1. Alcance

El usuario tiene agentes propios escritos en Go que se lanzan **por CLI**. Quiere que panzuda los use y que se puedan añadir herramientas de consola sin escribir código. Esta fase cubre dos cosas:

1. **Agentes externos como roles de `delegar`.** Un rol `[agentes.<nombre>]` con `externo = [...]` no consulta ningún modelo: ejecuta ese programa. El brief le llega por stdin o como argumento, y su **stdout** es el informe que vuelve al principal.
2. **Herramientas CLI declarativas.** `[herramientas_cli.<nombre>]` declara un programa con argumentos con plantilla y parámetros tipados con lista blanca. El modelo la llama como a cualquier otra herramienta.

**Fuera de alcance:**

- Cliente MCP y Burp vía MCP: F5.6.
- Alcance obligatorio de las pruebas de seguridad (`alcance.toml`): F8.
- Herramientas o agentes definidos por el proyecto. Solo cuenta la config del usuario (F5 §1.2). El proyecto solo puede restringir, con `denegar`.

## 2. Diseño

### 2.1 Ejecutor de procesos común (refactor)

El núcleo de `_ejecutar_comando` pasa a ser una función en `herramientas/ejecucion.py`:

```python
async def ejecutar_proceso(argv, ctx, timeout_s, *, entrada: bytes | None = None,
                           separar_stderr: bool = False, entorno_extra: dict[str, str] | None = None
                           ) -> ResultadoProceso  # (codigo | None, salida: str, errores: str, agotado: bool)
```

**Lo que conserva de hoy:**

- Entorno filtrado con `entorno_filtrado` y `cwd` en la raíz confinada.
- Grupo o sesión de procesos nuevos, y muerte del árbol de procesos ante un timeout o un Ctrl+C.
- Salida recortada en cabeza y cola.
- No limita el timeout a `TIMEOUT_MAX`; cada llamador aplica su propio tope.

**Lo nuevo:**

- **`entrada`.** Se escribe en stdin desde una **tarea concurrente** con el lector, para que no se bloquee si el programa escribe antes de leer. Después se cierra stdin. Se suprimen `BrokenPipeError` y `ConnectionResetError` (un programa que sale sin leer stdin) y la tarea se cancela en el `finally`, igual que el lector. Sin `entrada`, stdin es `DEVNULL`.
- **`separar_stderr`.** stdout y stderr se leen por separado, cada uno con su propio recorte. Si es `False`, van juntos, como hoy.
- **`entorno_extra`.** Variables que se añaden **después** del filtrado (§2.5).
- **Errores claros en lugar de "Error interno":** el `ValueError` de un argumento con `\0` y el `OSError` de una línea de órdenes demasiado larga (E2BIG o el error de Windows) se convierten en `ErrorHerramienta`.

`ejecutar_comando` sigue usando `argumentos_shell(comando)` y sus pruebas siguen verdes sin tocarlas (QA-02). Las herramientas CLI y los agentes externos lo llaman con un argv **sin shell**, ya resuelto (§2.2).

### 2.2 Resolución del programa (`argv[0]`)

**Qué se admite en la config** (si no, `ErrorConfig`):

- `argv[0]` es un **nombre sin separadores** (`nmap`) o una **ruta absoluta** (`C:/agentes/recon.exe`). Las rutas relativas (`./x`, `bin/x`) no se admiten.
- Sin marcadores en `argv[0]`.

**Resolución propia en tiempo de ejecución**, que no usa `shutil.which`, porque en Windows busca en el directorio actual:

- Ruta absoluta: se usa tal cual si existe y es un archivo.
- Nombre: se recorren solo las entradas **absolutas** del `PATH` del entorno filtrado. Las entradas vacías, `.` y las relativas se ignoran. En Windows se prueban las extensiones `.exe` y `.com`, y se ignora `PATHEXT`.
- **Se rechaza el programa resuelto si está dentro de la raíz confinada.** El modelo puede escribir ahí, así que un `nmap.exe` plantado en el proyecto no se ejecuta nunca. También se rechaza si la ruta absoluta de la config apunta dentro del proyecto.
- **Windows: `.bat` y `.cmd` nunca.** `CreateProcess` los lanza a través de `cmd.exe`, que reinterpreta `& | < > ^ %` aunque no haya shell. Una ruta absoluta con esas extensiones da `ErrorConfig`. La resolución por nombre no las encuentra porque solo busca `.exe` y `.com`. Para un script hay que declarar el intérprete: `["C:/Python311/python.exe", "C:/agentes/x.py"]`.
- Se ejecuta **la ruta absoluta resuelta**. Si no se encuentra, da `ErrorHerramienta("no se encontró el programa '<nombre>' en el PATH (solo directorios absolutos, fuera del proyecto)")`.

### 2.3 Plantillas de argumentos

- Un marcador es `{nombre}` con `nombre` = `[a-z_][a-z0-9_]*`. Las llaves literales se escriben `{{` y `}}`. Cualquier otra llave (`{0}`, `{x!r}`, `{x:>5}`, `{a.b}`, una llave suelta) da `ErrorConfig`.
- Se implementa con un analizador propio, **no con `str.format`**.
- El valor se sustituye **dentro de su elemento**: nunca crea elementos nuevos ni se vuelve a expandir.
- Una sola función, `construir_argv(args)`, aplica los valores por defecto y la normalización (los enteros con `int()`, así que `1.0` queda `1`). Esa misma función alimenta `comando`, `vista_previa` y `ejecutar`, de modo que se ejecuta exactamente lo que se aprobó.

### 2.4 Herramientas CLI declarativas

```toml
[herramientas_cli.escaneo_puertos]
descripcion = "Escanea los puertos de un host autorizado con nmap"
comando = ["nmap", "-sV", "--top-ports", "{puertos}", "{objetivo}"]
timeout_s = 300

[herramientas_cli.escaneo_puertos.parametros.objetivo]
descripcion = "Host o IP"
patron = "[A-Za-z0-9.:-]+"

[herramientas_cli.escaneo_puertos.parametros.puertos]
tipo = "entero"
minimo = 1
maximo = 1000
defecto = 100
```

**Nombre de la herramienta**

- Debe cumplir `^[a-z][a-z0-9_]{0,39}$`.
- No puede coincidir con una herramienta integrada (`leer_archivo`, `listar`, `buscar`, `editar`, `escribir_archivo`, `ejecutar_comando`, `delegar`) ni con `agente_externo`.
- Tampoco puede coincidir con una **categoría** (`lectura`, `escritura`, `ejecucion`), porque las reglas casan por nombre o por categoría.

**Claves de la herramienta**

| Clave | Uso |
|---|---|
| `descripcion` | Obligatoria. |
| `comando` | Obligatoria. Lista no vacía. |
| `timeout_s` | Entre 1 y 3600; 120 por defecto. |
| `parametros` | Tabla de parámetros. |
| `entorno_pasar` | Variables que se pasan al programa (§2.5). |

**Claves de cada parámetro**

| Clave | Uso |
|---|---|
| `descripcion` | Descripción del parámetro. |
| `tipo` | `"texto"` (por defecto) o `"entero"`. |
| `patron` | Obligatorio en los de texto. Se compara con `fullmatch` y se compila al cargar. |
| `minimo`, `maximo` | Límites de los enteros. |
| `defecto` | Valor por defecto. Se valida al cargar como si lo enviara el modelo. |
| `guion` | Booleano, `false` por defecto. Si es `false`, un valor de texto que empieza por `-` se rechaza para evitar la inyección de opciones. A los enteros no se les aplica: el rango manda. |

**Validación al cargar**

- Una clave desconocida da `ErrorConfig`.
- Todo marcador de `comando` debe ser un parámetro declarado, y todo parámetro debe usarse.

**Validación de llamadas**

- `validar` (`herramientas/esquema.py`) admite ahora la palabra clave `pattern`, con `re.fullmatch`. Así, un valor que no cumple el patrón se rechaza **antes** de la política: ni se pregunta ni se recuerda con `t`.
- `construir_argv` vuelve a comprobar el patrón y la regla del guion como defensa.

**Categoría y permisos**

- La categoría es `"ejecucion"`: pregunta en el modo `preguntar` y se deniega en `solo_lectura`.
- `comando(args)` devuelve `shlex.join(construir_argv(args))`, así que funcionan las reglas de comandos, la lista de denegados por defecto y `t`.
- Una regla de categoría `ejecucion(...)` también alcanza a estas herramientas (§3).
- `vista_previa` muestra `$ <argv unido>`. Es una representación con comillas POSIX; en Windows la línea real la arma `list2cmdline`.

**Campo nuevo de `Herramienta`:** `origen: str = "integrada"` (`"cli"` en las herramientas CLI). `/tools` muestra `(ejecucion, cli)`.

**Sujetos de las reglas**

- `sujetos_validos(extra)` y `parsear_regla(texto, extra)` reciben los nombres de las herramientas CLI.
- En `cargar`, `herramientas_cli` se valida **antes** que `permitir` y `denegar`.
- `cargar_reglas_proyecto(raiz, extra)` y la construcción de `Estado` pasan los mismos nombres extra.
- Una regla del proyecto sobre una herramienta no declarada se descarta con un aviso, como hoy.

**Integración**

- `Estado` añade las herramientas a `self.registro` y a `registro_base`: el `trabajador` las recibe y el `revisor` no.
- Resultado: `Código de salida: N.` seguido de la salida (stdout y stderr juntos), redactado y truncado.

### 2.5 Variables de entorno que se pasan (`entorno_pasar`)

- Los agentes en Go pueden necesitar su propia clave, por ejemplo para su LLM. `entorno_pasar = ["RECON_API_KEY"]`, en un rol externo o en una herramienta CLI, son **nombres exactos** (sin comodines).
- Esas variables se copian del entorno de panzuda al del programa **después** del filtrado. Si no existen, se ignoran.
- Si un nombre está en `Config.variables_protegidas()` (las claves y URLs de los perfiles de panzuda), da `ErrorConfig`: un agente externo no recibe las claves de panzuda.
- Los valores pasados se registran en el `Redactor`, de modo que no salen en las sesiones ni en la consola.
- Así la clave no tiene que ir en `externo = [..., "--key", "sk-…"]`. El README lo desaconseja de forma explícita.

### 2.6 Agentes externos (roles con `externo`)

```toml
[agentes.recon]
descripcion = "Agente de reconocimiento en Go"
externo = ["C:/agentes/recon.exe", "--modo", "informe"]
entrada = "stdin"          # o "argumento": el brief sustituye {brief}
timeout_s = 900
entorno_pasar = ["RECON_API_KEY"]
```

#### Configuración

- **Claves admitidas:** `descripcion` (obligatoria), `externo` (obligatoria), `entrada` (`"stdin"` por defecto o `"argumento"`), `timeout_s` (1–3600, por defecto 600) y `entorno_pasar`.
- **Claves que dan `ErrorConfig`:** `prompt`, `modelo`, `herramientas`, `max_pasos` y `respaldo`.
- **Roles predefinidos:** no se les puede poner `externo`.
- **`prompt`:** la regla de que un rol nuevo necesita `prompt` se exceptúa para los externos.
- **Marcador `{brief}`:**
  - en el modo `argumento` debe aparecer exactamente una vez;
  - en el modo `stdin` no puede aparecer;
  - no se admite ningún otro marcador.
- **`Rol`** gana los campos `externo: tuple[str, ...] | None`, `entrada`, `timeout_s` y `entorno_pasar`.

#### Herramienta sintética `agente_externo`

Es el sujeto de las reglas y de la confirmación. `Delegador.herramienta_externa(rol)` construye una `Herramienta` con:

- nombre `agente_externo` y categoría `"ejecucion"`;
- `objetivo` = nombre del rol;
- `comando` = `shlex.join(argv)`, con el brief sustituido por el texto literal `<brief>` en el modo `argumento`. Así el contenido del brief no dispara la lista de denegados ni cambia la clave de `t`;
- `vista_previa` = `$ <comando>` más `brief (stdin|argumento): <primeros 500 caracteres>`, en los dos modos, para que el usuario vea qué recibe el programa.

`agente_externo` es un sujeto válido de las reglas.

#### Reglas por nombre con objetivo

Es un cambio en `permisos.py`. Si la regla nombra la herramienta (no su categoría) y la herramienta tiene objetivo (`delegar`, `agente_externo`), el patrón se compara **con el objetivo**, con o sin comando:

- `denegar = ["agente_externo(recon)"]` deniega ese agente.
- `permitir = ["agente_externo(recon)"]` lo autopermite: es una decisión explícita del usuario.

Las reglas de categoría `ejecucion(...)` se siguen comparando con el comando.

`delegar(<rol>)` en `denegar` bloquea también a los agentes externos. Lo hace la evaluación de la propia `delegar`, antes de llegar al `Delegador`.

#### Opción `t` y vista previa reales

- `Estado.preparar(nombre, args)`: si `nombre == "agente_externo"`, pide la herramienta a `delegador.herramienta_externa(args["rol"])`, de modo que la vista previa y `t` funcionan con `confirmador_de_consola`.
- La clave de `t` es `("agente_externo", comando con <brief>)`: **`t` permite ese programa con cualquier brief durante la sesión**. Se documenta.
- El confirmador recibe `("agente_externo", {"rol": ..., "brief": ...}, "[rol] " + motivo)`.

#### Ejecución

`Delegador` sigue un camino propio para los roles externos.

1. **`_preparar`**, que es síncrono y va antes del semáforo:
   - **No** resuelve modelo, perfil ni proveedor. El argumento `modelo` da `ErrorHerramienta`.
   - Construye el argv y resuelve el programa (§2.2).
   - Si el modo es `solo_lectura`, da `ErrorHerramienta`.
2. **`_correr_externo`**, dentro del semáforo:
   1. Evalúa la política sobre la herramienta sintética:
      - `DENEGAR` da `ErrorHerramienta("Denegado: …")`.
      - `PREGUNTAR` usa `_confirmador(rol)`, que es el serializado de F5 con su lock y `_cancelando`. Sin confirmador, se deniega. Si el usuario dice que no, da `ErrorHerramienta`.
   2. Emite `InicioSubagente`.
   3. Llama a `ejecutar_proceso(argv, ctx, timeout_s, entrada=…, separar_stderr=True, entorno_extra=…)`.
   4. En un `finally`, emite `FinSubagente(uso=None)` y después llama a `_esperar_pregunta`.
3. **Resultado:**
   - **Código 0:** `"[<rol> · externo] " + stdout`.
   - **Código distinto de 0 o tiempo agotado:** `ErrorHerramienta`, con el código o el tiempo agotado, el stdout y el stderr (recortados).
   - **Ctrl+C:** mata el árbol de procesos y la cancelación se propaga.
4. **Uso de tokens:** no se registra. `/agentes` muestra `externo: <argv[0]>` y `delegar` describe esos roles como "externo".
5. **Modo `argumento`:**
   - El brief no se somete a la regla del guion: va en un único elemento y no hay shell.
   - Si tiene más de 30 000 caracteres, da `ErrorHerramienta` y se recomienda `stdin`, por el límite de Windows.
   - Un `\0` da `ErrorHerramienta`.

## 3. Seguridad

- **Sin shell:** argv directo y valores dentro de su elemento. En Windows nunca se ejecutan `.bat` ni `.cmd` (§2.2).
- **Programa:** se resuelve solo desde directorios absolutos del PATH y nunca dentro del proyecto. El modelo no puede plantar un ejecutable que lo sustituya.
- **Parámetros:** la lista blanca (`patron`) es obligatoria, se valida antes de la política y se rechazan los valores que empiezan por `-`.
- **Permisos:** la categoría es siempre `ejecucion`. No se ejecuta en `solo_lectura`. Las reglas `ejecucion(...)` de categoría ya existentes en tu config también aplican a estas herramientas y a los agentes externos.
- **Entorno:** el programa no recibe las claves de panzuda. Solo recibe las variables de `entorno_pasar`, que no pueden ser las protegidas y se redactan.
- **Origen:** solo la config del usuario. El proyecto solo puede denegar.
- **Uso legítimo:** declarar `nmap` no autoriza a escanear cualquier objetivo. Hasta F8, el README advierte que su uso es responsabilidad del usuario y solo contra sistemas autorizados. El modo `preguntar` muestra cada comando antes de ejecutarlo.

## 4. Pruebas (TDD) en `tests/test_f55_cli.py`

Los programas de prueba son scripts de Python ejecutados con el intérprete por ruta absoluta (`sys.executable`). No hay red.

**Ejecutor**

1. Las pruebas existentes de `ejecutar_comando` pasan sin cambios.
2. `ejecutar_proceso`:
   - `entrada` llega por stdin; sin `entrada`, el programa ve EOF;
   - **1 MB de entrada** con un programa que escribe antes de leer no se bloquea;
   - un programa que sale sin leer stdin no produce "Error interno";
   - `separar_stderr` separa los dos flujos;
   - `entorno_extra` llega;
   - `\0` en el argv y E2BIG dan errores claros.

**Resolución del programa**

3. Un nombre se resuelve en un directorio absoluto del PATH.
4. Un ejecutable falso con el mismo nombre en la raíz del proyecto, o en una entrada del PATH vacía, relativa o `.`, **no** se ejecuta.
5. Un programa resuelto dentro de la raíz da error.
6. Una ruta absoluta dentro del proyecto da error.
7. Una ruta relativa en la config da `ErrorConfig`.
8. Windows simulado (función pura): `.bat` y `.cmd` se rechazan y no se buscan.

**Plantillas**

9. La sustitución ocurre dentro de su elemento.
10. `{{` y `}}` se tratan como llaves literales.
11. Las llaves inválidas dan `ErrorConfig`.
12. `;`, comillas y `$(…)` llegan literales al programa.
13. Un valor que empieza por `-` se rechaza, salvo con `guion`.
14. El entero `1.0` se convierte en `1`.

**Herramientas CLI**

15. El esquema tiene `pattern`, `minimum` y `required`, y la ejecución recibe el argv correcto.
16. Un valor que no cumple el `patron` se rechaza **sin preguntar**.
17. Se aplica `defecto`.
18. Un `defecto` inválido da `ErrorConfig`.
19. Política:
    - en `preguntar` se confirma con `$ argv` a través de `Estado.preparar` y la vista previa real;
    - en `solo_lectura` no se ofrece;
    - `denegar = ["escaneo_puertos(*)"]` la deniega, también desde `.panzuda/permisos.toml`;
    - `permitir = ["ejecucion(nmap *)"]` permite un comando con un valor entrecomillado;
    - `t` permite exactamente ese comando.
20. El `trabajador` recibe la herramienta y el `revisor` no.
21. El entorno no contiene las claves de los perfiles y sí las de `entorno_pasar`.
22. Un nombre protegido en `entorno_pasar` da `ErrorConfig`.
23. Un tiempo agotado mata el proceso.

**Agentes externos**

24. En modo `stdin`, el agente recibe el brief y su **stdout** vuelve como informe con `[rol · externo]`; el stderr no entra en el informe.
25. En modo `argumento`, el brief llega en un solo argumento, aunque lleve espacios y `;`.
26. Un brief con `rm -rf /` en modo `argumento` **no** activa la denegación por defecto.
27. Un código distinto de 0 se informa con stderr y el turno continúa.
28. En `preguntar`:
    - la confirmación recorre `Estado.preparar` y `confirmador_de_consola` reales, y muestra el argv y el brief;
    - si se deniega, no se ejecuta;
    - `t` permite el mismo agente con otro brief.
29. Reglas:
    - `agente_externo(recon)` en `denegar` lo bloquea;
    - en `permitir` lo autopermite;
    - `delegar(recon)` en `denegar` lo bloquea.
30. En `solo_lectura`, `delegar` no se ofrece y una llamada directa al `Delegador` se deniega.
31. Ctrl+C mata el proceso y repara el historial.
32. Un agente externo y uno con modelo van en paralelo en el mismo paso, y sus confirmaciones se serializan.
33. Un Ctrl+C en una confirmación cancela la del hermano (`_cancelando`).
34. Tiempo agotado, `entorno_pasar` y entorno sin claves también para los agentes externos.
35. El argumento `modelo` con un rol externo da error.
36. Un rol externo funciona sin modelo activo válido.

**Config y regresión**

37. `[herramientas_cli]` y los roles externos, en sus casos válidos e inválidos:
    - claves desconocidas;
    - nombres reservados, incluidos los de categoría;
    - falta de `patron`;
    - marcadores no declarados o sin usar;
    - marcador en `argv[0]`;
    - patrón inválido;
    - rol externo con `prompt` o `modelo`;
    - `externo` en un rol predefinido;
    - `{brief}` ausente o sobrante;
    - una regla de usuario sobre una herramienta CLI;
    - `.bat` en una ruta absoluta.
38. `/tools` muestra `(ejecucion, cli)` y `/agentes` muestra `externo`.
39. Todas las pruebas existentes pasan sin cambios.

**e2e:** un "agente en Go" simulado con un script de Python lanzado por un intérprete con ruta absoluta (no hay toolchain de Go aquí), más una herramienta CLI. El principal, con un servidor falso, delega en el agente y usa la herramienta. Debe terminar con EXIT 0.

## 5. Criterios de aceptación

- Un agente externo por CLI se configura solo con TOML, se delega en él y su informe vuelve al principal (pruebas 24 y 25, y e2e).
- Una herramienta CLI declarativa funciona sin shell, con lista blanca y con permisos (pruebas 12, 15, 16 y 19).
- Ningún ejecutable plantado en el proyecto se ejecuta (pruebas 4–6).
- `pytest` pasa en 3.11 y 3.13, y `ruff` no da avisos.
- Las revisiones Goldfish de la spec y de la diff no dejan ningún Blocker ni Major abierto.
- README, CHANGELOG 0.8.0 y `config.ejemplo.toml` están actualizados.

## 6. Revisión Goldfish de la spec (ronda 1)

| Id | Severidad | Hallazgo | Resolución |
|---|---|---|---|
| B1 | Blocker | `shutil.which` usa el directorio actual o un PATH relativo, así que un ejecutable plantado sustituye al real | §2.2: resolución propia que solo usa directorios absolutos y nunca la raíz; `argv[0]` es un nombre o una ruta absoluta; pruebas 3–7 |
| B2 | Blocker | Los `.bat`/`.cmd` de Windows reinterpretan metacaracteres | §2.2: nunca `.bat`/`.cmd`, solo `.exe`/`.com`; prueba 8 |
| M1 | Major | La herramienta sintética no tenía vista previa ni `t`, y era falso que `delegar(<rol>)` funcionara por su objetivo | §2.6: `agente_externo` con `Estado.preparar` y reglas por nombre que comparan con el objetivo; pruebas 28 y 29 |
| M2 | Major | La escritura en stdin podía bloquearse o romperse | §2.1: escritor concurrente que suprime BrokenPipe; prueba 2 |
| M3 | Major | Los agentes externos se quedaban sin sus credenciales | §2.5: `entorno_pasar` con nombres exactos, que no pueden ser los protegidos y se redactan; pruebas 21, 22 y 34 |
| M4 | Major | El brief entraba en el comando que evalúa la política | §2.6: `<brief>` en el comando y el brief visible en la vista previa; pruebas 26 y 28 |
| m1 | Minor | Orden de validación y sujetos extra | §2.4 |
| m2 | Minor | Faltaban los nombres de categoría entre los reservados | §2.4 |
| m3 | Minor | `pattern` se comprobaba después de la política | `validar` con `pattern` y `construir_argv` único; prueba 16 |
| m4 | Minor | Entero `1.0` | Normalización; prueba 14 |
| m5 | Minor | `defecto` sin validar | Se valida al cargar; prueba 18 |
| m6 | Minor | Gramática de los marcadores | §2.3, con un analizador propio; prueba 11 |
| m7 | Minor | stdout y stderr | `separar_stderr` en los agentes; prueba 24 |
| m8 | Minor | El camino externo en el `Delegador` no estaba especificado | §2.6, Ejecución; pruebas 35 y 36 |
| m9 | Minor | `\0` y E2BIG | §2.1 y §2.6; prueba 2 |
| m10 | Minor | Alcance de `ejecucion(...)` | Documentado en §2.4 y §3 |
| Nits | Nit | Tope del timeout, comillas de la vista previa, origen y descripción de `delegar` | §2.1, §2.4 y §2.6 |

## 6.1 Revisión Goldfish de la spec (ronda 2)

Veredicto: B1, B2 y M1–M4 quedan resueltos y no hay Blocker ni Major nuevos. Los Minor y los Nits se incorporan así y **prevalecen sobre el texto anterior de §2** donde difieran.

| Id | Hallazgo | Resolución |
|---|---|---|
| m-A | `_permitido` sale con `False` si `not es_comando_simple(comando)`, así que `permitir agente_externo(recon)` nunca casaría en modo `argumento` (`<brief>`) ni con rutas con `\` | Las reglas **por nombre con objetivo** se evalúan **antes** de `es_comando_simple`; ese filtro solo afecta a las reglas que se comparan con el comando. Una regla de categoría `permitir ejecucion(...)` nunca autopermite un agente en modo `argumento` (por `<>`): es intencionado. La prueba 29 cubre `stdin` y `argumento` |
| m-B | La regla nueva no debe romper F5 n1 (`lectura(*)` bloquea `delegar`) | La rama por nombre con objetivo **se añade**. Se mantiene la comparación de categoría con el objetivo cuando `comando is None`. Prueba de regresión |
| m-C | Semántica de «dentro de la raíz» | Se compara la ruta **real** (`resolve()`, con enlaces) con `Confinamiento.contiene` (casefold en Windows). Una entrada del PATH dentro de la raíz se **salta** y la búsqueda sigue. Si una ruta absoluta declarada queda dentro, se da un error que explica que está dentro del directorio de trabajo (si panzuda arranca en `~`, los programas de `~/go/bin` quedan dentro: se documenta). Pruebas: enlace simbólico y entrada saltada |
| m-D | Momento de la resolución | Las reglas y la clave de `t` usan el `argv[0]` **declarado** (así `ejecucion(nmap *)` casa). La vista previa muestra además la ruta resuelta. Agentes externos: se resuelve una vez en `_preparar`, y esa ruta es la que se muestra y la que se ejecuta. Herramientas CLI: se resuelve en la vista previa y otra vez al ejecutar; las dos resoluciones excluyen la raíz, así que solo podría cambiar si alguien escribe fuera del proyecto entre ambas |
| m-E | Normalización de Win32 (`x.bat.`, `x.cmd `, `.exe` implícito) | En Windows, **lista blanca**: una ruta absoluta debe terminar en `.exe` o `.com`. Se rechaza cualquier nombre con punto o espacio final o con `:` fuera de la unidad. `.bat` y `.cmd` se rechazan en todas las plataformas (config portable). Se documenta que declarar `cmd.exe`, `powershell.exe` o `bash` como `argv[0]` reintroduce el shell, y entonces la única defensa es el `patron` |
| m-F | `entorno_pasar` comparado con mayúsculas | Se compara con `casefold` frente a `variables_protegidas()` y frente a los patrones de exclusión no aplica (pasar es explícito). Prueba 22 con minúsculas |
| m-G | Cuándo se registran en el `Redactor` | Al construir `Estado`, como las claves de los perfiles |
| m-H | `_esperar_pregunta` en el `finally` | `FinSubagente` se emite en el `finally`. `_esperar_pregunta` solo se llama en el camino normal, como en F5 |
| m-I | `pattern` en el esquema del modelo | Se envía `^(?:<patron>)$`, que en JSON Schema equivale a `fullmatch`. El harness usa `re.fullmatch`. Se documenta que el `patron` debe usar sintaxis común a ECMA y Python (clases, cuantificadores, alternativas) |
| Nits | | Un nombre que ya acaba en `.exe` o `.com` se prueba tal cual. Una regla por nombre de una herramienta CLI se compara con el comando completo (documentado en §2.4). El brief va en UTF-8. Salida vacía: `(sin salida)`. Si el usuario deniega un agente externo, el `ErrorHerramienta` incluye su motivo |

Pruebas añadidas por esta ronda: 29 en los dos modos y con `\`; regresión F5 n1; enlace simbólico; entrada del PATH saltada; Windows `x.bat.`, `x.cmd ` y ruta sin extensión; `entorno_pasar` en minúsculas; Ctrl+C con la confirmación de un hermano abierta.

## 6.2 Revisión Goldfish de la diff

Veredicto: sin Blocker ni Major. Resoluciones:

| Id | Hallazgo | Resolución |
|---|---|---|
| m1 | Un valor con guion inicial llegaba a la confirmación con el comando plantilla | Sin `guion`, el esquema envía `^(?!-)(?:<patron>)$`: `validar` lo rechaza antes de la política. Prueba en modo `preguntar` sin preguntas (verificada por mutación) |
| m2 | La ruta mostrada en la confirmación de un agente externo se resolvía otra vez | Mientras la llamada está en curso, `herramienta_externa` devuelve la herramienta ya preparada, con la ruta que se ejecuta. Prueba (verificada por mutación). Herramientas CLI: TOCTOU aceptado y comentado (las dos resoluciones excluyen el proyecto) |
| m3 | Las denegaciones del camino externo podían pintarse sobre la pregunta de un hermano | `_esperar_pregunta` antes de devolver la denegación |
| m4 | Las pruebas de `entorno_pasar` no comprobaban que el valor llegaba, ni la exclusión por `variables_protegidas()` | El programa imprime las tres variables y la prueba exige `VARS None None <REDACTADO>`, con un perfil cuyo `clave_env` no casa con ningún patrón por defecto |
| m5 | `CancelledError` suprimido en el `finally` del ejecutor | Ya no se suprime |
| m6 | La prueba no comprobaba la serialización de las confirmaciones | Prueba nueva con un detector de solapamiento y dos agentes externos |
| m7 | `ejecutar_comando` lanza `powershell.exe` por nombre en Windows (anterior a F5.5) | Fuera de alcance: tarea aparte |
| Nits | `C:x.exe` y rutas UNC; mensaje cuando se salta un programa del proyecto; `cwd` inexistente; la vista previa ignoraba su argumento | Se rechazan `:` en nombres desnudos y las rutas UNC; el error explica qué entrada se saltó y por qué; el mensaje menciona el directorio de trabajo; la vista previa usa el brief de sus argumentos |

## 6.3 Decodificación de la salida (CI de Windows)

**Causa.** En la CI de Windows, `test_agente_externo_que_falla` recibía `rompi\ufffd`: el Python hijo escribe su stderr en cp1252 (codificación local) y panzuda decodificaba siempre en UTF-8.

**Diseño.** `decodificar(datos, alternativa, cortado_inicio, cortado_fin)` en `ejecucion.py`:
1. Si los bytes son UTF-8 válido, se decodifican en UTF-8. Se tolera un carácter cortado solo en el borde donde `_Salida` recortó la salida: el final de la cabeza y el principio de la cola. Sin recorte no hay tolerancia.
2. Si no son UTF-8 válido pero contienen algún carácter UTF-8 multibyte válido, se trata como UTF-8 con bytes sueltos: se reemplazan solo esos bytes (`errors="replace"`), sin convertir todo el texto en mojibake.
3. En otro caso se usa la codificación local, `locale.getpreferredencoding(False)`. Si falla, UTF-8 con `errors="replace"`.

**Límites aceptados.**
- En Windows, la codificación local es la página ANSI (cp1252). Las herramientas nativas de consola que escriben en la página OEM (cp850/cp437) pueden salir con mojibake donde antes salía `\ufffd`. `ejecutar_comando` no se ve afectado, porque PowerShell fuerza UTF-8. Afecta a las herramientas CLI y a los agentes externos lanzados directamente. No se fuerza `PYTHONIOENCODING` en el entorno del hijo, para no alterar el programa del usuario.
- En Linux el locale es UTF-8 (incluso con `LC_ALL=C` desde Python 3.7), así que el comportamiento no cambia.

**Pruebas.** `test_salida_no_utf8_usa_la_codificacion_local`, `test_salida_utf8_no_cambia_y_los_bordes_cortados_no_activan_la_alternativa`, `test_texto_cp1252_sin_bordes_cortados_no_se_toma_por_utf8`, `test_salida_utf8_con_un_byte_invalido_no_se_convierte_en_mojibake` y `test_salida_recortada_usa_la_codificacion_local`. Esta última simula cp1252 con `monkeypatch` sobre `_Salida`, y se verificó por mutación quitando los indicadores de borde.

**Goldfish de la diff.** Veredicto: aprobado con cambios menores, sin Blocker ni Major. Resueltos:
- Minor 1: bordes tolerados solo donde hubo recorte.
- Minor 2: la salida mixta no se convierte en mojibake.
- Minor 3: specs actualizadas.
- Nit 1: ANSI frente a OEM, documentado arriba.
- Nit 2: prueba de integración de `_Salida`.
