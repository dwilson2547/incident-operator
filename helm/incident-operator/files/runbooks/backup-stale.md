---
name: backup-stale
description: >-
  A backup or restore-test CronJob has gone too long without a successful run (Postgres dumps, volume and object
  backups, the weekly restore tests): its runs fail, hang or don't start.
match:
  alertname: [PostgresBackupStale, PostgresRestoreTestStale]
priority: 10
precursors: [cronjob-status, cronjob-history, cronjob-last-failed, cronjob-last-failed-job]
operations: [tower-load]
---

## What this looks like
No run of this CronJob has succeeded for a day or more (8 days for the weekly restore tests). Its runs fail, hang,
or don't start. A failed run raised its own JobFailed alert at the time; this one says the cause is still there.
The alert's pod and container labels are the metrics exporter's, not a pod of this CronJob.

## Investigation
- cronjob-status: suspend true means nothing runs until it is resumed. A run in status.active that started long ago
  has hung. No recent lastScheduleTime with suspend false: the CronJob isn't starting runs.
- cronjob-last-failed: the newest failed run on record, started that many hours ago. If that is more than
  hours_since_last_success, it failed before the last success and isn't the cause. No result: no failed run is left
  (deleted, or past the history limit); say so and don't guess the error.
- cronjob-last-failed-job is that run. With several attempts, the first failed attempt is the cause.
  DeadlineExceeded means it hung, most often on the NFS backup share (ask for tower-load). OOMKilled: out of memory.
- pg_dump, pg_restore and psql run in the Job's pod but work on the database server (PGHOST, a postgres or
  postgres-pgvector pod). A line with `ERROR:` is the server's error. "could not resize shared memory segment ...
  No space left on device" is the server's /dev/shm (shared memory) being too small, not a full disk.
- The logs show what ran, not the script. Quote the error line.

## Remediation
- Suspended: resume it once the reason is gone:
  `kubectl -n <namespace> patch cronjob <name> -p '{"spec":{"suspend":false}}'`.
- The failed run's cause, fixed in git: OOMKilled, the Job's memory limit; the server's shared memory, a bigger
  memory-backed /dev/shm (emptyDir, medium Memory) on the server's StatefulSet, not the Job; credentials, the
  secret. A hang on the NFS share: escalate "check Tower and the NFS client on the node".
- The alert clears only when a run succeeds. After the fix, a weekly restore test can be run now instead of next
  week: `kubectl -n <namespace> create job --from=cronjob/<name> <name>-manual-<yyyymmdd>`.
- Say whether the data is safe: for a restore test, whether the nightly dumps it checks still succeed.
- Operation none: nothing here fixes it from the cluster side.
