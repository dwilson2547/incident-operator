"""Taking secrets and private identifiers out of text before it goes to a hosted model (hosted.py, design §9.6).

Evidence is whatever a log, an event or a Job's status held, so it can carry a password, a token, a signed URL or a
home address. Two kinds of thing come out:
- **secrets**: replaced by `[redacted]`. Known values first (this process's own credentials), then by shape: private
  keys, JWTs, vendor tokens, credentials in URLs and headers, `password=…`-style pairs, long random strings.
- **identifiers**: e-mail, IP and MAC addresses, hex ids and the names in HOSTED_REDACT. Each gets a numbered
  placeholder that stays the same for the whole run (`[ip-2]` is always the same machine), because triage needs to see
  that two lines are about one thing.

It errs towards taking out too much: a lost word costs an answer some quality, a missed secret can't be called back.
Patterns can't know every secret, so `leftovers()` lists what still looks random, for the person reading a dry run.
"""
from __future__ import annotations

import ipaddress
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from urllib.parse import unquote, urlsplit

GONE = "[redacted]"

_NAME = (r"(?:pass(?:word|wd|phrase)|pwd|secret|token|api[_-]?key|access[_-]?key(?:[_-]?id)?|secret[_-]?key"
         r"|private[_-]?key|auth[_-]?key|credentials?|signature|session[_-]?id)")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_JWT = re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}(?:\.[\w-]*)?")
_VENDOR = re.compile(r"\b(?:gh[oprsu]_|github_pat_|glpat-|sk-|xox[abeoprs]-|AKIA|ASIA|AIza|hf_|npm_|pypi-|dckr_pat_)"
                     r"[\w-]{10,}")
_URL_LOGIN = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/?#@\"'<>]+@", re.I)
_AUTH_HEADER = re.compile(r"(\b(?:proxy-)?authorization\\?[\"']?\s*[:=]\s*\\?[\"']?)[^\"'\\\r\n]+", re.I)
_BEARER = re.compile(r"(\bbearer\s+)(?=\S*\d)[\w.~+/=-]{8,}", re.I)
_COOKIE = re.compile(r"(\b(?:set-)?cookie\\?[\"']?\s*[:=]\s*)[^\r\n]+", re.I)
# name=value, name: value, "name": "value" (also with escaped quotes, as JSON inside a JSON log line) and name%3Dvalue.
_PAIR = re.compile(rf"([\w.-]*{_NAME}\\?[\"']?\s*(?:=|:|%3D)\s*)(?:(\\?[\"'])(.*?)\2|([^\s,;&\"'}}\])]+))", re.I)
# A container's env as Kubernetes writes it, the value apart from the name: {"name": "DB_PASSWORD", "value": "…"}, and
# the same in YAML.
_ENV = re.compile(rf"(\bname\\?[\"']?\s*[:=]\s*\\?[\"']?[\w.-]*{_NAME}[\w.-]*\\?[\"']?,?\s*"
                  r"\\?[\"']?value\\?[\"']?\s*[:=]\s*)"
                  r"(?:(\\?[\"'])(.*?)\2|([^\s,;&\"'}\])]+))", re.I)
_FLAG = re.compile(rf"(--?[\w-]*{_NAME}\s+)(?!-)(\S+)", re.I)
_NOT_A_VALUE = {"", "null", "none", "nil", "true", "false", "<nil>", "<none>", "<unset>", GONE, "[redacted"}
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:.])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])", re.I)
_MAC = re.compile(r"\b[0-9a-f]{2}(?::[0-9a-f]{2}){5}\b", re.I)
_HEX = re.compile(r"(?<![\w-])(?:0x)?[0-9a-f]{32,}(?![\w-])", re.I)
_LONG = re.compile(r"[A-Za-z0-9+/_=-]{20,}")
_LEFTOVER = re.compile(r"[\w+/=~.-]{16,}")


def _mixed(run: str) -> bool:
    return (any(c.islower() for c in run) and any(c.isupper() for c in run) and any(c.isdigit() for c in run))


def _random_looking(s: str, run_length: int) -> bool:
    """An unbroken run of letters and digits with upper case, lower case and digits in it: a key, not a name or path."""
    return any(len(run) >= run_length and _mixed(run) for run in re.split(r"[^A-Za-z0-9]+", s))


def known_secrets(environ: Mapping[str, str]) -> list[str]:
    """This process's own credentials, which evidence could quote back: every variable named like one, and the
    passwords inside URLs. Short values are left out: blanking every "dev" in a log would only damage it."""
    found = []
    for name, value in environ.items():
        if re.search(_NAME, name, re.I):
            found.append(value)
        if "://" in value:
            try:
                found.append(unquote(urlsplit(value).password or ""))
            except ValueError:                                    # not a URL after all
                continue
    return sorted({v for v in found if len(v) >= 8}, key=len, reverse=True)


class Redactor:
    """One per run, so placeholders mean the same thing in every prompt of it. `counts` is what was taken out."""

    def __init__(self, names: Iterable[str] = (), secrets: Iterable[str] = ()):
        self.names = sorted({n for n in names if n}, key=len, reverse=True)
        self.secrets = [s for s in secrets if s]
        self.counts: Counter[str] = Counter()
        self._seen: dict[tuple[str, str], str] = {}

    def _number(self, kind: str, value: str) -> str:
        self.counts[kind] += 1
        key = (kind, value.lower())
        if key not in self._seen:
            self._seen[key] = f"[{kind}-{sum(k == kind for k, _ in self._seen) + 1}]"
        return self._seen[key]

    def _secret(self, pattern: re.Pattern[str], text: str, keep: bool = False) -> str:
        def sub(m: re.Match[str]) -> str:
            kept = m.group(1) if keep else ""
            if m.group(0) != kept + GONE:                         # not already taken out
                self.counts["secret"] += 1
            return kept + GONE
        return pattern.sub(sub, text)

    def _pair(self, m: re.Match[str]) -> str:
        quote, value = m.group(2) or "", m.group(3) if m.group(2) else m.group(4)
        if value.lower() in _NOT_A_VALUE or value.startswith(GONE):
            return m.group(0)
        self.counts["secret"] += 1
        return f"{m.group(1)}{quote}{GONE}{quote}"

    def _flag(self, m: re.Match[str]) -> str:
        if m.group(2).startswith(GONE):
            return m.group(0)
        self.counts["secret"] += 1
        return m.group(1) + GONE

    def _ip(self, m: re.Match[str]) -> str:
        try:
            ip = ipaddress.ip_address(m.group(0))
        except ValueError:                                        # a time, a version, a port range
            return m.group(0)
        return m.group(0) if ip.is_loopback or ip.is_unspecified else self._number("ip", str(ip))

    def _hex(self, m: re.Match[str]) -> str:
        return self._number("hex", m.group(0))

    def _long(self, m: re.Match[str]) -> str:
        if not _random_looking(m.group(0), 16):
            return m.group(0)
        self.counts["secret"] += 1
        return GONE

    def text(self, s: str) -> str:
        for value in self.secrets:
            if value in s:
                self.counts["secret"] += s.count(value)
                s = s.replace(value, GONE)
        for pattern in (_PRIVATE_KEY, _JWT, _VENDOR):
            s = self._secret(pattern, s)
        for pattern in (_AUTH_HEADER, _BEARER, _COOKIE):
            s = self._secret(pattern, s, keep=True)
        s = _URL_LOGIN.sub(self._url_login, s)
        steps: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = [
            (_ENV, self._pair), (_PAIR, self._pair), (_FLAG, self._flag),
            (_EMAIL, lambda m: self._number("email", m.group(0))),
            (_MAC, lambda m: self._number("mac", m.group(0))),
            (_IPV4, self._ip), (_IPV6, self._ip), (_HEX, self._hex), (_LONG, self._long)]
        for pattern, sub in steps:
            s = pattern.sub(sub, s)
        for name in self.names:
            s = re.sub(re.escape(name), lambda m: self._number("name", m.group(0)), s, flags=re.I)
        return s

    def _url_login(self, m: re.Match[str]) -> str:
        out = f"{m.group(1)}{GONE}@"
        self.counts["secret"] += m.group(0) != out
        return out

    def messages(self, messages: list[dict]) -> list[dict]:
        return [{**m, "content": self.text(m.get("content") or "")} for m in messages]


def leftovers(redacted: str, limit: int = 20) -> list[str]:
    """What still looks random after redaction, most suspicious (longest) first: for a person to read, not a gate."""
    found = {t for t in _LEFTOVER.findall(redacted) if _random_looking(t, 10)}
    return sorted(found, key=len, reverse=True)[:limit]
