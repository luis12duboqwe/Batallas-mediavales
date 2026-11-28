# G5 — preparación multiinstancia real: evidencia parcial

**NO-GO.** El laboratorio no certifica rollback, adopción ni RPO=0.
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

## Laboratorio independiente

Ejecutar únicamente en un runner GitHub alojado, desde el checkout deseado,
con Docker local e imágenes PG15 y Nginx disponibles:

```sh
WORKSPACE_PRIVADO="$(mktemp -d)"
chmod 700 "$WORKSPACE_PRIVADO"
python -m ops.ci_g5_actual_multiwriter "$WORKSPACE_PRIVADO"
```

El laboratorio construye la imagen backend con `git archive` del HEAD, valida
su ID y etiqueta de revisión y ejecuta dos backends y dos workers con esa
misma imagen. Utiliza PG15 y una red interna desechable sin puertos publicados;
los roles, credenciales y jugadores son sintéticos. Nginx apunta al primer
backend; las escrituras y Socket.IO autenticado también se ejercitan
directamente en cada backend dentro de la red, no se afirma balanceo Nginx.

Se crean colas por HTTP, se adelanta exclusivamente su deadline sintético y
se comprueba su consumo por procesos worker reales. No se atribuye cada
trabajo a una réplica individual ni se afirma haber observado un job en vuelo.
Un GET autenticado marca un mensaje como leído. Un socket autenticado existente
se comprueba vivo tras cerrar admisión y se observa su desconexión al parar
escritores. El coordinador aplica fences existentes de Nginx, SQL y Docker;
comprueba sesiones y transacciones preparadas, rechazo explícito de login y
recibo versionado por ID de las cuatro réplicas antes y después del dump.

El descriptor del snapshot verificado se usa para restaurar una **base
testigo separada**, donde se comprueban el GET, ciudades y edificios
confirmados. Esto no es rollback de la fuente. Tras PREPARED se inyectan
reinicio del backend original y creación de una réplica extra, y se exige
detectar deriva, conservar las barreras y rechazar un registro HTTP. La
limpieza solo elimina identidades conocidas; un inventario ambiguo conserva
el directorio y requiere conciliación. No se prueba una carrera exhaustiva,
exclusión de administradores externos ni recuperación de crash.

Pruebas focalizadas:

```sh
python -m pytest --noconftest -o addopts='' \
  tests/test_g5_actual_multiwriter_receipt.py \
  tests/test_g5_actual_multiwriter_guards.py \
  tests/test_g5_actual_multiwriter_blockers.py tests/test_g5_docker_writer_fence.py
```

### Resultado observado

- Checkout ejecutado: `155123b65b8af9420c3bd1f022a2692f1e5dc347`, descendiente
  de la base sincronizada `dd7fbb2d3f47d4864afecdcefda22678c655fd93`.
- Imagen construida desde ese commit:
  `sha256:b581e4f9b4a38ee5b73032d047aa953dbf46c368cac5e4b97be11040ee0c83c8`.
- Snapshot verificado:
  `bee6e5a4a3f71a43e1ab353bf02ad550c7bca6b7e88146987ba127b29c197985`.
  La ejecución terminó en PREPARED con estado de salida 0 y eliminó el
  fixture; no se conservó el archivo y no se ejecutó rollback de la fuente.
- Las cuatro suites focalizadas anteriores dieron **49 passed** en la imagen
  backend. CodeQL para Python no reportó alertas.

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

Quedan pendientes la ejecución de rollback/commit sobre el mismo snapshot,
la equivalencia de catálogo y pruebas adicionales de trabajos en vuelo,
carreras y fallos. Nunca sustituir actividad del worker por SQL directo ni
tratar la ausencia de esa evidencia como éxito.

## Validación alojada

Se añade un ensayo obligatorio de esta evidencia parcial al job G5 operations recovery en la rama de revisión. Debe alcanzar PREPARED con procesos reales y limpiar el fixture; no acredita rollback ni RPO=0. CI del nuevo HEAD pendiente. PR listo para revisión únicamente para ejecutar el guard de CI existente; no fusionar ni certificar hasta revisión de alcance y resultados.
