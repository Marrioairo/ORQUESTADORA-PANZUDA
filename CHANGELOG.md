# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).

## [0.2.0] - 2026-12-16 · F2: bucle de agente y herramientas de solo lectura

### Añadido
- **Bucle de agente:** el modelo pide herramientas y el harness las ejecuta según los permisos y le devuelve el resultado, hasta 25 pasos.
  - Tras 2 respuestas inválidas seguidas, el turno termina con un error claro.
- **Tool calling:**
  - Nativo, en el formato de OpenAI y de Ollama.
  - Protocolo JSON de respaldo (`herramientas = "json"`) para modelos sin herramientas nativas, como los de 7B del puente Kaggle/Colab.
- **Herramientas:**
  - `leer_archivo`, con rango y números de línea.
  - `listar`, por glob.
  - `buscar`, con `rg` sin shell y una búsqueda en Python si `rg` no está instalado.
- **Confinamiento al directorio de trabajo:**
  - Se deniegan `..`, los enlaces simbólicos que salen fuera, las rutas absolutas externas, las rutas UNC y los flujos de datos alternativos de Windows.
- **Permisos (F2):**
  - Modos `solo_lectura`, `preguntar` y `automatico`.
  - Leer archivos con secretos pide confirmación en todos los modos, y `buscar` los excluye.
- **Resultados de herramientas:** se redactan y se truncan a 20 000 caracteres.
- **Comando `/tools`.**
- **Historial válido tras cancelar a mitad de un paso:** las llamadas pendientes reciben "cancelado por el usuario".

### Cambiado
- Cada petición lleva un prompt de sistema con el directorio de trabajo. Tres pruebas de F1 que comprobaban la lista exacta de mensajes, o un texto que mencionaba F1, se adaptaron a este requisito nuevo sin perder lo que comprueban.
- Los adaptadores fusionan los mensajes `user` consecutivos.

## [0.1.0] - 2026-12-16 · F1: proveedores y chat en streaming

### Añadido
- **Comando `panzuda`:** un REPL con historial de entrada, entrada multilínea (Alt+Enter) y salida en streaming. El razonamiento del modelo se muestra atenuado.
- **Interfaz `Provider`** con estos adaptadores:
  - API compatible con OpenAI: DeepSeek, OpenRouter, Gemini, OpenAI, el puente Kaggle/Colab y llama-server.
  - Ollama nativo.
  - Un proveedor simulado, solo para pruebas.
- **Perfiles de proveedor** en `config.toml`, guardado fuera del repo. Ver `config.ejemplo.toml`.
- **Comandos:**
  - `/model`: lista, consulta los modelos del servidor y cambia de modelo en caliente conservando el historial.
  - `/proveedor url`: fija la URL de un túnel.
  - `/ayuda` y `/salir`.
- **Ctrl+C** cancela el turno sin cerrar la sesión. Un turno cancelado o fallido no deja rastro en el historial.
- **Seguridad:**
  - Las claves solo se leen de variables de entorno o del `secrets.toml` del usuario.
  - Solo se envían por HTTPS o a loopback (D7).
  - No se siguen redirecciones.
  - Las claves se redactan en pantalla y en los errores.
- **Errores tipificados**, sin respuestas simuladas cuando no hay modelo (RNF-05).
- **CI** en Ubuntu y Windows con Python 3.11 y 3.13 (ruff y pytest).

### Pendiente de verificar
- Ctrl+C en una consola real de Windows. La prueba de integración con SIGINT solo corre en Linux.
- Conversación real con DeepSeek API y con el puente Kaggle/Colab (criterio de aceptación F1.1). Necesita las claves y los modelos del usuario.
