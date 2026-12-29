# Alerts that were mailed every day could not be found on the incident page

**Date:** 2026-12-28
**Component:** `src/incident_operator/db.py` — `list_incidents`; the webhook intake (`record_firing`, `record_resolved`); new: `alerts.py`
**Severity:** Medium — nothing was lost, but the page could not answer "what is firing now", which is what it is opened for.

## Symptom

Daily emails for `TargetDown` (two targets) and for a stale CSI mount, and "none of them are showing up in incident
operator". The incidents existed: the two `TargetDown` incidents, opened 2026-11-22, were rows 145 and 146 of the
list, and the stale-mount incident, opened 2026-12-18, was row 34 of 209, with a fix proposal that had waited ten
days for approval.

## Root cause

### The list was ordered by when an incident opened

`list_incidents` ordered by `greatest(first_seen, last repeat)`. Alertmanager's daily re-send of a firing alert only
moved `last_seen`, which the order ignored. So the longer an alert had been firing, the further down its incident
sat, under every incident opened since, resolved or not.

### "Firing" meant "no resolve notice has arrived"

The operator knew an alert's state only from the webhook. Two cases the webhook can't report:

- An alert silenced in Alertmanager stops notifying and never sends its resolve. Its incident stays open with nothing
  saying it was muted on purpose. (The two `TargetDown` alerts were silenced again that day; without this change they
  would have read as firing for as long as the silence lasts.)
- A resolve notice that never arrives leaves the incident open for good. `docs/design.md` §11 said the operator
  "reconciles from Alertmanager's API on start"; that was never built.

## Troubleshooting steps

1. Queried the incidents table for the alert names from the emails: all three had open incidents, so intake worked.
2. Found their row numbers in `list_incidents()` output: 145, 146 and 34.
3. Read Alertmanager's `/api/v2/alerts` from the operator pod: every open incident's fingerprint was in the list with
   the same fingerprint as the webhook's, silenced ones as `status.state: suppressed`; an alert that resolved was
   dropped from the list at once.

## Fix

### The operator reads Alertmanager's alert list

`alerts.Watch` reads `/api/v2/alerts` once a minute (first step of a triage pass, never raises) and
`Store.reconcile_alerts` records on each open incident `alert_state`: `firing`, `muted` or `gone` (migration `0002`).
`list_incidents` orders firing first, then muted, then the rest, newest first in each; a row counts as firing when one
of its folded repeats is. The page shows the three groups and how fresh the read is.

An incident `gone` for 30 minutes (`alertmanager.goneAfterSeconds`) is closed without a notice. The wait matters:

- Alertmanager's list is empty for about a minute after it restarts, until Prometheus sends its alerts again.
- A flap shorter than `group_interval` (10m) never produces a resolve notice; closing at once would split one incident
  into two.

A firing notice makes a `gone` or `muted` incident `firing` again as of the notice.

### What was checked

- `tests/test_alerts.py`: the client against a scripted transport, the Store against Postgres, and both against a real
  Alertmanager 0.31.1 (firing, silenced, silence removed, resolved, unreachable). Each guard was removed in turn to
  confirm a test fails for it.
- Released as `sha-03eac2564660`. On the first read the two `TargetDown` incidents became `muted` and 16
  `ScrapeJobSuspended` incidents `firing`; the list then had 16 firing rows, the two muted rows at 17 and 18, and 180
  others. Every field the page already used was unchanged for all 198 rows.

## Not changed

- The model's context block (`investigate.py`) still says "still firing" for a related alert with no resolve yet.
- An open incident is only created from a webhook notice, never from the list: a firing notice lost for good is not
  recovered until Alertmanager's `repeat_interval` (1d) sends it again.
