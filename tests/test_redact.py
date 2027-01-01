"""What must not leave the house, in the forms logs and Kubernetes objects carry it, and what triage needs kept."""
import os
import random
import string
import subprocess
import sys
import time

import pytest

from incident_operator.redact import GONE, Redactor, known_secrets, leftovers, secret_name

# Made up, and put together here so that no secret scanner mistakes the file for a leak.
KEY = "Zk3" + "vQ9tLm2XbR7" + "wPa5Yc8"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0In0" + ".c2lnbmF0dXJl"
PASSWORD = "hunter2" * 2                       # "@@" in the lines below
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----"


@pytest.mark.parametrize("line", [
    "password=@@", 'password: "@@"', "PGPASSWORD=@@ psql -h db",
    '{"db_password": "@@", "port": 5432}', r'{\"token\": \"@@\"}',
    "client_secret='@@'", '[{"name": "DB_PASSWORD", "value": "@@"}, {"name": "A"}]',
    "- name: API_TOKEN\n  value: @@\n- name: B",
    r'{\"name\":\"APP_SECRET_V2\",\"value\":\"@@\"}',
    "--api-key @@ --verbose", "https://x.io/cb?access_token=@@&page=2",
    "https://x.io/cb?next=a%26token%3D@@", "postgresql://app:@@@postgres:5432/app",
    "redis://:@@@redis:6379/0", "Authorization: Basic @@==", "X-Api-Key: @@",
    "{'Authorization': 'Token @@'}", "Cookie: sid=@@; theme=dark", "set-cookie: @@",
    "sent bearer @@ to upstream", "aws_secret_access_key = @@",
    "https://s3/b/k?X-Amz-Credential=@@&X-Amz-Signature=@@",
    # cut off before the closing quote, by a log tail or a prompt's budget
    'config {"password": "@@', r'{\"token\": \"@@',
    # lists, bytes and wrappers: HTTP headers as Go, ASGI and pydantic print them
    '{"X-Api-Key":["@@"],"Authorization":["Basic @@"]}', "map[Authorization:[Basic @@] X-Token:[@@]]",
    "{'x-api-key': b'@@'}", "[(b'x-api-key', b'@@'), (b'host', b'h')]", "password=SecretStr('@@')",
    '"secrets": {"db": "@@"}',
    # names with something after or in front of the telling word
    "SECRET_KEY_BASE=@@", "API_TOKEN_V2=@@", "DB_PASS=@@", "SMTP_PASS: @@", '"auth": "@@"', "redis-cli --pass @@",
    # values with quotes, separators and spaces in them
    r'"password": "ab\"@@"', r'"msg": "{\"password\": \"a\\\"@@\"}"', "PASSWORD='it''s@@'", "PASSWORD=ab,@@",
    "password: correct @@ battery", 'password="""@@"""', "PASSWORD=a&@@", "token=sk-abcdefghijkl!@@ x",
    "postgres://u:" + "ab/@@@h/d", "postgres://u:" + "p@" + "@@" + "@h/d",
    # over more than one line
    "password: |\n  a\n  @@\nnext: 1", "- name: a\n  password: >-\n    @@\n  other: b",
    "args:\n- --token\n- @@\n- --verbose", 'args: ["--api-key", "@@"]',
    "ALTER USER u WITH PASSWORD '@@'", "x?next=a%2526token%253D@@%2526p%253D2", "basic dXNlcj@@==",
])
def test_credentials_go_in_every_form(line):
    r = Redactor()
    out = r.text(line.replace("@@", PASSWORD))
    assert "hunter2" not in out and GONE in out
    counts = r.counts.copy()
    assert r.text(out) == out and r.counts == counts              # what is clean stays as it is


def test_only_the_value_goes():
    r = Redactor()
    assert r.text(f"msg=ok password={PASSWORD} user=bob") == f"msg=ok password={GONE} user=bob"
    assert r.text(f"(a=1,password={PASSWORD},user=bob)") == f"(a=1,password={GONE},user=bob)"
    assert r.text(f"password={PASSWORD},user=bob") == f"password={GONE}"      # an env file's line: a comma may be part
    assert r.text(f"password: |\n  {PASSWORD}\nnext: 1") == f"password: |\n  {GONE}\nnext: 1"
    assert r.text(f'{{"X-Api-Key":["{PASSWORD}"],"Host":["h"]}}') == f'{{"X-Api-Key":{GONE},"Host":["h"]}}'


@pytest.mark.parametrize("name, secret", [
    ("DB_PASSWORD", True), ("PGPASSWORD", True), ("clientSecret", True), ("X-Api-Key", True), ("SECRET_KEY_BASE", True),
    ("smtp_pass", True), ("aws_access_key_id", True), ("max_tokens", True), ("secretName", False),
    ("tokenExpirationSeconds", False), ("password_file", False), ("tokenizer", False), ("bypass", False),
    ("author", False), ("key", False), ("monkey", False), ("image", False)])
def test_names(name, secret):
    assert secret_name(name) is secret                            # max_tokens is let through for its value, a number


@pytest.mark.parametrize("secret", [
    "ghp_" + KEY, "github_pat_" + KEY, "sk-or-v1-" + "0a1b2c3d4e" * 4, "hf_" + KEY, "AKIA" + "ABCDEFGHIJKLMNOP", JWT,
    KEY, "key-" + "0a1b2c3d4e5f6071" * 2, "q7w8e9r0t1y2" + "u3i4o5p6a7s8",
    "wJalrXUtnFEMI/K7MDENG" + "/bPxRfiCYEXAMPLEKEY"])
def test_bare_tokens_go_without_a_name_in_front(secret):
    assert secret not in Redactor().text(f"upstream said no to {secret} (403)")


def test_private_keys_go_whole_even_when_the_log_was_cut_before_the_end():
    body = "\nMIIEowIBAAKCAQEA\nabc/def+ghi\n"
    whole = f"key:\n{PEM}{body}{PEM.replace('BEGIN', 'END')}\nnext line"
    assert Redactor().text(whole).endswith("\nnext line") and "MIIE" not in Redactor().text(whole)
    assert "MIIE" not in Redactor().text(PEM + body)
    tail = body.replace("abc/def+ghi", "abc/def+ghi" * 3) + PEM.replace("BEGIN", "END") + "\nnext line"
    assert "MIIE" not in Redactor().text(tail) and "abc/def" not in Redactor().text(tail)      # a log's tail


def test_what_a_cut_left_without_its_name_or_end_goes():
    log = f"--- logs a/b [c] (truncated)\n…{PASSWORD} rejected\nnext line\nusing key {KEY[:12]}…"
    assert Redactor().text(log) == "--- logs a/b [c] (truncated)\n…\nnext line\nusing key …"
    for ours in ("x\n… (cut to fit the budget)", "x\n… (truncated)"):
        assert Redactor().text(ours) == ours


def test_random_keys_go_or_are_listed():
    """Of keys nobody could name, drawn from the alphabets keys are made of."""
    rnd = random.Random(1)
    alnum = string.ascii_letters + string.digits
    for alphabet in (alnum, alnum + "-_", alnum + "+/", string.ascii_lowercase + string.digits):
        for size in (24, 32, 40):
            keys = ["".join(rnd.choices(alphabet, k=size)) for _ in range(500)]
            kept = [k for k in keys if k in Redactor().text(f"got {k} here")]
            silent = [k for k in kept if not leftovers(f"got {k} here")]
            assert len(kept) <= 10 and len(silent) <= 3, (alphabet, size, kept)


@pytest.mark.parametrize("text", [
    "a" * 50_000, "aA1/" * 12_000, "password" * 5_000, "x=" * 20_000, "\\" * 50_000, '"' * 50_000, "password=[" * 3_000,
    "https://a:" * 5_000, "a b " * 12_000, "a: " * 15_000, "x.jpg " * 8_000])
def test_no_log_line_makes_it_slow(text):
    start = time.monotonic()
    Redactor().text(text)
    assert time.monotonic() - start < 5                           # all under 0.2 s on a laptop


def test_known_values_go_wherever_they_appear():
    url = "postgresql://u:@@@h/d".replace("@@", "p%40ssword9", 1)
    secrets = known_secrets({"GPU_SCHEDULER_TOKEN": "plain-words-only", "DATABASE_URL": url, "PGPASSWORD": "dev",
                             "TRIAGE_MODEL": "qwen35-9b"})
    # "dev" would blank half a log, and the model is no secret.
    assert secrets == ["plain-words-only", "p%40ssword9", "p@ssword9"]
    assert Redactor(secrets=secrets).text("got plain-words-only and p@ssword9") == f"got {GONE} and {GONE}"


def test_identifiers_keep_their_identity():
    r = Redactor(names=["example-lab.net", "alice"])
    first = r.text("192.168.0.38:9100 down; 10.1.2.3 up; mail Alice@example-lab.net; node alice-node1")
    assert first == "[ip-1]:9100 down; [ip-2] up; mail [email-1]; node [name-1]-node1"
    assert r.text("again 192.168.0.38, ALICE, api.example-lab.net") == "again [ip-1], [name-1], api.[name-2]"
    assert r.text("fe80::1ff:fe23:4567:890a and 00:1a:2b:3c:4d:5e") == "[ip-3] and [mac-1]"


@pytest.mark.parametrize("line, out", [
    ("08:51:39 INFO  : 9-Jane Doe/75307-DSCN9811.jpg: Copied (new)", "08:51:39 INFO  : [file-1].jpg: Copied (new)"),
    ("ERROR : a b/c d.HEIC: Failed to copy: denied", "ERROR : [file-1].HEIC: Failed to copy: denied"),
    ("No such file: '/data/Jane D/x.mp4'", "No such file: '[file-1].mp4'"),
    ("GET /img/logo.png 200", "GET [file-1].png 200"), ('{"file": "Jane/a [2019].pdf"}', '{"file": "[file-1].pdf"}')])
def test_photos_and_documents_lose_their_path(line, out):
    """A photo backup's log names people in its folders; no pattern for names would find them."""
    r = Redactor()
    assert r.text(line) == out and r.text(out) == out


@pytest.mark.parametrize("line", [
    "2026-11-01T10:00:00.123Z 12:30:45 exit code 137, restarts 4, 0.566 cores, v1.35.6, 5,102 MiB",
    "pod gyopart/ryans-29384756-abcde on k8s-worker2: OOMKilled (limit 512Mi)", "127.0.0.1:8080 and 0.0.0.0:80",
    "output_tokens: 200, max_tokens=1536", "password: null, token=, secret: <none>", "--token --next",
    "/var/lib/kubelet/pods/0b0f5b1c-4f0e-4c60-9a55-0d5f8b1f2f11/volumes",
    "GET https://x.io/inventory?make=AUDI&page=3 404", '{"name": "web", "value": "80"}',
    "FailedMount MountVolume.SetUp failed for volume pvc-0b0f5b1c", "secretKeyRef name=app",
    "image ghcr.io/x/gpu-scheduler:sha-b6bf4cadd855", "startedAt=2026-10-19T07:44:52Z finishedAt=2026-10-19T08:00:00Z",
    "The wedge signature: load_per_core above 2 with cpu_busy below 0.5", 'secret "postgres-auth" not found',
    "secretName: postgres-auth", "tokenizer: qwen", "pass: 12, fail: 0", "Deployment/iggy-df69bc5d7-sks8n",
    "condition PodReadyToStartContainers=False", "topic telemetry.raw.can",
    "KubeDaemonSetRolloutStuck NodeFilesystemAlmostOutOfSpace",
])
def test_what_triage_reads_stays(line):
    r = Redactor()
    assert r.text(line) == line and not r.counts


def test_numbers_are_the_same_in_every_process():
    """The real run repeats the dry run's text in a process of its own, where a set of strings has another order."""
    code = ("from incident_operator.redact import Redactor; names = {'daniel', 'megas4', 'abcdef', 'zzzzzz'};"
            "print(Redactor(names).text('zzzzzz daniel megas4 abcdef'))")
    out = {subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONHASHSEED": str(seed)},
                          capture_output=True, text=True, check=True).stdout for seed in range(6)}
    assert out == {"[name-4] [name-2] [name-3] [name-1]\n"}


def test_redacting_twice_changes_nothing():
    r = Redactor(names=["alice"])
    once = r.text(f"alice password={PASSWORD} --token abcdefgh1 http://u:{KEY}@10.0.0.9/ {KEY} Cookie: a=b")
    counts = r.counts.copy()
    assert r.text(once) == once and r.counts == counts


def test_messages_are_copied_and_the_originals_left_alone():
    original = [{"role": "user", "content": f"token={PASSWORD}"}, {"role": "assistant", "content": None}]
    out = Redactor().messages(original)
    assert out == [{"role": "user", "content": f"token={GONE}"}, {"role": "assistant", "content": ""}]
    assert original[0]["content"] == f"token={PASSWORD}"


def test_leftovers_point_at_what_the_patterns_let_through():
    text = Redactor().text("code Ab3dEf9hKl2M-x77 in gyopart/ryans-29384756-abcde, PodReadyToStartContainers=False"
                           " since 2026-12-08 07:12:22.586000+00:00 (memory=16157996Ki) NewReplicaSetAvailable")
    assert leftovers(text) == ["Ab3dEf9hKl2M-x77"]
