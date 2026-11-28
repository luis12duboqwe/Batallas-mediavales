# G5 — investigación de equivalencia de catálogo PG15

**NO-GO.** Esta investigación no demuestra equivalencia semántica entre el
catálogo fuente y el restaurado. No cambia la exigencia de igualdad exacta del
planner, no proporciona un hash equivalente ni autoriza adopción o despliegue.
La implementación y sus pruebas adversarias siguen pendientes.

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

## Cobertura pendiente

No se ha establecido una comparación tipada que cubra las expresiones y
predicados de índices, restricciones, tipos y defaults de columnas, secuencias,
funciones y triggers, propietarios y ACL, extensiones ni objetos no admitidos.
Tampoco se han probado deriva de catálogo, cambios adversarios de predicado,
operador, constraint, grant, owner, función o default, objetos ausentes ni
alias de OID. Por tanto, ni siquiera se afirma equivalencia de un subconjunto
de catálogo, y menos aún del esquema completo.

Se necesita una especificación revisada del subconjunto y de las reglas
tipadas admitidas antes de producir evidencia positiva; todo lo no cubierto
debe seguir siendo NO-GO. El ensayo no prueba backup externo, aislamiento
continuo de administradores ni condiciones de producción.
