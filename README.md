# ORQUESTADORA-PANZUDA

Harness de agentes para la consola, que trabaja con tus propios modelos: Ollama local y APIs compatibles con OpenAI, como DeepSeek.

Escribes una tarea y el modelo la resuelve como agente:
1. Pide herramientas (leer, buscar, editar, ejecutar comandos).
2. El harness las ejecuta según tus permisos y le devuelve los resultados.
3. El ciclo se repite hasta terminar la tarea.

El modelo también puede delegar en sub-agentes, cada uno con su propio modelo.

## Estado
**Fase F2: agente con herramientas de solo lectura.** El modelo puede leer, listar y buscar archivos del directorio donde arrancas `panzuda`, nunca fuera de él. La edición y la ejecución de comandos llegan en F3.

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
- [`docs/designs/2026-12-16-mision-harness-consola.json`](docs/designs/2026-12-16-mision-harness-consola.json): misión, requisitos, ruta y decisiones D1–D8.
- [`docs/designs/2026-12-16-harness-consola.md`](docs/designs/2026-12-16-harness-consola.md): spec aprobada (arquitectura, seguridad, pruebas y criterios de aceptación).
- [`AGENTS.md`](AGENTS.md): instrucciones y protocolo obligatorio (Spec-First + Elephant-Goldfish) para cualquier agente que trabaje aquí.

## Instalación
Requiere Python 3.11 o superior.

```powershell
git clone https://github.com/Marrioairo/ORQUESTADORA-PANZUDA
cd ORQUESTADORA-PANZUDA
python -m venv .venv
.venv\Scripts\Activate.ps1        # Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## Configuración
Copia [`config.ejemplo.toml`](config.ejemplo.toml) a tu carpeta de usuario y deja solo los perfiles que uses:
- Windows: `%APPDATA%\panzuda\config.toml`
- Linux: `~/.config/panzuda/config.toml`

Las claves **nunca** van en ese archivo. `clave_env` es el *nombre* de una variable de entorno:

```powershell
$env:DEEPSEEK_API_KEY = "..."      # o setx DEEPSEEK_API_KEY "..." para que persista
```

Reglas de seguridad:
- Una clave solo se envía por HTTPS, o por HTTP a `127.0.0.1` o `localhost`.
- Un Ollama de tu red local por `http://` se puede usar, pero sin clave.

## Uso
```
panzuda                                  # usa modelo_por_defecto
panzuda --model kaggle:qwen2.5-coder:7b
```

| Comando | Qué hace |
|---|---|
| `/model` | Lista los perfiles y sus modelos. |
| `/model kaggle` | Pregunta al servidor qué modelos tiene. No gasta tokens. |
| `/model deepseek:deepseek-chat` | Cambia de modelo sin perder la conversación. |
| `/proveedor url kaggle https://xxxx.trycloudflare.com/v1` | Fija la URL del túnel de Kaggle o Colab, que cambia en cada sesión. |
| `/tools` | Herramientas disponibles, modo de permisos y directorio de trabajo. |
| `/ayuda`, `/salir` | Ayuda y salida. |

Leer un archivo con secretos (`.env`, `*.key`, `*.pem`, `id_rsa`…) siempre pide permiso: `s` para permitir, `n <motivo>` para denegar y explicarle el motivo al modelo.

En el prompt:
- **Ctrl+C** cancela la respuesta en curso sin cerrar la sesión.
- **Alt+Enter** inserta un salto de línea.
- **Ctrl+D** sale.

## Desarrollo
```
pytest -q
ruff check . && ruff format --check .
```
Sigue el protocolo de [`AGENTS.md`](AGENTS.md): Spec-First, revisión Goldfish y QA gates.
