# G5 — PostgreSQL 15 autovacuum adversary (#254, #174)

Status: **laboratory candidate, NO-GO for real maintenance and deployment**.

The same-statement diagnostic in #249 identified an unattributed autovacuum
worker during a rejected strict fence. Disabling ordinary autovacuum in the
disposable source-restore fixture allowed the recovery matrix to finish; this
does not establish a safe operational policy with autovacuum enabled.

## Mandatory isolated adversary

`python -m ops.ci_g5_autovacuum_fence` requires GitHub-hosted CI, creates an
isolated PG15 container with no published ports, exact container ID and owner
label, and uses synthetic data only. It verifies global autovacuum is on.
A bounded synthetic table creates dead tuples; ordinary autovacuum is
enabled for that table after the initial strict gate passes. Cost throttling
makes the real worker observable in pg_stat_progress_vacuum. The expected
worker PID must appear as the sole blocker in the same SQL statement as the
unchanged strict fence predicate. A missing worker, different PID, extra
session, role drift, prepared transaction or ambiguous scalar is a failure.

After that deliberate rejection, an independent diagnostic phase observes
completion of ordinary vacuum using table statistics and a clean snapshot,
then executes a separate strict assertion. This does **not** authorize
reopening or continuing the rejected operation. No cancellation, bypass,
mutation by the observation adapter, or retry of a failed gate is permitted.
Cleanup targets only the exact owned disposable container.

The backend regressions test original gate results, malformed scalars,
unattributed clients, different/extra worker PIDs, role/limit/prepared
transaction drift, bounded observation timeout and refusal outside hosted CI.
The real adversary is mandatory in the G5 validation job.

## Operational prerequisites still open

- Inventory actual PG version, autovacuum settings, XID/MXID age and
  freeze headroom, maintenance progress, all sessions, prepared transactions,
  external writers and privileged topology, without recording secrets or SQL text.
- Schedule approved maintenance before a new cutover attempt, confirm completion
  and verify the fresh strict gate. Never treat a later clear diagnostic as
  authority to resume a rejected cutover.
- Do not cancel emergency wraparound prevention, disable autovacuum on the
  real system, suppress workers, or weaken the gate. See PostgreSQL 15
  documentation on routine vacuuming and autovacuum configuration.
- Validate the actual staging maintenance policy, bounded duration, lock and
  recovery behavior, external backup, and operator authorization separately.
  There is no installed production adapter in this patch.

A green CI run is evidence for the isolated scenario only, not production
authorization or a claim about all maintenance races.
