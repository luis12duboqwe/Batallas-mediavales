# G5 — commit y reapertura de escritores 2+2

**NO-GO hasta una ejecución alojada satisfactoria de todos los escenarios.**
Este laboratorio es desechable y exclusivo de GitHub-hosted CI. No habilita
staging ni producción, no usa VPS, secretos reales ni datos reales, y no
certifica recuperación ante crash ni exclusión frente a administradores
privilegiados externos.

## Alcance e integración

`ops/ci_g5_multiwriter_commit.py` compone los contratos ya presentes en esta
rama: `G5Preparation`/`PreparationRequest` y `G5Lifecycle`, el recibo exacto
2 backend + 2 worker de `ci_g5_actual_multiwriter`, y las comprobaciones de
identidad, publicación, COMMITTED y admisión de `ci_g5_actual_reopen`.
No depende de la PR #243 ni requiere integrar o modificar su rama. Su interfaz
temporal depende de esos módulos del checkout actual; si una integración
posterior cambia sus firmas, debe conservar estos mismos contratos e
invariantes. No se modifican workflows, planner, producción ni PR ajenos.

La fixture construye la imagen desde el SHA del checkout, verifica su ID y
ejecuta PostgreSQL 15, Nginx, dos réplicas backend y dos workers en una red
Docker interna sin puertos publicados. Antes de migrar, deja datos sintéticos
en el esquema histórico `0019_privacy_active_unique` y comprueba HTTP y
Socket.IO reales. El recibo 2+2 conserva IDs, servicios, imagen, huellas de
configuración y políticas completas, sin guardar variables de entorno.

La secuencia usa Alembic y seed reales con rol de mantenimiento. Valida el
dump original con checksum y `pg_restore --list`, verifica en modo readonly
la revisión `0020_wonder_funding`, una fila histórica y el catálogo, y publica
un recibo durable e inmutable ligado a operación, SHA anterior/candidato,
hash del backup, revisión, catálogo, imagen y recibo 2+2. Solo entonces
`G5Lifecycle` persiste `COMMITTED_WRITERS_ALLOWED`. Bajo ese estado exacto y
su lock se habilita PostgreSQL; después se arrancan exclusivamente los cuatro
IDs originales, se restauran sus políticas exactas y se comprueba salud de
ambos backends, identidad/configuración e inventario 2+2. La admisión Nginx
se abre al final. No se restaura el snapshot después de COMMITTED; el fixture
comprueba que el API de restore lo rechaza.

Tras la reapertura, una escritura HTTP autenticada crea una cola y el proceso
worker real la consume; únicamente se adelanta el deadline sintético. En los
fallos posteriores a COMMITTED, las barreras se vuelven a cerrar, se exige
que el manifiesto siga COMMITTED y se conserva la escritura SQL confirmada.
La salida registra SHA exactos del checkout, imagen, backup y catálogo.

## Escenarios

El CLI acepta `success`, `precommit`, `publication-lost`, `start-failure`,
`health`, `policy-drift`, `receipt-altered`, `replica-replaced`,
`edge-failure`, `lost-response` y `lost-response-after-write`. Un error
posterior a COMMITTED no degrada el manifiesto ni autoriza rollback. El caso
`replica-replaced` crea solo una identidad backend detenida, confirma que se
rechaza antes de cualquier start y la elimina por ID verificado; nunca inicia
esa identidad. La regresión unitaria también simula reemplazo de ID y deriva
de política antes de cualquier acción Docker. Las pruebas existentes del
recibo multiwriter cubren inventarios con altas, bajas, duplicados y
reemplazos.
`start-failure` establece un fallo sintético del comando Docker en el siguiente
start después de una réplica ya iniciada; `lost-response` cubre el caso
distinto en que el start sí ocurrió y se pierde la respuesta.

Estos escenarios no prueban recuperación ante crash, carreras exhaustivas,
ni exclusión de administradores Docker/PostgreSQL externos. La detección de
deriva se basa en identidad/configuración exactas y recibos, nunca en una
observación puntual presentada como prueba de exclusión continua.

## Ejecución aislada

No se añade una llamada al workflow por el límite de alcance de este issue.
Para integrar temporalmente el ensayo en un job de GitHub-hosted CI, con
Docker local y las imágenes `postgres:15-alpine` y `nginx:1.28-alpine`:

```sh
set -euo pipefail
docker pull postgres:15-alpine
docker pull nginx:1.28-alpine
workspace="$(mktemp -d "$RUNNER_TEMP/g5-multiwriter-commit.XXXXXX")"
chmod 700 "$workspace"
for scenario in success precommit publication-lost start-failure health \
  policy-drift receipt-altered replica-replaced edge-failure lost-response \
  lost-response-after-write; do
  python3 -m ops.ci_g5_multiwriter_commit "$scenario" "$workspace"
done
rmdir "$workspace"
```

La imagen backend se construye desde el archivo Git del SHA fijado; el
adaptador exige `CI=true`, `GITHUB_ACTIONS=true` y
`RUNNER_ENVIRONMENT=github-hosted`. Si la limpieza no puede verificar las
identidades etiquetadas, conserva el workspace e informa el proyecto para
conciliación manual.

## Evidencia

Este checkout contiene la implementación y pruebas unitarias, pero no se ha
ejecutado el laboratorio Docker en GitHub-hosted CI desde este cambio.
Por tanto, el resultado sigue siendo **NO-GO** hasta que todos los escenarios
terminen correctamente en ese entorno y se revisen sus SHA y logs. No se
afirma certificación operacional con pruebas unitarias ni con el CI anterior.

## Validación alojada incorporada

El mantenedor integra los once escenarios en tres pasos del job G5 operations recovery, sin alterar los gates anteriores, tras sincronizar con main 7bc45b5d2bb23e13323f0e19a9ddb38071dfff34. Pendientes de CI y revisión exacta. NO-GO.

## Correcciones antes del primer CI real

Se eliminó la segunda restauración de políticas, se limita el cierre de emergencia a los cuatro escritores y se deshabilitan todas sus políticas antes de detenerlos. PostgreSQL, Nginx y el cliente permanecen activos para verificar el cierre. Se conserva y comprueba la identidad de las escrituras HTTP y el resultado worker tras el fallo posterior a escritura. El hash de catálogo usa el fingerprint existente que normaliza solo el token aleatorio de pg_dump, no predicados. Se añadieron regresiones focalizadas. El run 46217583973 rechazó el evento draft en el guard de admisión; no llegó a los escenarios nuevos. CI nuevo pendiente.

## Segunda revisión

El CI 46278835568 alcanzó el ensayo real y rechazó el runtime IP vacío de contenedores detenidos; además una prueba falló por mocks sin assert_closed. Se valida ahora la dirección estática IPAM para todos los miembros, runtime IP exacta para activos, ausencia de IP permitida solo en escritores detenidos. Se conserva nginx en el adaptador y se corrigen los mocks. Diez casos adicionales, pendiente CI del nuevo HEAD.
