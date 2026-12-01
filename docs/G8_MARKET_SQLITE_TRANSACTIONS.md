# G8 — mercado: primera protección transaccional SQLite

Rama independiente de #234, base exacta d846997e4f997a982e524f6b0cbe4acaa37338fe. #256.

SQLite no implementa SELECT FOR UPDATE; se reserva el escritor con UPDATE sin filas antes de leer estado económico autoritativo. Se refresca ciudad y se comprueba propietario/mundo abierto tras reserva; se refrescan ofertas y capacidad. Se conservan locks y orden PostgreSQL. No hay reintentos de operaciones confirmadas ni cambios de balance.

Ocho casos WAL coordinados mediante eventos: aceptación/cancelación con ambos órdenes, doble aceptación y doble cancelación, gasto duplicado entre ofertas, NPC y transportes. Pendiente CI exacto. Las llegadas, cancelaciones y retornos de movimientos del worker, demás mutaciones económicas y transacciones SQLite iniciadas externamente requieren revisión separada. No certificación G8 ni producción.
