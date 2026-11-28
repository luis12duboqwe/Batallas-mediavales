# G5 multiwriter lifecycle: trabajo independiente y bloqueo de integración

**NO-GO.** No se certifica #174, G5, RPO ni recuperación de producción.
Este cambio contiene pruebas de contrato locales, no un ensayo integral ni
un adaptador operativo. No se han ejecutado writers, migraciones, restores
PG15 ni contenedores para este cambio.

## Base y dependencias

- Base de trabajo: `2e343deb69b9cb03a3184f3c58b93c4e71939750`.
- #239: `6b69ad4e49bf7d63fff512c37cdf5ae5125a0eab`, padre inmediato
  `1821d9d8eb7aaff5eab30520a70e0eaabf289213`. Su historia incluye la base.
  El [job 141143220757](https://github.com/luis12duboqwe/Batallas-mediavales/actions/runs/46197908222/job/141143220757)
  terminó correctamente para ese SHA, incluido el ensayo multiwriter parcial.
  No demuestra trabajo en vuelo ni restore de la fuente.
- #241: `27dba1b19c33b33e799a63cfc3d4622ac55e469f`, padre inmediato
  `495020a6cc9b57b8e9be046774b497ba9fac35c6`. Su historia incluye la base.
  Sus checks de G5 estaban en curso al revisar el cambio; no se atribuye
  ningún resultado a este SHA sin evidencia posterior.
- Ambas ramas siguen abiertas e independientes. No se han fusionado en esta
  rama, ni se ha creado o ejecutado una rama de integración temporal.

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

## Bloqueos para el ensayo conjunto

1. El snapshot de #239 y el restore de #241 proceden de fixtures distintos.
   `Preparation.capture_snapshot` de #239 no conserva el FD ni la huella
   que exige `FixtureRestorePort` de #241. Componer ambos requiere un
   adaptador de laboratorio que conserve **el mismo** archivo, FD, base,
   volumen, roles e identidad durante preparación, migración y restore, y
   combine las comprobaciones continuas de ambos sin reabrir por nombre.
   Un testigo restaurado separado no es restauración de la fuente.
2. El lock consultivo del scheduler usa una conexión distinta de la sesión
   ORM del job. Observar solo ese lock o dos procesos worker no prueba que
   haya una transacción del job en curso. Falta instrumentar una espera
   determinista del job real y correlacionar sesión, locks, cierre de acceso
   y resultado confirmado o rollback antes del snapshot, sin reemplazar el
   job con SQL de aplicación directo.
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

Tras la revisión de las dependencias, el mantenedor deberá combinar sus
commits exactos en una rama temporal separada y ejecutar allí el ensayo
únicamente en Docker local desechable de GitHub-hosted CI. Sin esa evidencia
no hay resultado integral PASS ni autorización de activación.
