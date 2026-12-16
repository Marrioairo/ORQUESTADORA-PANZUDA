# Fixture `fallo_prueba` (criterio de aceptación de F3)

`estadistica.media` tiene un error deliberado y `test_estadistica.py` falla.

Prueba manual:

```bash
cd ejemplos/fallo_prueba
panzuda
> Las pruebas de este directorio fallan. Encuentra el fallo, corrígelo y comprueba que pasan.
```

El agente debe leer el código, proponer el cambio con `editar` (mostrando el diff y pidiendo
permiso), ejecutar `python -m pytest` y confirmar que pasa. Después restaura el archivo con
`git checkout -- ejemplos/fallo_prueba`.
