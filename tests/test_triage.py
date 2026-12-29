"""Intake, the triage engine and the email, with a fake gpu-scheduler, a fake Kubernetes and a real local SMTP
server."""
import uuid
from datetime import UTC, datetime
from unittest.mock import ANY

import pytest
from alembic import command
from conftest import URL, alert, needs_pg, sql
from fastapi.testclient import TestClient
from test_evidence import EVENTS, POD, FakeK8s
from testconfig import smtp_config, triage_config, ui_settings

from incident_operator import db, schema
from incident_operator.alerts import Watch
from incident_operator.app import create_ui_app, create_webhook_app
from incident_operator.models import Incident
from incident_operator.notify import Notifier, compose
from incident_operator.ops import Runner
from incident_operator.states import IncidentStatus
from incident_operator.triage import PROMPT_VERSION, Engine, GpuScheduler, build_messages

pytestmark = needs_pg


class FakeGpu(GpuScheduler):
    def __init__(self):
        self.jobs, self.submitted, self.down = {}, [], False

    def submit(self, messages, json_schema=None, max_new_tokens=None, model=None):
        if self.down:
            raise ConnectionError("gpu-scheduler unreachable")
        jid = str(uuid.uuid4())
        self.jobs[jid] = {"status": "queued"}
        self.submitted.append(messages)
        return jid

    def job(self, jid):
        return self.jobs[jid]

    def finish(self, text="Where it failed: ...", ran_model="gemma4-26b-a4b", worker="mac-mini"):
        for j in self.jobs.values():
            j.update(status="done", result={"text": text, "input_tokens": 900, "output_tokens": 200},
                     ran_model=ran_model, worker=worker)


class Mailbox:
    def __init__(self):
        self.sent = []

    def send_incident(self, inc):
        self.sent.append(inc)


def k8s():
    return FakeK8s({"/api/v1/namespaces/gyopart/pods/x": POD, "/api/v1/namespaces/gyopart/events": EVENTS,
                    "/api/v1/namespaces/gyopart/pods/x/log?previous=false": "fetching",
                    "/api/v1/namespaces/gyopart/pods/x/log?previous=true": "Broken: 0 vehicles"})


def engine(store, gpu, mail, tmp_path):
    primer = tmp_path / "primer.md"
    primer.write_text("Exit 65 = Broken: permanent.")
    cluster = k8s()
    return Engine(store, triage_config(primer_path=str(primer)), cluster, gpu, mail, Runner(cluster))


def test_intake_dedupes_and_resolves(store):
    a1, created = store.record_firing(alert(namespace="gyopart", pod="x"))
    a2, again = store.record_firing(alert(namespace="gyopart", pod="x"))
    assert created and not again and a1 == a2
    assert store.record_resolved(alert(status="resolved")) == a1
    assert store.record_resolved(alert(status="resolved")) is None            # nothing open any more
    a3, created3 = store.record_firing(alert())                                # fires again: a new incident
    assert created3 and a3 != a1


def test_full_triage_flow(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    inc_id, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    assert e.step() == 1                                                          # evidence + submit
    inc = store.incident(inc_id)
    assert inc.status == "triaging" and [x.kind for x in inc.evidence] == ["pod", "events", "logs", "logs"]
    (turn,) = inc.turns
    assert turn.prompt_version == PROMPT_VERSION and turn.fallback == ["gemma4-26b-a4b"]
    system, user = turn.messages
    assert "Exit 65 = Broken" in system["content"] and "Where it failed:" in system["content"]
    assert "KubePodCrashLooping" in user["content"] and "Broken: 0 vehicles" in user["content"]
    assert e.step() == 0                                                          # still queued: nothing moves
    gpu.finish()
    assert e.step() == 2                                                          # analysed, then mailed
    inc = store.incident(inc_id)
    assert (inc.status, inc.analysis_model, inc.analysis_worker) == ("analysed", "gemma4-26b-a4b", "mac-mini")
    assert inc.turns[0].ran_model == "gemma4-26b-a4b" and inc.notified_at is not None
    assert len(mail.sent) == 1 and e.step() == 0                                   # mailed once


def test_failed_job_is_reported(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    inc_id, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    e.step()
    for j in gpu.jobs.values():
        j.update(status="failed", error="LM Studio refused the job")
    e.step()
    inc = store.incident(inc_id)
    assert inc.status == "triage_failed" and "refused" in inc.error and len(mail.sent) == 1


def test_unreachable_gpu_scheduler_leaves_the_incident_for_the_next_pass(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    gpu.down = True
    e = engine(store, gpu, mail, tmp_path)
    inc_id, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    assert e.step() == 0
    inc = store.incident(inc_id)
    assert inc.status == "new" and inc.evidence == []                       # no half-recorded attempt
    gpu.down = False
    assert e.step() == 1 and len(store.incident(inc_id).evidence) == 4  # collected once


def test_build_messages_shows_labels_and_annotations():
    inc = Incident(alertname="KubeJobFailed", severity="warning", starts_at=None, first_seen=datetime.now(UTC),
                   labels={"alertname": "KubeJobFailed", "namespace": "postgres", "job_name": "b1", "prometheus": "x"},
                   annotations={"summary": "Job failed to complete."})
    system, user = build_messages(inc, "--- job postgres/b1\nfailed=1", "")
    assert "job_name=b1" in user["content"] and "prometheus" not in user["content"]
    assert "Summary: Job failed to complete." in user["content"] and "failed=1" in user["content"]


def test_email_composition(store):
    inc_id, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    store.set_status(inc_id, IncidentStatus.ANALYSED, analysis="Where it failed: the scraper.",
                  analysis_model="qwen35-9b", analysis_worker="ainode")
    msg = compose(store.incident(inc_id), smtp_config(sender="a@b", to=["c@d"], public_url="http://io.local"))
    assert msg["Subject"] == "[triage] KubePodCrashLooping · namespace=gyopart pod=x"
    body = msg.get_content()
    assert "Where it failed: the scraper." in body and "Answered by qwen35-9b on ainode" in body
    assert f"http://io.local/#/incident/{inc_id}" in body and "nothing was changed" in body


def test_email_goes_through_smtp(store):
    from aiosmtpd.controller import Controller
    got = []

    class Handler:
        async def handle_DATA(self, server, session, envelope):
            got.append(envelope)
            return "250 OK"
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ctl = Controller(Handler(), hostname="127.0.0.1", port=port)
    ctl.start()
    try:
        inc_id, _ = store.record_firing(alert())
        store.set_status(inc_id, IncidentStatus.ANALYSED, analysis="ok")
        Notifier(smtp_config(host="127.0.0.1", port=port, starttls=False,
                             sender="io@x", to=["me@x"])).send_incident(store.incident(inc_id))
    finally:
        ctl.stop()
    assert got and got[0].rcpt_tos == ["me@x"] and b"[triage] KubePodCrashLooping" in got[0].content


def test_webhook_and_ui_apps(store):
    with TestClient(create_webhook_app(store)) as wh, TestClient(create_ui_app(store, ui_settings())) as ui:
        payload = {"version": "4", "status": "firing", "alerts": [alert("a", namespace="n", pod="p"), alert("b"),
                                                                    {"status": "firing", "labels": {}}]}
        assert wh.post("/alertmanager", json=payload).json() == {"opened": 2, "updated": 0, "resolved": 0}
        assert wh.post("/alertmanager", json=payload).json() == {"opened": 0, "updated": 2, "resolved": 0}
        assert wh.post("/alertmanager", json={"alerts": [alert("a", status="resolved")]}).json()["resolved"] == 1
        d = ui.get("/api/incidents").json()
        assert len(d["incidents"]) == 2 and d["needs_runbook"][0]["alertname"] == "KubePodCrashLooping"
        assert d["needs_runbook"][0]["incidents"] == 2 and d["needs_runbook"][0]["open"] == 1
        one = ui.get(f"/api/incidents/{d['incidents'][0]['id']}").json()
        assert one["evidence"] == [] and one["turns"] == []
        assert ui.get("/api/incidents/99999").status_code == 404
        assert "<title>Incidents</title>" in ui.get("/").text
        assert ui.post("/alertmanager", json=payload).status_code in (404, 405)    # not on the UI's port


@needs_pg
def test_needs_runbook_leaves_out_incidents_a_runbook_now_matches(store, tmp_path):
    from incident_operator.library import Library
    (tmp_path / "runbooks").mkdir()
    (tmp_path / "runbooks" / "crash-in-n.md").write_text(       # written after both incidents fired
        "---\nname: crash-in-n\ndescription: d\nmatch: {alertname: KubePodCrashLooping, namespace: n}\n---\n\nbody\n")
    lib = Library(str(tmp_path / "runbooks"), None)
    lib.refresh()
    assert "crash-in-n" in lib.runbooks, lib.errors
    with TestClient(create_webhook_app(store)) as wh, TestClient(create_ui_app(store, ui_settings(), lib)) as ui:
        wh.post("/alertmanager", json={"alerts": [alert("a", namespace="n", pod="p"), alert("b", namespace="m")]})
        # the runbook matches on namespace too, so only the incident in n is covered, not the alertname as a whole
        assert ui.get("/api/incidents").json()["needs_runbook"] == [
            {"alertname": "KubePodCrashLooping", "incidents": 1, "open": 1, "last_seen": ANY}]


# -- brakes: repeats and the hourly cap -----------------------------------------------------------------------------

def test_problem_key_ignores_generated_names():
    a = db.problem_key({"alertname": "KubeJobFailed", "namespace": "n", "job_name": "backup-29886270",
                        "instance": "10.1.2.3:8080", "uid": "u1"})
    b = db.problem_key({"alertname": "KubeJobFailed", "namespace": "n", "job_name": "backup-29886271",
                        "instance": "10.1.9.9:8080", "uid": "u2"})
    assert a == b
    assert a != db.problem_key({"alertname": "KubeJobFailed", "namespace": "n", "job_name": "restore-29886270"})
    node = {"alertname": "NodeMemoryHighUtilization", "instance": "192.168.0.36:9100"}
    assert db.problem_key(node) != db.problem_key({**node, "instance": "192.168.0.37:9100"})


def test_flapping_alert_is_triaged_and_mailed_once(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    first, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    e.step()
    gpu.finish()
    e.step()
    for _ in range(5):                                                            # resolve, fire, resolve, ...
        store.record_resolved(alert(status="resolved"))
        store.record_firing(alert(namespace="gyopart", pod="x"))
        e.step()
    assert len(gpu.submitted) == 1 and len(mail.sent) == 1
    with TestClient(create_ui_app(store, ui_settings())) as ui:
        d = ui.get("/api/incidents").json()
    assert [(i["id"], i["repeats"], i["repeats_firing"], i["live"]) for i in d["incidents"]] == [
        (first, 5, 1, "firing")]
    assert len(store.repeats(first)) == 5


def test_a_pass_reads_alertmanagers_list_before_a_stage_that_can_fail(store, tmp_path):
    """One incident whose triage raises on every pass must not stop the page's firing/muted from being refreshed."""
    class Reader(Watch):
        def __init__(self):
            self.steps = 0

        def step(self):
            self.steps += 1
            return 0

    def broken():
        raise RuntimeError("evidence for one incident can't be collected")
    e, reader = engine(store, FakeGpu(), Mailbox(), tmp_path), Reader()
    e.alerts, e.start_new = reader, broken
    with pytest.raises(RuntimeError):
        e.step()
    assert reader.steps == 1


def test_cronjob_runs_under_new_names_are_repeats(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    first, _ = store.record_firing(alert("r1", namespace="gyopart", job_name="backup-29886270"))
    e.step()
    second, _ = store.record_firing(alert("r2", namespace="gyopart", job_name="backup-29886271"))
    e.step()
    inc = store.incident(second)
    assert (inc.status, inc.repeat_of) == ("repeat", first) and len(gpu.submitted) == 1


def test_after_the_window_it_is_triaged_again(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    first, _ = store.record_firing(alert(namespace="gyopart", pod="x"))
    e.step()
    sql(store, "UPDATE incidents SET first_seen = now() - interval '7 hours' WHERE id = %s", (first,))
    store.record_resolved(alert(status="resolved"))
    store.record_firing(alert(namespace="gyopart", pod="x"))
    e.step()
    assert len(gpu.submitted) == 2


def test_hourly_cap_holds_the_rest_and_skips_long_resolved(store, tmp_path):
    gpu, mail = FakeGpu(), Mailbox()
    e = engine(store, gpu, mail, tmp_path)
    e.cfg.max_per_hour = 2
    ids = [store.record_firing(alert(f"s{k}", namespace="gyopart", pod=f"app{k}-x"))[0] for k in range(4)]
    e.step()
    assert [store.incident(i).status for i in ids] == ["triaging", "triaging", "new", "new"]
    # one waiting incident resolves long before there is room again: dropped, the other still waits
    sql(store, "UPDATE incidents SET alert_resolved_at = now() - interval '2 hours' WHERE id = %s", (ids[2],))
    e.step()
    assert [store.incident(i).status for i in ids[2:]] == ["skipped", "new"]
    sql(store, "UPDATE model_turns SET submitted_at = now() - interval '2 hours'")    # the hour passes
    e.step()
    assert store.incident(ids[3]).status == "triaging" and len(gpu.submitted) == 3


@needs_pg
def test_startup_refuses_a_database_from_before_alembic_until_it_is_stamped(store):
    inc_id, _ = store.record_firing(alert())
    command.downgrade(schema.alembic_config(URL), "0001")          # the schema the startup DDL built,
    sql(store, "DROP TABLE alembic_version")                       # with no record of it: production before the stamp
    with pytest.raises(schema.NotStamped):
        store.migrate()
    command.stamp(schema.alembic_config(URL), "0001")
    store.migrate()                                                # every revision after 0001, on a table with rows
    store.migrate()                                                # and again: nothing to do
    inc = store.incident(inc_id)
    assert inc.alertname == "KubePodCrashLooping" and inc.alert_state is None


@needs_pg
def test_metrics_for_the_operators_own_alerts(store):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from incident_operator.app import create_webhook_app
    store.record_firing(alert("a"))
    sql(store, "UPDATE incidents SET first_seen = now() - interval '2 hours'")
    i, _ = store.record_firing(alert("b"))
    store.set_status(i, IncidentStatus.ANALYSED)
    engine = SimpleNamespace(last_pass=None)
    with TestClient(create_webhook_app(store, engine)) as c:
        text = c.get("/metrics").text
        assert 'incident_operator_incidents{status="new"} 1' in text
        assert 'incident_operator_incidents{status="analysed"} 1' in text
        waiting = float(next(line.split()[1] for line in text.splitlines()
                             if line.startswith("incident_operator_oldest_waiting_seconds ")))
        assert 7100 < waiting < 7300                                        # the new one, 2 h old
        assert "last_pass" not in text                                     # no pass yet: absent() is what fires
        engine.last_pass = 1793550000.4
        assert "incident_operator_last_pass_timestamp_seconds 1793550000" in c.get("/metrics").text


def test_long_prompts_skip_the_small_context_fallback():
    from incident_operator.triage import fits_fallback
    cfg = triage_config()
    assert fits_fallback([{"role": "user", "content": "x" * 30000}], cfg)               # ~10k tokens
    assert not fits_fallback([{"role": "user", "content": "x" * 60000}], cfg)           # ~20k: over the Mac's 16k
