# G5: interrupción antes de migrar y conciliación de la release anterior

**Evidencia de ensayo, no autorización operativa.** Este ejercicio no cambia
la implementación de producción, no restaura un snapshot, no inicia una
release y no reabre admisión. La reconciliación automática no existe; todos
los resultados permanecen sin resolver.

## Alcance del ensayo

`ops/ci_g5_premutation_recovery.py` ejecuta el fixture desechable real de
PostgreSQL 15, Nginx y dos backends más dos workers de
`ops/ci_g5_actual_multiwriter.py`. Instrumenta en memoria solo las llamadas
del proceso de prueba, escribe un diario fsyncado después de cada frontera y
se envía SIGKILL a sí mismo antes de devolver el acuse al coordinador. No
señala procesos externos al grupo de procesos privado del caso. El proceso
supervisor mide el estado de cada ID inmutable, el contenedor/volumen de la
base, la imagen, los OID de base y roles, los recibos y los datos testigo; el
grupo restante se termina y solo se eliminan IDs e imagen con la etiqueta
única del fixture. Si la identidad es ambigua, el espacio temporal se conserva
para inspección. Un sentinel propio mantiene vivo el líder del grupo mientras
se señala o limpia; el runner no vuelve a señalizar un PGID después de recolectar
ese líder. La verificación de edge comparte la sonda `wget -S` de
`EdgeAdmission`, exige exactamente una línea HTTP y valida conjuntamente el
estado observado y el código de salida. Los diagnósticos solo imprimen etapa,
estado y código, nunca cuerpos ni credenciales.

El ensayo requiere opt-in explícito, GitHub-hosted CI y Docker local:

```sh
WORKSPACE_PRIVADO="$(mktemp -d)"
chmod 700 "$WORKSPACE_PRIVADO"
G5_PREMUTATION_RECOVERY_LIVE=1 \
  python -m ops.ci_g5_premutation_recovery "$WORKSPACE_PRIVADO"
```

La suite unitaria no necesita Docker. La prueba live se omite si no se
cumplen todos los guards. Para ejecutarla desde pytest en un job hosted
confiable:

```sh
G5_PREMUTATION_RECOVERY_LIVE=1 \
  python -m pytest --noconftest -o addopts='' \
  tests/test_g5_premutation_recovery.py
```

No habilitar el opt-in para código de pull requests no confiables ni runners
self-hosted. El ensayo requiere poder construir/ejecutar las imágenes
disponibles en el runner; una ejecución omitida o interrumpida no cuenta como
evidencia.

## Matriz y significado de observaciones

| Interrupción después de | Admission HTTP observada | Fence SQL observada | Backend/worker | Manifiesto |
|---|---|---|---|---|
| Activación durable, antes de cerrar edge | Abierta (HTTP 200 medido) | No | Corriendo | Ausente |
| Cierre de admission | Cerrada (HTTP 503 medido) | No | Corriendo | Ausente |
| Fence SQL | Cerrada | `NOLOGIN` y límite 0 | Corriendo | Ausente |
| Parada de escritores | Cerrada | `NOLOGIN` y límite 0 | Parados | Ausente |
| Fsync del dump y directorio | Cerrada | `NOLOGIN` y límite 0 | Parados | Ausente |
| Publicación durable de PREPARED | Cerrada | `NOLOGIN` y límite 0 | Parados | PREPARED |
| Justo antes de avanzar a MIGRATING | Cerrada | `NOLOGIN` y límite 0 | Parados | PREPARED |

El runner exige el marcador de activación exacto en las siete interrupciones.
Para PREPARED valida la identidad completa de la operación, release anterior
y candidata, proyecto, base y dump (hash e inode); también conserva la
identidad del recibo de las cuatro réplicas. Reconsulta por separado filas
confirmadas de jugadores/ciudades/edificios, lectura de mensaje y versión
Alembic antes y después. El proxy de prueba registra si se alcanza la entrada
a `migrate` y falla si ocurre; la matriz debe acreditar que no se alcanzó.
Esto solo es evidencia del fixture y del intervalo ensayado, no una prueba
general de ausencia de escritores externos.

Antes de completar la barrera, la evidencia se expresa como medidas
independientes, no como una afirmación de cierre: tras activar, la ruta HTTP
responde 200, el rol aún puede entrar y los cuatro escritores siguen
corriendo; después del cierre de edge se mide 503, pero los escritores siguen
corriendo y SQL todavía acepta al rol app. El ensayo **no** deduce que una
escritura ya iniciada dejó de ejecutarse solo porque se prohibió nueva
admission. Después del fence SQL verifica ambos atributos de PostgreSQL, y
solo después de parar verifica que los IDs exactos de backend y worker estén
detenidos. El hecho de que un manifiesto no exista nunca demuestra por sí solo
que no hubo mutación.

Cada muerte libera el lock del kernel, pero la marca durable sigue impidiendo
una nueva preparación. Tras tomar las medidas, un intento nuevo debe fallar y
se comparan de nuevo las identidades de la marca, el lock, manifiesto, dump y
recibo. El runner no llama scripts de deploy/rollback legacy ni elimina/unarma
la marca para habilitarlos. Tras verificar la evidencia, destruye los
contenedores exactos del fixture y descarta el directorio temporal completo
del caso; esa limpieza del laboratorio no es una operación de recuperación. No
cambia roles/volúmenes/imágenes para reabrirlos, no consume el dump para
restaurar y no abre escritores.

## Contrato de conciliación posterior que falta

La máquina actual no expresa de forma segura una recuperación iniciada por un
proceso posterior cuando el marcador existe y el manifiesto falta o está en
PREPARED. No hay transición de reentrada automática ni certificado durable
que permita declarar restablecida la release anterior. `PREPARED` no prueba
que MIGRATING no comenzara en un proceso diferente, y un archivo ausente,
truncado o corrupto no prueba ausencia de mutación. No reinterpretar
`COMMITTED_WRITERS_ALLOWED` como permiso para reabrir la release previa.

Un futuro diseño, separado y sujeto a revisión/aprobación, debe adquirir el
lock exclusivo y:

1. Revalidar la marca, el manifiesto/estado de incidente, lock, archivos y
   recibos por identidad de inode, hash, propietario y permisos; toda
   sustitución, fase desconocida o acuse perdido detiene la conciliación.
2. Obtener evidencia **autenticada y durable por separado** de la release
   anterior exacta y de que ninguna mutación de migración/restauración pudo
   ocurrir. El journal del ensayo y una copia local de la marca no son
   autenticación. La falta de manifiesto no satisface esta condición.
3. Medir/reestablecer barreras de admission, SQL y Docker; cotejar la misma
   base, volumen, imagen, roles y las cuatro identidades de writer. Verificar
   datos y esquema de solo lectura contra evidencia independiente. Si hay
   ambigüedad, conservar las barreras y no restaurar una captura antigua.
4. Proponer una transición durable versionada nueva, por ejemplo
   `ACTIVATED/PREPARED -> PREMUTATION_RECOVERY_REQUIRED ->
   PREVIOUS_RELEASE_RECONCILED`, donde el último estado solo pueda publicarse
   con una autorización nueva, revisada y durable que incluya ambas
   evidencias autenticadas e identidades exactas. Esa autorización —no una
   observación, receipt ni estado COMMITTED— sería el único gate futuro para
   una operación explícita de reapertura.

Hasta que se diseñe, revise e implemente esa máquina y su gate por separado,
el resultado correcto es **lockout y revisión manual**, sin deploy legacy,
rollback, restauración de snapshot ni reapertura. Este archivo y sus tests no
implementan ni otorgan dicha transición.

## Revisión del supervisor

Copilot reportó 97 tests unitarios aprobados y un live omitido en dca1071. El mantenedor conserva el sentinel y restablece SIGTERM por defecto en el coordinador hijo para no heredar SIG_IGN. La validación alojada requiere nuevo HEAD; el run previo action_required no acredita la matriz.

## Corrección de inventario de montajes

Job 142280978065: HTTP 200 en activation verificado; la comparación de mounts rechazó el inventario sin distinguir servicio ni orden. Se ordena por destino único y se amplía la identidad (incluye Source, Driver, Mode y Propagation), sin ignorar cambios reales. Regresión orden/deriva/duplicado. CI pendiente; no se atribuye definitivamente la causa a orden hasta repetir.
