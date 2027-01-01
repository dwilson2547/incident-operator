"""Phase 3: fixes (mutating operations) from proposal through approval, pre-checks, the executor and post-checks."""
import re
import shutil
import subprocess

import pytest
from conftest import alert, needs_pg, sql
from fastapi.testclient import TestClient
from test_evidence import FakeK8s
from test_runbooks import CHART, FINDINGS, FakeProm, ScriptedGpu, load
from testconfig import smtp_config, triage_config, ui_settings

from incident_operator import db, executor, fixes
from incident_operator.app import create_ui_app
from incident_operator.library import Library
from incident_operator.models import Incident, OpRun
from incident_operator.ops import Prometheus, Result, Runner
from incident_operator.states import FixStatus
from incident_operator.triage import Engine

NODE = {"metadata": {"name": "k8s-worker1"},
        "status": {"addresses": [{"type": "InternalIP", "address": "192.168.0.36"}],
                   "conditions": [{"type": "Ready", "status": "True"}]}}
WEDGED = {"mount_nfs_dstate_total": 40, "mount_nfs_dstate_older_than_10m": 38, "parents_are_csi_nfs_node": True}
CLEAR = {"mount_nfs_dstate_total": 0, "mount_nfs_dstate_older_than_10m": 0, "parents_are_csi_nfs_node": False}
ADVICE_FIX = {"suggestion": "Restart the node's CSI pod.", "operation": "restart-csi-nfs-node", "why": "w",
              "will_it_fix_itself": "No.", "escalate_to_human": ""}


class Cluster(FakeK8s):
    """FakeK8s that also records deletes and creates (the executor's verbs)."""

    def __init__(self, routes):
        super().__init__(routes)
        self.deleted, self.posted, self.patched = [], [], []

    def delete(self, path, params=None):
        self.deleted.append(path)

    def post(self, path, body):
        self.posted.append((path, body))
        return body

    def patch(self, path, body):
        self.patched.append((path, body))
        return body


class ProbeStub(Runner):
    """The nfs-dstate probe answers from `self.dstate` instead of running a Job on a node."""

    dstate = WEDGED

    def _probe(self, op, params):
        return Result(op.name, f"probe on {params['node']}", str(self.dstate), data=dict(self.dstate))


class ClusterProm(FakeProm):
    """Prometheus for the fix's checks: `wedged` nodes and Tower's load per core, settable per test."""

    def __init__(self, wedged=1, tower=0.05):
        super().__init__()
        self.wedged, self.tower = wedged, tower

    def get(self, path, params):
        q = params["query"]
        if "tower-node" in q and "node_load15" in q and path.endswith("/query"):
            self.queries.append(q)
            return {"result": [{"metric": {}, "value": [0, str(self.tower)]}] if self.tower is not None else []}
        if q.startswith("count(") and "or vector(0)" in q:
            self.queries.append(q)
            return {"result": [{"metric": {}, "value": [0, str(self.wedged)]}]}
        return super().get(path, params)


class Mailbox:
    def __init__(self):
        self.incidents, self.fixes = [], []

    def send_incident(self, inc):
        self.incidents.append(inc)

    def send_fix(self, run, inc):
        self.fixes.append(run)


def cluster(pods=1, ds_unavailable=None):
    ds = {"status": {"desiredNumberScheduled": 4, "numberReady": 4 - (ds_unavailable or 0)}}
    if ds_unavailable:
        ds["status"]["numberUnavailable"] = ds_unavailable
    return Cluster({
        "/api/v1/nodes": {"items": [NODE]}, "/api/v1/nodes/k8s-worker1": NODE,
        "/api/v1/events": {"items": []}, "/api/v1/namespaces/default/events": {"items": []},
        "/api/v1/namespaces/kube-system/pods": {
            "items": [{"metadata": {"name": f"csi-nfs-node-{i}"}} for i in range(pods)]},
        "/apis/apps/v1/namespaces/kube-system/daemonsets/csi-nfs-node": ds,
    })


def op_run(store, run_id: int) -> OpRun:
    run = store.get_op_run(run_id)
    assert run is not None
    return run


def setup(store, tmp_path, replies=None, k8s=None, lib=None):
    k8s = k8s or cluster()
    runner = ProbeStub(k8s, ClusterProm())
    runner.dstate = WEDGED
    mail = Mailbox()
    primer = tmp_path / "primer.md"
    primer.write_text("")
    gpu = ScriptedGpu(replies or [{"action": "done", "requests": [], "reason": "r", "findings": FINDINGS}, ADVICE_FIX])
    e = Engine(store, triage_config(primer_path=str(primer)), k8s, gpu, mail, runner, library=lib or load(CHART))
    return e, k8s, runner, mail


def wedge_alert(fp="w1"):
    return alert(fp, alertname="NodeLoadHighCPUIdle", instance="192.168.0.36:9100")


def analysed(store, e):
    inc_id, _ = store.record_firing(wedge_alert())
    for _ in range(4):
        e.step()
    return store.incident(inc_id)


def approve(store, run_id, settings=None):
    with TestClient(create_ui_app(store, settings or ui_settings(allow_anonymous_decisions=True))) as c:
        return c.post(f"/api/fixes/{run_id}/approve", json={})


# -- files ------------------------------------------------------------------------------------------------------------

def test_shipped_fix_loads_and_stays_off_the_investigation_menu():
    lib = load(CHART)
    op, rb = lib.operations["restart-csi-nfs-node"], lib.runbooks["nfs-client-wedge"]
    assert op.mutating and op.autonomy == "suggest" and rb.fixes == {"restart-csi-nfs-node": "approve"}
    assert "restart-csi-nfs-node" not in rb.operations
    assert op.limits == {"perTarget": (1, 3600), "global": (3, 86400)} and op.settle_seconds == 120
    assert fixes.command(op, {"node": "k8s-worker1"}) == \
        "kubectl -n kube-system delete pod -l app=csi-nfs-node --field-selector spec.nodeName=k8s-worker1"


@pytest.mark.parametrize("change, error", [
    (("post:", "nopost:"), "post is required"),
    (("namespaces: [kube-system]", "namespaces: [default]"), "run.namespace"),
    (("== 0\"}", "is 0\"}"), "expect"),
    (("node: {from: target.name}", "node: {from: result:nfs-dstate.node}"), "never from check results"),
    (("autonomy: suggest ", "autonomy: auto "), "autonomy"),
    (("maxPods: 1", "maxPods: 50"), "maxPods"),
    (("{op: csi-nfs-node-status,", "{op: restart-csi-nfs-node,"), "mutating operations"),
])
def test_fix_validation(tmp_path, change, error):
    shutil.copytree(CHART / "runbooks", tmp_path / "runbooks")
    shutil.copytree(CHART / "operations", tmp_path / "operations")
    p = tmp_path / "operations" / "restart-csi-nfs-node.yaml"
    assert change[0] in p.read_text()
    p.write_text(p.read_text().replace(change[0], change[1]))
    lib = Library(str(tmp_path / "runbooks"), str(tmp_path / "operations"))
    lib.refresh()
    assert error in lib.errors["operations/restart-csi-nfs-node.yaml"]
    assert "restart-csi-nfs-node" not in lib.operations                  # and the NFS runbook can't load without it
    assert "runbooks/nfs-client-wedge.md" in lib.errors


def test_expectations():
    assert fixes.evaluate("a.b > 0", {"a": {"b": 3}}) == (True, "a.b = 3")
    assert fixes.evaluate("x == true", {"x": True})[0] and not fixes.evaluate("x == true", {"x": 1})[0]
    assert fixes.evaluate("missing == null", {})[0]
    assert not fixes.evaluate("x > 0", {"x": "5"})[0]                   # strings never compare as numbers
    assert fixes.evaluate('s == "Running"', {"s": "Running"})[0]


# -- the whole path ---------------------------------------------------------------------------------------------------

@needs_pg
def test_proposed_approved_executed_and_verified(store, tmp_path):
    e, k8s, runner, mail = setup(store, tmp_path)
    inc = analysed(store, e)
    assert inc.status == "analysed" and "Proposed fix: restart-csi-nfs-node" in inc.analysis
    assert isinstance(e.gpu, ScriptedGpu)
    remediation = e.gpu.submitted[-1]
    assert remediation[1]["properties"]["operation"]["enum"] == ["restart-csi-nfs-node", "none"]
    assert "restart-csi-nfs-node:" in remediation[0][0]["content"]
    [run] = inc.fixes
    assert run.status == "proposed" and run.params == {"node": "k8s-worker1"} and run.autonomy == "approve"
    assert "Proposed fix, waiting for your approval" in _mail_text(e, inc)

    e.step()                                                          # nothing runs without approval
    assert op_run(store, run.id).status == "proposed" and not k8s.deleted

    assert approve(store, run.id).status_code == 200
    assert approve(store, run.id).status_code == 409                # once
    e.step()                                                          # pre-checks against a fresh probe
    r = op_run(store, run.id)
    assert r.status == "ready" and r.decided_by == "anonymous (local)" and r.checks.count("pass:") == 4
    pre = [x for x in store.incident(inc.id).evidence if x.trigger == "pre"]
    assert [x.operation for x in pre] == ["nfs-dstate", "nodes-wedged-now", "tower-load-now"]   # one probe for two

    lib = Library(None, str(CHART / "operations"))
    assert executor.step(store, lib, k8s) == 1
    assert k8s.deleted == ["/api/v1/namespaces/kube-system/pods/csi-nfs-node-0"]
    r = op_run(store, run.id)
    assert r.status == "settling" and "deleted pod kube-system/csi-nfs-node-0" in r.result

    e.step()
    assert op_run(store, run.id).status == "settling"     # waits out `settle`
    sql(store, "UPDATE op_runs SET post_due_at = now() WHERE id = %s", (run.id,))
    runner.dstate = CLEAR
    e.step()
    r = op_run(store, run.id)
    assert r.status == "succeeded" and r.finished_at and "FAIL" not in r.checks
    assert [f.status for f in mail.fixes] == ["succeeded"]
    e.step()
    assert len(mail.fixes) == 1                                       # each outcome mailed once
    rec = {x["operation"]: x for x in store.operation_records()}["restart-csi-nfs-node"]
    assert (rec["ran"], rec["succeeded"]) == (1, 1)


@needs_pg
def test_post_check_failure_is_reported(store, tmp_path):
    e, k8s, runner, mail = setup(store, tmp_path)
    run = analysed(store, e).fixes[0]
    approve(store, run.id)
    e.step()
    executor.step(store, Library(None, str(CHART / "operations")), k8s)
    sql(store, "UPDATE op_runs SET post_due_at = now()")
    e.step()                                                          # the mounts came back: Tower's side
    r = op_run(store, run.id)
    assert r.status == "post_failed" and "FAIL: nfs-dstate expects mount_nfs_dstate_total == 0" in r.checks
    assert mail.fixes[-1].status == "post_failed"


@needs_pg
def test_pre_check_refuses_when_the_wedge_has_cleared(store, tmp_path):
    e, k8s, runner, mail = setup(store, tmp_path)
    run = analysed(store, e).fixes[0]
    runner.dstate = CLEAR
    approve(store, run.id)
    e.step()
    r = op_run(store, run.id)
    assert r.status == "refused" and "FAIL" in r.checks and not k8s.deleted
    assert mail.fixes[-1].status == "refused"


@needs_pg
@pytest.mark.parametrize("wedged, tower, why", [
    (3, 0.05, "FAIL: nodes-wedged-now expects wedged.0.value <= 1; wedged.0.value = 3"),     # the server, not this node
    (1, 2.5, "FAIL: tower-load-now expects load15_per_core.0.value < 1"),                    # Tower's nfsd in trouble
    (1, None, "FAIL: tower-load-now expects load15_per_core.0.value < 1; load15_per_core.0.value = null"),
])
def test_pre_check_refuses_when_the_server_is_the_problem(store, tmp_path, wedged, tower, why):
    e, k8s, runner, mail = setup(store, tmp_path)
    run = analysed(store, e).fixes[0]
    assert isinstance(runner.prom, ClusterProm)
    runner.prom.wedged, runner.prom.tower = wedged, tower
    approve(store, run.id)
    e.step()
    r = op_run(store, run.id)
    assert r.status == "refused" and why in r.checks and not k8s.deleted


@needs_pg
def test_limits_and_changed_operation_refuse(store, tmp_path):
    e, k8s, runner, mail = setup(store, tmp_path)
    first = analysed(store, e).fixes[0]
    approve(store, first.id)
    e.step()
    assert op_run(store, first.id).status == "ready"
    second = store.add_op_run(first.incident_id, first.operation, first.op_rev, first.params,
                           "approve", FixStatus.PROPOSED)
    approve(store, second)
    e.step()
    assert op_run(store, second).error.startswith("limit: restart-csi-nfs-node already ran 1 time")
    third = store.add_op_run(first.incident_id, first.operation, "0ldrev", {"node": "k8s-worker2"},
                          "approve", FixStatus.PROPOSED)
    approve(store, third)
    e.step()
    assert "changed since it was proposed" in op_run(store, third).error


@needs_pg
def test_executor_refuses_what_the_operation_does_not_allow(store, tmp_path):
    lib = Library(None, str(CHART / "operations"))
    lib.refresh()
    op = lib.operations["restart-csi-nfs-node"]
    inc_id, _ = store.record_firing(wedge_alert())
    for params in ({"node": "k8s-worker1 --all"}, {"node": "k8s-worker1", "namespace": "default"}):
        rid = store.add_op_run(inc_id, op.name, op.rev, params, "approve", FixStatus.READY)
        executor.step(store, lib, cluster())
        assert op_run(store, rid).status == "failed"
    k8s = cluster(pods=2)                                             # selector matches more than maxPods
    rid = store.add_op_run(inc_id, op.name, op.rev, {"node": "k8s-worker1"}, "approve", FixStatus.READY)
    executor.step(store, lib, k8s)
    r = op_run(store, rid)
    assert r.status == "failed" and "more than maxPods=1" in r.error and not k8s.deleted


@needs_pg
def test_decisions_need_sign_in_and_json(store):
    inc_id, _ = store.record_firing(wedge_alert())
    rid = store.add_op_run(inc_id, "restart-csi-nfs-node", "r", {"node": "n"}, "approve", FixStatus.PROPOSED)
    assert approve(store, rid, ui_settings()).status_code == 403              # open LAN page: no approvals
    with TestClient(create_ui_app(store, ui_settings(allow_anonymous_decisions=True))) as c:
        assert c.post(f"/api/fixes/{rid}/approve", content="x",
                      headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 415
        assert c.get("/api/me").json() == {"user": None, "can_decide": True}
        assert c.post(f"/api/fixes/{rid}/reject", json={}).json()["status"] == "rejected"
    sid = store.add_op_run(inc_id, "restart-csi-nfs-node", "r", {"node": "n"}, "suggest", FixStatus.SUGGESTED)
    assert approve(store, sid).status_code == 409                      # suggest-only never runs from here


def test_signed_in_ui_redirects_and_guards_the_api():
    app = create_ui_app(db.Store("postgresql://unused"), ui_settings(oidc_issuer="https://auth.example/application/o/x/",
                                                       oidc_client_id="io", oidc_client_secret="s"))
    c = TestClient(app)                                               # no `with`: the pool isn't needed
    assert c.get("/api/incidents").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].startswith("/api/auth/oidc/login")
    assert c.post("/api/fixes/1/approve", json={}).status_code == 401


def test_chart_generates_rbac_from_the_fix_files():
    if not shutil.which("helm"):
        pytest.skip("helm not installed")
    out = subprocess.run(["helm", "template", "t", str(CHART.parent), "-n", "incident-operator"], capture_output=True,
                         text=True, check=True).stdout
    roles = [d for d in out.split("\n---\n") if "kind: Role\n" in d and "incident-operator-fix-" in d]
    assert sorted((r.split("namespace: ")[1].split("\n")[0], "delete" in r, "create" in r) for r in roles) == [
        ("gpu-scheduler", False, False), ("gyopart", False, False), ("gyopart", False, False),
        ("kube-system", True, False), ("motorcycles", False, False), ("motorcycles", False, False),
        ("offsite-backup", False, True),
        ("postgres", False, True), ("private", False, False), ("secrets-backup", False, True)]
    assert all("verbs: [patch]" in r and "resources: [scrapejobs]" in r
               for r in roles if "namespace: gyopart" in r or "namespace: motorcycles" in r)
    restarts = [r for r in roles if "namespace: private" in r or "namespace: gpu-scheduler" in r]
    assert len(restarts) == 2
    assert all('resources: [deployments]\n    resourceNames: ["web-workflows-worker","gpu-scheduler-transcode"]\n'
               '    verbs: [patch]' in r for r in restarts)


# -- run-now and resume ------------------------------------------------------------------------------------------------

SJOB = "/apis/scrape.danwils.com/v1alpha1/namespaces/gyopart/scrapejobs/site-a"
SITE = Incident(target={"kind": "ScrapeJob", "name": "site-a", "namespace": "gyopart"}, labels={})


class JobStartProm(Prometheus):
    """Prometheus for the post-checks: `started` Jobs of the ScrapeJob."""

    def __init__(self, started):
        self.started = started

    def get(self, path, params):
        assert 'job_name=~"site-a-[0-9]+-[0-9]+"' in params["query"]
        return {"result": [{"metric": {}, "value": [0, str(self.started)]}] if self.started else []}


def _checks(which, status, started=0):
    lib = load(CHART)
    op = lib.operations["run-scrapejob-now" if which.startswith("run") else "resume-scrapejob"]
    runner = Runner(Cluster({SJOB: {"status": status, "spec": {"scraperRef": "s"}}}), JobStartProm(started))
    return fixes.run_checks(runner, lib, op.post if which.endswith("post") else op.pre, SITE)


def test_shipped_scrapejob_fixes_load_and_wait_for_approval():
    lib = load(CHART)
    assert not {"run-scrapejob-now", "resume-scrapejob"} & set(lib.runbooks["scraper-failures"].operations)
    assert lib.runbooks["scraper-failures"].fixes == {"run-scrapejob-now": "approve", "resume-scrapejob": "approve"}
    assert fixes.command(lib.operations["resume-scrapejob"], {"namespace": "gyopart", "name": "site-a"}) == \
        "kubectl -n gyopart annotate scrapejob site-a scrape.danwils.com/resume=$(date +%s) --overwrite"


def test_annotate_verb_allows_only_its_actions(tmp_path):
    shutil.copytree(CHART / "runbooks", tmp_path / "runbooks")
    shutil.copytree(CHART / "operations", tmp_path / "operations")
    p = tmp_path / "operations" / "run-scrapejob-now.yaml"
    p.write_text(p.read_text().replace("action: run-now", "action: dry-run"))
    lib = Library(str(tmp_path / "runbooks"), str(tmp_path / "operations"))
    lib.refresh()
    assert "action must be one of" in lib.errors["operations/run-scrapejob-now.yaml"]


@pytest.mark.parametrize("which, status, passes", [
    ("run", {"phase": "Degraded", "lastRun": {"exitCode": 1}}, True),
    ("run", {"phase": "Healthy", "stale": True}, True),
    ("run", {"phase": "Degraded",                                                 # waiting retry
             "currentRun": {"trigger": "scheduled", "nextAttemptAt": "x"}}, True),
    ("run", {"phase": "Suspended"}, False),                                       # that's resume
    ("run", {"phase": "Disabled"}, False),                                        # the operator would run it anyway
    ("run", {"phase": "Degraded", "currentRun": {"k8sJob": "site-a-1-1"}}, False),
    ("run", {"phase": "Degraded", "lastRun": {"exitCode": 65}}, True),            # a block exits 65 too
    ("resume", {"phase": "Suspended", "lastRun": {"exitCode": 1}}, True),
    ("resume", {"phase": "Degraded"}, False),                                     # the operator would do nothing
    ("resume", {"phase": "Suspended", "lastRun": {"exitCode": 137}}, True),       # after raising the limit
])
def test_scrapejob_pre_checks(which, status, passes):
    assert _checks(which, status)[0] is passes


@pytest.mark.parametrize("which, status, started, passes", [
    ("run-post", {"phase": "Degraded"}, 1, True),
    ("run-post", {"phase": "Degraded"}, 0, False),
    ("resume-post", {"phase": "Degraded"}, 1, True),                              # probing: no longer suspended
    ("resume-post", {"phase": "Suspended"}, 1, False),                            # the probe failed
    ("resume-post", {"phase": "Degraded"}, 0, False),
])
def test_scrapejob_post_checks(which, status, started, passes):
    assert _checks(which, status, started)[0] is passes


@needs_pg
def test_executor_annotates_only_where_allowed(store):
    lib = Library(None, str(CHART / "operations"))
    lib.refresh()
    op = lib.operations["run-scrapejob-now"]
    inc_id, _ = store.record_firing(alert("s1", alertname="ScrapeJobFailing"))
    k8s = cluster()
    rid = store.add_op_run(inc_id, op.name, op.rev, {"namespace": "gyopart-dev", "name": "site-a"},
                        "approve", FixStatus.READY)
    executor.step(store, lib, k8s)
    assert op_run(store, rid).status == "failed" and not k8s.patched
    rid = store.add_op_run(inc_id, op.name, op.rev, {"namespace": "gyopart", "name": "site-a"}, "approve",
                        FixStatus.READY)
    executor.step(store, lib, k8s)
    assert op_run(store, rid).status == "settling"
    want = {"metadata": {"annotations": {"scrape.danwils.com/run-now": f"incident-operator-{rid}"}}}
    assert k8s.patched == [(SJOB, want)]


def _mail_text(e, inc):
    from incident_operator.notify import compose
    return compose(e.store.incident(inc.id), smtp_config(sender="a@b", to=["c@d"])).get_content()


# -- stale CSI mount: restart the Deployment ---------------------------------------------------------------------------

DEPLOY = "/apis/apps/v1/namespaces/private/deployments/web-workflows-worker"
STALE_LABELS = {"alertname": "CSIVolumeStatsFailing", "node": "k8s-main", "driver_name": "smb.csi.k8s.io",
                "namespace": "private", "persistentvolumeclaim": "tower-share", "owner_kind": "Deployment",
                "owner_name": "web-workflows-worker"}
WORKER = Incident(target={"kind": "Deployment", "name": "web-workflows-worker", "namespace": "private"},
                  labels=STALE_LABELS)


class StaleProm(Prometheus):
    """Prometheus for the stale-mount checks: each query answers by what it asks, settable per test."""

    def __init__(self, failed_5m=32, usage_missing=1, other_users=0):
        self.failed_5m, self.usage_missing, self.other_users = failed_5m, usage_missing, other_users
        self.queries = []

    def get(self, path, params):
        q = params["query"]
        self.queries.append(q)
        assert "k8s-main" in q
        if 'node!="k8s-main"' in q or 'grpc_status_code="OK"' in q:   # other nodes, OK calls: none
            return {"result": []}
        if "kubelet_volume_stats" in q:
            assert 'owner_name="web-workflows-worker"' in q            # this Deployment's pods, by owner
            val = self.usage_missing
        elif "unless on(namespace, created_by_name)" in q:
            assert 'owner_name="web-workflows-worker"' in q
            val = self.other_users
        elif "[5m]" in q:
            val = self.failed_5m
        else:
            return {"result": []}
        return {"result": [{"metric": {}, "value": [0, str(val)]}]}


def deployment(strategy="Recreate", unavailable=None):
    d = {"spec": {"strategy": {"type": strategy}, "replicas": 1},
         "status": {"replicas": 1, "updatedReplicas": 1, "availableReplicas": 1 - (unavailable or 0)}}
    if unavailable:
        d["status"]["unavailableReplicas"] = unavailable
    return d


def _restart_checks(which, prom, dep):
    lib = load(CHART)
    op = lib.operations["restart-stale-volume-workload"]
    return fixes.run_checks(Runner(Cluster({DEPLOY: dep}), prom), lib, op.pre if which == "pre" else op.post, WORKER)


def test_shipped_restart_fix_loads_and_waits_for_approval():
    lib = load(CHART)
    op, rb = lib.operations["restart-stale-volume-workload"], lib.runbooks["csi-stale-mount"]
    assert op.mutating and op.autonomy == "suggest" and rb.fixes == {"restart-stale-volume-workload": "approve"}
    assert op.settle_seconds == 240 and op.limits == {"perTarget": (1, 3600), "global": (3, 86400)}
    assert fixes.command(op, {"namespace": "private", "deployment": "web-workflows-worker"}) == \
        "kubectl -n private rollout restart deployment/web-workflows-worker"
    assert rb.matches(STALE_LABELS) and lib.match(STALE_LABELS) is rb
    assert not rb.matches({**STALE_LABELS, "owner_kind": "StatefulSet"})       # no fix for other owners
    assert fixes.fix_params(op, WORKER.target, STALE_LABELS) == \
        {"namespace": "private", "deployment": "web-workflows-worker"}


@pytest.mark.parametrize("prom, dep, why", [
    (StaleProm(), deployment(), None),
    (StaleProm(failed_5m=0), deployment(), "FAIL: csi-stats-failures-node expects failed_5m.0.value > 0"),
    (StaleProm(usage_missing=0), deployment(), "FAIL: csi-volume-users-node expects usage_missing.0.value == 1"),
    (StaleProm(other_users=2), deployment(), "FAIL: csi-volume-users-node expects other_users.0.value == 0"),
    (StaleProm(), deployment("RollingUpdate"),
     'FAIL: deployment-strategy expects spec.strategy.type == "Recreate"; spec.strategy.type = "RollingUpdate"'),
])
def test_restart_pre_checks(prom, dep, why):
    ok, results, lines = _restart_checks("pre", prom, dep)
    assert ok is (why is None)
    assert why is None or why in "\n".join(lines)
    assert len(results) == 3                                          # csi-volume-users-node runs once for two


@pytest.mark.parametrize("prom, dep, passes", [
    (StaleProm(usage_missing=0), deployment(), True),
    (StaleProm(usage_missing=1), deployment(), False),                # the new pod is back on a stale mount
    (StaleProm(usage_missing=0), deployment(unavailable=1), False),   # rolled, but the new pod isn't up
    (StaleProm(usage_missing=0, failed_5m=9), deployment(), True),    # another volume of the driver still failing
])
def test_restart_post_checks(prom, dep, passes):
    assert _restart_checks("post", prom, dep)[0] is passes


def test_restart_fix_covers_the_transcode_engine():
    op = load(CHART).operations["restart-stale-volume-workload"]
    engine = {"kind": "Deployment", "name": "gpu-scheduler-transcode", "namespace": "gpu-scheduler"}
    assert fixes.fix_params(op, engine, STALE_LABELS) == \
        {"namespace": "gpu-scheduler", "deployment": "gpu-scheduler-transcode"}


def test_restart_refused_for_a_deployment_the_file_does_not_list():
    op = load(CHART).operations["restart-stale-volume-workload"]
    other = {"kind": "Deployment", "name": "web-workflows-api", "namespace": "private"}
    with pytest.raises(fixes.ParamError, match="isn't one this operation may restart"):
        fixes.fix_params(op, other, STALE_LABELS)
    with pytest.raises(fixes.ParamError, match="namespace"):
        fixes.fix_params(op, {**other, "name": "web-workflows-worker", "namespace": "photo-dump"}, STALE_LABELS)


@needs_pg
def test_executor_restarts_only_the_listed_deployment(store):
    lib = Library(None, str(CHART / "operations"))
    lib.refresh()
    op = lib.operations["restart-stale-volume-workload"]
    inc_id, _ = store.record_firing(alert("c1", **STALE_LABELS))
    k8s = Cluster({})
    rid = store.add_op_run(inc_id, op.name, op.rev, {"namespace": "private", "deployment": "web-workflows-api"},
                           "approve", FixStatus.READY)
    executor.step(store, lib, k8s)
    assert op_run(store, rid).status == "failed" and not k8s.patched
    rid = store.add_op_run(inc_id, op.name, op.rev,
                           {"namespace": "private", "deployment": "web-workflows-worker"}, "approve",
                           FixStatus.READY)
    executor.step(store, lib, k8s)
    r = op_run(store, rid)
    assert r.status == "settling" and r.result.startswith("restarted deployment private/web-workflows-worker")
    [(path, body)] = k8s.patched
    ann = body["spec"]["template"]["metadata"]["annotations"]
    assert path == DEPLOY and ann["incident-operator/fix-run"] == str(rid)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ann["kubectl.kubernetes.io/restartedAt"])
