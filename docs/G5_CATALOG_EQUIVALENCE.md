# G5 — investigación de equivalencia de catálogo PG15

**NO-GO para el esquema completo.** La comparación es experimental y limitada
al catálogo observado en el fixture. No cambia la exigencia de igualdad exacta
del planner, no proporciona un hash equivalente ni autoriza adopción o
despliegue.

## Observación en el fixture

En un runner GitHub hospedado se usaron `Fixture` de
`ops.ci_g5_full_schema_restore` y `identity`, `require_distinct` y
`restore_empty` de `ops.ci_g5_logical_clone`: fuente migrada hasta 0019,
semilla y escritura app confirmada, barrera cerrada y un mismo archivo custom
verificado restaurado en dos clústeres PG15 desechables distintos. El
inventario de la fuente no cambió durante el ensayo. Los recursos del fixture
se eliminaron al finalizar. Esta inspección puntual no constituye una
validación automatizada ni conserva un recibo completo de identidad y datos.

Para el índice parcial `uq_support_privacy_active_user_subject`,
`pg_get_indexdef`, `pg_get_expr` y `pg_index.indpred` mostraron:

* Fuente: un `ARRAYCOERCEEXPR` convierte el array de `varchar` a `text[]`.
* Ambas restauraciones: un `ARRAYEXPR` de `text` con un `RELABELTYPE` por
  constante. La presentación de los casts en SQL también difiere.

La coincidencia entre las dos restauraciones no prueba que cualquiera de
ellas conserve la semántica de la fuente. Tampoco basta sustituir texto,
eliminar casts o comparar OID numéricos entre clústeres. Cualquier regla de
equivalencia tendría que verificar tipos, collations, operadores, conversiones
y constantes, identificar las referencias de catálogo sin alias de OID y
rechazar formas desconocidas.

## Contrato limitado

`ops.g5_catalog_equivalence.compare_predicates` admite únicamente el árbol
PG15 específico de una conjunción ordenada de dos `= ANY` sobre las columnas
`status` y `subject` de tipo `varchar`, con encoding UTF8 y la misma
configuración de collation observada en ambas bases. Admite la conversión binaria
`varchar` → `text` de un array unidimensional no vacío de constantes no nulas,
comparando sus valores y orden, tipos, typmods y collation. Verifica en ambos
catálogos la identidad y firma del operador builtin `text = text`, su función
inmutable interna, los tipos, la conversión binaria y la collation por defecto.
No acepta otros nodos, campos, casts, operadores o collations: el rechazo
incluye representaciones equivalentes no contempladas. Los OID numéricos
esperados no bastan sin comprobar las identidades de los objetos builtin.

`ops.ci_g5_catalog_equivalence` restaura el mismo archivo verificado en dos
clústeres distintos mediante los fixtures existentes. Compara los datos,
secuencias, propiedades de DB y namespace, los bloques del dump y las partes
no correspondientes al predicado del índice. Solo admite la diferencia del
predicado después de comprobarlo independientemente frente a cada restauración;
mantiene por separado los hashes reales de fuente, testigo y clon. Rechaza la
ausencia o ambigüedad del bloque, cambios ajenos al predicado y deriva observada
de identidad, barrera o inventario. La comparación no debe usarse como fuente
de un `schema_sha256` compartido para el planner.

Para el ensayo se necesita el runner GitHub hospedado, Docker en
`unix:///var/run/docker.sock`, la imagen `postgres:15-alpine` y la imagen
backend construida desde el HEAD exacto con la etiqueta
`bm-g5-full-schema-head:<HEAD>`. Ejecutar desde la raíz:

```sh
python -m ops.ci_g5_catalog_equivalence
```

No acepta un destino de base de datos ni realiza ninguna operación en un VPS.
El archivo de fixture se crea exclusivamente con modo 0600 en la raíz del
checkout, está ignorado por Git y se elimina al completar el ensayo; tras
fallo se conserva para diagnóstico. En ese caso no se garantiza que el fence
de recursos retenidos siga cerrado. La rama añade un paso experimental al job
de imágenes de Validation: utiliza el backend construido y etiquetado en ese
mismo job, verifica que ambos tags apuntan al mismo ID, ejecuta el ensayo real
y habilita explícitamente las mutaciones PostgreSQL mediante G5_CATALOG_LIVE=1.
El paso debe fallar si falla cualquiera de los ensayos; no cambia el gate de
hash exacto del planner ni certifica G5. Su resultado está pendiente de CI.

Las pruebas enfocadas usan pytest existente:

```sh
python -m pytest --noconftest -o addopts='' \
  tests/test_g5_catalog_equivalence_predicate.py \
  tests/test_g5_catalog_equivalence_ci.py
```

La prueba PG15 con mutaciones reales exige además `G5_CATALOG_LIVE=1`,
`CI=true`, `GITHUB_ACTIONS=true` y `RUNNER_ENVIRONMENT=github-hosted`, el
socket local y la imagen backend etiquetada como arriba. Las pruebas sin opt-in
no equivalen a un ensayo real y no requieren Docker.

La etiqueta de imagen es mutable: el ensayo comprueba que existe y registra
su ID, pero no autentica que se haya construido desde el checkout indicado.
La procedencia debe verificarse independientemente; no se deduce del HEAD
registrado ni de la coincidencia entre restauraciones.

En el runner hospedado de esta investigación, el comparador pasó 67 casos
con evidencia de árboles PG15 capturada de fixtures (esa selección aislada
no estableció que ambos árboles procedieran del mismo archivo). El ensayo
integrado sí restauró un único archivo en dos clústeres independientes:
50 tablas y 48 secuencias. La ejecución opt-in del archivo de pruebas del
ensayo informó 22 casos aprobados, incluyendo mutaciones reales de operador y
lenguaje en los catálogos desechables; la ejecución sin opt-in informó 21
aprobados y un omitido. Tras añadir el bloqueo de procedencia, la ejecución
sin opt-in informó 22 aprobados y un omitido; no se repitió el ensayo real.
Son resultados históricos de este runner, anteriores al nuevo paso experimental
de CI; no acreditan el HEAD que incorpora dicho paso.

## Límites

Los bloques de `pg_dump` son una comprobación estricta de contenido exportado,
no una demostración completa del catálogo: propiedades internas o no
exportadas, dependencias, roles y configuración global, extensiones y sus
objetos, semántica de código de funciones, tipos y operadores definidos por
usuarios, collations y ambiente externo requieren validación independiente.
Los demás predicados, expresiones, constraints, defaults, funciones, triggers,
ACL y propietarios solo se comparan como contenido exportado; igualdad textual
no garantiza la equivalencia de todas sus dependencias. Los OID embebidos en
datos o SQL no se resuelven ni se certifican. No se afirma que el subconjunto
cubra el esquema completo ni que sea seguro para producción.

El ensayo no prueba backup externo, aislamiento continuo de administradores,
RPO ni condiciones de producción. Las comprobaciones son observaciones
puntuales en clústeres desechables, no una barrera contra administradores
privilegiados concurrentes. Todo lo no cubierto debe seguir siendo NO-GO.

## Validación alojada y límite de revisión

El job Container images 141131900510, Validation 46193826119, del HEAD de PR
4e558849c1f035f8c256d2661a643f22a9fea851 ejecutó el ensayo PG15 y 23 pruebas,
incluidas las mutaciones reales. Se verificaron 50 tablas, 48 secuencias,
igualdad de bloques no objetivo y validación tipada del predicado. Los hashes
originales del catálogo fuente/restaurado siguieron siendo distintos; no se
certificó equivalencia completa ni procedencia integral.

En la sincronización con main, Validation 46196182122 se detuvo en el guard
`pr.is_draft_or_unknown` antes del ensayo de edge. Se habilita revisión del PR
para ejecutar el guard sin cambiar sus requisitos. Se repite CI del nuevo HEAD;
no se autoriza merge automático, relajación del planner ni apertura G5.
