"""The hosted client against a real HTTP server, and `replay --hosted` end to end from a real database: what reaches
the server is what counts, so the assertions are on the bytes it received."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from conftest import URL, needs_pg, sql
from test_rerun import answered, done
from test_runbooks import ADVICE, FINDINGS

from incident_operator import hosted, investigate, replay
from incident_operator.hosted import BudgetSpent, HostedConfig, HostedError, HostedModel, Spending, sendable_format
from incident_operator.library import Library
from incident_operator.redact import Redactor
from incident_operator.settings import Env

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}
PASSWORD = "hunter2" * 2
ASK = [{"role": "system", "content": "s"}, {"role": "user", "content": f"node 10.0.0.9 token={PASSWORD}"}]


def reply(content, cost: float | None = 0.001, **over) -> dict:
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost,
             "completion_tokens_details": {"reasoning_tokens": 2}}
    return {"model": "qwen/test", "provider": "Somewhere", "usage": usage,
            "choices": [{"finish_reason": "stop", "message": {"content": content}}], **over}


@pytest.fixture
def server(monkeypatch):
    """Answers each request with the next of `replies`: a body, or (status, headers, body)."""
    monkeypatch.setattr(hosted.time, "sleep", lambda s: waits.append(s))
    waits: list[float] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            srv.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, raw.decode()))
            answer = srv.replies.pop(0)
            status, headers, body = answer if isinstance(answer, tuple) else (200, {}, answer)
            data = json.dumps(body).encode()
            self.send_response(status)
            for k, v in {**headers, "content-length": str(len(data))}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(HTTPServer):
        requests: list[tuple[str, dict, str]]
        replies: list
        waits: list[float]

    srv = Server(("127.0.0.1", 0), Handler)
    srv.requests, srv.replies, srv.waits = [], [], waits
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def model(server, **over) -> HostedModel:
    cfg = HostedConfig(**{"url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "k", "model": "qwen/test",
                          "redact": [], "max_cost_usd": 1.0, "timeout": 5.0, **over})
    return HostedModel(cfg, Redactor(cfg.redact), Spending(cfg.max_cost_usd))


def openrouter(handler, **over) -> HostedModel:
    """The client as it is for OpenRouter, which is told by its address, with `handler` in the network's place."""
    cfg = HostedConfig("https://openrouter.ai/api/v1", "k", "m", [], 1.0, **over)
    return HostedModel(cfg, Redactor(), Spending(1.0), httpx.MockTransport(handler))


def test_answer_has_the_shape_of_a_scheduler_job_and_the_request_was_redacted(server):
    server.replies = [reply('```json\n{"a": "b"}\n```')]
    m = model(server)
    job = m.ask(ASK, SCHEMA, 100)
    assert (job["status"], job["ran_model"], job["worker"]) == ("done", "qwen/test", "Somewhere")
    assert job["result"]["json"] == {"a": "b"} and job["result"]["finish"] == "stop"
    assert (job["result"]["output_tokens"], job["result"]["reasoning_tokens"], m.spending.cost) == (5, 2, 0.001)
    path, headers, raw = server.requests[0]
    assert path == "/v1/chat/completions" and headers["authorization"] == "Bearer k"
    assert "hunter2" not in raw and "10.0.0.9" not in raw and "[ip-1]" in raw
    assert json.loads(raw)["response_format"]["json_schema"]["schema"] == SCHEMA


def test_openrouter_is_always_asked_for_zero_retention():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply("hi"))

    openrouter(handler, reasoning="high").ask(ASK, None, 100)
    assert seen[0]["provider"] == {"zdr": True, "data_collection": "deny", "require_parameters": True}
    assert seen[0]["reasoning"] == {"effort": "high"} and seen[0]["max_tokens"] == 100 + hosted.REASONING_ROOM


def test_the_temperature_can_be_left_out_for_a_model_that_takes_none(server):
    server.replies = [reply("hi"), reply("hi")]
    for temperature in (0.0, None):
        model(server, temperature=temperature).ask(ASK, None, 100)
    first, second = (json.loads(raw) for _, _, raw in server.requests)
    assert first.pop("temperature") == 0.0 and second == first


def test_busy_is_retried_as_asked_and_refusals_are_not(server):
    busy = {"error": {"code": 429, "message": "slow down"}}
    server.replies = [(429, {"retry-after": "7"}, busy), (502, {}, busy), reply("ok")]
    assert model(server).ask(ASK, None, 10)["result"]["text"] == "ok"
    assert server.waits == [7.0, 4.0]
    for status, text in ((402, "insufficient credits"), (401, "bad key")):
        server.replies = [(status, {}, {"error": {"code": status, "message": text}})]
        with pytest.raises(HostedError, match=text):
            model(server).ask(ASK, None, 10)
    server.replies = [(503, {}, {"error": {"message": "no provider meets your routing requirements"}})] * 4
    with pytest.raises(HostedError, match="routing requirements.*4 attempts"):
        model(server).ask(ASK, None, 10)
    server.replies = [(429, {"retry-after": "3600"}, busy)]                    # an hour is an answer, not a pause
    with pytest.raises(HostedError, match="slow down"):
        model(server).ask(ASK, None, 10)


def test_an_error_inside_a_200_is_an_error_and_its_cost_counts(server):
    server.replies = [{"error": {"code": 502, "message": "upstream died"}},
                      reply("half", choices=[{"finish_reason": "error", "error": {"message": "cut off"}}])]
    m = model(server)
    with pytest.raises(HostedError, match="upstream died"):
        m.ask(ASK, None, 10)
    with pytest.raises(HostedError, match="cut off"):
        m.ask(ASK, None, 10)
    assert m.spending.cost == 0.001


def test_unreachable_says_so(server):
    m = model(server, url="http://127.0.0.1:1/v1")
    with pytest.raises(HostedError, match="ConnectError.*4 attempts"):
        m.ask(ASK, None, 10)


def test_nothing_is_sent_once_the_limit_is_spent(server):
    server.replies = [reply("one", cost=0.02)]
    m = model(server, max_cost_usd=0.02)
    m.ask(ASK, None, 10)
    with pytest.raises(BudgetSpent):
        m.ask(ASK, None, 10)
    assert len(server.requests) == 1


def breaks(error):
    def handler(request):
        raise error
    return handler


@pytest.mark.parametrize("handler, why", [
    (breaks(httpx.ReadTimeout("t")), "no answer within"), (breaks(httpx.ReadError("gone")), "the connection broke"),
    (breaks(httpx.RemoteProtocolError("gone")), "the connection broke"),
    (lambda r: httpx.Response(504, json={"error": {"message": "late"}}), "late"),
    (lambda r: httpx.Response(200, text="<html>"), "wasn't JSON")])
def test_an_answer_that_was_lost_is_not_asked_for_twice_and_ends_the_run(handler, why):
    """It may have been billed, and nothing says how much: the limit can't be kept after it."""
    asked = []
    m = openrouter(lambda r: (asked.append(r), handler(r))[1])
    with pytest.raises(HostedError, match=why) as e:
        m.ask(ASK, None, 10)
    assert not isinstance(e.value, BudgetSpent) and len(asked) == 1
    with pytest.raises(BudgetSpent, match="is unknown"):
        m.ask(ASK, None, 10)
    assert len(asked) == 1


def test_an_answer_without_a_cost_is_used_but_is_the_last_one(server):
    no_cost = reply("ok", cost=None)
    m = openrouter(lambda r: httpx.Response(200, json=no_cost))
    assert m.ask(ASK, None, 10)["result"]["text"] == "ok"
    with pytest.raises(BudgetSpent, match="without its cost"):
        m.ask(ASK, None, 10)
    server.replies, own = [no_cost, no_cost], model(server)       # our own server bills nobody
    own.ask(ASK, None, 10)
    assert own.ask(ASK, None, 10)["result"]["text"] == "ok"


def test_a_reply_format_with_a_name_to_take_out_is_refused(server):
    m = model(server, redact=["tower"])
    with pytest.raises(HostedError, match="reply format"):
        m.ask(ASK, {"type": "object", "properties": {"a": {"enum": ["tower-load"]}}}, 10)
    assert server.requests == []


def test_every_runbook_of_ours_has_a_reply_format_that_can_be_sent():
    lib = Library(str(replay.CHART / "runbooks"), str(replay.CHART / "operations"))
    lib.refresh()
    assert lib.runbooks
    for rb in lib.runbooks.values():
        menu, _ = investigate.menu_text(rb, lib.operations)
        fixes, _ = investigate.fixes_text(rb, lib.operations)
        for schema in (investigate.investigation_schema(menu, final=False), investigate.advice_schema(fixes)):
            assert sendable_format(Redactor(), schema), rb.name


def test_a_dry_run_needs_no_key_and_a_real_one_does():
    env = Env({"HOSTED_URL": "http://x/v1/", "HOSTED_MAX_COST_USD": "1", "HOSTED_REDACT": "a, b"})
    cfg = HostedConfig.from_env(env, "m", sending=False)
    assert env.missing == [] and (cfg.url, cfg.redact, cfg.max_cost_usd) == ("http://x/v1", ["a", "b"], 1.0)
    HostedConfig.from_env(env, "m", sending=True)
    assert env.missing == ["HOSTED_API_KEY"]


@pytest.mark.parametrize("args", [["1", "--dry-run", "d"], ["1", "--reviewed", "d"], ["1", "--redact", "n"],
                                  ["1", "--hosted", "m"], ["1", "--hosted", "m", "--dry-run", "d", "--reviewed", "d"],
                                  ["1", "--hosted", "m", "--reviewed", "d", "--live"],
                                  ["1", "--hosted", "m", "--dry-run", "d", "--model", "n"]])
def test_combinations_that_would_send_something_unread_are_refused(args):
    with pytest.raises(SystemExit):
        replay.main(args)


# -- the command, end to end ---------------------------------------------------------------------------------------


@pytest.fixture
def incident(store, tmp_path, monkeypatch, server):
    """A triaged incident whose stored evidence holds secrets, and the environment `replay` reads (local.env's)."""
    local = Path(__file__).resolve().parents[1] / "local.env"
    for line in local.read_text().splitlines():
        name, eq, value = line.partition("=")
        if eq and name.isidentifier():
            monkeypatch.setenv(name, value.split(" #")[0].strip().strip("'"))
    for name, value in {"DATABASE_URL": URL, "GPU_SCHEDULER_TOKEN": "", "HOSTED_API_KEY": "key-of-the-test",
                        "HOSTED_URL": f"http://127.0.0.1:{server.server_port}/v1"}.items():
        monkeypatch.setenv(name, value)
    _, _, inc_id = answered(store, tmp_path)
    sql(store, "UPDATE evidence SET content = content || %s, data = NULL WHERE incident_id = %s",
        (f"\nlogin failed password={PASSWORD} from 192.168.7.9 for danwils.com", inc_id))
    return inc_id


def no_secrets(text: str) -> bool:
    return not any(s in text for s in ("hunter2", "192.168.", "danwils", "key-of-the-test"))


@needs_pg
def test_dry_run_sends_nothing_and_shows_all_a_run_could_send(incident, server, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("HOSTED_API_KEY")
    assert replay.main([str(incident), "--hosted", "qwen/test", "--dry-run", str(tmp_path / "out")]) == 0
    assert server.requests == []
    path = tmp_path / "out" / f"incident-{incident}.txt"
    shown = path.read_text()
    assert path.stat().st_mode & 0o077 == 0
    assert no_secrets(shown) and "login failed password=[redacted] from [ip-" in shown
    assert "##### if it asks for " in shown and "##### remediation system" in shown
    assert "secret" in capsys.readouterr().out


def dry(incident, folder, *more) -> str:
    replay.main([str(incident), "--hosted", "qwen/test", "--dry-run", str(folder), *more])
    return (folder / f"incident-{incident}.txt").read_text()


def reviewed(incident, folder, *more) -> int:
    return replay.main([str(incident), "--hosted", "qwen/test", "--reviewed", str(folder), *more])


@needs_pg
@pytest.mark.parametrize("flags, sent", [([], 0.0), (["--temperature", "0.6"], 0.6), (["--temperature", "none"], None)])
def test_the_temperature_flag_reaches_the_request_and_not_the_review(incident, server, tmp_path, flags, sent):
    dry(incident, tmp_path)
    reviewed(incident, tmp_path, *flags)
    assert server.requests and all(json.loads(raw).get("temperature") == sent for _, _, raw in server.requests)


@needs_pg
def test_hosted_run_sends_only_what_the_dry_run_showed(incident, server, tmp_path, capsys):
    shown = dry(incident, tmp_path)
    menu = [line.removeprefix("##### if it asks for ") for line in shown.splitlines()
            if line.startswith("##### if it asks for ")]
    ask = {"action": "request", "requests": menu[:1], "reason": "more", "findings": FINDINGS}
    server.replies = [reply(json.dumps(ask)), reply(json.dumps(done(FINDINGS))), reply(json.dumps(ADVICE))]
    assert reviewed(incident, tmp_path) == 0
    sent = [json.loads(raw) for _, _, raw in server.requests]
    assert len(sent) == 3 and all(no_secrets(raw) for _, _, raw in server.requests)
    assert all(m["content"] in shown for m in sent[0]["messages"])
    results = sent[1]["messages"][-1]["content"].removeprefix("Results:\n\n").rsplit("\n\n", 1)[0]
    assert results in shown
    for body in (sent[0], sent[2]):
        assert json.dumps(body["response_format"]["json_schema"]["schema"], ensure_ascii=False) in shown
    out = capsys.readouterr().out
    assert FINDINGS["summary"] in out and "3 calls to qwen/test, $0.0030" in out


@needs_pg
def test_a_secret_that_the_budget_cuts_in_two_is_gone_before_the_cut(incident, server, store, tmp_path, monkeypatch):
    """Cut first, `"password": "hun` has no closing quote and, asked for next to another check, is cut elsewhere than
    the dry run shows."""
    monkeypatch.setattr(investigate, "REQUESTED_CHARS", 400)
    sql(store, "UPDATE evidence SET content = %s WHERE incident_id = %s",
        ("x" * 50 + f' {{"db": {{"password": "{PASSWORD * 40}"}}}} after', incident))
    shown = dry(incident, tmp_path)
    menu = [line.removeprefix("##### if it asks for ") for line in shown.splitlines()
            if line.startswith("##### if it asks for ")]
    ask = {"action": "request", "requests": menu[:3], "reason": "more", "findings": FINDINGS}
    server.replies = [reply(json.dumps(ask)), reply(json.dumps(done(FINDINGS))), reply(json.dumps(ADVICE))]
    assert reviewed(incident, tmp_path) == 0
    assert "hunter2" not in shown and all("hunter2" not in raw for _, _, raw in server.requests)
    assert len(server.requests) == 3


@needs_pg
def test_nothing_is_sent_that_was_not_reviewed(incident, server, store, tmp_path, capsys):
    assert reviewed(incident, tmp_path) == 1                                  # no dry run at all
    assert "make a dry run" in capsys.readouterr().out
    dry(incident, tmp_path)
    assert reviewed(incident, tmp_path, "--redact", "login") == 1             # another list of names
    sql(store, "UPDATE evidence SET content = content || ' and more' WHERE incident_id = %s", (incident,))
    assert reviewed(incident, tmp_path) == 1                                  # new evidence
    assert "no longer what" in capsys.readouterr().out and server.requests == []


@needs_pg
def test_hosted_run_stops_at_the_limit_and_says_so(incident, server, tmp_path, capsys, monkeypatch):
    dry(incident, tmp_path)
    monkeypatch.setenv("HOSTED_MAX_COST_USD", "0.001")
    server.replies = [reply(json.dumps(done(FINDINGS)))]
    assert reviewed(incident, tmp_path) == 1
    assert "stopped before" in capsys.readouterr().out and len(server.requests) == 1
