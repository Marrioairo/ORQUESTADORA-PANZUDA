# ORQUESTADORA-PANZUDA

Harness de agentes para la consola, que trabaja con tus propios modelos: Ollama local y APIs compatibles con OpenAI, como DeepSeek.

Escribes una tarea y el modelo la resuelve como agente:
1. Pide herramientas (leer, buscar, editar, ejecutar comandos).
2. El harness las ejecuta según tus permisos y le devuelve los resultados.
3. El ciclo se repite hasta terminar la tarea.

El modelo también puede delegar en sub-agentes, cada uno con su propio modelo.

## Estado
**Fase F0: decisiones y spec.** Todavía no hay código.

| Fase | Contenido |
|---|---|
| F0 | Decisiones y spec |
| F1 | Proveedores de modelos y chat en streaming |
| F2 | Bucle de agente y herramientas de solo lectura |
| F3 | Edición y ejecución con permisos |
| F4 | Sesiones, contexto del proyecto y modo no interactivo |
| F5 | Orquestador de sub-agentes (planificador, trabajador y revisor Goldfish) |
| F6 | Integración con BUKI OS / Krishna Security |

## Documentos
- [`docs/designs/2026-12-16-mision-harness-consola.json`](docs/designs/2026-12-16-mision-harness-consola.json): misión, requisitos, ruta y decisiones abiertas (D2–D6).
- [`AGENTS.md`](AGENTS.md): instrucciones y protocolo obligatorio (Spec-First + Elephant-Goldfish) para cualquier agente que trabaje aquí.

## Cómo empezar
Abre una sesión de Claude en esta carpeta y pídele que lea la misión y responda contigo las decisiones D2–D6. Con ellas se escribe la spec de F0.
