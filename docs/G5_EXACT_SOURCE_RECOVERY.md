# G5 exact same-source recovery rehearsal

`ops/ci_g5_exact_source_recovery.py` is a hosted-CI-only, disposable PG15
rehearsal. It reuses the real 2+2 backend/worker fixture, its durable edge and
database write barriers, the pinned backup descriptor, and `G5Lifecycle`.
It does not change workflows, production paths, or the successful 0020 upgrade
path. It is not production authorization.

The rehearsal captures the complete row and sequence inventory, catalog dump
fingerprint, database/schema ACL evidence, the application-role identity,
extensions, target-index metadata, dependency graph, and typed index predicate
before the source archive is captured. An independently provisioned PG15
witness restores that same verified archive first. It must retain the same
non-target catalog, data, index metadata, dependencies, extensions, role and
typed predicate; then it reconstructs the known 0019 index and verifies exact
catalog and data fingerprints.

Only the reviewed `0019_privacy_active_case_uniqueness.py` index operation is
approved for reconstruction. The SQL is derived from and checked against its
original index name, table, ordered key columns, uniqueness and both dialect
predicates. The same-source restore drops/recreates that one index using the
original predicate inside the existing restore transaction. The archive is
verified from the descriptor held under `CutoverStore`'s restore lock, the
source container/database/volume/system identifier and role remain pinned, and
the barriers stay closed. No casts are stripped and no other catalog objects
are normalized.

After the transaction commits, the adapter requires exact row, sequence,
database, namespace, catalog, and fingerprint equality plus exact index
metadata/dependency evidence and typed predicate acceptance. A post-commit
mismatch cannot roll back that already committed transaction: it leaves the
source fenced in `RECOVERY_REQUIRED` and the rehearsal fails. This path never
reopens writers. No restore is attempted after
`COMMITTED_WRITERS_ALLOWED`.

Run only in a GitHub-hosted CI job with Docker and the repository's existing
Python dependencies:

```bash
workspace="$(mktemp -d "$RUNNER_TEMP/g5-exact-source.XXXXXX")"
chmod 700 "$workspace"
python3 -m ops.ci_g5_exact_source_recovery "$workspace"
rmdir "$workspace"
```

For the hosted PG15 adversarial matrix, set the explicit opt-in and use a
mode-0700 workspace that is retained for inspection:

```bash
workspace="$(mktemp -d "$RUNNER_TEMP/g5-exact-source.XXXXXX")"
chmod 700 "$workspace"
export G5_EXACT_SOURCE_RECOVERY_LIVE=1
export G5_EXACT_SOURCE_RECOVERY_WORKSPACE="$workspace"
python3 -m pytest --noconftest -q -o addopts= \
  tests/test_g5_exact_source_recovery.py -k hosted_pg15
```

The matrix covers successful recovery, restore-transaction rollback with the
candidate retained, post-commit mismatch, verified-descriptor mismatch, and
wrong predicate/DDL rejection on the independent witness. Expected fail-closed
cases intentionally retain their Docker fixture and workspace evidence; do
not remove that workspace until reviewed. The runner's `--scenario` option
selects one of `success`, `restore-transaction-failure`,
`postcommit-mismatch`, `fd-mismatch`, `wrong-predicate`, or `wrong-ddl`.

The runner refuses non-hosted environments and creates no public port or
external resource. A failed transactional restore leaves the candidate state
and fixture evidence for diagnosis; it does not clean up an uncertain source.
The maintainer must separately review and integrate any workflow invocation.

## Ajuste del control de reconstrucción

El ensayo alojado 46536510756 alcanzó el testigo reconstruido y rechazó la igualdad byte a byte de evidencia interna pg_node_tree. La comparación #247 ya valida ambos árboles tipados y los literales fijos, sin requerir posiciones de parser iguales. Se mantiene igualdad exacta del catálogo completo, fingerprint del planner, filas, secuencias, ACL, dependencias e identidad; se exige forma de migración original en post-restore. La evidencia raw de la fuente sin mutar sigue siendo exacta. Nueva regresión y CI pendientes.

## Evidencia alojada 1 de diciembre

HEAD 379dab12efac8dbd2dbbc260c2345aab4b53e47c, Validation 46541139144 job 142279813436: success, restore-transaction-failure y postcommit-mismatch aprobados. Source/restored hash exacto e52c9d7b99f3ec455631eec44934ee7c0ad8ceb7765462cb3e80220d407ce12b en caso positivo; mismo contenedor/volumen/rol y escritores cerrados. fd-mismatch falló por descriptor temporal vacío y sin enlace, antes del control de identidad. Nuevo adversario usa archivo privado con enlace y contenido; no modifica PinnedBackup. Tres casos restantes pendientes. Codex agotó cuota de revisiones; no se certifica el PR.

## Evidencia de rechazo en la misma consulta

Validation 46747114552, job 142999800887: restauración exacta positiva y fallo transaccional aprobados. El escenario siguiente rechazó el fence; diagnóstico posterior indicó cero sesiones, limit=0, NOLOGIN y sin prepared xacts. No demuestra la causa original. Se añade adaptador exclusivo SourceRestorePort que ejecuta la expresión CASE original sin modificación, junto a snapshot sanitizado en la misma consulta, y devuelve el mismo escalar; cero sigue rechazado, sin reintentos o terminación. Tres regresiones. La barrera no se debilita y la causa sigue pendiente de evidencia.

## Observación de concurrencia interna de PostgreSQL (2026-12-01)

La ejecución 46765779608 (job 143065947165, HEAD e2db5d0a49a56c317ad304beb0f536f849d18c83) identificó en la misma sentencia que rechazó el fence un `autovacuum worker` activo, no una sesión del ejecutor. Una muestra posterior sin sesiones no autoriza continuar. El laboratorio desechable de recuperación de la fuente inicia PG15 con `autovacuum=off` y comprueba el ajuste antes de crear la base; los ensayos multiwriter sin recuperación mantienen su configuración normal. No se modifica el fence, no se reintenta tras su rechazo ni se excluye ninguna clase de sesión. PostgreSQL puede ejecutar vacuum de emergencia incluso con el ajuste deshabilitado; se rechaza también.

Este control experimental separa la reconstrucción exacta del trabajo de mantenimiento interno del motor. **No demuestra que una instalación real con autovacuum habilitado pueda completar el corte de forma segura.** Antes de G5 debe definirse y probarse una política operativa de mantenimiento y drenaje verificable; no desactivar autovacuum en staging ni producción como consecuencia de este ensayo. No se ha autorizado ninguna reapertura ni despliegue.
