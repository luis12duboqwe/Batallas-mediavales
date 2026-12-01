# G5 — ensayo de sustitución de releases 2+2

**NO-GO para despliegue.** Este fixture está aislado para un runner GitHub
Actions desechable y no certifica staging ni producción. No usa VPS,
credenciales externas, puertos publicados ni datos reales. No modifica
workflows; su integración automática queda pendiente de revisión del
maintainer.

## Identidades de releases

- Release histórica exacta: `eafc5bbd5fdc9caad698db48cbb8ad80df942f0e`.
  Su árbol debe contener `0019_privacy_active_case_uniqueness.py` y no debe
  contener la migración `0020_wonder_funding_rules.py`.
- Candidata: SHA completo de `HEAD`, consultado en la ejecución y distinto de
  la release histórica. Su árbol debe contener la revisión candidata `0020`.
- Para cada release se calcula SHA-256 de los bytes de `git archive` de
  `batalla_medieval_backend`. La imagen se construye desde ese archivo extraído,
  no desde el directorio de trabajo. Las dos imágenes llevan labels de SHA,
  hash del archivo, configuración de runtime y base inmutable. Se exige un ID
  `sha256:` diferente por imagen; los tags locales solo ayudan a construir y no
  son identidad.
- El recibo protegido registra ambos SHAs, hashes de archivo, IDs de imagen,
  configuración y los cuatro IDs/configuraciones Docker por release. No guarda
  valores de entorno ni credenciales. Se conservan por separado el recibo
  original de G5 y el recibo 2+2.

## Ejecución manual pendiente de integración

Usar solo un job **GitHub-hosted** con Docker local y un checkout que ya
contenga el objeto del SHA histórico. El fixture no hace `git fetch` ni usa
credenciales GitHub para resolverlo. Preparar un directorio privado fuera del checkout:

```sh
install -d -m 700 "$RUNNER_TEMP/g5-release-pair"
python -m ops.ci_g5_release_pair success "$RUNNER_TEMP/g5-release-pair"
python -m ops.ci_g5_release_pair replace "$RUNNER_TEMP/g5-release-pair"
```

`success` exige migración real 0019→0020, comprobaciones de publicación,
reapertura con el edge al final, HTTP autenticado, y trabajo real del worker.
Antes del corte se ejercitan dos backends históricos y se fuerza una cola a
ser completada mientras el worker histórico secundario es el único worker
activo. Tras COMMITTED se autentica una escritura directa en el backend
candidato secundario y se fuerza la cola candidata mientras el worker
secundario candidato es el único activo. Los cuatro backends/workers por fase
se identifican por IDs y hashes de configuración; réplicas inesperadas o
identidades repetidas bloquean el paso.

`replace` inyecta el fallo tipado solo después de comprobar escrituras HTTP y
de worker posteriores a COMMITTED. Debe cerrar edge, LOGIN, conexiones SQL y
las cuatro réplicas candidatas e históricas, verificar el recibo y la fase
COMMITTED, y comprobar que las escrituras comprometidas permanecen en la base.
No restaura el snapshot. Una excepción no clasificada conserva el fixture para
conciliación.

Las dos pruebas integrales en `tests/test_g5_release_pair.py` solo se habilitan
en GitHub-hosted CI cuando se define explícitamente
`G5_RELEASE_PAIR_WORKSPACE` a ese directorio privado. No se conectan por
defecto ni modifican workflows.

Pruebas unitarias focalizadas:

```sh
pytest -q -o addopts= tests/test_g5_release_pair.py
```

## Límites y estado de evidencia

La barrera de migración, publicación, COMMITTED y activación se delega al
`G5Lifecycle` existente; esta extensión añade una identidad/recibo 2+2 y no
relaja sus recibos. Los cuatro candidatos se crean detenidos. El adaptador
rechaza el inicio anticipado, verifica las identidades antes de habilitar SQL,
y solo abre el edge después de verificar commit, publicación y salud. Un error
posterior a COMMITTED vuelve a cerrar todos los escritores y no repone el
snapshot.

La implementación no ha sido ejecutada en un runner GitHub-hosted en esta
rama. Por tanto, las pruebas unitarias no demuestran la sustitución Docker,
el comportamiento real de Alembic ni la reclosure adversaria; la integración
y revisión del maintainer siguen pendientes. No prueba exclusión frente a un
administrador externo, recuperación tras crash/pérdida del runner, restore,
RPO/RTO, ni una autorización de despliegue. No debe interpretarse como cierre
de #174 ni mezclarse con los trabajos separados de rollback o reconstrucción
de catálogo.

## Corrección de preparación del archive

El CI 46536392138 falló antes de construir la imagen: mkdtemp ya crea el directorio raíz. Ahora se extrae en un hijo inexistente privado, manteniendo el rechazo de rutas inseguras. Regresión verifica el contexto y Dockerfile fijado antes de invocar Docker. CI pendiente.

## Corrección de ruta directa secundaria

Job 142280041040 llegó a la prueba HTTP y falló respuesta inválida. Las llamadas directas al segundo backend usaban el cliente del edge (puerto 80 y prefijo /api). Se usa puerto 8000 y rutas nativas solo para la prueba directa, manteniendo las demás pruebas del edge. Regresión del comando/rutas; CI pendiente. No se atribuyen todos los fallos HTTP posibles a esta causa.

## Reclosure e integridad de escrituras

CI 46721914288 llegó a la reapertura, pero la excepción genérica de reclosure ocultó el paso fallido. Se emiten etiquetas fijas y clases de error sin datos sensibles, se desactivan todas las políticas antes de parar y se conservan controles. La evidencia postcommit ahora exige usuario secundario verificado con ciudad en mundo correcto y resultado exacto de la cola/level, no solo warehouse>0. Tres regresiones añadidas; causa histórica todavía no confirmada.

## Diagnóstico de identidad durante inicio

Validation 46735238769, job 142957201469: candidate-start StateError y candidate.inventory StateError durante reclosure. No se identifica aún la propiedad alterada. Se añade diagnóstico de categorías y nombres de campos permitidos, nunca valores de configuración, argumentos o credenciales. Se preserva la comparación exacta y el cierre. Regresión para evitar filtración de campos no reconocidos. CI nuevo pendiente.

## Política OOM explícita en las imágenes candidatas

Validation 46747013928, job 142999433413: la única divergencia clasificada fue HostConfig.OomKillDisable en las cuatro réplicas. Se fija explícitamente false en creación primaria y secundaria, se exige booleano false antes de publicar recibos y al iniciar, y se mantiene la igualdad de toda la configuración. No se normaliza null ni se admite true. Si el motor no conserva el valor explícito, el ensayo seguirá bloqueado. Cinco casos de regresión. CI pendiente; causa de materialización todavía por confirmar.

## Representación del control OOM verificada en Docker (2026-12-01)

Validation 46766015189, job 143066805740, HEAD 44d0483cb0d790ae1bc099c41a41f945945f432a: las cuatro réplicas registraron cgroups v2 y OomKillDisable=false antes del arranque, null después. La única diferencia identificada fue ese campo. La adaptación se limita al ensayo de pareja de releases: el recibo conserva la configuración raw anterior al arranque, el modo cgroups queda fijado y se vincula al hash del recibo publicado. La expectativa se deriva del recibo previo, no de la observación posterior: false en created y en cgroups v1; null únicamente en running/exited con cgroups v2. Se compara el inventario raw completo contra esa expectativa exacta; ausencia, true, tipos distintos, cambio de plataforma y cualquier otra deriva siguen rechazados. No se modifica el contrato general de OriginalContainer ni la barrera PostgreSQL. La comprobación alojada del nuevo HEAD y revisión independiente siguen pendientes. NO-GO para producción.
