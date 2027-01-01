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

from incident_operator import hosted, replay
from incident_operator.hosted import BudgetSpent, HostedConfig, HostedError, HostedModel
from incident_operator.redact import Redactor
from incident_operator.settings import Env

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}
PASSWORD = "hunter2" * 2
ASK = [{"role": "system", "content": "s"}, {"role": "user", "content": f"node 10.0.0.9 token={PASSWORD}"}]


def reply(content, cost=0.001, **over) -> dict:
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
    return HostedModel(cfg, Redactor(cfg.redact))


def test_answer_has_the_shape_of_a_scheduler_job_and_the_request_was_redacted(server):
    server.replies = [reply('```json\n{"a": "b"}\n```')]
    m = model(server)
    job = m.ask(ASK, SCHEMA, 100)
    assert (job["status"], job["ran_model"], job["worker"]) == ("done", "qwen/test", "Somewhere")
    assert job["result"]["json"] == {"a": "b"} and job["result"]["finish"] == "stop"
    assert (job["result"]["output_tokens"], job["result"]["reasoning_tokens"], m.cost) == (5, 2, 0.001)
    path, headers, raw = server.requests[0]
    assert path == "/v1/chat/completions" and headers["authorization"] == "Bearer k"
    assert "hunter2" not in raw and "10.0.0.9" not in raw and "[ip-1]" in raw
    assert json.loads(raw)["response_format"]["json_schema"]["schema"] == SCHEMA


def test_openrouter_is_always_asked_for_zero_retention():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply("hi"))

    cfg = HostedConfig("https://openrouter.ai/api/v1", "k", "m", [], 1.0, reasoning="high")
    HostedModel(cfg, Redactor(), httpx.MockTransport(handler)).ask(ASK, None, 100)
    assert seen[0]["provider"] == {"zdr": True, "data_collection": "deny", "require_parameters": True}
    assert seen[0]["reasoning"] == {"effort": "high"} and seen[0]["max_tokens"] == 100 + hosted.REASONING_ROOM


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
    assert m.cost == 0.001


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


def test_a_dry_run_needs_no_key_and_a_real_one_does():
    env = Env({"HOSTED_URL": "http://x/v1/", "HOSTED_MAX_COST_USD": "1", "HOSTED_REDACT": "a, b"})
    cfg = HostedConfig.from_env(env, "m", sending=False)
    assert env.missing == [] and (cfg.url, cfg.redact, cfg.max_cost_usd) == ("http://x/v1", ["a", "b"], 1.0)
    HostedConfig.from_env(env, "m", sending=True)
    assert env.missing == ["HOSTED_API_KEY"]


@pytest.mark.parametrize("args", [["1", "--dry-run", "d"], ["1", "--hosted", "m", "--live"],
                                  ["1", "--hosted", "m", "--model", "n"]])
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


@needs_pg
def test_hosted_run_sends_only_what_the_dry_run_showed(incident, server, tmp_path, capsys):
    replay.main([str(incident), "--hosted", "qwen/test", "--dry-run", str(tmp_path)])
    shown = (tmp_path / f"incident-{incident}.txt").read_text()
    menu = [line.removeprefix("##### if it asks for ") for line in shown.splitlines()
            if line.startswith("##### if it asks for ")]
    ask = {"action": "request", "requests": menu[:1], "reason": "more", "findings": FINDINGS}
    server.replies = [reply(json.dumps(ask)), reply(json.dumps(done(FINDINGS))), reply(json.dumps(ADVICE))]
    assert replay.main([str(incident), "--hosted", "qwen/test"]) == 0
    sent = [json.loads(raw)["messages"] for _, _, raw in server.requests]
    assert len(sent) == 3 and all(no_secrets(raw) for _, _, raw in server.requests)
    assert all(m["content"] in shown for m in sent[0])
    results = sent[1][-1]["content"].removeprefix("Results:\n\n").rsplit("\n\n", 1)[0]
    assert results in shown
    out = capsys.readouterr().out
    assert FINDINGS["summary"] in out and "3 calls to qwen/test, $0.0030" in out


@needs_pg
def test_hosted_run_stops_at_the_limit_and_says_so(incident, server, capsys, monkeypatch):
    monkeypatch.setenv("HOSTED_MAX_COST_USD", "0.001")
    server.replies = [reply(json.dumps(done(FINDINGS)))]
    assert replay.main([str(incident), "--hosted", "qwen/test"]) == 1
    assert "stopped before" in capsys.readouterr().out and len(server.requests) == 1
