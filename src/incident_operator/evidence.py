"""Read-only evidence for an alert, collected by code before any model call (docs/design.md §5).

This is the generic set (design §6.5), used when no runbook matches and by the `alert-objects` read op: whatever the
alert's labels name. A pod gets its status, events and log tail (previous container's too, after a restart); a Job its
status, events and its newest pod; a Deployment/StatefulSet/DaemonSet its status and events; a node (label `node`, or
`instance` mapped to a node by IP) its conditions and events. Every item is capped, and the whole set has a budget,
so a small model's prompt stays small.

Everything here only reads, through `K8s.get` (the operator's ClusterRole for this can only get/list pods, pods/log,
events, jobs, workloads and nodes).
"""
from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass

from .k8s import K8s, node_by_instance
from .text import cap, error_text

log = logging.getLogger("incident_operator.evidence")

ITEM_CHARS = 8000
LOG_CHARS = 16000
LOG_LINES = 300
EVENTS = 30
BUDGET_CHARS = 48000            # all evidence for one incident: ~14k tokens, well inside the 9B's 64k context


@dataclass
class Item:
    kind: str
    source: str
    content: str | None
    truncated: bool = False
    error: str | None = None


def exporter_labels(labels: dict[str, str]) -> bool:
    """Whether the alert's pod label is kube-state-metrics' own pod. Its series keep the object's labels (namespace,
    and pod/container on kube_pod_* metrics) and otherwise carry the exporter's scrape labels: a CronJob alert in
    postgres has pod=prometheus-kube-state-metrics-..., a pod that isn't there (incident 366 read the 404 as "the
    kube-state-metrics pod is missing"). The exporter's pod is named after its service; a pod KSM reports on isn't."""
    svc, pod = labels.get("service"), labels.get("pod") or ""
    return labels.get("job") == "kube-state-metrics" and bool(svc) and pod.startswith(f"{svc}-")


def collect(k8s: K8s, labels: dict[str, str]) -> list[Item]:
    ns = labels.get("namespace") or labels.get("exported_namespace")
    ksm = labels.get("job") == "kube-state-metrics"         # its instance label is the exporter's address, never a node
    steps: list[Callable[[], list[Item]]] = []
    if ns and labels.get("pod") and not exporter_labels(labels):
        steps.append(lambda: for_pod(k8s, ns, labels["pod"], labels.get("container")))
    if ns and labels.get("job_name"):
        steps.append(lambda: for_job(k8s, ns, labels["job_name"]))
    for kind in WORKLOADS:                                       # the alert label is the kind in lower case
        if ns and labels.get(kind.lower()):
            steps.append(lambda k=kind: for_workload(k8s, ns, k, labels[k.lower()]))
    node = labels.get("node")
    if not node and labels.get("instance") and not ksm:
        steps.append(lambda: _node_by_instance(k8s, labels["instance"]))
    elif node:
        steps.append(lambda: for_node(k8s, node))

    items: list[Item] = []
    used = 0
    for step in steps:
        try:
            got = step()
        except Exception as e:                                   # one failed read doesn't lose the rest
            log.warning("evidence step failed: %s", e)
            got = [Item("error", "collecting evidence", None, error=error_text(e, 300))]
        for it in got:
            size = len(it.content or "")
            if used + size > BUDGET_CHARS:
                keep = max(0, BUDGET_CHARS - used)
                it.content, it.truncated = (it.content or "")[-keep:] if keep else None, True
                if not keep:
                    it.error = it.error or "left out: evidence budget used up"
            used += len(it.content or "")
            items.append(it)
    return items


# -- collectors ------------------------------------------------------------------------------------------------------

def collapse_repeats(text: str) -> str:
    """Adjacent identical log lines become one, prefixed `(n) ` (the primer tells the model what that means). Scraper
    logs are mostly such runs. Nothing but exact repeats goes, so a unique line is never lost."""
    out: list[str] = []
    for line, run in itertools.groupby(text.split("\n")):
        n = sum(1 for _ in run)
        out.append(f"({n}) {line}" if n > 1 and line.strip() else line)
    return "\n".join(out)


def _events(k8s: K8s, ns: str, kind: str, name: str) -> Item:
    source = f"events for {kind} {ns}/{name}"
    try:
        evs = k8s.get(f"/api/v1/namespaces/{ns}/events",
                      {"fieldSelector": f"involvedObject.name={name},involvedObject.kind={kind}"})["items"]
    except Exception as e:
        return Item("events", source, None, error=error_text(e, 300))
    if not evs:
        return Item("events", source, "(no events: they expire after an hour)")
    evs.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp") or "")
    lines = [f"{e.get('lastTimestamp') or e.get('eventTime') or ''} {e.get('type', '')} {e.get('reason', '')}: "
             f"{(e.get('message') or '').strip()}" + (f" (x{e['count']})" if e.get("count", 1) > 1 else "")
             for e in evs[-EVENTS:]]
    text, cut = cap("\n".join(lines), ITEM_CHARS)
    return Item("events", source, text, cut)


def _state(s: dict | None) -> str:
    if not s:
        return "-"
    k, v = next(iter(s.items()))                                  # one of waiting / running / terminated
    bits = [k] + [f"{f}={v[f]}" for f in ("reason", "exitCode", "startedAt", "finishedAt") if v.get(f) is not None]
    if v.get("message"):
        bits.append(f"message={v['message'][:300]!r}")
    return " ".join(bits)


def for_pod(k8s: K8s, ns: str, name: str, container: str | None = None, log_chars: int = LOG_CHARS) -> list[Item]:
    """A pod's status, its events and its log tail (the previous container's too, after a restart)."""
    p = k8s.get(f"/api/v1/namespaces/{ns}/pods/{name}")
    st = p.get("status", {})
    lines = [f"phase: {st.get('phase')}  node: {p['spec'].get('nodeName')}  started: {st.get('startTime')}"]
    for c in st.get("conditions", []):
        if c.get("status") != "True":
            lines.append(f"condition {c['type']}={c['status']} {c.get('reason', '')} {c.get('message', '')}".rstrip())
    restarted = []
    for cs in st.get("initContainerStatuses", []) + st.get("containerStatuses", []):
        lines.append(f"container {cs['name']}: ready={cs.get('ready')} restarts={cs.get('restartCount', 0)} "
                     f"state: {_state(cs.get('state'))}  last: {_state(cs.get('lastState'))}")
        if cs.get("restartCount", 0) > 0:
            restarted.append(cs["name"])
    limits = [f"{c['name']}: {c.get('resources', {}).get('limits', {})}" for c in p["spec"].get("containers", [])]
    lines.append("limits: " + "; ".join(limits))
    text, cut = cap("\n".join(lines), ITEM_CHARS)
    items = [Item("pod", f"pod {ns}/{name}", text, cut), _events(k8s, ns, "Pod", name)]
    names = [container] if container else [c["name"] for c in p["spec"].get("containers", [])]
    for c in names[:2]:
        items.append(_logs(k8s, ns, name, c, previous=False, limit=log_chars))
        if c in restarted:
            items.append(_logs(k8s, ns, name, c, previous=True, limit=log_chars))
    return items


def _logs(k8s: K8s, ns: str, pod: str, container: str, previous: bool, limit: int = LOG_CHARS) -> Item:
    source = f"logs {ns}/{pod} [{container}]" + (" (previous container)" if previous else "")
    try:
        text = k8s.get(f"/api/v1/namespaces/{ns}/pods/{pod}/log",
                       {"container": container, "tailLines": LOG_LINES, "previous": str(previous).lower()}, text=True)
    except Exception as e:
        return Item("logs", source, None, error=error_text(e, 300))
    text, cut = cap(collapse_repeats(text.strip()) or "(empty)", limit, tail=True)
    return Item("logs", source, text, cut)


def for_job(k8s: K8s, ns: str, name: str) -> list[Item]:
    """A Job's status and events, a line per attempt, and the pods: the first that failed and the newest."""
    j = k8s.get(f"/apis/batch/v1/namespaces/{ns}/jobs/{name}")
    st = j.get("status", {})
    lines = [f"active={st.get('active', 0)} succeeded={st.get('succeeded', 0)} failed={st.get('failed', 0)} "
             f"started: {st.get('startTime')}  completed: {st.get('completionTime')}",
             f"backoffLimit={j['spec'].get('backoffLimit')} "
             f"activeDeadlineSeconds={j['spec'].get('activeDeadlineSeconds')}"]
    for c in st.get("conditions", []):
        lines.append(f"condition {c['type']}={c['status']} {c.get('reason', '')}: {c.get('message', '')}".rstrip(": "))
    items = [Item("job", f"job {ns}/{name}", cap("\n".join(lines), ITEM_CHARS)[0]), _events(k8s, ns, "Job", name)]
    pods = sorted(k8s.get(f"/api/v1/namespaces/{ns}/pods", {"labelSelector": f"job-name={name}"})["items"],
                  key=lambda p: p["metadata"].get("creationTimestamp", ""))
    if pods:
        # Every attempt, oldest first: with a backoff limit the last attempt can fail differently because of what the
        # first one left behind (2026-11-01: the first was OOMKilled, its retry tripped over the leftover lock).
        attempts = [f"{p['metadata']['name']} created {p['metadata'].get('creationTimestamp')} "
                    f"phase={p.get('status', {}).get('phase')}: "
                    + "; ".join(f"{cs['name']} {_state(cs.get('state'))}"
                                for cs in p.get("status", {}).get("containerStatuses", []))
                    for p in pods]
        items.append(Item("pod", f"attempts of job {ns}/{name}, oldest first", cap("\n".join(attempts), ITEM_CHARS)[0]))
        first_failed = next((p for p in pods if p.get("status", {}).get("phase") == "Failed"), None)
        shown = ([first_failed] if first_failed is not None and first_failed is not pods[-1] else []) + [pods[-1]]
        for p in shown:                               # two pods share what one would get, so the op's budget holds both
            items += for_pod(k8s, ns, p["metadata"]["name"], log_chars=LOG_CHARS // len(shown))
    else:
        items.append(Item("pod", f"pods of job {ns}/{name}", "(none left: the job's pods were deleted)"))
    return items


# Object kind -> (API group/version, resource plural), for the workloads evidence reads.
WORKLOADS = {"Deployment": ("apps/v1", "deployments"), "StatefulSet": ("apps/v1", "statefulsets"),
             "DaemonSet": ("apps/v1", "daemonsets")}


def for_workload(k8s: K8s, ns: str, kind: str, name: str) -> list[Item]:
    """A Deployment's, StatefulSet's or DaemonSet's status and events (`kind` as in WORKLOADS)."""
    api, plural = WORKLOADS[kind]
    w = k8s.get(f"/apis/{api}/namespaces/{ns}/{plural}/{name}")
    st = w.get("status", {})
    fields = ("replicas", "readyReplicas", "updatedReplicas", "availableReplicas", "unavailableReplicas",
              "desiredNumberScheduled", "numberReady", "numberUnavailable")
    lines = [" ".join(f"{f}={st[f]}" for f in fields if f in st)]
    for c in st.get("conditions", []):
        lines.append(f"condition {c['type']}={c['status']} {c.get('reason', '')}: {c.get('message', '')}".rstrip(": "))
    label = kind.lower()
    return [Item(label, f"{label} {ns}/{name}", cap("\n".join(lines), ITEM_CHARS)[0]), _events(k8s, ns, kind, name)]


def for_node(k8s: K8s, name: str) -> list[Item]:
    """A node's conditions, allocatable resources and events."""
    n = k8s.get(f"/api/v1/nodes/{name}")
    lines = [f"{c['type']}={c['status']} {c.get('reason', '')}: {c.get('message', '')}".rstrip(": ")
             for c in n.get("status", {}).get("conditions", [])]
    alloc = n.get("status", {}).get("allocatable", {})
    lines.append(f"allocatable: cpu={alloc.get('cpu')} memory={alloc.get('memory')} "
                 f"gpu={alloc.get('nvidia.com/gpu', 0)}")
    return [Item("node", f"node {name}", cap("\n".join(lines), ITEM_CHARS)[0]), _events(k8s, "default", "Node", name)]


def _node_by_instance(k8s: K8s, instance: str) -> list[Item]:
    """node-exporter alerts carry instance="IP:9100" and no node name (design §5.4)."""
    node = node_by_instance(k8s, instance)
    return for_node(k8s, node) if node else []                   # not a cluster node (e.g. Tower)


def render(items: list[Item]) -> str:
    """The evidence block as the model sees it."""
    out = []
    for it in items:
        head = f"--- {it.source}" + (" (truncated)" if it.truncated else "")
        body = it.content if it.content is not None else f"(could not read: {it.error})"
        out.append(f"{head}\n{body}")
    return "\n\n".join(out) if out else "(no evidence: the alert names no pod, job, workload or node)"
