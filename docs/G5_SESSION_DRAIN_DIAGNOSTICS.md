# Diagnóstico de sesiones residuales G5 / PostgreSQL 15

**Solo diagnóstico en un laboratorio aislado; no es una barrera ni una
autorización de recuperación.** `ops/ci_g5_session_drain_diagnostics.py`
crea una instancia PostgreSQL 15 efímera con `--network none`, sin puertos,
montajes, volúmenes ni credenciales reales. Solo debe ejecutarse en un runner
GitHub-hosted con Docker:

```bash
CI=true GITHUB_ACTIONS=true RUNNER_ENVIRONMENT=github-hosted \
  python -m ops.ci_g5_session_drain_diagnostics
```

El ensayo separa cuatro clases de evidencia que el `assert_closed` actual
reporta como un único rechazo:

- límite de conexiones de la base distinto de cero;
- rol de aplicación todavía habilitado para login;
- transacciones preparadas;
- sesiones restantes, con PID, rol, `backend_type`, estado y clasificación
  como executor fijado o sesión sin atribución.

El executor de mantenimiento del ensayo recibe un `application_name` aleatorio
de laboratorio y su PID se contrasta con la sesión observada. Se muestrea
mientras la sentencia sintética sigue activa y después de que el proceso
`psql` termina. La salida nunca incluye sentencias SQL, `application_name`
arbitrarios, direcciones de cliente, credenciales ni errores del cliente.
Una sesión que no coincide exactamente con PID, base, rol y tipo de backend
se clasifica como no atribuida. El ensayo no termina sesiones desconocidas.

El muestreo posterior al cierre solo caracteriza el teardown; **no** es un
reintento ni permite continuar una recuperación. Un estado no limpio debe
seguir bloqueando el gate estricto. No se añadió espera, reconexión,
terminación de sesiones, cambio al fence compartido ni modificación de
la lógica del fence.

En el fixture `SourceRestorePort`, si `verify_drain` lanza el `FenceError`
estricto, se ejecuta una observación `SELECT` de solo lectura y sanitizada;
después se vuelve a lanzar el mismo error. Si la observación no puede
validarse, solo se registra `read_only_observation_unavailable`. Esta
observación no sustituye ni vuelve a intentar la verificación fallida.

Cada operación Docker usa explícitamente
`--host unix:///var/run/docker.sock` con variables `DOCKER_*` retiradas del
entorno. El harness valida el ID completo devuelto, verifica la etiqueta de
propiedad, `NetworkMode=none` y ausencia de puertos publicados antes de
conectar. Si el resultado de `docker run` es incierto, no intenta borrar por
nombre. La limpieza solo inspecciona y elimina el ID completo fijado cuando
la etiqueta de propiedad vuelve a coincidir.

## Evidencia del fallo previo y límites

El job de validación indicado reportó únicamente
`PostgreSQL writer fence is not closed or sessions remain` desde
`SourceRestorePort.migrate → inventory → observe_source → verify_drain`.
No imprimió cuál de los predicados falló ni datos de propiedad de la sesión.
La reproducción local aislada en PostgreSQL 15.20 realizó 100 ciclos de
`psql` síncrono con DDL sintético y no observó sesiones después de la salida
del proceso. Por tanto, el teardown tardío del executor **no está probado**
como causa del fallo original. No se cambia el fixture de origen ni se
debilita el fence sin evidencia nueva.

La prueba unitaria de `tests/test_g5_session_drain_diagnostics.py` cubre
deriva de rol/límite, transacciones preparadas, sesiones rogue y atribución
exacta del executor, incluida la sesión que permanece tras su salida. El
ensayo PostgreSQL real es opt-in:

```bash
G5_SESSION_DRAIN_PG15=1 CI=true GITHUB_ACTIONS=true \
RUNNER_ENVIRONMENT=github-hosted \
  pytest -q -o addopts= tests/test_g5_session_drain_diagnostics_pg15.py
```

Su resultado describe solo el contenedor desechable y no certifica el runner,
el coordinador, los escritores privilegiados externos ni la causa histórica.
La integración en CI hospedado requiere revisión del mantenedor.

## Sincronización del ejecutor observado

P2 4760266710: se reemplaza la espera fija de 500 ms por un psql con stdin abierto, observación de PID/rol/aplicación y salida explícita tras el reconocimiento. Tiempo acotado, cancelación solo del Popen propio, diagnóstico no autoriza continuación ni cambia la barrera. Nueva regresión y CI pendientes.
