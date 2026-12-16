# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).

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
