# G5 — reconstrucción exacta del índice PG15

**NO-GO para producción.** Un ensayo desechable ha recuperado el hash exacto
con el SQL de la migración, pero se ejecutó con el checkout modificado y no
certifica el código final ni un procedimiento de reparación real. El planner
conserva su comparación exacta; esto no autoriza adopción, reapertura ni
despliegue. El mantenedor decide si añade un gate de CI.

## Ensayo ejecutable posterior

`ops.ci_g5_exact_catalog_reconstruction` usa únicamente fixtures PG15 de
GitHub-hosted CI y Docker local. Captura en el log de la fuente desechable el
`CREATE UNIQUE INDEX` emitido por Alembic y exige que sus bytes coincidan con
el SQL fijo permitido. Restaura el archivo custom mediante descriptor
verificado; cada variante se ejecuta en una transacción en un destino nuevo,
independiente y cercado. El destino se descarta después, tanto si el hash
coincide como si no. No se ejecuta SQL arbitrario ni se modifica una fuente
real. Se comparan con la fuente anterior al snapshot los datos y secuencias,
catálogo canónico, fingerprint existente, metadata del índice, dependencias,
extensiones y predicados tipados. El hash del árbol crudo es solo diagnóstico:
puede incluir posiciones de análisis y OIDs locales.

En un runner hospedado PG 15.20, con HEAD
`3b36c9df77d66c768bd9d1ce6a5f9449c5b0a2b2` **y árbol de trabajo sucio**, la
imagen backend construida desde `git archive` de ese HEAD tenía ID
`sha256:125411bbbe72df2983fddbccdd546b094d1dfb4217bfb5d7b9207b26d7d39cfd`.
El SQL registrado coincidió con el literal permitido. Los resultados fueron:

| Revisión | Fingerprint fuente y tras replay de migración | Antes de replay y tras casts explícitos | Catálogo canónico tras replay / casts |
|---|---|---|---|
| 0019 | `24a00c2ca867737a84cfa8a284ac43030bde5e5f0a963d782a99d51a3e687ad7` | `ad45e17214b16dc1d0afe6a8260c43f51570391c54470756c6c2a7e98e14a5bb` | igual / distinto |
| 0020 | `e52c9d7b99f3ec455631eec44934ee7c0ad8ceb7765462cb3e80220d407ce12b` | `3e4a32480af46d22cb5e033c67666b785d5418998d16fefda0935864e45301fb` | igual / distinto |

El ensayo observó 50 tablas y 48 secuencias en 0019, y 52 y 50 en 0020.
Los SHA-256 de los archivos custom fueron
`9e8254c94d275f8d9253fcaf2350d82da4b95926b63e2a0de0a543a81eb045e3` y
`000bccc8d3e42c5c083b8e282dee1815b15d84e07ec4a1f9c7add8a1d89c1698`.
El proceso terminó con código 0, pero **el código probado no era la versión
final de estos archivos** y no se conservó su checksum. Se añadieron después
comprobación de dependencias salientes, gate de fallback y hashes de árboles.
También se cambiaron después el arranque y el ejecutor para fijar las
operaciones a IDs inmutables de Docker y el archivo se trasladó a un descriptor
anónimo verificado. No se ha repetido el ensayo completo
con un commit limpio ni se han verificado en vivo todos sus resultados con
esas modificaciones posteriores. La etiqueta de imagen no autentica por sí
sola la procedencia; el ensayo no certifica semántica completa del catálogo,
backup externo, aislamiento de administradores ni condiciones de producción.

Tras las últimas modificaciones, las pruebas enfocadas informaron 60 aprobadas
con el caso PG15 opt-in y, sin él, 59 aprobadas y una omitida, sobre el árbol
de trabajo sucio. Una ejecución anterior informó un fallo en la comprobación
de cleanup de un destino alterado; se corrigió y la ejecución posterior pasó.
La primera prueba del nuevo arranque también falló cerrada debido a un campo
de red vacío antes de arrancar; se corrigió, se eliminó el fixture identificado
y la repetición pasó. No se debe presentar esto como CI verde de un commit limpio.

Para repetir en el runner hospedado, se requieren la imagen PG15 fijada local y
una imagen backend construida desde el commit exacto y etiquetada
`bm-g5-full-schema-head:<SHA>`. El laboratorio verifica y fija los IDs de las
imágenes; no autentica por sí mismo la procedencia de la etiqueta.

```sh
docker --host unix:///var/run/docker.sock pull postgres@sha256:71280c83ff4f237f613c69f706729310e1ab65f70f6c06824bc53ba6b7480875
python -m ops.ci_g5_exact_catalog_reconstruction
G5_EXACT_LIVE=1 python -m pytest --noconftest -o addopts='' \
  tests/test_g5_exact_catalog_reconstruction.py
```

El primer comando devuelve éxito solo cuando al menos una variante de cada
revisión pasa el gate exacto; incluso entonces emite `NO-GO` para producción.
Los rechazos de árbol, metadata y deriva tienen cobertura en pruebas aisladas;
el ensayo vivo de adversarios no sustituye la validación en un commit limpio.
El directorio privado `.g5-exact-private` queda vacío al terminar; el archivo
custom no tiene nombre y se elimina al cerrar el descriptor. Se requiere un
sistema de archivos con soporte de `O_TMPFILE`.

## Ensayo anterior limitado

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

## Límite del ensayo anterior

`pg_dump` usa otra sesión y no observa la reconstrucción sin confirmar. Por
ello no se midieron ni el catálogo completo ni el hash del planner con el
índice recreado: una definición visible igual no prueba que el dump completo
o su orden sean idénticos. Confirmar primero y comprobar después tampoco
garantiza rollback si falla la comprobación. En particular, no se verificaron
en este ensayo constraints, dependencias internas completas ni metadata del
índice recreado dentro de la transacción, ni los casos negativos solicitados
de predicado, índice, dependencias, deriva, duplicados y fallo de reconstrucción.

El ensayo posterior evita esa barrera confirmando únicamente en destinos
desechables. Falta repetir el código final desde un commit limpio, verificar
los casos adversarios restantes en PG15 y revisar sus límites antes de
considerar cualquier uso fuera del laboratorio. El gate exacto y el NO-GO
permanecen.

## CI limpio verificado

PR HEAD 3cfad5765d696fd810967caae5a8482bf78789b3, merge checkout e033dfc343fc3f4213f5e99fe09c4932a78a88c5, Validation 46293345148 8/8, Independent journeys 46293345136, Codex sin hallazgos. Job 141444705661: checkout_dirty=false, PG15.20; replay migration exact_verified=true, canonical_schema_exact=true y planner_fingerprint_exact=true para 0019 y 0020; casts explícitos rechazados; 60 pruebas live aprobadas. Resultados de destinos desechables, no de restauración en la misma fuente, no producción. Se sincroniza con #245 fusionado; CI nuevo pendiente.
