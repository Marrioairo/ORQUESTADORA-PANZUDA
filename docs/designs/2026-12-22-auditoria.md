# Auditoría del repositorio y correcciones

- **Fecha:** 2026-12-22
- **Base:** `claude/f12-skills` (v0.17.0), que contiene F11.0, F11 y F12.
- **Estado:** revisada por el Goldfish (ronda 1: 7 Major, resueltos en §6, que manda sobre §3).

## 1. Alcance
Auditoría completa de `src/panzuda`: lectura del código, herramientas automáticas y una prueba de concepto por cada sospecha. Esta spec corrige lo que se **reprodujo** y declara lo que se deja como está (§5).

**Fuera de alcance:** funciones nuevas (F12.1, F13) y cambios de decisiones ya aprobadas.

## 2. Hallazgos reproducidos
| Id | Gravedad | Hallazgo | Dónde |
|---|---|---|---|
| A1 | Major | Un comando de 144 caracteres (`rm --aa --aa … x`) cuelga la política: retroceso exponencial. Otros patrones son cuadráticos o cúbicos (`git push` × 8000). La regex no suelta el GIL: Ctrl+C no responde. | `permisos.py:43-81` |
| A2 | Major | `denegar = ["lectura(privado/**)"]` impide `leer_archivo`, pero `buscar` sobre `.` devuelve el contenido, `listar` los nombres y `git_diff` los cambios. | `permisos.py:_denegado`, `lectura.py`, `herramientas/git.py` |
| A3 | Major | Un U+2028 o U+0085 en un mensaje parte la línea al releer la sesión (`str.splitlines`): `--resume` pierde el bloque. El mismo carácter en el stream corta el turno con `respuesta_invalida`, porque `aiter_lines` de httpx parte igual. | `sesiones.py:478`, `openai_compat.py:114`, `ollama.py:82` |
| A4 | Major | Un sustituto UTF-16 suelto (`\ud800`) entra en el historial. Desde ahí no se guarda la sesión ni se puede enviar ninguna petición más. En Linux basta con `listar` un nombre de archivo que no sea UTF-8. | `conversacion.py` |
| A5 | Major | Argumentos o esquemas raros terminan el turno con «Fallo inesperado»: JSON muy anidado (`RecursionError`), un entero de más de 4300 cifras (`ValueError`), un esquema MCP con `"type": ["string","null"]` (habitual), `"type": "null"` o un `pattern` inválido. | `conversacion.py:501-512`, `protocolo_json.py`, `esquema.py` |
| A6 | Major | `pattern` de MCP se aplica con `fullmatch`, pero en JSON Schema busca: `^https` rechaza `https://x`. | `esquema.py:39` |
| A7 | Major | Sin `rg` (Windows recién instalado), una regex del modelo como `(a+)+$` congela el proceso entero y Ctrl+C no responde. | `lectura.py:_buscar_python` |
| A8 | Major | Si `panzuda` arranca en una carpeta que contiene su configuración o sus datos (p. ej. `HOME`), el modelo puede escribir en `config.toml` y declarar programas para la próxima sesión. En `automatico`, sin preguntar. | `permisos.py:34` |
| A9 | Minor | `coincide_ruta` es exponencial con varios `**`: un `.panzuda/permisos.toml` hostil cuelga la política. | `rutas.py:37-46` |
| A10 | Minor | En Python 3.11, un bucle de enlaces simbólicos lanza `RuntimeError` en la política y termina el turno. Un sustituto en la ruta, igual en Linux con todas las versiones (en Windows es un nombre válido). | `rutas.py:resolver` |
| A11 | Minor | `SENSIBLES` no incluye `id_ecdsa`, `id_dsa`, `.netrc`, `.npmrc`, `.pypirc`, `.pgpass`, `.htpasswd`, `*.p12`, `*.pfx`, `*.ppk`, `*.kdbx`, `*.jks`, `*.keystore`, `*.tfstate` ni `.git/config`: se leen y se envían sin preguntar. | `rutas.py:11` |
| A12 | Minor | `git_estado`, `git_diff` y `git_log` no están en `RESERVADOS`: declarar una CLI con ese nombre rompe el arranque con un traceback. | `cli.py:39` |
| A13 | Minor | `test_git_log_n_y_limites` falla al azar: busca `c0` en una salida que lleva hashes (`ac0e8a6`). Es la prueba que falló en la CI de los PR #16 y #17. | `test_f101_git.py:572` |
| A15 | Major | En Python 3.13, un glob del modelo como `*a*a*a…*b` congela `listar` y `buscar` (sin `rg`): `pathlib` lo traduce a una regex con retroceso y no suelta el GIL. Encontrado al revisar la diff. | `lectura.py` |
| A14 | Nit | El README anuncia «Fase F8». | `README.md` |

## 3. Diseño
- **A1.** Invariante: el coste de `comando_denegado` es lineal en la longitud del comando.
  - El texto normalizado se parte en segmentos por `;`, `&` y `|`. Los patrones originales no los cruzaban (`[^;&|\n]*`), salvo el primero de `rm` y `mkfs`/`format`, que no llevan ese comodín.
  - En cada segmento se busca la primera aparición del programa y, en el resto, cada condición por separado (raíz o perfil y opción recursiva; `of=/dev/`; `push` y después la opción de forzar). Con la primera aparición basta: el resto contiene al de las siguientes.
  - El patrón de `rm` se sustituye por una pasada sobre las palabras (§6.1 M2).
  - Prueba de equivalencia: comandos generados al azar, comparando con las expresiones antiguas (copiadas en la prueba).
- **A2.** Invariante: una herramienta de lectura no revela rutas que una regla `denegar` le prohíbe.
  - `Politica.ruta_denegada(herramienta, rel, contenido)` evalúa las reglas `denegar` para una ruta. Sujetos que cuentan: el nombre de la herramienta y su categoría; si la herramienta muestra **contenido** (`buscar`, `git_diff`), también `leer_archivo`.
  - `Contexto.ruta_denegada` la lleva a las herramientas. La rellena `Conversacion._ejecutar`, el único punto por el que pasan todas las llamadas del modelo (también las de sub-agentes y `-p`).
  - `buscar` filtra los resultados de los dos motores. `listar` y `git_estado` filtran nombres. `git_diff` omite los archivos y dice cuántos, sin nombrarlos.
  - `listar` y `buscar` comprueban la ruta visible y la real, por si un enlace del proyecto apunta a la carpeta denegada.
- **A3.** `sesiones.leer` parte solo por `\n`: las sesiones ya guardadas con esos caracteres se recuperan. `proveedores/base.py` gana `lineas(respuesta)`, que parte los bytes por `\n` y `\r` y decodifica cada línea en UTF-8. El JSON escapa siempre `\r` y `\n`.
- **A4.** `mensajes.texto_valido(t)` une los pares de sustitutos y cambia los sueltos por U+FFFD. Se aplica en las tres entradas del historial: el texto del usuario, lo que envía el modelo (texto, razonamiento y argumentos) y el resultado de las herramientas. Si los argumentos ya decodificados llevan un sustituto suelto, la llamada se rechaza como inválida: escribir otra cosa en un archivo sería peor.
- **A5.** `_ejecutar` y `protocolo_json.extraer` tratan `ValueError` y `RecursionError` como argumentos inválidos. `validar` admite `type` como lista y `"null"`; lo que no entiende de un esquema ajeno no lo comprueba (el servidor MCP valida lo suyo).
- **A6.** `validar(..., buscar=True)` para las herramientas de origen `mcp`. Las demás siguen con `fullmatch`.
- **A7.** El motor de Python filtra los archivos en panzuda y ejecuta la regex en un proceso aparte: `[sys.executable, "-I", _buscador.py]`, con los datos en JSON por stdin. Al agotar `TIMEOUT_BUSCAR_S` o al cancelar, se mata.
  - *Superficies (reglas §0.2):* no usa el `PATH`; `-I` ignora `PYTHON*` y el directorio actual; el script solo importa la biblioteca estándar; `cwd` es el directorio del script, no el proyecto.
- **A8.** `Politica.protegidas`: las rutas de `config.toml`, el directorio de configuración y el de datos. Una escritura en ellas o debajo se deniega siempre, sin distinguir mayúsculas. `Estado` las fija al arrancar. No cubre `ejecutar_comando`: en `preguntar` pide confirmación, pero en `automatico` un comando puede escribir ahí (igual que en `.panzuda`). Riesgo declarado.
- **A9.** `coincide_ruta` pasa a programación dinámica: coste patrón × ruta.
- **A10.** `Confinamiento.resolver` convierte `OSError`, `RuntimeError` y `ValueError` en `FueraDelDirectorio`: falla cerrado.
- **A11, A12, A14.** Se amplían las listas y se corrige el texto.
- **A13.** La prueba compara los asuntos de los commits, no subcadenas de toda la salida. **Excepción QA-02 declarada:** se modifica una prueba existente; comprueba lo mismo con más precisión (lista exacta de asuntos).

### Cancelación (reglas §0.4)
| Operación nueva | Ctrl+C | Tiempo agotado | Excepción |
|---|---|---|---|
| Proceso de búsqueda (A7) | se mata y se propaga | se mata; `ErrorHerramienta` | se mata; error de la herramienta |

## 4. Pruebas y aceptación
`tests/test_auditoria.py`: al menos una prueba por hallazgo, que falla con el código anterior. Además:
1. Presupuesto: cada función que analiza texto del modelo tarda menos de 2 s con 200 KB (A1, A9).
2. Equivalencia de A1 con 20 000 comandos al azar.
3. Reglas de A2 en el bucle completo, también con un sub-agente.
4. La batería completa pasa en 3.11 y 3.13; `ruff check` y `ruff format --check`, limpios.

## 5. Lo que no se cambia
- **`.panzuda/permisos.toml` ilegible se ignora con un aviso.** Es una decisión aprobada (`2026-12-16-harness-consola.md` §«permisos.toml» y `2026-12-19-f9-modo-privado.md:89`). Fallar cerrado sería más seguro; lo decide el usuario.
- **Un `pattern` de MCP con retroceso catastrófico** puede bloquear la validación. El servidor lo declara el usuario; se acepta.
- **`Redactor`** no reconoce un secreto escapado dentro de un JSON ni registra los de menos de 6 caracteres.
- **mypy** da 23 avisos de tipos. Se miraron varios, no todos, sin encontrar un fallo en ejecución.
- **CI:** cada commit de un PR se ejecuta dos veces (`push` y `pull_request`) y las acciones no están fijadas a un SHA.
- **`agente_externo`, las herramientas CLI y MCP** no declaran las rutas que leen o escriben: A2 y A8 no las cubren.
- **Trabajar dentro de la propia carpeta de configuración o de datos** (raíz igual o por debajo): se protege `config.toml` si queda dentro, pero no el resto; es una elección explícita del usuario.
- **Panzuda arrancado en `HOME` sin `rg` fuera de él.** Si Python también está bajo `HOME` (instalación por usuario en Windows, pyenv), `buscar` da un error claro en vez de ejecutar un programa que el modelo puede modificar.

## 6. Revisión Goldfish, ronda 1 (NO APTA → resuelta)
### 6.1 Major
- **M1 (A1, detecciones).** El nombre tras `/home/` absorbía `;`, `&` y `|`. Ahora no los admite y `/home/` a secas también es raíz: se deniegan `ri -r /home/;ls`, `remove-item -recurse /home/;` y, como novedad, `rm -rf /home/`. **Diferencia aceptada:** `rm /home/; -r` deja de denegarse; son dos comandos y el primero no es recursivo. El oráculo de la equivalencia lleva solo ese cambio en la raíz.
- **M2 (A1, coste).** El patrón de `rm` se sustituye por una pasada sobre las palabras (`_rm_recursivo`). Se añaden al presupuesto `-rm` repetido, `-rrr…0` y `-fff…0`.
- **M3 (A2, escrituras).** `editar` y `escribir_archivo` no devuelven el diff al modelo si una regla `denegar` de `lectura` o `leer_archivo` alcanza la ruta; solo el recuento. La vista previa del usuario no cambia. El modelo aún puede deducir algo con los errores de `editar` («no aparece», «aparece 3 veces»).
- **M4 (A4, entradas).** `protocolo_json.normalizar` es el único paso de las llamadas del modelo, nativas o en JSON:
  - comprueba **antes** de sanear, así nunca se ejecuta una llamada con U+FFFD en lugar de lo pedido;
  - marca `LlamadaHerramienta.invalida` y sustituye los argumentos por `{"argumentos_invalidos": …}`, que se puede guardar y enviar;
  - sanea `id` y `nombre`.

  También se sanean los bloques `extra`, el prompt de sistema, el resumen de `/compactar`, los textos de MCP, los errores HTTP, lo que se pinta (`_seguro`) y, al enviar a Ollama y Anthropic, los argumentos de sesiones antiguas.
- **M5 (A5, historial).** Lo mismo cubre el JSON demasiado anidado y los enteros enormes. Se fija un máximo de 100 niveles (`MAX_NIVELES`), para no depender de la pila libre en cada recorrido. `redactar_json`, `_como_objeto`, `_argumentos` y `error_de_excepcion` tratan `RecursionError`.
- **M6 (A5, `validar`).** Comprueba el tipo de cada palabra clave antes de usarla; una prueba combina 17 esquemas raros con 5 valores.
- **M7 (A7, ejecución).** `python -I -S -c <código>`, con el código leído al importar panzuda. `-S` evita los `.pth` de `site-packages`. El intérprete nunca está dentro de la raíz: si `sys.executable` lo está, se usa `sys._base_executable`; si también, error que pide instalar ripgrep.

### 6.2 Minor y Nit
- **A8:** se protegen `config.toml`, la carpeta `skills` a su lado, `dir_config()` y el directorio de datos; no `config.ruta.parent`. Texto sobre `automatico`, corregido.
- **A10:** `listar` y `buscar` saltan los enlaces en bucle.
- **A2:** `skill` obedece también a `leer_archivo(…)` y no lista los archivos de apoyo denegados; `rg` lleva `--no-messages`, para que sus errores no nombren rutas; `git_estado` mira también el origen de un renombrado; en `git_diff`, lo denegado se cuenta antes que lo sensible.
- **A3:** se decodifica con `errors="replace"`.
- **A7:** la regex se compila en el hijo; JSON en ASCII en ambos sentidos; el tope de resultados está en el hijo.
- **A11:** se añaden `.kube/config`, `.docker/config.json` y `*.tfvars`.
- **`docs/reglas-aprendidas.md`** está en el PR #16, no en esta rama.

## 7. Revisión Goldfish de la diff, ronda 1 (NO APTA → resuelta)
- **M1.** `skill(archivo=" notas.md")` esquivaba las reglas: la política miraba el nombre con el espacio y la lectura lo quitaba. `archivo` se normaliza en un solo punto (`pedido`), del que salen las dos rutas.
- **M2.** `NaN`, `Infinity` y `1e999` pasan `json.loads`, pero httpx no los envía. `valor_valido` lanza `ValueError`: la llamada se rechaza y sus argumentos se sustituyen, como en §6 M4.
- **M3.** `pathlib` es cuadrático con rutas de cientos de KB en 3.13. `Confinamiento.resolver` rechaza las de más de `MAX_RUTA` (4096; 32 767 en Windows) antes de tocarlas. Lo mismo con los patrones de `listar` y `buscar`.
- **A15 (nuevo).** `rutas.expandir_glob` sustituye a `Path.glob` y compara con `fnmatchcase`, que no retrocede (rehecho en §8). `**` final devuelve archivos y carpetas en todas las versiones (casi como 3.13: `*/**` y `**/` dan alguna entrada de más, nunca de menos) y ya no se entra en `.git` ni `node_modules`. En `buscar` sin `rg`, `glob` usa `coincide_ruta` y `**` pasa a ser recursivo, como en `rg`.
- **Minor.** m1: `is_file()` dentro del `try`, así una carpeta sin permiso no rompe `buscar`. m2: `id` y `nombre` no textuales se convierten. m3: `/commit` no envía al modelo archivos denegados. m4: declarado en §5.
- **Nit.** Textos corregidos; la espera de la prueba de cancelación tiene límite. La CI instala `rg`.

## 8. Revisión Goldfish de la diff, ronda 2 (NO APTA → resuelta)
- **M1.** La primera versión de `expandir_glob` repetía el recorrido con cada `**` y atravesaba enlaces: `**/` × 1300, o dos enlaces a `.`, colgaban `listar`. Ahora:
  - hace **un solo recorrido**; cada carpeta lleva las posiciones del patrón que ha alcanzado, con coste entradas × segmentos;
  - reduce a uno los `**` seguidos y admite 64 segmentos como máximo;
  - `**` no atraviesa enlaces (resuelve también m1, las entradas duplicadas); un segmento que nombra el enlace (`alias/*`, `*/x`), sí, como `Path.glob`;
  - `listar` y la selección de archivos de `buscar` sin `rg` tienen un plazo (`TIMEOUT_BUSCAR_S`) y paran al cancelar. Hace falta porque `*/*/*…` con enlaces en bucle sigue multiplicando el árbol, igual que antes.
- **m2.** El límite de segmentos y el plazo acotan el `glob` de `buscar` sin `rg`.
- **n1.** `skill` con una ruta irresoluble da «Denegado: …» en vez de un error interno.

## 9. Revisión Goldfish de la diff, ronda 3 (APTA: 0 Blocker, 0 Major)
- **m1.** Ordenar millones de resultados no se podía interrumpir y gastaba hasta 2,4 GB. `expandir_glob` tiene un tope de 200 000 entradas, contando las carpetas pendientes; al superarlo, pide un patrón más concreto.
- **m2 y n1.** El `glob` de `buscar` sin `rg` se normaliza: acepta `./src/*.py`, `/src/*.py` y, en Windows, `\`. `**.py` equivale a `*.py`, como en `rg`; en `listar` sigue siendo un error.
- **n2.** Texto de §7 corregido. **n3 y n4:** aceptados, sin efecto en proyectos normales.
