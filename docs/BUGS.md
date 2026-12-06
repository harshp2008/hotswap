# Bugs found by the tests (and fixed)

| id | run | found by | what was wrong | fix |
|---|---|---|---|---|
| B1 | build | smoke flow | `EventBus.emit(kind=...)` clashed with `notice(kind=...)` keyword | first parameter made positional-only |
| B2 | build | history tests | `parse_ts_name` used `mktime` (local timezone) for UTC names | `calendar.timegm` |
| B3 | build | policy tests | a transaction could plan more than `max_txn_gb` when one big file did not fit | files that would exceed the budget are skipped, `needs_confirmation` set |
| B4 | build | remote tests | `RcloneRemote.reachable` treated a missing local base as a failure | exit code 3 accepted |
| B5 | invariants | inv9 lifecycle | `wait_job` returned `queued` while an earlier job was still in the queue | loop until our job ran or nothing can run |
| B6 | eviction | fill-past-low test | every automatic eviction (cleaner, quota, make-room) failed: `_execute_plan` passed file names, the offload engine unpacked `(name, size)` pairs | the engine accepts both forms |
| B7 | edges | resolve test | two containers with the same name in different collections could not be addressed | `Collection/name` accepted by every command |
