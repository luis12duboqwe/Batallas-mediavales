# G5 — drenaje multiinstancia real: bloqueado

**NO-GO. No se ha ejecutado ni implementado el ensayo integral solicitado.**
Este documento y las pruebas focalizadas describen límites verificables de
reutilización; no constituyen evidencia de drenaje, rollback ni RPO=0.
Sin VPS, datos reales, cambios de producción, activación ni reapertura beta.

## Inventario de cobertura

| PR | Evidencia y límite |
| --- | --- |
| [#188](https://github.com/luis12duboqwe/Batallas-mediavales/pull/188) | Pruebas adversariales del scheduler, SIGTERM y GET con commit; no es una barrera integral. |
| [#202](https://github.com/luis12duboqwe/Batallas-mediavales/pull/202) | Nginx, PG15 y Docker reales; dos backends HTTP/WebSocket sintéticos y worker SQL, no procesos del juego. |
| [#204](https://github.com/luis12duboqwe/Batallas-mediavales/pull/204) | Alembic y seed reales con rol app cercado; sin backends ni workers del juego. |
| [#219](https://github.com/luis12duboqwe/Batallas-mediavales/pull/219) | Permisos experimentales y tráfico/colas de releases históricas y candidatas; no prueba el corte multiinstancia solicitado. |
| [#224](https://github.com/luis12duboqwe/Batallas-mediavales/pull/224) | Observador de solo lectura y huella de esquema; no autoriza acciones ni acredita configuración Nginx cargada. |
| [#231](https://github.com/luis12duboqwe/Batallas-mediavales/pull/231) | Matriz de privilegios y pruebas SQL; no certifica todos los servicios reales. |
| [#230](https://github.com/luis12duboqwe/Batallas-mediavales/pull/230) | PR independiente abierta: arranque controlado con HTTP y Socket.IO reales; no demuestra el corte multiinstancia. |

`ops/ci_g5_actual_reopen.py` tiene un cliente real HTTP/Socket.IO y
una cola consumida por el worker real, pero usa un único backend y worker.
Su documentación advierte que los escenarios finales requieren validación.
`ops/ci_g5_full_schema_restore.py` ensaya restauración PG15 por separado;
no conecta ese restore al snapshot ni a los procesos del fixture de reapertura.

## Bloqueos reproducibles

- `ActualReopenPort` recibe `writers` como mapa de servicio a un solo ID.
  Su recibo `_original_payload` rechaza incluso IDs distintos del mismo
  servicio. `DockerWriterFence`, en cambio, sí contempla réplicas; no se debe
  confundir ese soporte con un recibo de reapertura multiinstancia.
- `ActualReopenPort.restore_previous` rechaza la operación y
  `verify_previous_readonly` devuelve `False`. Por tanto, ese adaptador no
  puede demostrar el rollback real de la misma captura de un ensayo multiwriter.
- El planner exige coincidencia exacta de hash de esquema fuente/restaurado.
  [#235](https://github.com/luis12duboqwe/Batallas-mediavales/issues/235)
  y la PR independiente [#236](https://github.com/luis12duboqwe/Batallas-mediavales/pull/236)
  describen una discrepancia PG15 de representación; dos restauraciones
  iguales no demuestran equivalencia semántica con la fuente. No se relaja
  el hash ni se certifica adopción.

Regresiones sin Docker ni acceso a datos externos:

```sh
python -m pytest --noconftest -o addopts='' tests/test_g5_actual_multiwriter_blockers.py
```

Estas pruebas reproducen las restricciones existentes del fixture, no un
defecto demostrado en producción. No prueban el comportamiento de procesos
Docker, conexiones, trabajos en vuelo ni el contenido de un snapshot.

En esta sesión, sobre la base `6ee57a196db4f6a99f253e38771ac80227203044`
(descendiente verificado de `0e44e34ba122074ad45d5f43375f678fa3ec5809`),
la prueba anterior junto con `tests/test_g5_actual_reopen_receipt.py` y
`tests/test_g5_cutover_lifecycle.py` produjo **63 passed**. No se ejecutó
un laboratorio real ni se verificó una imagen backend en este HEAD.

## Interfaz necesaria para continuar

Un adaptador nuevo y revisado debe conservar un inventario inmutable por ID
completo, con servicio, imagen, configuración y política por réplica, y
rechazar altas, bajas, reemplazos y respuestas ambiguas antes de mutar
contenedores. Debe conectar `G5Preparation`/`G5Lifecycle` a los fences
existentes y a una restauración íntegra que consuma **el FD verificado del
mismo snapshot**, mantenga identidad y barreras y verifique datos y esquema.
Solo un rechazo de migración positivamente clasificado permite restaurar;
la reapertura requiere COMMITTED durable. La comparación de esquema no debe
debilitar el gate existente; cualquier equivalencia pendiente se resuelve
independientemente antes de afirmar adopción.

Quedan pendientes la imagen construida desde HEAD exacto y verificada por ID,
guard hosted-only, PG15 y red interna sin puertos, tráfico autenticado a dos
backends y dos workers reales, GET con efecto lateral, trabajos en vuelo,
carreras y reinicios, ausencia de sesiones/transacciones preparadas, limpieza
por identidad y ejecución completa de rollback/commit. Deben registrarse SHA,
resultados reales y límites; nunca sustituir actividad del worker por SQL
directo ni tratar la ausencia de esa evidencia como éxito.
