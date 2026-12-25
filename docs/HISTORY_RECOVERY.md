# Historical API recovery

The backend and research backfill require the same Redis database and the same
durable local file, `try12/backend/history-checkpoints.sqlite3`. The file stores
the latest budget payload per hashed client identifier, including a random
revision. Keep it outside Redis snapshot rollback and retain it across code
updates. This is a single-host design. Separate containers or checkouts with
independent copies cannot coordinate safely. Do not use a network filesystem
or restore both stores from the same old backup.

## First use

Enrollment is an offline operator action. Keep all historical producers idle.
Check that the client has no outstanding requests, pauses, retry deadlines or
usage in the preceding hour. Resolve any uncertainty with broker records.
After verification, the provisioning API is
`await HistoryStore(lambda: redis).enroll(history_key(client_code), verified_idle=True)`
with an authenticated async client for the intended database. The flag is an
operator attestation. The method cannot establish inactivity by itself.
Enrollment refuses an existing Redis key or local row. For a legacy producer,
allow the old expiring key to age out while idle and verify the quiet period
before first enrollment. Keep legacy writers disabled after migration.

## Lost or mismatched state

1. Keep historical producers stopped or deferred. Preserve both records and
   examine the `recovery_required` admission counter, logs and broker history.
   Check for wrong paths, Redis database selection and rolled-back volumes.
2. A confirmed current Redis record matching the independently retained local
   payload resumes automatically. During a write the local payload advances
   first. An interrupted write can leave it ahead even if no HTTP request ran.
3. For missing or stale Redis state, verify that the SQLite row is current,
   the only writer set used this checkpoint and no later attempt is missing.
   With producers quiescent, an authorized operator can restore the exact
   `budgets.payload` text for that client to the matching Redis key without
   expiration. Preserve its revision and serialization. Do not delete the
   checkpoint or initialize blank counters as a recovery mechanism.
4. A dispatch with no confirmed outcome remains blocked after its lease.
   Reconcile the owner, response and any longer Retry-After before resolving
   it. For a verified response, the store's `finish` method accepts the original
   owner and cooldown. Never mark an uncertain request successful. If either
   record cannot be trusted, keep admission blocked pending manual reconciliation.
5. Confirm the next admission respects all remaining windows and pauses.
   A new connection can initially defer during reconnect. A retry must still
   pass both stores. A genuine outage never authorizes a local fallback.
