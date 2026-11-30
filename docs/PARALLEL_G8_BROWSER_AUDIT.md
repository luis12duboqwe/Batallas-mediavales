# Auditoría independiente G8 — navegadores y resiliencia

Trabajo anticipado sobre `86adbd83dedc9a3e4c2d89b3adc247b72184d158`. **No certifica G8 ni sustituye G5**: la certificación y el merge quedan pendientes de G5 y de revisión independiente. El PR debe permanecer en borrador.

## Alcance y antecedentes

Se revisaron `g21-accessibility.mjs` (teclado, diálogo y diseño), `g22-media-performance.mjs` (medios y presupuesto), `g23-localization.mjs` (español), `g24-resilience.mjs` (sesión y conectividad) y `g25-states.mjs` (estados y reintentos), además de `parallel-map-navigation.mjs`, `parallel-map-actions-integration.mjs`, `parallel-adventures-flow.mjs` y `docs/PARALLEL_E2E_REPORT.md`. El PR #222 obliga a esperar la ciudad hidratada y su respuesta real antes de probar el mapa: esta auditoría espera la casilla de la ciudad y `aria-busy=false` antes de cambiar coordenadas. No repite sus respuestas vacías ni pretende volver a certificar G21–G25.

`e2e/parallel-g8-browser.mjs` añade cinco escenarios por motor y viewport, cada uno en un contexto nuevo:

1. Abrir la invitación de alianza con teclado, comprobar foco, ciclo Tab/Shift+Tab, Escape y restauración del foco.
2. Con la ciudad real ya cargada, retener un GET de mapa cuya respuesta procede del backend, pedir otra zona y entregar primero la respuesta más reciente. Comprobar carga, ausencia de falso vacío y que la respuesta antigua no sustituya las casillas reales de la última zona.
3. Provocar 503 solo en GET de bandeja y reportes. Recuperar primero reportes y comprobar que el aviso global sigue por la bandeja; recuperar la bandeja con el backend real y comprobar que desaparece el aviso. No se fabrican respuestas exitosas.
4. Cambiar la red del contexto offline/online, notificar ambos eventos al documento y volver a autenticar contra el backend. Después, cargar una ruta protegida con JWT inválido, comprobar el aviso y la eliminación del token y volver a entrar.
5. Rechazar una única petición de inicio de aventura con 503, comprobar que el fixture G13 real sigue disponible y, tras reintento explícito, verificar la respuesta y el estado persistido del backend. A diferencia de `parallel-adventures-flow.mjs`, que usa filas sintéticas para probar recuperación de lectura y resultados de reclamación, este escenario prueba un inicio fallido seguido de una mutación real.

El arnés falla ante excepciones, errores de consola, HTTP >=400 y fallos de red inesperados. Solo admite los 503 de los endpoints inyectados y los 401/errores de consola esperados durante la expiración; inspecciona el error Axios para no ignorar otros errores de aplicación. Para evitar que una redirección escape del guard, el arnés obtiene respuestas reales sin seguir redirecciones automáticamente, comprueba cada destino y solo sigue redirecciones GET/HEAD a los orígenes loopback configurados; otras redirecciones fallan. Bloquea WebSocket externos y service workers. Los WebSocket locales se encaminan mediante el cliente `ws` incluido en Playwright, con redirecciones desactivadas: WebKit sí siguió una redirección de upgrade durante una prueba local y no es seguro usar `connectToServer()` sin esta protección. Usa `assertIsolated`, `loginUi` y fixtures G2/G13/G14 reales. Los 503 son deliberados, no evidencia de disponibilidad del backend.

## Ejecución observada

El 2026-11-28, en Linux con Node 22.23.5 y Playwright 1.55.0, se instalaron Firefox 141.0 (build 1490) y WebKit 26.0 (build 2203), además de sus bibliotecas Linux. Con backend y preview en loopback, SQLite desechable migrada y semillas G2/G14, la versión anterior del test ejecutó **16 escenarios, 0 fallos**:

| Motor | 1440×900 | 390×844 con `hasTouch` |
|---|---:|---:|
| WebKit | 4/4 | 4/4 |
| Firefox | 4/4 | 4/4 |

También pasaron `npm run lint`, `npm run build` y `node --check` del nuevo script. El primer intento del arnés retuvo una preflight CORS y eligió coordenadas fuera del mundo; se corrigió el arnés y se repitió. No es un defecto de producto. La primera clasificación de logs también señaló como inesperados errores deliberados de 503/401; se restringió por endpoint y estado antes de repetir.

En la continuación, el arnés aislado ejecutó el commit limpio `70574b00e3d99ce2993fbcfbcc68b507313efdce`: **20/20** escenarios (cinco por motor y viewport), `npm ci` con SHA-256 del lockfile `491412b84fd1f1bcceb6945913f0bc91b898dd36fa8a618cc33ec1f83fb78634`, Vite 8.3.8, WebKit y Firefox. Se comprobó el rechazo de HEAD incorrecto y checkout sucio y la limpieza tras SIGTERM. Una prueba local separada mostró que WebKit sigue una redirección de upgrade; el cliente sin redirecciones rechazó el 302 sin conectar al destino. Esta evidencia corresponde a ese commit, no implica que otro HEAD o CI hayan pasado.

**Defectos reproducibles de producto agrupados:** ninguno confirmado en esta matriz. No se propone modificar frontend ajeno al alcance. Los defectos de mapa/militar descritos en la auditoría anterior deben mantenerse y volver a comprobarse por separado; este resultado no los cierra.

En Validation `46201280485`, job `141153806729`, `webkit/mobile/outages` sí detectó un 500 real en `GET /city/`: se agotaron los cinco intentos de recalculación concurrente. La regresión posterior reproduce el agotamiento con escrituras entre lecturas y también una instantánea WAL obsoleta; la lectura de producción reserva ahora el escritor SQLite y reintenta `SQLITE_BUSY` de forma acotada. Las pruebas cubren lecturas simultáneas y un pago en curso en SQLite y PostgreSQL. Esto no garantiza serialización general de transacciones económicas en SQLite: una operación que lea el saldo antes del tick y escriba después podría aún sobrescribirlo. Ampliar el bloqueo sin revisar las cancelaciones que leen sus colas previamente podría provocar reembolsos duplicados; la corrección integral requiere revisar esas rutas por separado. El resultado histórico de navegador no certifica el commit corregido: requiere nueva ejecución CI.

### Auditoría de transacciones económicas SQLite

En `52b84300b11d4691051f147c29ba44bd4ef332f9` se reprodujeron en SQLite WAL dos entrelazados controlados con sesiones independientes y relojes fijados:

1. **Saldo obsoleto:** con el modo de transacción habitual de SQLite/Python, una sesión económica carga 1000 de madera y recalcula con tiempo transcurrido cero; otra lectura de ciudad adelanta una hora y confirma 1015; la primera paga 100 y confirma 900, perdiendo las 15 unidades generadas mientras el reloj ya avanzó. Con `BEGIN` explícito antes de la primera lectura, la misma promoción de snapshot falla con `SQLITE_BUSY_SNAPSHOT` y no se confirma el pago. No son resultados intercambiables ni debe reintentarse únicamente el último `UPDATE`.
2. **Reembolso duplicado de una solución ingenua:** se añadió solo en memoria una reserva SQLite al helper compartido de bloqueo y se sincronizaron dos llamadas a `cancel_building_queue` después de que ambas leyeran la misma cola. Las dos devolvieron éxito; una madera inicial de 100 pasó a 260 en vez de 180, aunque la cola se eliminó una sola vez. Esto prueba el riesgo de esa modificación experimental, **no** que el HEAD actual haya producido ese mismo doble reembolso.

Los grupos de llamadores que hay que revisar juntos son:

- `building.queue_upgrade`/`cancel_building_queue`, `troops.queue_training`/`cancel_troop_queue`, `research.queue_research`/`cancel_research_queue`: las altas bloquean ciudad; las cancelaciones leen y bloquean cola **antes** de ciudad. Sus `process_*_queues` compiten por esas mismas colas.
- `market.create_offer`, `npc_trade`, `cancel_offer`, `accept_offer` y `send_resources`: la cancelación lee oferta antes de ciudad; aceptación bloquea oferta y luego ciudades, y transporte bloquea ambas ciudades por ID. No todas estas rutas usan el helper compartido.
- `queue._settle_due_training_economy`, `_settle_due_movement_economy` y `_settle_cities`, más `movement.resolve_due_movements` y sus entregas: el trabajador intenta bloquear cola o movimiento antes de ciudades y liquidar recursos en la transacción de la transición. Sin embargo, las consultas de liquidación y transición usan relojes y selecciones separados: una fila que vence entre ambas podría procesarse sin liquidación previa. `conquest.resolve_conquest` también recalcula dos ciudades en una transacción.
- `expansion.found_settlement`/`promote_camp` y `wonder_funding.contribute` comprueban o bloquean mundo, membresía o proyecto además de pagar; `pve.process_pve_tick`/`_regenerate_barbarian` y `admin.update_city_resources`/`revert_action` también alteran saldos. `tutorial.sync_progress`/`_grant_reward` leen la recompensa reclamada y acreditan recursos, por lo que también deben coordinarse.
- `world_lifecycle.transition_world`/`_lock_world_clock_rows`/`_shift_world_clocks` bloquean mundo, movimientos, ciudades y colas y pueden desplazar sus relojes; su orden debe conciliarse con cancelaciones que bloquean cola antes de mundo. `hero.revive_hero` y `adventure._resource_loot` recalculan y modifican esos mismos saldos: están fuera de la intervención autorizada, pero una solución general no puede declararse completa hasta coordinarlos también.

La estructura propuesta es reservar el escritor SQLite **al comienzo de cada operación completa**, antes de leer filas de cola, oferta, ciudad o condiciones de autorización relevantes; después releer y validar en esa misma transacción. En PostgreSQL mantener bloqueos de filas y definir un orden global compatible con trabajadores, cancelaciones y ciclo de vida; las ciudades múltiples deben ordenarse de forma estable. La liquidación y transición deben operar sobre las mismas filas reclamadas o un mismo corte temporal. Un conflicto de snapshot, deadlock o error transitorio solo puede reiniciar la **operación completa** desde su propietario, con rollback y límite, si se sabe que el commit no se realizó; nunca hacer rollback/reintento dentro de un helper que recibe una transacción ajena. Un fallo posterior al commit requiere tratamiento separado o idempotencia, pues repetir el pago o transporte puede duplicarlo. Cancelar/completar/aceptar debe reclamar una única fila y comprobar el ganador antes del reembolso o creación de movimientos. La solución también debe cubrir liquidación, costes, límites de almacenamiento, mundo y efectos posteriores al commit.

Esta coordinación requiere cambios transversales. Antes de considerar corregida toda la economía hacen falta regresiones deterministas de lectura frente a pago y dos pagos, cancelación frente a cancelación/completado, aceptación frente a cancelación, recompensa frente a pago y reclamación concurrente, pausa/reanudación frente a operaciones económicas, y filas que vencen entre liquidación y transición, tanto con SQLite WAL (incluyendo `BEGIN` explícito y comportamiento por defecto) como PostgreSQL 15, además de la matriz estricta de navegador. En la auditoría previa solo se ejecutaron suites existentes: SQLite 22 aprobadas; PostgreSQL 15.20 18 aprobadas y 3 omitidas específicas de SQLite. No prueban la corrección de los entrelazados pendientes.

**Primer tramo de construcción:** creación, cancelación y completado reservan el escritor SQLite antes de leer el estado autoritativo de ciudad o cola; PostgreSQL conserva sus bloqueos de filas. El servicio de premium puede confirmar la creación de su estado antes de esa reserva, por lo que la operación vuelve a validar ciudad y mundo después. Las regresiones WAL ejercitan lectura/pago, dos pagos distintos, doble cancelación y cancelación/completado en ambos órdenes; un snapshot WAL explícito obsoleto falla con `SQLITE_BUSY_SNAPSHOT` y debe reiniciarse desde el propietario, sin reintentar un commit. Una reserva sin resultados se libera si la transacción física y los cambios no pertenecían ya al llamador; de otro modo el llamador debe terminarla. Esto solo protege las operaciones de construcción entre sí y frente a lecturas de producción: **no** protege frente a los demás escritores económicos enumerados arriba ni resuelve la coordinación global o los efectos post-commit.

En SQLite, si hay cambios pendientes de ciudad, edificio o cola, se rechaza la operación antes de aplicarlos: podrían basarse en saldos obsoletos, incluso con una transacción física iniciada después de la lectura. El llamador debe descartarlos y reiniciar la operación completa con una transacción adecuada; no se reintentan automáticamente. La comprobación no valida cambios ya enviados o confirmados por otros llamadores. Con una sesión vinculada a una conexión, una transacción ya presente se considera del llamador por precaución, incluso si la sesión inició la conexión; el llamador debe terminarla también tras un resultado vacío.

**Tramo de tropas e investigación:** las altas, cancelaciones y completados reservan el mismo escritor SQLite antes de releer ciudad o cola; las altas revalidan propietario y mundo y las cancelaciones reclaman la fila antes del reembolso. Se rechazan cambios pendientes de ciudad, edificio, tropas, investigación y sus colas; una transacción WAL con snapshot obsoleto sigue fallando y corresponde al llamador reiniciar la operación completa. El trabajador de entrenamiento reserva antes de liquidar y limita el completado a las colas seleccionadas en el mismo corte, evitando completar una fila no liquidada entre consultas. Se conservan los bloqueos PostgreSQL y no se reintentan efectos posteriores al commit.

Esta protección cubre los grupos de construcción, tropas e investigación entre sí y frente a lecturas de producción, no toda la economía. Mercado sigue acoplando ofertas, dos ciudades y movimientos de transporte; el trabajador de movimientos selecciona y liquida separadamente y resuelve también combate, retornos y entregas. No se ha aplicado una reserva aislada a esas rutas ni demostrado su seguridad SQLite; todavía requieren coordinar el propietario transaccional, los mismos movimientos seleccionados y sus efectos posteriores al commit, sin modificar héroes ni comunidad. Tampoco se corrigen las escrituras económicas externas enumeradas arriba.

## Reproducir

### Regresiones SQLite de construcción

Con el entorno Python del backend ya instalado, desde la raíz del repositorio:

```bash
test_db_dir="$(mktemp -d)"
DATABASE_URL="sqlite:///$test_db_dir/test.db" PYTHONDONTWRITEBYTECODE=1 \
  python -m pytest -q tests/test_building_sqlite_transactions.py
rm -rf "$test_db_dir"
```

La suite usa WAL y sesiones independientes, y omite sus casos si el motor no es SQLite. Los tests PostgreSQL de concurrencia existentes requieren una base PostgreSQL de pruebas separada; no deben apuntar a producción.

Para tropas e investigación, usando también una SQLite desechable:

```bash
test_db_dir="$(mktemp -d)"
DATABASE_URL="sqlite:///$test_db_dir/test.db" PYTHONDONTWRITEBYTECODE=1 \
  python -m pytest -q tests/test_troop_sqlite_transactions.py \
    tests/test_research_sqlite_transactions.py tests/test_unit_queue_sqlite_boundaries.py
rm -rf "$test_db_dir"
```

`tests/test_unit_queue_pg_transactions.py` cubre cancelación doble y cancelación/completado mediante bloqueos PostgreSQL reales; requiere una base PostgreSQL de pruebas vacía y dedicada.

### Arnés CI aislado

El arnés `e2e/parallel-g8-ci.mjs` requiere Linux con `/proc` accesible. Exige el SHA completo y un checkout limpio, exporta **ese commit** con `git archive` a un directorio temporal, instala únicamente el lockfile frontend con `npm ci`, migra y siembra una SQLite desechable, compila y arranca servicios loopback propios con puertos efímeros. Espera el anuncio de arranque de cada proceso y falla si alguno termina. Ejecuta obligatoriamente ambos motores y ambos tamaños. Al fallar o recibir SIGINT/SIGTERM, rastrea grupos descendientes —incluidos los navegadores separados de Playwright— y elimina procesos, DB y export; SIGKILL del propio arnés o una caída del sistema impiden esa limpieza. No instala ni actualiza paquetes en el checkout.

Playwright no está incluido en el lockfile del frontend: el arnés exige una instalación externa de `@playwright/test` **1.55.0** ya preparada (como en CI existente), y comprueba su versión; no ejecuta `npm install` sobre el frontend ni altera su grafo fijado. El intérprete Python debe estar previamente preparado con `batalla_medieval_backend/requirements.txt`; sus dependencias transitivas no tienen lockfile y no se afirma reproducibilidad bit a bit. Instalar antes los navegadores y bibliotecas de sistema según la plataforma. Los únicos argumentos externos son rutas locales y el SHA; las URL y la configuración de test las fija el arnés.

Por ejemplo, preparar las herramientas fuera del checkout, con acceso al registro y permisos adecuados para las bibliotecas de sistema:

```bash
python -m venv /tmp/medievol-g8-python
/tmp/medievol-g8-python/bin/pip install -r batalla_medieval_backend/requirements.txt
npm install --prefix /tmp/medievol-g8-tools --no-save --package-lock=false @playwright/test@1.55.0
/tmp/medievol-g8-tools/node_modules/.bin/playwright install firefox webkit
/tmp/medievol-g8-tools/node_modules/.bin/playwright install-deps firefox webkit
```

```bash
export G8_EXPECTED_HEAD="$(git rev-parse HEAD)"
export G8_PYTHON=/ruta/absoluta/venv/bin/python
export G8_PLAYWRIGHT_MODULE=/ruta/absoluta/node_modules/@playwright/test/index.js
node batalla_medieval_frontend/e2e/parallel-g8-ci.mjs
```

Un motor ausente o que no arranque es **fallo** en el arnés CI. No usar `G8_ENGINES` para el arnés: siempre ejecuta ambos. Mantener el checkout sin archivos modificados ni no rastreados; no usar la fuente de trabajo como evidencia de otro commit. `npm ci` puede necesitar acceso al registro de paquetes; el navegador solo accede a los servicios locales. No se integra ningún workflow ni se convierte esta ejecución en una puerta obligatoria.

## Límites

- Viewport/touch emulados en Linux no equivalen a Safari/iOS, Firefox móvil, lectores de pantalla o dispositivos físicos. No se verificaron Chromium ni otros navegadores en esta matriz.
- Firefox de Playwright no produjo el evento offline en el primer intento usando únicamente `setOffline`; por eso se inyectan explícitamente los eventos de plataforma, además de cambiar el estado de red. El guard usa `route.fetch`, que no demuestra que las solicitudes de la aplicación fallen durante la desconexión. No demuestra detección automática del SO ni reconexión Socket.IO tras una interrupción de larga duración.
- Se prueba un JWT inválido, no el vencimiento por reloj real ni todas las carreras entre sesiones. Las respuestas deliberadamente retenidas o 503 no miden latencia, recuperación bajo carga ni una caída real del servidor.
- No cubre todas las interacciones, traducciones, medios ni estados de G21–G25; tampoco sustituye las auditorías de aventuras, mapa o las pruebas existentes. No se han ejecutado staging, CI de este nuevo script, G5 ni certificación G8.
