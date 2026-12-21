# Bench database migration 0002 → 0005: runbook

**Status:** plan only. Not applied. Apply only with explicit approval.
**Target:** the bench database `rescueswarm_bench` (PostgreSQL 18, local service `postgresql-x64-18`).
**Why:** the bench is at revision `0002_sector_reassignments`. The current code needs `0005_execution_journal`: the task model (Stage D1), one open task per aircraft (D2) and the durable execution journal (D3/D4). The backend must not run against the bench until this is done.

`nidar_gcs_test` and `nidar_gcs_itest` are already at 0005. The same migrations ran there.

---

## 1. What the migrations change

All three add things. No existing table is rewritten, renamed or dropped, and no existing row changes.

| Revision | Adds |
|---|---|
| `0003_mission_tasks` | Table `mission_tasks`; indexes `ix_mission_tasks_created_at`, `ix_mission_tasks_mission_state`; partial unique indexes `uq_mission_tasks_open_sector` and `uq_mission_tasks_open_survivor_type` |
| `0004_one_task_per_aircraft` | Partial unique index on `mission_tasks.assigned_drone_uuid` (one open task per aircraft) |
| `0005_execution_journal` | Tables `mission_executions` and `mission_execution_steps`; index `uq_mission_executions_one_active` (one active start per mission); `ix_mission_execution_steps_execution`; replaces the `mission_tasks → search_sectors` foreign key |

The new unique indexes are built on the new, empty `mission_tasks` table, so they can't conflict with existing data. The bench's last fingerprint (2026-12-20) showed 0 missions and 0 search sectors.

## 2. Preconditions (all must hold)

1. **The backend is stopped.** Nothing listens on port 8000:
   `netstat -ano | findstr ":8000 "` prints nothing.
2. **`ENABLE_DRONE_CONNECTIONS=false`.** No aircraft, SITL or COM port is involved in this procedure.
3. **Free space on C: is at least 5 GB.** The PostgreSQL data directory is `C:\Program Files\PostgreSQL\18\data`; C: ran completely full on 2026-12-20. Check with `Get-PSDrive C`.
4. **There is a backup folder on D:,** never C:, for example `D:\GCS_backups`.
5. **You know the bench database user.** Each command below prompts for its password; never put it on the command line or in this document.
6. **The working tree has the migration files** `alembic/versions/0003_*`, `0004_*` and `0005_*`.

## 3. Take a full backup

```powershell
$stamp = Get-Date -Format yyyyMMdd_HHmm
& "C:\Program Files\PostgreSQL\18\bin\pg_dump.exe" -h 127.0.0.1 -U <bench-db-user> -Fc `
    -f "D:\GCS_backups\rescueswarm_bench_pre0003_$stamp.dump" rescueswarm_bench
```

Check that the file exists and is not empty, and that it lists the existing tables:

```powershell
& "C:\Program Files\PostgreSQL\18\bin\pg_restore.exe" -l "D:\GCS_backups\rescueswarm_bench_pre0003_$stamp.dump" | Select-String "TABLE DATA" | Measure-Object
```

**Record the pre-migration fingerprint:** the alembic revision, the table count, and row counts for `operators`, `drones`, `missions`, `mission_events` and `audit_logs`. The audit helper `bench_snapshot.py` prints exactly these values without secrets.

## 4. Rehearse on a copy (required)

```powershell
$bin = "C:\Program Files\PostgreSQL\18\bin"
& "$bin\createdb.exe" -h 127.0.0.1 -U <bench-db-user> rescueswarm_bench_rehearsal
& "$bin\pg_restore.exe" -h 127.0.0.1 -U <bench-db-user> -d rescueswarm_bench_rehearsal `
    "D:\GCS_backups\rescueswarm_bench_pre0003_$stamp.dump"
```

Run the migrations against the copy only. `DATABASE_URL` in the process environment takes precedence over `.env`, so `.env` stays unchanged:

```powershell
$env:ENABLE_DRONE_CONNECTIONS = "false"
$env:DATABASE_URL = "postgresql+asyncpg://<bench-db-user>:<password>@127.0.0.1:5432/rescueswarm_bench_rehearsal"
.\.venv312\Scripts\alembic.exe upgrade 0005_execution_journal
.\.venv312\Scripts\alembic.exe current          # expect: 0005_execution_journal (head)
Remove-Item Env:DATABASE_URL
```

Type the URL in an interactive shell and don't save it to a script or to the shell history file. Then check the copy:

- `alembic current` shows `0005_execution_journal`.
- The tables `mission_tasks`, `mission_executions` and `mission_execution_steps` exist.
- Every count from the pre-migration fingerprint is unchanged.

Rehearse the rollback on the copy too (§7, option A), then upgrade it again. If anything differs from what is expected, **stop**; the bench has not been touched.

When finished, drop the copy:

```powershell
& "$bin\dropdb.exe" -h 127.0.0.1 -U <bench-db-user> rescueswarm_bench_rehearsal
```

## 5. Apply to the bench

Only after §4 passed and the approval is recorded:

```powershell
$env:ENABLE_DRONE_CONNECTIONS = "false"
$env:DATABASE_URL = "postgresql+asyncpg://<bench-db-user>:<password>@127.0.0.1:5432/rescueswarm_bench"
.\.venv312\Scripts\alembic.exe upgrade 0005_execution_journal
.\.venv312\Scripts\alembic.exe current
Remove-Item Env:DATABASE_URL
```

Name the target revision explicitly rather than `head`, so that a later, unreviewed migration can't ride along.

## 6. Verify

1. `alembic current` shows `0005_execution_journal (head)`.
2. The three new tables exist and are empty.
3. The pre-migration counts are unchanged, especially `mission_events`. The audit history must be identical.
4. Start the backend with `ENABLE_DRONE_CONNECTIONS=false` and check `/api/v1/system/health`. It should report the database reachable and no schema error.
5. Record the outcome, with the date and who applied it, in `docs/REAL_HARDWARE_VALIDATION_LOG.md`.

## 7. Roll back

- **Option A, schema only.** This drops the three new tables, which are empty unless the new backend has already run:
  `alembic downgrade 0002_sector_reassignments` (with `DATABASE_URL` set as in §5).
  Use it only if nothing has been written to `mission_tasks` or `mission_executions`.
- **Option B, full restore** from the §3 backup. Stop the backend, then:
  ```powershell
  & "$bin\dropdb.exe" -h 127.0.0.1 -U <bench-db-user> rescueswarm_bench
  & "$bin\createdb.exe" -h 127.0.0.1 -U <bench-db-user> rescueswarm_bench
  & "$bin\pg_restore.exe" -h 127.0.0.1 -U <bench-db-user> -d rescueswarm_bench "D:\GCS_backups\rescueswarm_bench_pre0003_<stamp>.dump"
  ```
  This is destructive to the live database, so it needs its own approval.

## 8. Out of scope

- No aircraft, SITL, COM port, MAVLink or camera configuration is involved.
- `.env`, credentials and security settings stay unchanged.
- The open housekeeping items stay separate decisions: deactivating `audit_operator` and rotating the secrets. This runbook does not do them.
