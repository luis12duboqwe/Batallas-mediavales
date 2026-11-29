# Puente de restauración verificada: laboratorio PG15

Este ensayo es exclusivamente para GitHub-hosted CI, con Docker local y una
base PG15 desechable. No es un adaptador de despliegue, una recuperación
operativa, una certificación G5 ni autorización para abrir escritores. No
conecta con VPS, bases existentes o credenciales reales.

## Alcance e interfaz

`FixtureRestorePort` implementa los callbacks de `G5Preparation` y
`G5Lifecycle` sobre el fixture de `ci_g5_full_schema_restore`. Crea y mantiene
abierto el archivo del snapshot para fijar su identidad; la restauración
consume exclusivamente el descriptor que entrega `verify_restore_allowed`,
comprobando además identidad, tamaño y digest con `Snapshot.read_verified`.
No reabre la ruta para restaurar ni reemplaza la base. El rechazo provocado es
un error SQL conocido, con el ejecutor terminado; excepciones genéricas no se
clasifican como `MigrationRejected`.

El ensayo comprueba identidad del contenedor, red interna, volumen, instancia
PG, base y rol; cierre del rol, límite de conexiones y ausencia de sesiones y
transacciones preparadas; inventario y alcance del catálogo. La restauración
es transaccional en `public`, mediante los helpers existentes, y valida filas,
secuencias, metadatos y catálogo. El proceso termina en `RECOVERY_REQUIRED`,
incluso después de restaurar correctamente. No implementa publicación ni
reapertura.

El fixture no demuestra exclusión frente a un administrador de Docker o
PostgreSQL externo: la continuidad solo se ensaya dentro del entorno aislado
controlado por el laboratorio. La limpieza usa las identidades capturadas; si
no puede verificarlas, falla y conserva los recursos en vez de eliminar un
posible reemplazo.

## Ejecución

Requiere `CI=true`, `GITHUB_ACTIONS=true`, `RUNNER_ENVIRONMENT=github-hosted`,
Docker en `/var/run/docker.sock` y la imagen `postgres:15-alpine`. El caso
histórico construye su imagen local desde el árbol Git del SHA exacto, sin
utilizar una etiqueta preexistente ni archivos no confirmados:

```sh
python -m ops.ci_g5_verified_restore_bridge --scenario synthetic
python -m ops.ci_g5_verified_restore_bridge --scenario restore-failure
python -m ops.ci_g5_verified_restore_bridge --scenario drift
python -m ops.ci_g5_verified_restore_bridge --scenario historical
python -m pytest --noconftest -o addopts='' \
  tests/test_g5_verified_restore_bridge.py tests/test_g5_cutover_lifecycle.py \
  tests/test_g5_full_schema_restore_safety.py tests/test_g5_logical_clone.py
```

`synthetic` verifica restauración real e igualdad exacta del hash de catálogo
del observador (`pg_dump --schema-only --no-owner --no-privileges`).
`restore-failure` comprueba que un fallo dentro de la transacción conserva el
candidato. `drift` comprueba que un cambio no previsto se rechaza sin mutación.
`historical` crea el esquema real 0019 y reporta la diferencia de hash como
`historical_exact_catalog_barrier_pending`; si los hashes coinciden, verifica
igualmente la igualdad completa antes de informar éxito. No usa el catálogo
testigo normalizado como sustituto del gate exacto del planner.

## Resultados de referencia

En el checkout base `02b22992c9e700e9fce388f87a83a2508c8d0eb1`
(descendiente de `2e343deb69b9cb03a3184f3c58b93c4e71939750`), con los archivos
de este laboratorio en el árbol de trabajo y PG15 desechable:

* `synthetic`: restauración verificada, hash fuente y restaurado
  `57f603f14e1104f34bf0fbd45e96e90bd949a46ffc0a18e457184c4efc3bfec3`.
* `restore-failure`: transacción fallida, candidato conservado.
* `drift`: restauración rechazada sin alterar la deriva.
* `historical`: filas y secuencias recuperadas, pero hash fuente
  `24a00c2ca867737a84cfa8a284ac43030bde5e5f0a963d782a99d51a3e687ad7`
  distinto del restaurado
  `ad45e17214b16dc1d0afe6a8260c43f51570391c54470756c6c2a7e98e14a5bb`.
  La barrera de equivalencia histórica sigue pendiente de #236.
  La repetición construida desde `git archive` del commit
  `2df80b08b14566432d739bea9a02072bb7818173` produjo los mismos hashes.
* 95 pruebas focalizadas aprobadas, incluidas las pruebas preexistentes del
  ciclo y los guards del fixture.

Los hashes son evidencia de esta ejecución y pueden variar con versiones de
imagen o catálogo; no son valores de autorización.

## Integración futura con #239

Un integrador debe aportar un inventario y recibo auditables, drenaje y
exclusión continua de todas las instancias y canales privilegiados, identidad
durable del objetivo y evidencia independiente de backup y restauración.
Debe conservar el contrato de FD del ciclo y el gate exacto del planner. Este
ensayo no modifica ni sustituye esos componentes, no prueba recuperación tras
caída del proceso y no resuelve la equivalencia histórica de #236.

## Validación alojada

La rama de revisión incorpora los cuatro escenarios reales al job G5 operations recovery. La ejecución debe terminar con las barreras cerradas y sin autorización de producción; el caso histórico conserva el hash exacto como bloqueo si difiere. CI del nuevo HEAD pendiente. PR listo para revisión exclusivamente para ejecutar CI; no constituye autorización de merge ni certificación.
