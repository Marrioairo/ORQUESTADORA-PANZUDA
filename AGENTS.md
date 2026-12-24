# Instrucciones para agentes: ORQUESTADORA-PANZUDA

Este archivo es la fuente única de instrucciones para cualquier agente que trabaje en este repositorio (Claude, el propio harness cuando exista u otros). `CLAUDE.md` solo lo importa.

## Qué es este proyecto
Un **harness de agentes independiente para la consola**, que trabaja con los modelos del usuario: Ollama local y APIs compatibles con OpenAI, como DeepSeek.

El harness funciona así:
- Ofrece un REPL donde el usuario escribe una tarea.
- Ejecuta un bucle **modelo → llamadas a herramientas → resultados → modelo** hasta terminar la tarea.
- Controla los permisos de cada herramienta.
- Orquesta sub-agentes, cada uno con su propio modelo.
- Guarda las sesiones y permite reanudarlas.

La misión completa, con la ruta F0–F6, los requisitos y las decisiones abiertas, está en
[`docs/designs/2026-12-16-mision-harness-consola.json`](docs/designs/2026-12-16-mision-harness-consola.json). Léela antes de empezar cualquier trabajo.

## Qué NO es (no repetir el error de origen)
- No es una tubería fija de "agentes" que no consultan a ningún modelo. Eso era `swarm/harness.py` en el proyecto TOOLS-firm, y el usuario lo rechazó.
- No es un menú Rich de un solo disparo ni un dashboard web.
- No inventa respuestas cuando no hay modelo: si no hay modelo, falla con un error claro.
- No depende de ningún IDE.

Si una tarea te lleva hacia cualquiera de esas cosas, para y pregunta al usuario.

## Protocolo obligatorio: Factoría Spec-First + Elephant-Goldfish (EGM)
0. **Reglas aprendidas:** antes de escribir una spec, lee [`docs/reglas-aprendidas.md`](docs/reglas-aprendidas.md) y responde en la spec su lista de comprobación (§0). Si una revisión o la CI encuentra un error que una regla habría evitado, añade la regla en el mismo PR.
1. **Spec antes de código**, en `docs/designs/<AAAA-MM-DD>-<tema>.md`. Debe cubrir alcance, diseño, pruebas y criterios de aceptación.
2. **Revisión Goldfish:** un sub-agente sin contexto previo, con un brief autocontenido, revisa la spec y luego la diff. Clasifica cada hallazgo como Blocker, Major, Minor o Nit, con evidencia `archivo:línea`. No se avanza ni se hace commit con hallazgos Blocker o Major abiertos.
3. **Lectura económica:**
   - Localiza antes de leer (`rg`/`grep`).
   - Lee bloques de menos de 150 líneas.
   - Edita por deltas.
   - Delega las exploraciones amplias a sub-agentes con briefs autocontenidos.
4. **QA gates:**
   - **QA-01:** nunca reportes pruebas como aprobadas si no las ejecutaste DESPUÉS de tu última edición.
   - **QA-02:** prohibido modificar, debilitar, saltar o borrar pruebas existentes para forzar un PASS.
   - **QA-03:** el build y el linter no deben tener errores nuevos.
   - **QA-04/05:** cita solo lo observado directamente (salidas, archivos, líneas) y declara lo que no verificaste.
5. **Seguridad:**
   - Enlaza los servicios internos a `127.0.0.1`.
   - Sanitiza las entradas contra XSS e inyección.
   - Protege las escrituras con tokens, por variable de entorno o por cabecera.
   - Envía las API keys solo por HTTPS, salvo a loopback.
   - Nunca guardes secretos en el repositorio ni en los logs.
   - Nunca omitas un control de seguridad.
6. **Git:**
   - Una rama por cambio.
   - Conventional Commits en español.
   - PR con la CI en verde.
   - Fusión solo con la aprobación del usuario.

## Convenciones
- Idioma de documentación, commits e informes: español.
- Plataformas objetivo: Windows 11 (PowerShell) y Linux (Debian 12 / Negrita OS).
- Lenguaje de implementación: pendiente de la decisión D5 (recomendado: Python 3.11+).
- Saltos de línea: LF en todo, salvo `*.ps1` y `*.bat` (ver `.gitattributes`).
