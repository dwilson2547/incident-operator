# Restore-test failures: fix aimed at the Job, stale alerts read the exporter's pod

**Date:** 2026-12-02
**Status:** fixed in prod 2026-12-02: image `sha-3b26b21d9a80` (fix 3b26b21, release 289c331). No stale or backup alert
has fired on it yet; the replays below ran the same code against the live cluster.

## Symptoms

The weekly restore tests failed on 2026-11-29 (cause and fix in cluster-config:
`docs/issues/2026_12_01_restore_test_shm_and_stale_dir.md`). Four incidents, judged against that write-up:

- #347, `PostgresBackupJobFailed` for `postgres-restore-test-pgvector`: the 9B named the wrong cause. A Gemma re-run
  on the same stored evidence named the right one (the server's /dev/shm filled while building an HNSW index), but
  aimed the fix at the restore Job's pod instead of the pgvector server's StatefulSet.
- #366 and #368, `PostgresRestoreTestStale` (one per CronJob) a day later: no runbook matched, so the generic path ran.
  #366 concluded that the kube-state-metrics pod was missing from `postgres` and called the alert a false positive.
  #368 guessed at "exit code 65 or similar" and corrupt dumps. Neither saw the failed run's logs.

## Cause

- **The runbook didn't say whose error it was.** `pg_restore` runs in the Job's pod, but an `ERROR:` it relays comes
  from the database server, and "could not resize shared memory segment ... No space left on device" is that
  server's /dev/shm, not a disk. The backup runbook only said "no space left" names the cause, so the models read it
  as the Job's own space.
- **No runbook for the stale alerts.** `backup-job-failed` targets the Job named by `job_name`, and the stale alerts
  come from `kube_cronjob_*` series, which carry only `namespace` and `cronjob`.
- **The exporter's labels taken for the subject's.** kube-state-metrics series keep the object's labels (namespace,
  and pod and container on `kube_pod_*` metrics) and otherwise carry the exporter's scrape labels. On a CronJob
  metric, `pod` is `prometheus-kube-state-metrics-...`. The generic evidence looked that pod up in `postgres`, got a
  404, and the 9B treated the 404 as the finding.

## Fix

- `backup-job-failed.md`: an `ERROR:` line from pg_dump, pg_restore or psql is the server's; the shared-memory
  message means the server's /dev/shm is too small; the fix for it is a bigger memory-backed /dev/shm on the server's
  StatefulSet in git, not on the Job.
- New runbook `backup-stale.md` for `PostgresBackupStale` and `PostgresRestoreTestStale`, with no target. Its
  precursors read the CronJob (`cronjob-status`, `cronjob-history`). They then find its newest failed Job through
  Prometheus by owner (`cronjob-last-failed`, which also gives how many hours ago it started) and read that Job in
  full (`cronjob-last-failed-job`, the job name taken from the previous result). `cronjob-history` now takes the
  namespace from the alert, so it runs without a target.
- `evidence.collect` skips the pod when it is kube-state-metrics' own: `job=kube-state-metrics` and the pod name
  starts with the `service` label. A `kube_pod_*` alert names a pod that doesn't, so KubePodCrashLooping still reads
  its pod. It also skips looking up a kube-state-metrics `instance` as a node: that is always the exporter's address.

## Verification

- Tests: 131 pass (`test_kube_state_metrics_own_pod_is_not_read_as_the_subject`,
  `test_kube_state_metrics_pod_metric_still_reads_its_pod`, `test_stale_backup_finds_the_cronjobs_last_failed_run`).
- The newest-failed-Job query, run against prod Prometheus on 2026-12-02: `postgres-restore-test-29932440` and
  `postgres-restore-test-pgvector-29932470`, the two failed runs of 11-29.
- `replay --live 366 368` on qwen35-9b with the working tree's runbooks (both failed Jobs still existed):
  - #368 matched `backup-stale`, read the failed run's log and named the server's /dev/shm during the HNSW index
    build. It advised a bigger memory-backed /dev/shm on the pgvector StatefulSet in git, not on the Job, which is the
    fix that shipped (cluster-config 3483a73).
  - #366 read the failed run's log and quoted `photo_dump: FAILED, no dumps found`, with no 404 and no exporter pod.
    It still concluded that the backup was missing. The real cause, a renamed database's leftover directory, isn't
    visible in the logs, so the runbook can't give it.
- `replay 347` (stored evidence) on qwen35-9b with the edited `backup-job-failed`: it put the failure on
  postgres-pgvector-0's /dev/shm and the fix on the server's StatefulSet in git ("not on the Job itself"), where on
  11-29 the 9B named the wrong cause. It still wrote "full" where "too small" is meant.
- Prod, `sha-3b26b21d9a80`: both pods rolled; the triage pod logs `library: 14 runbooks, 55 operations, 0 rejected`.
