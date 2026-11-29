# G5 multiwriter lifecycle: base de integración y trabajo pendiente

**NO-GO.** No se certifica #174, G5, RPO ni recuperación de producción.
Las pruebas de contrato locales no son un ensayo integral ni un adaptador
operativo. La evidencia de los componentes separados no demuestra el ciclo
multiwriter en la misma base.

## Base y dependencias

- Base original: `2e343deb69b9cb03a3184f3c58b93c4e71939750`.
- Base de integración del PR:
  `5578f6f05134eb4e7c2385790e7973b24535c81a`
  (`integration/g5-multiwriter-lifecycle-20261128`). Contiene ambos
  componentes y sus gates de CI. Esta base es solo de laboratorio: **no
  fusionar este PR directamente a main**.
- #239: `6b69ad4e49bf7d63fff512c37cdf5ae5125a0eab`, padre inmediato
  `1821d9d8eb7aaff5eab30520a70e0eaabf289213`. Su historia incluye la base.
  El [job 141143220757](https://github.com/luis12duboqwe/Batallas-mediavales/actions/runs/46197908222/job/141143220757)
  terminó correctamente para ese SHA, incluido el ensayo multiwriter parcial.
  No demuestra trabajo en vuelo ni restore de la fuente.
- #241: `27dba1b19c33b33e799a63cfc3d4622ac55e469f`, padre inmediato
  `495020a6cc9b57b8e9be046774b497ba9fac35c6`. Su historia incluye la base.
  Sus checks de G5 estaban en curso al revisar el cambio; no se atribuye
  ningún resultado a este SHA sin evidencia posterior.
- Los componentes están disponibles en la base de integración; disponer de
  ambos no significa que sus fixtures estén conectados a una misma fuente.

## Pruebas realizadas

Desde la raíz del repositorio:

```sh
python3 -m unittest discover -s tests -p 'test_g5_multiwriter_lifecycle.py' -v
```

Estas pruebas ejecutan `G5Lifecycle` y `CutoverStore` reales con un puerto
**sintético**, archivos locales temporales y barreras simuladas. Cubren
rechazo con consumo del descriptor capturado, sustitución por archivo de
igual contenido o mutación antes y durante el consumo, descriptor de otro
archivo, barrera incierta, fallo de restore, publicación y prohibición de
restore tras COMMITTED. Un fallo durante el consumo puede ocurrir después
de una mutación simulada: se comprueba que no se declara recuperación ni
se reabre, no que la mutación haya sido revertida. Ninguna prueba acredita
exclusión real, durabilidad de datos PG15, imágenes o recibos Docker.

`ops/ci_g5_multiwriter_lifecycle.py` aporta `PinnedBackup`, una pieza
independiente que mantiene un duplicado del FD de captura y comprueba su
identidad, checksum y coincidencia con el FD y la identidad del ciclo. No
ejecuta un fixture ni sustituye las verificaciones de fase, lock y ruta de
`CutoverStore`; tampoco acredita que dos fixtures compartan base o barreras.
Sus pruebas son locales y no constituyen una restauración PG15.
También contiene una comprobación puntual de identidad de fuente con
miembros de red múltiples: contenedor, red, volumen, instancia PG y OID
de base. Se apoya en el drenaje de #239 antes y después de la observación;
no demuestra exclusión continua ni conecta el restore de #241.
Las suites focalizadas del componente y sus dependencias existentes
completaron 115 pruebas y 6 subtests:

```sh
python -m pytest -q -o addopts= --noconftest \
  tests/test_g5_multiwriter_lifecycle_adapter.py \
  tests/test_g5_multiwriter_lifecycle.py \
  tests/test_g5_verified_restore_bridge.py \
  tests/test_g5_actual_multiwriter_guards.py \
  tests/test_g5_actual_multiwriter_receipt.py \
  tests/test_g5_actual_multiwriter_blockers.py
```

Como control separado, en el checkout
`e1bfa71befc50bf7ee20e61cf10d65f5ac961013`, GitHub-hosted y Docker
local desechable, se ejecutó el fixture existente
`python3 -m ops.ci_g5_verified_restore_bridge --scenario synthetic`:
`exact_restore_verified`, escritores cerrados y hash de catálogo de fuente
y restauración
`57f603f14e1104f34bf0fbd45e96e90bd949a46ffc0a18e457184c4efc3bfec3`.
Es únicamente evidencia del fixture sintético del puente, **no** de
multiwriter, job en vuelo, ni restauración de la base del fixture #239.
En el mismo checkout se ejecutaron también los escenarios existentes
`restore-failure` (`restore_failed_candidate_retained`) y `drift`
(`drift_refused_without_mutation`); ambos reportaron escritores cerrados y
sin autorización de producción. Son igualmente controles separados.
El escenario `historical` del mismo puente terminó cerrado con
`historical_exact_catalog_barrier_pending`: hash fuente
`24a00c2ca867737a84cfa8a284ac43030bde5e5f0a963d782a99d51a3e687ad7`,
hash restaurado
`ad45e17214b16dc1d0afe6a8260c43f51570391c54470756c6c2a7e98e14a5bb`.
Esta discrepancia no se sustituye por igualdad entre testigos ni autoriza
relajar el gate exacto.

## Bloqueos para el ensayo conjunto

1. Los fixtures disponibles aún son distintos.
   `Preparation.capture_snapshot` de #239 no conserva el FD ni la huella
   que exige `FixtureRestorePort` de #241. Componer ambos requiere un
   adaptador de laboratorio que conserve **el mismo** archivo, FD, base,
   volumen, roles e identidad durante preparación, migración y restore, y
   combine las comprobaciones continuas de ambos sin reabrir por nombre.
   El primero usa `game_migration_ci`, el segundo `g5_full_schema`; además
   el verificador de identidad del segundo exige una red con el contenedor
   de base como único miembro. No se deben omitir estas guardas para poder
   combinar los fixtures. Un testigo separado no es restauración de fuente.
2. El lock consultivo del scheduler usa una conexión distinta de la sesión
   ORM del job. Observar solo ese lock o dos procesos worker no prueba que
   haya una transacción del job en curso. Falta instrumentar una espera
   determinista del job real y correlacionar sesión, locks, cierre de acceso
   y resultado confirmado o rollback antes del snapshot, sin reemplazar el
   job con SQL de aplicación directo. El fence SQL existente termina las
   sesiones activas, por lo que este camino necesita comprobar explícitamente
   el rollback del job y conservar toda escritura ya confirmada.
3. Falta el camino de commit con candidato verificado en solo lectura,
   publicación durable y recibo exacto multi-réplica antes de reabrir;
   también faltan escritura posterior y rechazo de restore anterior con
   barreras y roles reales. Los resultados sintéticos anteriores no lo prueban.
4. El esquema histórico conserva el bloqueo de equivalencia de catálogo de
   #236. No debilitar el gate de hash exacto ni equiparar dos restores
   independientes; cualquier demostración mecánica con esquema sintético
   debe identificarse como tal.
5. Quedan por ejecutar los casos adversariales reales de deriva, restore
   fallido, FD manipulado o reemplazado y mantenimiento incierto, con
   `RECOVERY_REQUIRED` y sin reapertura. También faltan límites de tiempo,
   aislamiento y limpieza por ID, logs y SHA del ensayo conjunto.

El ensayo conjunto debe ejecutarse únicamente sobre la base de integración,
en Docker local desechable de GitHub-hosted CI. Sin esa evidencia no hay
resultado integral PASS ni autorización de activación.

## Integración — prueba real de trabajo en vuelo (CI pendiente)

En esta rama aislada se añade un hook opcional al fixture #239; su modo por defecto no cambia. La prueba crea una segunda mejora por HTTP, bloquea la fila de almacén en una transacción de mantenimiento exclusivamente sintética, adelanta el vencimiento y observa `pg_stat_activity` con IP de una de las dos réplicas worker, transacción activa, espera de lock y `pg_blocking_pids` apuntando al titular exacto. Revalida el PID antes de activar el fence SQL. El fence puede terminar primero al titular o al worker; ambos resultados atómicos son válidos (cola original preservada o nivel incrementado y cola consumida). Se rechazan estados parciales y se exige que el testigo del snapshot conserve el estado cerrado de fuente. No demuestra aún restore de la fuente ni reapertura integral. Se añade regresión focalizada y se activa el ensayo real en el workflow de esta rama. No trasladar este hook a main sin revisión.

## Evidencia del trabajo en vuelo y siguiente ensayo

Job alojado 141157537507, run 46202444107, HEAD de PR fdbec1efe9d092c3371a1783a2a822618d981ca4 (checkout merge 1bb3eb9a843c5045b1c39e7b734301138f542752): transacción real observada antes del fence, rollback del job no confirmado, cola preservada y testigo igual al estado cerrado. Nueva prueba de restauración en la misma fuente: usa el mismo fixture de dos backends y dos workers, G5Lifecycle, recibo fijado desde captura, inventario completo antes/después, rechazo SQL sintético positivamente clasificado, restore transaccional desde FD verificado, y comprobación de identidad y barreras. Solo acepta la recuperación exacta o informa discrepancia de catálogo limitada al índice previamente investigado sin autorizar reapertura; no prueba una migración Alembic fallida real ni el camino de commit. CI y revisión pendientes. G5 NO-GO.

## Validación integral y cambio de base

PR HEAD `1b90032071d934d69cec0f43325ea24e8e9bd7cc`, checkout `3b7918a45077d3c99d04ffc0538ee5cc3da988a8`: Validation 46203689195 (8/8), Independent journeys 46203689260, backend 1897 passed/49 skipped y Codex sin hallazgos. Job 141161449021 confirmó `same_source=true`, `writers_closed=true`, `source_restored_exact_catalog_barrier_pending`, rollback de job no confirmado y cola preservada. Comparación tipada y metadatos del índice verificadas; hash exacto todavía diferente. No autorización de producción ni reapertura. Las dependencias #239 y #241 están ahora fusionadas en main `1071fe70f59d1521108bc90efec8de70c9fdfdca`; comprobadas las nueve huellas de archivos de la antigua base de integración, idénticas a main. Se cambia la base del PR a main para revisión de este alcance exclusivamente de laboratorio; no fusionar sin CI del nuevo HEAD y revisión independiente. El commit/reopen y adversarios adicionales quedan pendientes de la certificación G5.
