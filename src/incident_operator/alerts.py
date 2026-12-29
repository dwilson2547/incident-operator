"""Alertmanager's own word on the alerts behind open incidents: firing, muted or gone.

The webhook only carries what Alertmanager chose to notify, so by itself it leaves an incident "firing" for as long
as no resolve notice arrives. Two cases make that wrong:

- an alert silenced (or inhibited) in Alertmanager stops notifying and never sends a resolve, so its incident would
  read as firing for good, with nothing saying it was muted on purpose;
- a resolve notice that never arrived (the operator was down longer than Alertmanager retries).

So the operator also reads Alertmanager's alert list (API v2, read-only) every `poll_seconds` and records, on each open
incident, what the list says (states.AlertState, Store.reconcile_alerts). The list holds every alert that hasn't
ended, silenced ones included, and drops an alert once it resolves; an alert has the same fingerprint there as in the
webhook payload. An incident whose alert stays out of the list for `gone_after_seconds` is closed without a notice.
That wait is longer than Alertmanager's group_interval, so its own notice normally closes the incident first, and it
covers a restarted Alertmanager, whose list is empty until Prometheus sends its alerts again (about a minute).

A read that fails changes nothing: the states stay as last read, and `Watch.status()` says how old they are and why,
for the page. With the read turned off (no URL), states stored by an earlier run are forgotten (`start`), so that an
incident again counts as firing until its resolve notice arrives.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from . import db
from .settings import Env
from .states import AlertState
from .text import error_text

log = logging.getLogger("incident_operator.alerts")

TIMEOUT = 10                # seconds for one read; the triage loop waits on it
STALE_AFTER_POLLS = 5       # this many poll intervals without a read that worked: the page says the states are old


@dataclass
class Config:
    """From the chart's `alertmanager` values (settings.py: no fallbacks in code)."""
    url: str                    # empty: off, and an incident with no resolve notice counts as firing
    poll_seconds: int
    gone_after_seconds: int     # an alert out of the list this long closes its incident with no notice

    @classmethod
    def from_env(cls, env: Env) -> Config:
        """ALERTMANAGER_POLL_SECONDS and ALERTMANAGER_GONE_AFTER_SECONDS are read only when ALERTMANAGER_URL is
        set."""
        url = env.str("ALERTMANAGER_URL")
        return cls(url=url, poll_seconds=env.int("ALERTMANAGER_POLL_SECONDS") if url else 0,
                   gone_after_seconds=env.int("ALERTMANAGER_GONE_AFTER_SECONDS") if url else 0)


class Alertmanager:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=url.rstrip("/"), timeout=TIMEOUT, transport=transport)

    def alert_states(self) -> dict[str, AlertState]:
        """Every alert in Alertmanager's list, by fingerprint: muted when it is `suppressed` there (silenced or
        inhibited), firing otherwise (`active`, or `unprocessed`: received and not yet routed). Raises httpx.HTTPError
        when Alertmanager can't be reached or answers with an error, ValueError when the answer isn't its alert
        list."""
        r = self._http.get("/api/v2/alerts", params={"active": "true", "silenced": "true", "inhibited": "true",
                                                     "unprocessed": "true"})
        r.raise_for_status()
        alerts: Any = r.json()
        if not isinstance(alerts, list):
            raise ValueError(f"expected a list of alerts, got {type(alerts).__name__}")
        try:
            return {a["fingerprint"]: AlertState.MUTED if a["status"]["state"] == "suppressed" else AlertState.FIRING
                    for a in alerts}
        except (KeyError, TypeError) as e:
            raise ValueError(f"an alert without fingerprint or status.state ({error_text(e, 80)})") from None


def start(store: db.Store, cfg: Config) -> Watch | None:
    """The reader for this process, or None with the read turned off, after forgetting what an earlier run stored."""
    if cfg.url:
        return Watch(store, Alertmanager(cfg.url), cfg)
    forgotten = store.forget_alert_states()
    if forgotten:
        log.info("Alertmanager's alert list is not read: forgot the stored state of %s open incidents", forgotten)
    return None


class Watch:
    """Reads the list when it is due and has the Store apply it. One per process, stepped by the triage loop; the page
    reads `status()` from another thread (attribute reads, each replaced whole)."""

    def __init__(self, store: db.Store, client: Alertmanager, cfg: Config, clock: Callable[[], float] = time.monotonic):
        self.store, self.client, self.cfg, self._clock = store, client, cfg, clock
        self.read_at: datetime | None = None    # the database's time when the latest read that worked was asked for
        self.error: str | None = None           # why the latest read failed; None once one works again
        self._due = 0.0
        self._worked = clock()                  # when a read last worked, on `clock`; the start, before the first

    def status(self) -> dict[str, Any]:
        """`stale`: no read has worked for STALE_AFTER_POLLS intervals, whether it failed or was never tried (the
        triage loop that steps this is stuck)."""
        return {"read_at": self.read_at, "error": self.error,
                "stale": self._clock() - self._worked > STALE_AFTER_POLLS * self.cfg.poll_seconds}

    def step(self) -> int:
        """Read and apply, if `poll_seconds` have passed since the last try. Returns how many incidents changed.

        Never raises: whatever fails (Alertmanager, its answer, the database), the states stay as last read, the page
        says so through `status()`, and the rest of the triage pass goes on."""
        if self._clock() < self._due:
            return 0
        self._due = self._clock() + self.cfg.poll_seconds
        try:
            asked_at = self.store.now()
            changes = self.store.reconcile_alerts(self.client.alert_states(), asked_at, self.cfg.gone_after_seconds)
        except Exception as e:
            if self.error is None:              # once per outage, not once per poll
                log.warning("can't read or apply Alertmanager's alert list (%s): firing/muted stay as last read%s",
                            error_text(e, 200), f", at {self.read_at:%Y-%m-%d %H:%M:%S}" if self.read_at else "",
                            exc_info=not isinstance(e, httpx.HTTPError | ValueError))   # a traceback for the unexpected
            self.error = error_text(e, 200)
            return 0
        if self.error is not None:
            log.info("Alertmanager's alert list is readable again")
        self.read_at, self.error, self._worked = asked_at, None, self._clock()
        for inc_id, alertname, was, now in changes.moved:
            log.info("incident %s (%s): Alertmanager says %s (was %s)", inc_id, alertname, now, was or "not read")
        for inc_id, alertname in changes.closed:
            log.info("incident %s (%s): closed with no resolve notice, gone from Alertmanager for over %ss",
                     inc_id, alertname, self.cfg.gone_after_seconds)
        return len(changes.moved) + len(changes.closed)
