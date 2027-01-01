"""Replay (docs/design.md §9.5): re-run stored incidents against another model, or against edited runbooks and
prompts, and print the outcome next to what happened at the time.

    python -m incident_operator replay [--model M] [--runbooks DIR] [--operations DIR] [--live] ID [ID ...]
    python -m incident_operator replay --hosted M --dry-run DIR ID [ID ...]      # then the same without --dry-run

Needs the service's triage settings (local.env has them; DATABASE_URL, GPU_SCHEDULER_URL and GPU_SCHEDULER_TOKEN
pointing at port-forwards to the cluster's Postgres and gpu-scheduler). Runbooks and operations default to the
working tree's chart files, so a runbook edit can be tried before it is pushed.

Operation results come from what was stored for the incident, never from the live cluster: the cluster has moved on,
and replay must not depend on it. A check that wasn't run at the time is answered "not stored", which limits how far a
different model can explore (the design accepts that). The primer is the working tree's too.

--live runs the checks against the cluster as it is now instead (KUBE_API_URL, e.g. `kubectl proxy`, and
PROMETHEUS_URL), for trying a changed operation on an incident whose objects still exist. Probes don't run in live
replay: the runner gets no probe namespace, so they answer with an error.

--hosted asks a model behind an OpenAI-compatible API (hosted.py; HOSTED_* in local.env, HOSTED_API_KEY exported)
instead of gpu-scheduler. Everything sent is redacted first. --dry-run sends nothing: it writes, per incident, all the
text a hosted run could send, to be read before the real run. It can't be combined with --live, whose results nobody
would have read.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Protocol

from . import db, investigate
from .hosted import BudgetSpent, HostedConfig, HostedModel
from .k8s import K8s
from .library import Library
from .models import Incident
from .ops import Prometheus, Result, Runner
from .redact import Redactor, known_secrets, leftovers
from .settings import Env
from .states import Session
from .text import error_text
from .triage import Config, GpuScheduler, estimate_tokens

CHART = Path(__file__).resolve().parents[2] / "helm" / "incident-operator" / "files"


class Model(Protocol):
    """What replay asks. The answer is a finished gpu-scheduler job: result, ran_model, worker."""

    def ask(self, messages: list[dict], schema: dict | None, max_new_tokens: int) -> dict: ...


class ScheduledModel:
    """A gpu-scheduler model: submit, then wait for the job."""

    def __init__(self, gpu: GpuScheduler, timeout: float):
        self.gpu, self.timeout = gpu, timeout

    def ask(self, messages: list[dict], schema: dict | None, max_new_tokens: int) -> dict:
        job_id, end = self.gpu.submit(messages, schema, max_new_tokens), time.time() + self.timeout
        while time.time() < end:
            job = self.gpu.job(job_id)
            if job["status"] == "done":
                return job
            if job["status"] in ("failed", "cancelled"):
                raise RuntimeError(f"job {job['status']}: {job.get('error')}")
            time.sleep(3)
        raise TimeoutError(f"job {job_id} didn't finish in {self.timeout:.0f}s")


def _not_stored(name: str) -> Result:
    return Result(name, name, None, error="not stored for this incident (replay doesn't run checks)")


def _stored(inc: Incident) -> dict[str, Result]:
    return {e.operation: Result.from_evidence(e) for e in inc.evidence if e.operation}


def replay_runbook(inc: Incident, lib: Library, model: Model, cfg: Config, runner: Runner | None = None,
                   related: str = "") -> dict:
    rb = lib.match(inc.labels)
    if rb is None:
        return {"error": "no runbook in the working tree matches this alert"}
    stored, tokens = _stored(inc), cfg.investigate_max_new_tokens
    if runner is not None:                    # --live: what the checks say now, earlier results feeding later params
        ran: dict[str, Result] = {}

        def check(n):
            if n not in ran:
                ran[n] = runner.run(lib.operations[n], inc.target, inc.labels, ran)
            return ran[n]
    else:
        def check(n):
            return stored.get(n) or _not_stored(n)
    pre = [check(n) for n in rb.precursors]
    menu, menu_txt = investigate.menu_text(rb, lib.operations)
    messages = investigate.first_messages(inc, rb, inc.target, pre, menu_txt, cfg.primer(), related)
    turns, findings, answered_by = [], {}, None
    for n in range(1, investigate.MAX_ROUNDS + 1):
        schema = investigate.investigation_schema(menu, final=n >= investigate.MAX_ROUNDS)
        job = model.ask(messages, schema, tokens)
        res = job.get("result") or {}
        out, text = res.get("json"), res.get("text", "")
        answered_by = f"{job.get('ran_model')} on {job.get('worker')}"
        turns.append(out)
        if not isinstance(out, dict):
            return {"runbook": rb.name, "model": answered_by, "turns": turns,
                    "error": f"reply wasn't JSON (finish: {res.get('finish')}): {text[:200]}"}
        asked = list(dict.fromkeys(out.get("requests") or []))
        if not asked or n >= investigate.MAX_ROUNDS:
            findings = out.get("findings") or {}
            break
        results = [check(a) for a in asked if a in menu]
        messages = investigate.next_messages(messages, text, results, [a for a in asked if a not in menu],
                                             investigate.MAX_ROUNDS - 1 - n)
    fixes, fixes_txt = investigate.fixes_text(rb, lib.operations)
    messages = investigate.remediation_messages(inc, rb, inc.target, findings, cfg.primer(), fixes_txt, related)
    advice = model.ask(messages, investigate.advice_schema(fixes), tokens)
    return {"runbook": f"{rb.name}@{rb.rev}", "model": answered_by, "turns": turns, "findings": findings,
            "advice": (advice.get("result") or {}).get("json")}


def _triage_messages(inc: Incident) -> list[dict] | None:
    return next((t.messages for t in inc.turns if t.session == Session.TRIAGE), None)


def replay_triage(inc: Incident, model: Model, cfg: Config) -> dict:
    messages = _triage_messages(inc)
    if messages is None:
        return {"error": "no stored triage turn"}
    job = model.ask(messages, None, cfg.max_new_tokens)
    return {"model": f"{job.get('ran_model')} on {job.get('worker')}",
            "analysis": (job.get("result") or {}).get("text")}


def sendable(inc: Incident, lib: Library, cfg: Config, related: str) -> list[dict]:
    """Every text a replay of this incident could send, as messages: the first turn, each stored check the model might
    ask for, and the remediation call around its own findings. For a dry run, so what is read is what can leave."""
    rb = lib.match(inc.labels)
    if rb is None:
        return _triage_messages(inc) or []
    stored = _stored(inc)
    menu, menu_txt = investigate.menu_text(rb, lib.operations)
    messages = investigate.first_messages(inc, rb, inc.target, [stored.get(n) or _not_stored(n) for n in rb.precursors],
                                          menu_txt, cfg.primer(), related)
    for n in menu:
        messages.append({"role": f"if it asks for {n}",
                         "content": investigate.render_results([stored.get(n) or _not_stored(n)],
                                                               investigate.REQUESTED_CHARS)})
    _, fixes_txt = investigate.fixes_text(rb, lib.operations)
    final = investigate.remediation_messages(inc, rb, inc.target, {"…": "the model's own findings"}, cfg.primer(),
                                             fixes_txt, related)
    return messages + [{**m, "role": f"remediation {m['role']}"} for m in final]


def dry_run(inc: Incident, lib: Library, cfg: Config, related: str, redactor: Redactor, folder: Path) -> str:
    """Write what could be sent for one incident, redacted, and say in one line what to look at."""
    before = redactor.counts.copy()
    messages = redactor.messages(sendable(inc, lib, cfg, related))
    if not messages:
        return f"#{inc.id} {inc.alertname}: nothing to send (no runbook matches and no triage turn is stored)"
    text = "\n\n".join(f"##### {m['role']}\n{m['content']}" for m in messages)
    path = folder / f"incident-{inc.id}.txt"
    path.touch(mode=0o600)
    path.write_text(text)
    taken = ", ".join(f"{n} {kind}" for kind, n in sorted((redactor.counts - before).items())) or "nothing"
    left = leftovers(text)
    return (f"#{inc.id} {inc.alertname}: {path} (~{estimate_tokens(messages)} tokens); taken out: {taken}"
            + (f"\n  still looks random, check: {', '.join(left)}" if left else ""))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="incident_operator replay", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("ids", nargs="+", type=int)
    which = ap.add_mutually_exclusive_group()
    which.add_argument("--model", help="gpu-scheduler model to ask (default: TRIAGE_MODEL), no fallback")
    which.add_argument("--hosted", metavar="MODEL", help="ask this model at HOSTED_URL instead, redacted")
    ap.add_argument("--dry-run", metavar="DIR", type=Path, help="with --hosted: send nothing, write what would be sent")
    ap.add_argument("--reasoning", choices=["none", "low", "medium", "high"], default="none", help="with --hosted")
    ap.add_argument("--temperature", type=float, default=0.0, help="with --hosted (gpu-scheduler is always greedy)")
    ap.add_argument("--runbooks", default=str(CHART / "runbooks"))
    ap.add_argument("--operations", default=str(CHART / "operations"))
    ap.add_argument("--primer", default=str(CHART / "primer.md"))
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--live", action="store_true", help="run the checks against the cluster now (KUBE_API_URL)")
    a = ap.parse_args(argv)
    if a.dry_run and not a.hosted:
        ap.error("--dry-run goes with --hosted: nothing else leaves the house")
    if a.hosted and a.live:
        ap.error("--hosted can't be combined with --live: a dry run couldn't have shown what the live checks return")
    env = Env()
    cfg, url = Config.from_env(env), env.str("DATABASE_URL")
    live = (env.str("KUBE_API_URL"), env.str("PROMETHEUS_URL")) if a.live else None
    hosted_cfg = HostedConfig.from_env(env, a.hosted, sending=not a.dry_run, reasoning=a.reasoning,
                                       temperature=a.temperature, timeout=a.timeout) if a.hosted else None
    env.check()
    cfg.primer_path, cfg.fallback = a.primer, []
    if a.model:
        cfg.model = a.model
    redactor = Redactor(hosted_cfg.redact if hosted_cfg else (), known_secrets(os.environ))
    hosted = HostedModel(hosted_cfg, redactor) if hosted_cfg else None
    model: Model = hosted or ScheduledModel(GpuScheduler(cfg), a.timeout)
    if a.dry_run:
        a.dry_run.mkdir(parents=True, exist_ok=True)
    lib = Library(a.runbooks, a.operations)
    lib.refresh()
    for path, err in lib.errors.items():
        print(f"! {path}: {err}")
    store = db.Store(url, pool_size=1)
    # Live checks get no probe namespace or image, so probes answer with an error rather than start Jobs.
    runner = Runner(K8s(base=live[0]), Prometheus(live[1])) if live else None
    for i in a.ids:
        inc = store.get_incident(i)
        if inc is None:
            print(f"#{i}: no such incident")
            continue
        related = investigate.related_block(store.related(inc))
        if a.dry_run:
            print(dry_run(inc, lib, cfg, related, redactor, a.dry_run))
            continue
        then = {"runbook": inc.runbook, "model": f"{inc.analysis_model} on {inc.analysis_worker}",
                "findings": inc.findings, "advice": inc.advice,
                "analysis": None if inc.runbook else inc.analysis}
        try:
            now = (replay_runbook(inc, lib, model, cfg, runner, related) if lib.match(inc.labels)
                   else replay_triage(inc, model, cfg))
        except BudgetSpent as e:
            print(f"\n! stopped before #{i} was finished: {e}")
            return 1
        except Exception as e:
            now = {"error": error_text(e)}
        print(f"\n=== #{i} {inc.alertname} {inc.labels.get('namespace', '')}")
        print("--- then:\n" + json.dumps({k: v for k, v in then.items() if v}, indent=1, ensure_ascii=False))
        print("--- now:\n" + json.dumps(now, indent=1, ensure_ascii=False))
    if hosted and not a.dry_run:
        print(f"\n{hosted.calls} calls to {a.hosted}, ${hosted.cost:.4f}")
    return 0
