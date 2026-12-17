# Programas del sistema por ruta absoluta

- **Fecha:** 2026-12-17
- **Rama:** `claude/programas-ruta-absoluta`, sobre `claude/f55-cli-externos`
- **Versión objetivo:** 0.8.1
- **Origen:** hallazgo m7 de la revisión Goldfish de la diff de F5.5 (§6.2 de `2026-12-17-f55-cli-externos.md`).
- **Estado:** revisión 2. Incorpora la revisión Goldfish de la spec (§5).

## 1. Problema

El modelo puede escribir en la raíz del proyecto, y panzuda suele arrancar con esa raíz como directorio actual (`Confinamiento(raiz or Path.cwd())`, `repl.py`). Cualquier programa que panzuda lance **por nombre** puede acabar ejecutando un archivo plantado ahí:

- **En Windows**, `CreateProcess` busca un nombre sin ruta en el directorio actual antes que en el `PATH`, y `shutil.which` también mira primero el directorio actual.
- **En POSIX**, `shutil.which` interpreta una entrada vacía, `.` o relativa del `PATH` como relativa al directorio actual. Por ejemplo, un `PATH` que termina en `:` incluye el directorio actual.

F5.5 cerró este vector para las herramientas CLI y los agentes externos con `resolver_programa`. Quedan cinco sitios:

| # | Sitio | Programa | Plataforma afectada | Gravedad |
|---|---|---|---|---|
| 1 | `buscar` (`lectura.py`) | `rg` con `shutil.which` | Windows siempre; POSIX con `PATH` relativo | **La más grave:** `buscar` es de lectura y se ejecuta sin confirmación, incluso en `solo_lectura` |
| 2 | `ejecutar_comando` (`ejecucion.py`) | `powershell.exe` | Windows | Confirmada en `preguntar`, pero el usuario aprueba el comando, no el binario |
| 3 | `ejecutar_comando` | `bash` con `shutil.which` | POSIX con `PATH` relativo | Igual que la 2 |
| 4 | `matar_arbol` y `detener_arrancados` | `taskkill` | Windows | Se ejecuta sin confirmación al cancelar, al agotar el tiempo o al salir |
| 5 | `/proveedor arrancar` (`repl.py`) | `arranque[0]` del perfil | Windows; POSIX con ruta relativa o `PATH` con entradas vacías o relativas | Baja: lo lanza el usuario |

## 2. Diseño

### 2.1 Herramientas del sistema de Windows

Nueva función `ruta_sistema(*partes, entorno=None) -> str` en `ejecucion.py`:

- Devuelve `%SystemRoot%\System32\<partes>`.
- Si `SystemRoot` falta o no es una ruta absoluta de Windows, usa `C:\Windows`.
- **No busca en el `PATH`:** `System32` es la ubicación canónica y su contenido no depende del proyecto.
- **No se compara con la raíz.** Si panzuda arranca en `C:\`, `System32` queda dentro de la raíz, pero escribir en `System32` exige permisos de administrador. Rechazarlo dejaría inservibles `ejecutar_comando` y `Ctrl+C`.

Usos:

- **PowerShell:** `ruta_sistema("WindowsPowerShell", "v1.0", "powershell.exe")`.
- **`taskkill`:** una sola función `argumentos_taskkill(pid)` que devuelve `[ruta_sistema("taskkill.exe"), "/T", "/F", "/PID", str(pid)]`. La usan `matar_arbol` y `detener_arrancados`.

### 2.2 Shell de `ejecutar_comando`

- `argumentos_shell(comando, windows)` sigue igual: es la forma lógica del comando. En POSIX su primer elemento pasa a ser `"bash"`, y `test_argumentos_shell` solo comprueba `[1:]`.
- Nueva función `ruta_shell(raiz, windows, entorno=None) -> str`:
  - **Windows:** devuelve `ruta_sistema(...powershell.exe)`.
  - **POSIX:** usa `resolver_programa("bash", path=PATH, raiz=raiz, windows=False)`, es decir, solo directorios absolutos y nunca dentro de la raíz.
    - Si no lo encuentra y `/bin/bash` existe, usa `/bin/bash`. Es una ubicación del sistema, así que tampoco se compara con la raíz, por la misma razón que §2.1.
    - Si tampoco existe, da `ErrorHerramienta("no se encontró bash …")`.
- `_ejecutar_comando` sustituye `argv[0]` por `ruta_shell(...)` antes de llamar a `ejecutar_proceso`.

### 2.3 `buscar`

Nueva función `_rg(ctx) -> str | None`:

- Si `shutil.which("rg")` es `None`, devuelve `None` (motor de Python). Así sigue funcionando el fixture `motor` de `tests/test_herramientas.py`, que fuerza el motor de Python sustituyendo `shutil.which`.
- Si no, devuelve `resolver_programa("rg", path=PATH, raiz=raíz)`, es decir, la ruta absoluta fuera del proyecto.
- Si `resolver_programa` falla (por ejemplo, porque el único `rg` está en el proyecto), devuelve `None` y se usa el motor de Python. **No falla:** `buscar` sigue funcionando.

`_buscar_rg` recibe esa ruta absoluta.

### 2.4 `/proveedor arrancar`

- Antes de `Popen`, se aplica `validar_programa(arranque[0])`. Si falla, da `ErrorConfig` con el mensaje (por ejemplo, para rutas relativas o `.bat`).
- Después se ejecuta `resolver_programa(arranque[0], path=PATH, raiz=raíz)`. Si falla, da `ErrorConfig("no se pudo arrancar '<perfil>': …")`.
- Se lanza la ruta resuelta.
- **Cambio para el usuario:** un `arranque` que use una ruta relativa, un `.bat` o un programa que solo exista dentro del proyecto deja de arrancar, con un mensaje que explica por qué. Se documenta en el CHANGELOG.

### 2.5 Fuera de alcance

- Los programas que el usuario o el modelo escriben dentro de un comando de `ejecutar_comando` (`git`, `npm`…). Los resuelve el propio shell y el usuario los confirma.
- `ollama`, que solo se usa por HTTP.

## 3. Pruebas (TDD), en `tests/test_programas_sistema.py`

1. **`ruta_sistema`:**
   - con `SystemRoot = "D:\Win"` devuelve `D:\Win\System32\WindowsPowerShell\v1.0\powershell.exe`;
   - sin `SystemRoot`, o con un valor relativo, usa `C:\Windows`.
2. **`argumentos_taskkill(123)`:** devuelve la ruta absoluta de `taskkill.exe` y `/T /F /PID 123`.
3. **`ruta_shell`:**
   - con `windows=True` devuelve la ruta de `System32`;
   - en POSIX, con un `bash` plantado en la raíz y `PATH = ":.:<raíz>:/usr/bin:/bin"`, devuelve el `bash` del sistema.
4. **e2e de `ejecutar_comando` (POSIX):**
   - se planta en la raíz un `bash` que crea un archivo testigo;
   - se fija `PATH` con entradas vacías y relativas y se hace `chdir` a la raíz;
   - `echo hola` devuelve `hola` y el testigo no existe.
   - En rojo antes del cambio.
5. **e2e de `buscar` (POSIX, con `rg` instalado):**
   - se planta en la raíz un `rg` que crea un testigo;
   - se usa el mismo `PATH` y el mismo `chdir`;
   - `buscar` encuentra la coincidencia y el testigo no existe.
   - En rojo antes del cambio.
6. **`buscar` sin `rg` fuera del proyecto:** si el único `rg` está en la raíz, se usa el motor de Python y el resultado es correcto.
7. **`/proveedor arrancar`:**
   - con un programa que solo existe en la raíz (y `PATH` con `""`), da error y no se ejecuta (testigo);
   - con una ruta relativa, da error;
   - la prueba existente con `sys.executable` sigue pasando.
8. **Regresión:** todas las pruebas existentes pasan sin cambios, incluidas `test_argumentos_shell` y el fixture `motor`.

## 4. Criterios de aceptación

- Ninguno de los cinco sitios ejecuta un programa del proyecto (pruebas 3–7).
- `pytest` pasa en 3.11 y 3.13, y `ruff check` y `ruff format --check` no dan avisos.
- Las revisiones Goldfish de la spec y de la diff no dejan ningún Blocker ni Major abierto.
- CHANGELOG 0.8.1 y versión actualizados.

## 5. Revisión Goldfish de la spec

Veredicto: sin Blocker ni Major. Los cambios siguientes **prevalecen sobre §2 y §3** donde difieran.

| Id | Hallazgo | Resolución |
|---|---|---|
| Minor 1 | Importación circular: `cli.py` importa `ejecucion.py` en el nivel del módulo | `ruta_shell` importa `resolver_programa` **dentro de la función** (importación diferida, comentada). `lectura.py` y `repl.py` lo importan desde `cli` |
| Minor 2 | Nada comprueba en Windows que las rutas de `System32` existan; un fallo de `taskkill` se suprime | Pruebas solo para Windows (la CI corre en `windows-latest`): `taskkill.exe` y `powershell.exe` existen en la ruta calculada, y un e2e que planta en la raíz un `powershell.exe` (copia de `whoami.exe`), hace `chdir` a la raíz y comprueba que `echo hola` devuelve `hola` |
| Minor 3 | `ruta_sistema` en POSIX con `os.path.join`; `SystemRoot` con mayúsculas distintas; rutas UNC | Se construye con `PureWindowsPath` en todas las plataformas. `SystemRoot` se busca sin distinguir mayúsculas. Solo vale una ruta con letra de unidad (`X:\…`): una ruta UNC o relativa usa `C:\Windows`. Se mantiene `SystemRoot` en lugar de `GetSystemDirectoryW` porque la variable la controla el usuario, no el modelo, y así se puede probar en cualquier plataforma |
| Minor 4 | Las pruebas 6 y 7 necesitan testigo, `chdir` y POSIX | La 6 tiene testigo y `PATH = ["", raíz]`. La 7 es `@POSIX`, hace `chdir` a la raíz y fija `XDG_DATA_HOME` |
| Minor 5 | Fila 5 de §1 inexacta | Corregida |
| Nit 1 | La guarda `shutil.which` de `_rg` existe por el fixture `motor` | Comentada en el código. Se llama como `shutil.which` (por el módulo) |
| Nit 2 | El paso silencioso al motor de Python | Documentado en el CHANGELOG |
| Nit 3 | La prueba 3 dependía de dónde esté `bash` | Comprueba que la ruta es absoluta y que está fuera de la raíz |
| Nit 4 | `validar_programa` lanza `ErrorPlantilla` | Se envuelve en `ErrorConfig` en `/proveedor arrancar` |
| Nit 5 | `CreateProcess` busca en el directorio actual **del padre** | Precisado: las pruebas de Windows hacen `chdir` en el proceso de pytest |

## 6. Revisión Goldfish de la diff

Veredicto: sin Blocker ni Major. La revisión confirma que los cinco sitios ejecutan la ruta segura y que ninguna prueba existente cambió.

| Id | Hallazgo | Resolución |
|---|---|---|
| Minor 1 | Ninguna prueba detectaría que `matar_arbol` o `detener_arrancados` vuelvan a lanzar `taskkill` por nombre | Prueba multiplataforma: simula Windows con `monkeypatch` y espía `subprocess.run`. Verificada por mutación |
| Nit 1 | El CHANGELOG no cubría `/proveedor arrancar` con una raíz amplia | Añadido |
| Nit 2 | La validación del arranque iba después de crear el directorio del registro | Movida antes |
| Nit 3 | `SystemRoot` con `..` | Sin cambio: la variable la controla el usuario, no el modelo (documentado en el docstring) |
| Nit 4 | La prueba 6 no distingue entre la guarda y el resolvedor | Anotado: prueba el resultado (no se ejecuta el `rg` plantado), no el mecanismo |
