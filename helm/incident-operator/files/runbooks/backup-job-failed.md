---
name: backup-job-failed
description: >-
  A backup or export Job from a CronJob failed (Postgres dumps, volume and object backups, restore tests, the
  offsite copy, the secrets export).
match:
  alertname: [PostgresBackupJobFailed, OffsiteBackupJobFailed, SecretsBackupJobFailed]
priority: 10
target: {kind: Job, name: job_name, namespace: namespace}
precursors: [job-status, cronjob-history]
operations: [job-logs-long, tower-load, cronjob-status, job-failure-kind, rerun-backup-job]
---

## What this looks like
One run of a backup CronJob failed; the next scheduled run is a fresh try (a separate Stale alert fires after a day
without success). The question is whether the next run will fail the same way.

## Investigation
- job-status: DeadlineExceeded means the run hung or was too slow, most often on the NFS backup share;
  BackoffLimitExceeded, the container failed with an error (in the pod's logs).
- job-status lists every attempt. With failed=2 or more, the first failed attempt is the cause; a later attempt can
  fail differently because of what the first left behind (a repository lock, a half-written file), and its error is
  only a symptom. restic's "already locked" or "already initialized" right after a killed attempt is such a leftover.
- The log lines before the error show which steps finished. A snapshot or dump saved before a later step (prune,
  check) failed is safe; say so.
- Logs show what ran, not the script; don't describe the script beyond them.
- Exit code 137 or OOMKilled: the copy tool ran out of memory (rclone and pg_dump on large data; rclone listing a
  big bucket counts). rclone's "Config file not found - using defaults" is normal, never the cause.
- "permission denied", authentication or connection errors name the cause directly.
- pg_dump, pg_restore and psql work on the database server (PGHOST): an `ERROR:` line is the server's, not this
  pod's. "could not resize shared memory segment ... No space left on device": the server's /dev/shm is too
  small, not a full volume. Other "no space left": the volume this pod writes to.
- cronjob-history: several failures in 7 days point at a lasting cause, a first failure after many successes at a
  passing one; long since the last success is urgent.
- Ask for job-logs-long if the log tail stops before the error, tower-load if the run hung on the backup share.

## Remediation
- A later attempt failing on what an earlier one left: fix the earlier attempt's cause, not the later error. A restic
  lock left by a killed attempt: run `restic unlock` in a one-off pod with the Job's own spec, then fix the cause.
- OOMKilled: raise the Job's memory limit in its manifest or values in git.
- Hung on the NFS share with Tower loaded: escalate "check Tower and the NFS client on the node"; the next run will
  hang too. Never suggest testing with a new NFS mount from a cluster node.
- A one-off network or upstream error with a good history: the next scheduled run will likely succeed; say when to
  check. Only for this cause, and only if that run is days away (the weekly offsite backup): rerun-backup-job.
  Any other cause (OOMKilled, a hang, credentials, permissions, config): operation none, since a rerun fails the
  same way.
- Credentials, permissions or a full volume: name the secret or volume. The server's /dev/shm: a bigger
  memory-backed emptyDir there on the server's StatefulSet in git, not on the Job. Retrying won't help.
- Say whether the data is safe: the last success from cronjob-history, and whether this run saved its copy first.
- The failed Job keeps its alert firing until it is deleted; once the cause is understood:
  `kubectl -n <namespace> delete job <name>`.
