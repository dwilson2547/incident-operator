"""What must not leave the house, in the forms logs and Kubernetes objects carry it, and what triage needs kept."""
import pytest

from incident_operator.redact import GONE, Redactor, known_secrets, leftovers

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
])
def test_credentials_go_in_every_form(line):
    out = Redactor().text(line.replace("@@", PASSWORD))
    assert PASSWORD not in out and GONE in out


@pytest.mark.parametrize("secret", [
    "ghp_" + KEY, "github_pat_" + KEY, "sk-or-v1-" + "0a1b2c3d4e" * 4, "hf_" + KEY, "AKIA" + "ABCDEFGHIJKLMNOP", JWT,
    KEY])
def test_bare_tokens_go_without_a_name_in_front(secret):
    assert secret not in Redactor().text(f"upstream said no to {secret} (403)")


def test_private_keys_go_whole_even_when_the_log_was_cut_before_the_end():
    body = "\nMIIEowIBAAKCAQEA\nabc/def+ghi\n"
    whole = f"key:\n{PEM}{body}{PEM.replace('BEGIN', 'END')}\nnext line"
    assert Redactor().text(whole).endswith("\nnext line") and "MIIE" not in Redactor().text(whole)
    assert "MIIE" not in Redactor().text(PEM + body)


def test_known_values_go_wherever_they_appear():
    url = "postgresql://u:@@@h/d".replace("@@", "p%40ssword9", 1)
    secrets = known_secrets({"GPU_SCHEDULER_TOKEN": "plain-words-only", "DATABASE_URL": url, "PGPASSWORD": "dev",
                             "TRIAGE_MODEL": "qwen35-9b"})
    assert secrets == ["plain-words-only", "p@ssword9"]           # "dev" would blank half a log; the model is no secret
    assert Redactor(secrets=secrets).text("got plain-words-only and p@ssword9") == f"got {GONE} and {GONE}"


def test_identifiers_keep_their_identity():
    r = Redactor(names=["example-lab.net", "alice"])
    first = r.text("192.168.0.38:9100 down; 10.1.2.3 up; mail Alice@example-lab.net; node alice-node1")
    assert first == "[ip-1]:9100 down; [ip-2] up; mail [email-1]; node [name-1]-node1"
    assert r.text("again 192.168.0.38, ALICE, api.example-lab.net") == "again [ip-1], [name-1], api.[name-2]"
    assert r.text("fe80::1ff:fe23:4567:890a and 00:1a:2b:3c:4d:5e") == "[ip-3] and [mac-1]"


@pytest.mark.parametrize("line", [
    "2026-11-01T10:00:00.123Z 12:30:45 exit code 137, restarts 4, 0.566 cores, v1.35.6, 5,102 MiB",
    "pod gyopart/ryans-29384756-abcde on k8s-worker2: OOMKilled (limit 512Mi)", "127.0.0.1:8080 and 0.0.0.0:80",
    "output_tokens: 200, max_tokens=1536", "password: null, token=, secret: <none>", "--token --next",
    "/var/lib/kubelet/pods/0b0f5b1c-4f0e-4c60-9a55-0d5f8b1f2f11/volumes",
    "GET https://x.io/inventory?make=AUDI&page=3 404", '{"name": "web", "value": "80"}',
    "FailedMount MountVolume.SetUp failed for volume pvc-0b0f5b1c", "secretKeyRef name=app",
    "image ghcr.io/x/gpu-scheduler:sha-b6bf4cadd855",
])
def test_what_triage_reads_stays(line):
    r = Redactor()
    assert r.text(line) == line and not r.counts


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
    text = Redactor().text("code Ab3dEf9hKl2M-x77 in gyopart/ryans-29384756-abcde")
    assert leftovers(text) == ["Ab3dEf9hKl2M-x77"]
