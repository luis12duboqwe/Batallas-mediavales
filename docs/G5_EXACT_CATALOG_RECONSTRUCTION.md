# G5 — reconstrucción exacta del índice PG15

**NO-GO.** No se ha demostrado la recuperación del hash exacto ni se ha
implementado un procedimiento de reparación. El planner conserva su
comparación exacta; este resultado no autoriza adopción, reapertura ni
despliegue. Los ensayos siguientes son observaciones manuales, no un gate de CI.

## Ensayo limitado

En un runner GitHub hospedado, checkout
`3cb1da8dd2178f01720e436418b973cb896e5305`, se construyó la imagen backend
desde ese checkout (ID
`sha256:df6d09a7826d7bc6a9bc938d710871742104678da47626f19ddaca4eb875a9cd`).
Se usó Docker local y `postgres:15-alpine` (PG 15.20; digest de imagen
`sha256:71280c83ff4f237f613c69f706729310e1ab65f70f6c06824bc53ba6b7480875`).
No se utilizaron datos ni servidores reales.

Para cada revisión, el fixture existente ejecutó las migraciones reales,
sembró datos sintéticos, cerró el fence y capturó un archivo custom en un
directorio temporal. Se verificó el descriptor del archivo y se restauró en
un clúster desechable distinto. Antes de intentar reconstruir, se compararon
contra la fuente los datos de todas las tablas, estado de secuencias, DB y
namespace; el inventario del índice, extensiones y comparación tipada del
predicado también coincidieron dentro de los límites de los helpers
existentes. Se comprobaron las identidades y el fence, y la fuente permaneció
sin cambios. El inventario no demuestra toda la semántica interna del catálogo.

La columna «planner» es el SHA-256 de `_schema_fingerprint` sobre el
`pg_dump --schema-only --no-owner --no-privileges`; no es un hash de planes
de consultas. Se muestran ambos hashes reales, sin normalización adicional:

| Revisión | Tablas / secuencias | Planner fuente | Planner restaurado |
|---|---:|---|---|
| `0019_privacy_active_unique` | 50 / 48 | `24a00c2ca867737a84cfa8a284ac43030bde5e5f0a963d782a99d51a3e687ad7` | `ad45e17214b16dc1d0afe6a8260c43f51570391c54470756c6c2a7e98e14a5bb` |
| `0020_wonder_funding` (head) | 52 / 50 | `e52c9d7b99f3ec455631eec44934ee7c0ad8ceb7765462cb3e80220d407ce12b` | `3e4a32480af46d22cb5e033c67666b785d5418998d16fefda0935864e45301fb` |

Los hashes del catálogo canónico de bloques fueron, respectivamente, para
0019 fuente/restaurado
`d2551b7063d0b681a24f44b48cac45f0aa3448d93032e44168860afed4176098` /
`1ded04a4926317ff9970d6b5fb96cf04d31f269648eaa4eed2688d12dc8c1c03`
y para 0020
`4d4d612c8c1b0cd058008fcb0b5aed0497e389070da6c7f3c3e6b68bd65c3027` /
`b9fa303fe231b9c895a439ca52c6e76906fecb1fc647ecec80022996bb02d975`.
Los SHA-256 de los archivos custom fueron
`07b3c7c9bd215a01cd4c1f7254e0f4a48ad0496f7c94e2d9e8347e868c90dbce`
y `b5af218949bf4ff542251a24d5c020750dae594b0ca131c4ea4cd57c28cb5efc`.

En cada restauración se ejecutó una única transacción que eliminó el índice
conocido y lo recreó sobre `public.support_cases (requester_id, subject)` como
único, usando el valor literal de `PRIVACY_PREDICATE` de la migración 0019.
Se observó `pg_get_indexdef` y `pg_index.indpred::text` en esa misma sesión y
se ejecutó **ROLLBACK**, no COMMIT. La definición presentada por PostgreSQL
coincidió con la fuente en ambas revisiones, pero el árbol interno crudo no:

| Árbol `indpred::text` | SHA-256 (ambas revisiones) |
|---|---|
| Fuente | `f8af343795092ed61dc783dde0ee142a1b56540dc42d68edcfc2eccaf4c836a2` |
| Restaurado antes de reconstruir | `4abe97b6e209ae5929ea8f5a541f9fd3cbbb28a1d457532d1eb0f80bc70e2a0b` |
| Recreado dentro de la transacción | `5a72c017200a89ff4ab5865aee4a32322269f9bbc154e01aae8dcc09f86041b2` |

Tras el rollback se verificaron de nuevo inventario, hash del planner y árbol
del índice restaurado, sin cambios. Los recursos y archivos temporales se
eliminaron. No se afirma que la diferencia del árbol sea semántica: tampoco se
ha establecido su causa. La sentencia usada reproduce el predicado y claves
de 0019, pero no se ha capturado y reproducido byte a byte el SQL emitido por
Alembic. No se ensayó la variante de casts explícitos.

Las pruebas existentes `test_g5_catalog_equivalence_predicate.py` y
`test_g5_catalog_equivalence_ci.py` se ejecutaron en la imagen backend con
checkout montado solo lectura y red deshabilitada: 87 aprobadas, 3 omitidas
(opt-in PG15). La observación manual anterior no sustituye pruebas adversarias.

## Barrera y alternativa

`pg_dump` usa otra sesión y no observa la reconstrucción sin confirmar. Por
ello no se midieron ni el catálogo completo ni el hash del planner con el
índice recreado: una definición visible igual no prueba que el dump completo
o su orden sean idénticos. Confirmar primero y comprobar después tampoco
garantiza rollback si falla la comprobación. En particular, no se verificaron
en este ensayo constraints, dependencias internas completas ni metadata del
índice recreado dentro de la transacción, ni los casos negativos solicitados
de predicado, índice, dependencias, deriva, duplicados y fallo de reconstrucción.

Como siguiente investigación, diseñar y revisar un laboratorio automatizado
que capture el SQL exacto de Alembic y pruebe tanto ese SQL como casts
explícitos únicamente en destinos desechables independientes, con comprobación
contra la fuente previa al snapshot y rechazo de todos los casos negativos.
Deberá definir cómo descartar atómicamente un destino fallido y cómo comprobar
el hash real tras una reconstrucción confirmada sin extrapolar ese resultado a
la fuente real. Hasta entonces, conservar el gate exacto y el NO-GO.
