"""Alertmanager's alert list decides which open incidents still fire, are muted, or are gone (alerts.py,
Store.reconcile_alerts), and the page's list puts them in that order (Store.list_incidents).

Three kinds of test: the client against a scripted HTTP transport, the Store against a real Postgres (needs_pg), and
the client and the whole path against a real Alertmanager of production's version (needs_am; conftest.py says how to
start one)."""
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import AM_URL, alert, needs_am, needs_pg, sql
from fastapi.testclient import TestClient
from testconfig import ui_settings

from incident_operator import alerts, db
from incident_operator.alerts import STALE_AFTER_POLLS, Alertmanager, Config, Watch
from incident_operator.app import create_ui_app
from incident_operator.settings import Env, MissingSettings
from incident_operator.states import AlertState, FixStatus, IncidentStatus

FIRING, MUTED, GONE = AlertState.FIRING, AlertState.MUTED, AlertState.GONE
GRACE = 1800


def row(store, inc_id) -> dict:
    return sql(store, "SELECT * FROM incidents WHERE id = %s", (inc_id,))[0]


def read(store, states, grace=GRACE):
    """One read of Alertmanager's list, asked for now."""
    return store.reconcile_alerts(states, store.now(), grace)


def backdate(store, inc_id, column, seconds):
    assert column in ("alert_state_since", "first_seen", "last_seen")
    sql(store, f"UPDATE incidents SET {column} = now() - make_interval(secs => %s) WHERE id = %s", (seconds, inc_id))


# -- the client, against a scripted transport --------------------------------------------------------------------------

def scripted(handler) -> Alertmanager:
    return Alertmanager("http://alertmanager.test/", transport=httpx.MockTransport(handler))


def am_alert(fp, state, **by):
    return {"fingerprint": fp, "labels": {"alertname": "X"},
            "status": {"state": state, "silencedBy": [], "inhibitedBy": [], "mutedBy": [], **by}}


def test_client_asks_for_every_alert_and_maps_suppressed_to_muted():
    asked = []

    def handler(request):
        asked.append(request.url)
        return httpx.Response(200, json=[am_alert("a", "active"), am_alert("s", "suppressed", silencedBy=["x"]),
                                         am_alert("i", "suppressed", inhibitedBy=["a"]), am_alert("u", "unprocessed")])
    assert scripted(handler).alert_states() == {"a": FIRING, "s": MUTED, "i": MUTED, "u": FIRING}
    [url] = asked
    assert url.path == "/api/v2/alerts"                          # the trailing slash of the configured URL is dropped
    assert dict(url.params) == {"active": "true", "silenced": "true", "inhibited": "true", "unprocessed": "true"}


@pytest.mark.parametrize("response, error", [
    (httpx.Response(500, text="boom"), httpx.HTTPStatusError),
    (httpx.Response(200, text="<html>a proxy's page</html>"), ValueError),
    (httpx.Response(200, json={"status": "error"}), ValueError),
    (httpx.Response(200, json=[{"fingerprint": "a"}]), ValueError),
    (httpx.Response(200, json=["a"]), ValueError),
], ids=["server error", "not json", "not a list", "no status", "not an alert"])
def test_client_refuses_an_answer_that_is_not_the_alert_list(response, error):
    with pytest.raises(error):
        scripted(lambda request: response).alert_states()


def test_client_reports_an_alertmanager_that_is_not_there():
    with pytest.raises(httpx.HTTPError):
        Alertmanager("http://127.0.0.1:9").alert_states()        # nothing listens on the discard port


def test_settings_other_two_are_needed_only_with_a_url():
    env = Env({"ALERTMANAGER_URL": ""})
    assert Config.from_env(env) == Config(url="", poll_seconds=0, gone_after_seconds=0)
    env.check()
    env = Env({"ALERTMANAGER_URL": "http://am"})
    Config.from_env(env)
    with pytest.raises(MissingSettings) as e:
        env.check()
    assert e.value.names == ["ALERTMANAGER_POLL_SECONDS", "ALERTMANAGER_GONE_AFTER_SECONDS"]


# -- the Store, against Postgres ---------------------------------------------------------------------------------------

@needs_pg
def test_open_incidents_take_their_state_from_the_list_and_keep_when_it_changed(store):
    a, _ = store.record_firing(alert("a"))
    b, _ = store.record_firing(alert("b"))
    c, _ = store.record_firing(alert("c"))
    assert row(store, a)["alert_state"] is None                              # not read yet
    changes = read(store, {"a": FIRING, "b": MUTED})
    assert changes.moved == [(a, "KubePodCrashLooping", None, FIRING), (b, "KubePodCrashLooping", None, MUTED),
                             (c, "KubePodCrashLooping", None, GONE)]
    assert changes.closed == []
    assert [row(store, i)["alert_state"] for i in (a, b, c)] == ["firing", "muted", "gone"]
    since = row(store, b)["alert_state_since"]
    assert since is not None

    assert read(store, {"a": FIRING, "b": MUTED}).moved == []                # the same answer changes nothing
    assert row(store, b)["alert_state_since"] == since
    assert read(store, {"a": FIRING, "b": FIRING}).moved == [(b, "KubePodCrashLooping", MUTED, FIRING)]  # unsilenced
    assert row(store, b)["alert_state_since"] > since


@needs_pg
def test_gone_closes_only_after_the_wait_and_as_of_when_it_went(store):
    inc, _ = store.record_firing(alert("a"))
    read(store, {})
    backdate(store, inc, "alert_state_since", GRACE - 60)
    assert read(store, {}).closed == [] and row(store, inc)["alert_resolved_at"] is None     # not long enough yet

    backdate(store, inc, "alert_state_since", GRACE + 60)
    went = row(store, inc)["alert_state_since"]
    assert read(store, {}).closed == [(inc, "KubePodCrashLooping")]
    r = row(store, inc)
    assert r["alert_resolved_at"] == went and r["alert_state"] == "gone"     # `gone` stays: no notice closed this one
    assert read(store, {}).closed == []                                      # once

    # Alertmanager's notice arriving late finds nothing open, and the next firing is a new incident.
    assert store.record_resolved(alert("a", status="resolved")) is None
    again, created = store.record_firing(alert("a"))
    assert created and again != inc


@needs_pg
def test_alert_back_in_the_list_before_the_wait_is_over_is_firing_again(store):
    """A flap shorter than Alertmanager's group_interval: it never sent a resolve, so the incident must stay open."""
    inc, _ = store.record_firing(alert("a"))
    read(store, {})
    backdate(store, inc, "alert_state_since", GRACE - 60)
    assert read(store, {"a": FIRING}).moved == [(inc, "KubePodCrashLooping", GONE, FIRING)]
    backdate(store, inc, "alert_state_since", GRACE + 60)                    # firing for long: that closes nothing
    assert read(store, {"a": FIRING}).closed == [] and row(store, inc)["alert_resolved_at"] is None


@needs_pg
def test_a_restarted_alertmanager_with_an_empty_list_closes_nothing(store):
    ids = [store.record_firing(alert(fp))[0] for fp in ("a", "b")]
    read(store, {"a": FIRING, "b": MUTED})
    changes = read(store, {})                                                # it has just started: no alerts yet
    assert [m[3] for m in changes.moved] == [GONE, GONE] and changes.closed == []
    read(store, {"a": FIRING, "b": MUTED})                                   # Prometheus has sent them again
    assert [row(store, i)["alert_state"] for i in ids] == ["firing", "muted"]
    assert all(row(store, i)["alert_resolved_at"] is None for i in ids)


@needs_pg
def test_a_notice_newer_than_the_list_wins(store):
    """The webhook says firing after the list was asked for: the list not having the alert proves nothing."""
    inc, _ = store.record_firing(alert("a"))
    asked_at = store.now()
    store.record_firing(alert("a"))                                          # a re-send lands while the list is read
    assert store.reconcile_alerts({}, asked_at, GRACE).moved == [] and row(store, inc)["alert_state"] is None
    assert read(store, {}).moved == [(inc, "KubePodCrashLooping", None, GONE)]   # a list asked for after it does count


@needs_pg
@pytest.mark.parametrize("listed_as", [{}, {"a": MUTED}], ids=["gone", "muted"])
def test_a_firing_notice_makes_a_gone_or_muted_incident_firing_as_of_the_notice(store, listed_as):
    """Alertmanager notifies only for an alert that fires unmuted. Without this, an alert that fired again between two
    reads would be closed as of when it first went, before its own latest notice."""
    inc, _ = store.record_firing(alert("a"))
    read(store, listed_as)
    backdate(store, inc, "alert_state_since", GRACE + 60)                    # gone long enough to be closed next
    went = row(store, inc)["alert_state_since"]

    assert store.record_firing(alert("a")) == (inc, False)                   # it fires again, and says so
    r = row(store, inc)
    assert r["alert_state"] == "firing" and r["alert_state_since"] > went and r["alert_resolved_at"] is None

    changes = read(store, {})                                                # and is out of the list at the next read
    assert changes.moved == [(inc, "KubePodCrashLooping", FIRING, GONE)] and changes.closed == []
    r = row(store, inc)
    assert r["alert_resolved_at"] is None and r["alert_state_since"] >= r["last_seen"]   # the wait starts over


@needs_pg
def test_a_firing_notice_leaves_a_firing_or_unread_incident_as_it_was(store):
    """The daily re-send must not reset how long the alert has been firing, or make an unread one look read."""
    a, _ = store.record_firing(alert("a"))
    b, _ = store.record_firing(alert("b"))
    read(store, {"a": FIRING, "b": FIRING})
    sql(store, "UPDATE incidents SET alert_state = NULL, alert_state_since = NULL WHERE id = %s", (b,))
    backdate(store, a, "alert_state_since", 3600)
    since = row(store, a)["alert_state_since"]
    store.record_firing(alert("a"))
    store.record_firing(alert("b"))
    assert (row(store, a)["alert_state"], row(store, a)["alert_state_since"]) == ("firing", since)
    assert (row(store, b)["alert_state"], row(store, b)["alert_state_since"]) == (None, None)


@needs_pg
def test_a_resolve_notice_clears_the_state_and_resolved_incidents_are_left_alone(store):
    inc, _ = store.record_firing(alert("a"))
    read(store, {"a": MUTED})
    assert store.record_resolved(alert("a", status="resolved")) == inc
    r = row(store, inc)
    assert r["alert_resolved_at"] is not None and r["alert_state"] is None and r["alert_state_since"] is None
    assert read(store, {"a": FIRING}).moved == []                            # the same fingerprint fires again later:
    assert row(store, inc)["alert_state"] is None                            # that is not this incident's alert


@needs_pg
def test_a_resolve_that_lands_between_reading_the_row_and_updating_it_is_kept(store):
    """reconcile_alerts reads the open incidents, then updates each: one resolved in between must stay resolved."""
    inc, _ = store.record_firing(alert("a"))
    asked_at = store.now()

    class ResolvingStates(dict):
        def get(self, key, default=None):                                    # called once per open incident, mid-pass
            store.record_resolved(alert("a", status="resolved"))
            return FIRING
    assert store.reconcile_alerts(ResolvingStates(), asked_at, GRACE).moved == []
    r = row(store, inc)
    assert r["alert_resolved_at"] is not None and r["alert_state"] is None


def listed(store, **kw) -> list[tuple[int, str | None]]:
    return [(i["id"], i["live"]) for i in store.list_incidents(**kw)]


@needs_pg
def test_list_puts_firing_first_then_muted_then_the_rest_newest_first_in_each(store):
    ids = {}
    for age, fp in enumerate(("resolved_new", "firing_new", "muted", "resolved_old", "firing_old", "unread", "going")):
        ids[fp], _ = store.record_firing(alert(fp, pod=fp))
        backdate(store, ids[fp], "first_seen", age * 3600)                   # in order: the first is the newest
        backdate(store, ids[fp], "last_seen", age * 3600)
    for fp in ("resolved_new", "resolved_old"):
        store.record_resolved(alert(fp, status="resolved"))
    assert [live for _, live in listed(store)] == ["firing"] * 5 + [None] * 2    # nothing read: no notice = firing

    read(store, {"firing_new": FIRING, "firing_old": FIRING, "muted": MUTED, "unread": FIRING})
    sql(store, "UPDATE incidents SET alert_state = NULL, alert_state_since = NULL WHERE id = %s", (ids["unread"],))
    assert listed(store) == [
        (ids["firing_new"], "firing"), (ids["firing_old"], "firing"), (ids["unread"], "firing"),
        (ids["muted"], "muted"),
        (ids["resolved_new"], None), (ids["resolved_old"], None), (ids["going"], None)]
    # The page shows the first rows only: what still fires is never the part cut off.
    assert listed(store, limit=3) == [(ids["firing_new"], "firing"), (ids["firing_old"], "firing"),
                                      (ids["unread"], "firing")]


@needs_pg
def test_a_row_is_firing_or_muted_when_one_of_its_folded_repeats_is(store):
    parents = {}
    for fp in ("p_firing", "p_muted", "p_quiet"):
        parents[fp], _ = store.record_firing(alert(fp, pod=fp))
        store.record_resolved(alert(fp, status="resolved"))                  # the answered incident itself resolved
        backdate(store, parents[fp], "first_seen", 7200)
        rep, _ = store.record_firing(alert(fp + "_again", pod=fp))
        store.set_status(rep, IncidentStatus.REPEAT, repeat_of=parents[fp])
    store.record_resolved(alert("p_quiet_again", status="resolved"))
    read(store, {"p_firing_again": FIRING, "p_muted_again": MUTED})
    rows = {i["id"]: i for i in store.list_incidents()}
    assert set(rows) == set(parents.values())                                # repeats are folded, not listed
    assert [(i["live"], i["repeats"], i["repeats_firing"], i["repeats_muted"])
            for i in (rows[parents[k]] for k in parents)] == [("firing", 1, 1, 0), ("muted", 1, 0, 1), (None, 1, 0, 0)]
    assert [i for i, _ in listed(store)][:2] == [parents["p_firing"], parents["p_muted"]]
    # The incident's own page lists its repeats with the same word, not "firing" for every one without a resolve.
    assert [[(r["alert_state"], r["alert_resolved_at"] is None, r["alert_state_since"] is not None)
             for r in store.repeats(parents[k])] for k in parents] == [
        [("firing", True, True)], [("muted", True, True)], [(None, False, False)]]


@needs_pg
def test_list_row_keeps_the_fields_the_page_reads(store):
    inc, _ = store.record_firing(alert("a", namespace="n", pod="p"))
    store.set_status(inc, IncidentStatus.ANALYSED, analysis="x" * 400, analysis_model="m", analysis_worker="w")
    store.add_op_run(inc, "fix-a", "rev", {}, "approve", FixStatus.PROPOSED)
    store.add_op_run(inc, "fix-b", "rev", {}, "approve", FixStatus.REJECTED)
    read(store, {"a": MUTED})
    [i] = store.list_incidents()
    assert set(i) == {"id", "fingerprint", "alertname", "severity", "labels", "status", "runbook", "first_seen",
                      "last_seen", "alert_resolved_at", "alert_state", "alert_state_since", "analysis_model",
                      "analysis_worker", "notified_at", "analysis_preview", "fix_status", "repeats", "repeats_firing",
                      "repeats_muted", "last_repeat", "live"}
    assert (i["fingerprint"], i["labels"]["pod"], i["status"], i["analysis_model"]) == ("a", "p", "analysed", "m")
    assert i["analysis_preview"] == "x" * 300 and i["fix_status"] == "rejected"      # its newest fix
    assert (i["repeats"], i["repeats_firing"], i["repeats_muted"], i["last_repeat"]) == (0, 0, 0, None)
    assert (i["alert_state"], i["live"]) == ("muted", "muted") and i["alert_state_since"] is not None


# -- the reader: when it reads, and what a failed read leaves behind ---------------------------------------------------

class Scripted(Alertmanager):
    """Answers in order: a dict is the list, an exception is a failed read."""

    def __init__(self, *answers):
        self.answers, self.reads = list(answers), 0

    def alert_states(self):
        self.reads += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def watch(store, *answers, poll=60, grace=GRACE) -> tuple[Watch, Clock, Scripted]:
    clock, client = Clock(), Scripted(*answers)
    return Watch(store, client, Config("http://am", poll, grace), clock), clock, client


@needs_pg
def test_reader_reads_once_per_poll_interval(store):
    inc, _ = store.record_firing(alert("a"))
    w, clock, client = watch(store, {"a": MUTED}, {"a": FIRING})
    assert w.status() == {"read_at": None, "error": None, "stale": False}
    assert w.step() == 1 and w.step() == 0 and client.reads == 1            # the second step isn't due
    assert row(store, inc)["alert_state"] == "muted" and w.read_at is not None
    clock.t += 59
    assert w.step() == 0 and client.reads == 1
    clock.t += 1
    assert w.step() == 1 and client.reads == 2 and row(store, inc)["alert_state"] == "firing"


@needs_pg
def test_failed_read_changes_nothing_says_so_once_and_recovers(store, caplog):
    inc, _ = store.record_firing(alert("a"))
    down = httpx.ConnectError("connection refused")
    w, clock, _ = watch(store, {"a": MUTED}, down, down, ValueError("expected a list of alerts, got dict"), {})
    w.step()
    read_at = w.read_at
    backdate(store, inc, "alert_state_since", GRACE + 60)                    # were it gone, it would close at once
    before = row(store, inc)

    caplog.set_level(logging.INFO, logger="incident_operator.alerts")
    for _ in range(3):
        clock.t += 60
        assert w.step() == 0
    assert row(store, inc) == before                                         # still muted, still open
    assert w.read_at == read_at and w.error == "ValueError: expected a list of alerts, got dict"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "ConnectError: connection refused" in warnings[0]      # once, not per poll
    assert "stay as last read" in warnings[0]

    clock.t += 60
    assert w.step() == 1 and w.error is None and w.read_at > read_at
    assert row(store, inc)["alert_state"] == "gone" and row(store, inc)["alert_resolved_at"] is None
    assert any("readable again" in r.getMessage() for r in caplog.records)


class BrokenStore(db.Store):
    """A Store whose database went away."""

    def __init__(self):
        pass

    def now(self):
        raise RuntimeError("connection to server failed")


@needs_pg
def test_reader_never_raises_and_reports_any_failure(store, caplog):
    """The triage pass calls step() first: an exception here would stop triage and email, for a list that only orders
    the page. A failure nobody expected gets a traceback, once."""
    inc, _ = store.record_firing(alert("a"))
    w, clock, client = watch(store, {"a": MUTED}, {"a": FIRING}, {"a": FIRING})
    w.step()
    working, w.store = w.store, BrokenStore()
    caplog.set_level(logging.INFO, logger="incident_operator.alerts")
    for _ in range(2):
        clock.t += 60
        assert w.step() == 0
    assert w.error == "RuntimeError: connection to server failed" and client.reads == 1
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.exc_info and "stay as last read" in warning.getMessage()
    assert row(store, inc)["alert_state"] == "muted"

    w.store = working
    clock.t += 60
    assert w.step() == 1 and w.error is None and row(store, inc)["alert_state"] == "firing"


@needs_pg
def test_reader_says_stale_when_no_read_has_worked_for_several_intervals(store):
    w, clock, _ = watch(store, {}, httpx.ConnectError("refused"), {})
    limit = STALE_AFTER_POLLS * 60
    clock.t += limit + 1                                                     # the loop never came round to it
    assert w.status() == {"read_at": None, "error": None, "stale": True}
    w.step()
    assert w.status()["stale"] is False and w.read_at is not None
    clock.t += limit
    assert w.status()["stale"] is False                                      # exactly the limit: not yet
    w.step()                                                                 # this read fails
    clock.t += 1
    assert (w.status()["stale"], w.status()["error"]) == (True, "ConnectError: refused")
    clock.t += 60
    w.step()
    assert w.status()["stale"] is False and w.error is None


@needs_pg
def test_read_turned_off_forgets_stored_states_so_no_resolve_means_firing_again(store, caplog):
    ids = [store.record_firing(alert(fp, pod=fp))[0] for fp in ("muted", "gone", "closed", "firing")]
    read(store, {"muted": MUTED, "firing": FIRING})
    backdate(store, ids[2], "alert_state_since", GRACE + 60)
    assert read(store, {"muted": MUTED, "firing": FIRING}).closed == [(ids[2], "KubePodCrashLooping")]
    assert [live for _, live in sorted(listed(store))] == ["muted", None, None, "firing"]

    caplog.set_level(logging.INFO, logger="incident_operator.alerts")
    assert alerts.start(store, Config(url="", poll_seconds=0, gone_after_seconds=0)) is None
    assert [live for _, live in sorted(listed(store))] == ["firing", "firing", None, "firing"]
    assert [row(store, i)["alert_state"] for i in ids] == [None, None, "gone", None]     # history keeps its word
    assert [r.getMessage() for r in caplog.records] == [
        "Alertmanager's alert list is not read: forgot the stored state of 3 open incidents"]
    assert alerts.start(store, Config(url="", poll_seconds=0, gone_after_seconds=0)) is None    # nothing left to forget
    assert len(caplog.records) == 1

    w = alerts.start(store, Config(url="http://127.0.0.1:9", poll_seconds=60, gone_after_seconds=GRACE))
    assert isinstance(w, Watch) and w.cfg.poll_seconds == 60


@needs_pg
def test_reader_logs_what_changed_and_what_it_closed(store, caplog):
    inc, _ = store.record_firing(alert("a", alertname="TargetDown"))
    w, clock, _ = watch(store, {"a": MUTED}, {}, {})
    caplog.set_level(logging.INFO, logger="incident_operator.alerts")
    w.step()
    clock.t += 60
    w.step()
    backdate(store, inc, "alert_state_since", GRACE + 60)
    clock.t += 60
    assert w.step() == 1
    said = [r.getMessage() for r in caplog.records]
    assert said == [f"incident {inc} (TargetDown): Alertmanager says muted (was not read)",
                    f"incident {inc} (TargetDown): Alertmanager says gone (was muted)",
                    f"incident {inc} (TargetDown): closed with no resolve notice, gone from Alertmanager for over "
                    f"{GRACE}s"]


@needs_pg
def test_api_lists_in_order_and_says_how_fresh_the_states_are(store):
    old, _ = store.record_firing(alert("old", pod="old"))
    store.record_resolved(alert("old", status="resolved"))
    mid, _ = store.record_firing(alert("mid", pod="mid"))
    new, _ = store.record_firing(alert("new", pod="new"))
    backdate(store, mid, "first_seen", 3600)
    w, clock, _ = watch(store, {"mid": FIRING, "new": MUTED}, httpx.ConnectError("refused"))
    with TestClient(create_ui_app(store, ui_settings(), None, w)) as c:
        w.step()
        d = c.get("/api/incidents").json()
        assert [(i["id"], i["live"], i["alert_state"]) for i in d["incidents"]] == [
            (mid, "firing", "firing"), (new, "muted", "muted"), (old, None, None)]
        assert (d["alertmanager"]["error"], d["alertmanager"]["stale"]) == (None, False)
        assert datetime.fromisoformat(d["alertmanager"]["read_at"]) == w.read_at
        clock.t += 60
        w.step()
        d = c.get("/api/incidents").json()
        assert d["alertmanager"]["error"] == "ConnectError: refused"         # the page says the states are old
        assert datetime.fromisoformat(d["alertmanager"]["read_at"]) == w.read_at
        assert c.get(f"/api/incidents/{new}").json()["alert_state"] == "muted"
    with TestClient(create_ui_app(store, ui_settings())) as c:              # no ALERTMANAGER_URL: not read at all
        d = c.get("/api/incidents").json()
        assert d["alertmanager"] is None and [i["id"] for i in d["incidents"]] == [mid, new, old]


# -- against a real Alertmanager ---------------------------------------------------------------------------------------

def post_alert(labels: dict, ends_at: datetime | None = None) -> None:
    body = {"labels": labels, "annotations": {}, "startsAt": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
    if ends_at:
        body["endsAt"] = ends_at.isoformat()
    httpx.post(f"{AM_URL}/api/v2/alerts", json=[body], timeout=10).raise_for_status()


def fingerprint_of(test_id: str) -> str | None:
    listed = httpx.get(f"{AM_URL}/api/v2/alerts", params={"filter": f'test_id="{test_id}"'}, timeout=10).json()
    return listed[0]["fingerprint"] if listed else None


def eventually(what, seconds=15):
    """Alertmanager applies an alert or a silence within moments, not within the request that posted it."""
    deadline = time.monotonic() + seconds
    while True:
        got = what()
        if got or time.monotonic() > deadline:
            return got
        time.sleep(0.25)


@pytest.fixture
def real_alert():
    """An alert firing in the real Alertmanager, labelled so that only this test sees it. Yields its labels and the
    fingerprint Alertmanager gave it (the one its webhook would carry)."""
    test_id = uuid.uuid4().hex
    labels = {"alertname": "IncidentOperatorTest", "severity": "warning", "test_id": test_id}
    post_alert(labels)
    fp = eventually(lambda: fingerprint_of(test_id))
    assert fp, "the posted alert never showed in Alertmanager's list"
    silences = []
    yield labels, fp, silences
    post_alert(labels, ends_at=datetime.now(UTC))
    for sid in silences:
        httpx.delete(f"{AM_URL}/api/v2/silence/{sid}", timeout=10)


def silence(labels: dict) -> str:
    now = datetime.now(UTC)
    r = httpx.post(f"{AM_URL}/api/v2/silences", timeout=10, json={
        "matchers": [{"name": "test_id", "value": labels["test_id"], "isRegex": False, "isEqual": True}],
        "startsAt": now.isoformat(), "endsAt": (now + timedelta(hours=1)).isoformat(),
        "createdBy": "incident-operator tests", "comment": "test_alerts.py"})
    r.raise_for_status()
    return r.json()["silenceID"]


@needs_am
def test_real_alertmanager_lists_firing_then_muted_then_drops_a_resolved_alert(real_alert):
    labels, fp, silences = real_alert
    client = Alertmanager(AM_URL)
    assert client.alert_states()[fp] is FIRING
    silences.append(silence(labels))
    assert eventually(lambda: client.alert_states()[fp] is MUTED), "a silenced alert must read as muted"
    post_alert(labels, ends_at=datetime.now(UTC))                            # it stops firing while still silenced
    assert eventually(lambda: fp not in client.alert_states()), "a resolved alert must leave the list"


@needs_am
@needs_pg
def test_real_path_from_alertmanager_to_the_list(store, real_alert):
    """Postgres and Alertmanager both real: an incident opened by the webhook's payload follows its alert through
    firing, muted, firing again and gone, and is closed after the wait."""
    labels, fp, silences = real_alert
    inc, _ = store.record_firing(alert(fp, **labels))
    clock = Clock()
    w = Watch(store, Alertmanager(AM_URL), Config(AM_URL, 60, GRACE), clock)

    def state_after_a_read():
        clock.t += 60
        w.step()
        assert w.error is None
        return row(store, inc)["alert_state"], store.list_incidents()[0]["live"]

    assert state_after_a_read() == ("firing", "firing")
    sid = silence(labels)
    silences.append(sid)
    assert eventually(lambda: state_after_a_read() == ("muted", "muted"))
    httpx.delete(f"{AM_URL}/api/v2/silence/{sid}", timeout=10).raise_for_status()
    assert eventually(lambda: state_after_a_read() == ("firing", "firing"))
    post_alert(labels, ends_at=datetime.now(UTC))
    assert eventually(lambda: state_after_a_read() == ("gone", None))
    assert row(store, inc)["alert_resolved_at"] is None                      # waiting for the notice
    backdate(store, inc, "alert_state_since", GRACE + 60)
    state_after_a_read()
    assert row(store, inc)["alert_resolved_at"] is not None


@needs_am
@needs_pg
def test_real_alertmanager_unreachable_leaves_the_states_and_says_so(store, real_alert):
    labels, fp, _ = real_alert
    inc, _ = store.record_firing(alert(fp, **labels))
    clock = Clock()
    w = Watch(store, Alertmanager(AM_URL), Config(AM_URL, 60, GRACE), clock)
    w.step()
    assert row(store, inc)["alert_state"] == "firing"
    w.client = Alertmanager("http://127.0.0.1:9")                            # it goes away
    clock.t += 60
    assert w.step() == 0 and w.error is not None and w.error.startswith("ConnectError")
    assert row(store, inc)["alert_state"] == "firing" and row(store, inc)["alert_resolved_at"] is None
