# Reglas aprendidas

Reglas preventivas sacadas de los errores que se repitieron en las revisiones Goldfish y en la CI de este proyecto (F4–F10.1). Sirven para este repositorio y para otros parecidos: harness o CLI en Python, multiplataforma (Windows y Linux) y con requisitos de seguridad.

**Uso:**
- Léelas antes de escribir una spec.
- Copia en la spec la **lista de comprobación** (§0) que aplique y respóndela.
- Cuando una revisión o la CI encuentre un error que una regla habría evitado, añade o ajusta la regla en el mismo PR, con su origen.

Los orígenes (`archivo:línea`) remiten a `docs/designs/`.

## 0. Lista de comprobación de la spec
Los cinco patrones que más rondas de revisión costaron. Cada spec con superficie de seguridad responde a los cinco antes de pedir la revisión.

1. **Invariante positivo, no lista negra.** Nombra la invariante («ningún nombre de opción viene del modelo», «git nunca ejecuta filtros ni gpg») y aplícala con un mecanismo positivo y en ejecución. Las listas negras costaron 3 rondas en F8 y 4 en F10.1 (f8-alcance.md:650; f101-git.md:444-450).
2. **Superficies de ejecución indirecta.** Para cada proceso que se lance, responde explícitamente qué ocurre con:
   - el `PATH`;
   - el `cwd`;
   - las variables de carga (`LD_*`, `DYLD_*`, `GCONV_PATH`, `PYTHONPATH`, `NODE_PATH`, `VIRTUAL_ENV`);
   - la config del usuario y la config incluida;
   - un `HOME` situado dentro de la raíz.

   Origen: f56-mcp.md:385, :401, :416; f101-git.md:299-377.
3. **Texto hostil.** Fija de antemano:
   - el presupuesto de complejidad (200 KB en menos de 2 s);
   - la gramática exacta que se acepta;
   - una tabla de falsos positivos aceptados.

   Origen: F8, rondas 5-9 (f8-alcance.md:700, :710, :723).
4. **Cancelación.** Por cada operación, una tabla de qué pasa con Ctrl+C, con el timeout y con una excepción en cada fase (f5-subagentes.md:369, :396; f56-mcp.md:415, :426; f101-git.md:253).
5. **Rutas de entrada alternativas.** Enumera todos los caminos que llegan al recurso (comando del usuario, reanudar, reconectar, adoptar a mitad de sesión, registro roto) y exige **un único punto de comprobación común** (f9-modo-privado.md:325-326, :346; f101-git.md:220; f8-alcance.md:642).

## A. Procesos y entorno
1. Resuelve cada ejecutable con un resolvedor propio que solo mire directorios absolutos del `PATH` fuera de la raíz, y compara la ruta **real**, enlaces incluidos. Nunca uses `shutil.which` ni el nombre a secas. Origen: f55-cli-externos.md:346, :372; f56-mcp.md:401; programas-ruta-absoluta.md:102.
2. Pasa a todo proceso hijo un entorno saneado:
   - quita del `PATH` las entradas vacías, relativas o dentro de la raíz;
   - quita `VIRTUAL_ENV`, `PYTHONPATH` y `NODE_PATH` si apuntan al proyecto;
   - elimina `LD_PRELOAD`, `LD_AUDIT`, `DYLD_INSERT_LIBRARIES` y `GCONV_PATH`;
   - sanea las listas de bibliotecas.

   Origen: f56-mcp.md:416; f101-git.md:301-304, :371-373.
3. Fija un `cwd` fuera de la raíz para los programas que cargan código del cwd (`npx`, `uv`, `python -m`). Origen: f56-mcp.md:385.
4. Neutraliza la ejecución por configuración de las herramientas externas (en git: hooks, filtros, gpg, fsmonitor) con opciones fijas de mayor prioridad, y quita sus variables de redirección (`GIT_*`). Origen: f101-git.md:251, :403-405, :444-451.
5. No pases una salida que vas a analizar por un ejecutor que la recorte o la decodifique: lee los bytes completos con un tope explícito. Origen: f101-git.md:489-491.
6. Toda espera o cierre de procesos hijos va en `finally`, con muerte del árbol de procesos. Usa `wait` + cancelar + esperar (no `gather`) y no te tragues `CancelledError`. Origen: f5-subagentes.md:369, :396; f56-mcp.md:418, :421; f55-cli-externos.md:393.

## B. Argv e inyección de opciones
7. Valida el argv **construido**, en ejecución, no la plantilla al cargarla. Ningún carácter del nombre de una opción puede salir de un valor. Origen: f8-alcance.md:650-655.
8. Deniega los valores vacíos, los que empiezan por guion y los enteros negativos en los parámetros sustituidos. Origen: f8-alcance.md:666, :680; f55-cli-externos.md:389.
9. Exige ASCII en los valores que llegan a un argv de Windows (WorstFit: `－` se convierte en `-`). Origen: f8-alcance.md:669.

## C. Windows
10. Rechaza `.bat` y `.cmd` en todas las plataformas y usa la lista blanca `.exe`/`.com`. Rechaza también el punto o espacio final, `:` fuera de la unidad y las rutas UNC. Origen: f55-cli-externos.md:347, :374, :396.
11. Llama a los binarios del sistema (`taskkill`, `powershell`) por ruta absoluta de `System32`, y pruébalo en la CI de Windows. Origen: programas-ruta-absoluta.md:114, :130.
12. Decodifica la salida de los hijos como UTF-8 y, si falla, con la codificación local. Origen: f55-cli-externos.md:400-405.
13. Compara rutas con `normcase`/`casefold` e inyecta esa función para poder probarla en Linux. Origen: f10-cambios-pruebas.md:336; f101-git.md:269.
14. **En las pruebas, borra los repositorios git con un `rmtree` que quite el atributo de solo lectura.** Git crea `.git/objects` de solo lectura en Windows, y `shutil.rmtree` falla con `WinError 5`. Origen: CI del PR #15, `test_gitdir_a_repo_externo_se_rechaza`.
15. Fíjate en el número de pruebas **omitidas** por plataforma en la CI. Si una función de seguridad solo se prueba en POSIX, dilo en el informe. Origen: PR #15, con 50 omitidas en Windows frente a 2 en Linux.

## D. Entrada hostil y archivos
16. Abre los archivos de entrada comprobando `S_ISREG` (y con `O_NONBLOCK` cuando aplique): un FIFO bloquea la lectura. Convierte todo `OSError` en el error de dominio. Origen: f8-alcance.md:628; f81-hallazgos-informe.md:284; f101-git.md:513.
17. Prueba cada regex y cada bucle que procesa texto del modelo con una entrada de 200 KB por debajo de 2 s, y pon una cota de longitud antes de analizar. Origen: f8-alcance.md:626, :710, :724; f81-hallazgos-informe.md:282.
18. Protege los análisis recursivos (profundidad de JSON y de esquemas) y los `int()` enormes. Usa `backslashreplace` para los surrogates. Origen: f56-mcp.md:415; f8-alcance.md:679, :727.
19. Un registro corrupto o ilegible falla **cerrado** (se trata como «cambiado»), nunca como si fuera la primera carga. Origen: f8-alcance.md:629, :642-643.
20. Escribe la evidencia de seguridad en dos fases: antes de ejecutar (si esa escritura falla, no se ejecuta) y en un `finally`. Origen: f8-alcance.md:558.

## E. Confinamiento y configuración
21. Si la raíz contiene `HOME`, `XDG_CONFIG_HOME` o `GNUPGHOME`, niégate a operar. Origen: f101-git.md:357; f56-mcp.md:403.
22. Toma una instantánea de confianza antes del primer turno del modelo y compárala en cada uso. Origen: f101-git.md:209-221.
23. Cuando la privacidad lo exija, dale al SDK de cada proveedor un cliente HTTP propio: sin redirecciones, sin proxies del entorno y sin telemetría. Comprueba qué tipo de cliente acepta el SDK. Origen: f9-modo-privado.md:327, :345, :367.

## F. Spec, pruebas y revisión
24. Antes de poner en la spec un ejemplo de regla de permisos, comprueba que su sujeto existe y tiene objetivo. Origen: f5-subagentes.md:368; f81-hallazgos-informe.md:240.
25. Cada ronda de revisión dice «sustituye a lo anterior cuando se contradicen», y las notas de implementación registran en qué se aparta el código de la spec. Origen: f101-git.md:201, :297, :487; f5-subagentes.md:405-414.
26. Escribe primero la prueba en rojo de cada hallazgo y verifica las condiciones críticas con mutaciones. Registra en la spec los mutantes equivalentes. Origen: f8-alcance.md:620; f9-modo-privado.md:373; f101-git.md:523.
27. **QA-02 en la práctica:** antes de cambiar una firma, un valor por defecto, un conjunto de herramientas o un orden de lecturas, busca con grep las pruebas que lo fijan, y también los `monkeypatch.setattr` sobre el módulo que vas a tocar. Origen: f46-cadena-continua.md:94, :113; f8-alcance.md:607; f101-git.md:507 (`sin_git`).
28. No hagas obligatoria una configuración nueva sin pensar en la compatibilidad: la ronda 2 de F8 hizo obligatoria `red` y la ronda 3 tuvo que deshacerlo. Origen: f8-alcance.md:590, :607.
29. Mide los falsos positivos con cargas reales (User-Agent `Chrome/131.0.0.0`, `xmlns`, `Referer`), no solo con ataques. Origen: f8-alcance.md:678, :688, :699.
30. Si la e2e de la spec se hace a mano, regístrala en la spec: escenario, lo observado y dónde está el guion. Origen: f101-git.md:510.

## G. Consola y concurrencia
31. Serializa las confirmaciones y las salidas concurrentes, y no pintes nada sobre una pregunta abierta. Origen: f5-subagentes.md:382, :422-423; f55-cli-externos.md:391.

## H. Forma de trabajar con el usuario
32. En las esperas largas (suite completa, CI, revisiones), da un aviso breve de progreso. El silencio de más de unos minutos se interpreta como un fallo. Origen: conversación de F10.
33. Antes de decir que algo está terminado, ejecuta la suite completa en **todas** las versiones de Python soportadas y el linter, y declara qué plataformas no verificaste (QA-01, QA-04/05).
34. Nunca abras un PR ni fusiones sin preguntar. Al terminar una fase, resume lo verificado y lo no verificado, y pregunta.

## I. Añadidas en F11.0 y F11
35. **Ejecuta las comprobaciones con las órdenes exactas de la CI** (por ejemplo, `ruff check .` y `ruff format --check .` sobre todo el repositorio), no con una versión recortada (`src tests`). ruff también formatea los bloques de Python dentro de los `.md` de las specs. Origen: revisión de la diff de F11.0, Major M1.
36. **Una prueba con `monkeypatch` sobre una función de la biblioteca estándar** (`copy.deepcopy`) debe filtrar por el objeto que le interesa: otras partes, como el proveedor simulado, también la usan. Comprueba con una mutación que la prueba detecta el fallo que busca. Origen: F11.0, `test_sin_suscriptores_no_se_copian_eventos`.
37. **El prompt de sistema depende del registro de herramientas activo** (`conversacion.sistema()`). Una spec no puede prometer que no cambia si cambia el registro. Origen: revisión de la spec de F11, M1.
38. **Una función que devuelve `None` para casos distintos** (cancelado, sin modelo, error) no sirve para decidir qué hacer después. Exige una señal explícita (evento o campo) antes de construir lógica encima. Origen: revisión de la spec de F11, M2.
39. **Un campo nuevo en un evento o dataclass congelado rompe las pruebas que lo comparan entero**, aunque tenga valor por defecto (`TurnoTerminado(1, False) != TurnoTerminado(1, False, True)`). Antes de proponerlo, busca con grep las comparaciones; si las hay, usa un evento nuevo. Origen: revisión de la spec de F11, ronda 2, R2-M1.
40. **Cuando una señal tiene varios productores** (el turno principal y las rondas de corrección), la spec dice de qué productor sale el valor que se consulta y quién lo escribe. «El texto final del turno» no basta. Origen: revisión de la spec de F11, ronda 3, R3-M1.
41. **Un mismo valor de estado puede tener causas distintas** (`"paradas"`: pruebas que no se ejecutaron, o un fallo sin corrección). Antes de escribir un mensaje para el usuario, enumera las rutas del código que producen ese valor y redacta un mensaje cierto en todas. Origen: revisión de la spec de F11, ronda 3, Minor 1.
42. **Las pruebas de inventario exacto** (lista de comandos, de herramientas) se amplían cuando una fase añade elementos. La spec lo anuncia de antemano como excepción declarada a QA-02: la comparación sigue siendo exacta y no se toca nada más. Origen: F11 §7.4.
43. **En los guiones e2e con un servidor en segundo plano**, para el servidor con `trap 'kill $S' EXIT`. Con `set -e`, un comando que falla a propósito (un código de salida esperado) deja el servidor vivo; esos comandos van con `|| echo`. Origen: e2e de F11.
