"""Taking secrets and private identifiers out of text before it goes to a hosted model (hosted.py, design §9.6).

Evidence is whatever a log, an event or a Job's status held, so it can carry a password, a token, a signed URL or a
home address. Two kinds of thing come out:
- **secrets**: replaced by `[redacted]`. Known values first (this process's own credentials), then what has a telling
  shape (private keys, JWTs, vendor tokens, URL logins), then the value of everything *named* like a credential, then
  long random strings.
- **identifiers**: e-mail, IP and MAC addresses, hex ids, the names of photos, videos and documents (a backup's log
  lists them, with people's names in the folders) and the names in HOSTED_REDACT. Each gets a numbered
  placeholder that stays the same for the Redactor's life (`[ip-2]` is always the same machine), because triage needs
  to see that two lines are about one thing.

Named values are found in two steps, not by one pattern: `secret_name()` decides from the words of a name, and
`_value()` then reads the whole value, whichever way it is written (quoted, escaped, a list, a YAML block, cut off
before its end). Guessing both at once is how half a password stays behind.

It errs towards taking out too much: a lost word costs an answer some quality, a missed secret can't be called back.
Patterns can't know every secret, so `leftovers()` lists what still looks random, for the person reading a dry run.
"""
from __future__ import annotations

import ipaddress
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from urllib.parse import unquote

GONE = "[redacted]"

# -- names ------------------------------------------------------------------------------------------------------------

# Looked for in a name with its case and separators taken out: DB_PASSWORD, clientSecret, X-Api-Key, PGPASSWORD.
_STEM = re.compile(r"password|passwd|passphrase|secret|token(?!iz)|credential|signature|session(?:id|key)"
                   r"|(?:api|access|private|auth|encryption|signing|master|hmac|ssh|license|client|shared|account|fernet"
                   r"|deploy|webhook)key")
_WORD = {"pass", "pwd", "pw", "jwt", "otp", "sig"}            # too short to look for inside other words
_HEADER = {"authorization", "cookie"}                         # the value is the rest of the line
# A name that ends in one of these is about a credential and doesn't hold it: secretName, token_count, password_file.
_ABOUT = {"name", "names", "file", "files", "path", "dir", "count", "counts", "type", "kind", "ref", "refs", "ttl",
          "expires", "expiry", "expiration", "expired", "seconds", "minutes", "length", "limit", "limits", "usage",
          "used", "status", "found", "missing", "mount", "mounts", "namespace", "provider", "policy", "store", "format",
          "version", "url", "uri", "endpoint", "host", "issuer", "algorithm", "method", "mode", "enabled", "required",
          "valid"}


def _words(name: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]


def secret_name(name: str) -> bool:
    """Whether something called this holds a credential."""
    words = _words(name)
    if not words or words[-1] in _ABOUT:
        return False
    return words == ["auth"] or words[-1] in _HEADER or bool(_WORD & set(words) or _STEM.search("".join(words)))


# -- values -----------------------------------------------------------------------------------------------------------

_Q = r"\\*[\"']"                                              # a quote, escaped as often as the nesting needs
_IS = r"(?:=>|[:=]=?|%(?:25)*3D)"
# Where a named value starts, in every form that puts a name next to a value:
_KEY = re.compile(rf"""(?<![\w.-])(?:
    (?:name|key){_Q}?[ \t]*[:=][ \t]*{_Q}?(?P<env>[\w.-]+){_Q}?,?\s*         # a container's env, as JSON or YAML:
        {_Q}?value{_Q}?[ \t]*[:=][ \t]*                                      # {{"name": "DB_PASSWORD", "value": "…"}}
  | (?P<flag>--?[a-z][\w-]*)(?:[ \t]+|{_Q}?[ \t]*\n[ \t]*-[ \t]+)(?![-\s])   # --token x, also as two YAML list items
  | (?P<name>[\w.-]+)(?:{_Q}?\]?[ \t]*{_IS}[ \t]*                            # name=x, "name": "x", name%3Dx
        |{_Q}[ \t]*,\s*(?=[bu]?{_Q}))                                        # ["--token", "x"], (b'x-api-key', b'x')
  | (?P<sql>password|identified[ ]by)[ \t]+(?={_Q})                          # ALTER USER u PASSWORD 'x'
)""", re.X | re.I)
_OPEN = re.compile(r"(?:[A-Za-z_]\w{0,20}\()?[bur]?(\\*)([\"'])", re.I)      # "x", b'x', \"x\", SecretStr('x')
_BLOCK = re.compile(r"[|>][+-]?\d?[ \t]*\n")                                 # YAML's multi-line strings
_NEXT = rf"\s*{_Q}?[\w.%-]+{_Q}?\s*{_IS}"                                    # another name=value after this one
_INLINE = re.compile(rf"(?:(?![&,;]{_NEXT})(?!%(?:25)*26)[^\s\"'])+", re.I)
_TO_NEXT = re.compile(r"(?:(?![ \t]+[\w.-]+(?:=|:[ \t]))[^\n])+")
_LINE_START = re.compile(r"[\s>#*-]*(?:export[ \t]+)?\Z")
_CLOSERS = {"[": "]", "(": ")", "{": "}"}
_NOT_A_VALUE = re.compile(r"(?:null|none|nil|true|false|<\w+>|[*x.]+|\[redacted\])?", re.I)


def _closing_quote(s: str, start: int, end: int, depth: int, quote: str) -> int:
    """Where a quoted value ends; `end` if it was cut off before its closing quote. A quote escaped more often than
    the opening one, or with a letter right behind it, belongs to the value."""
    for m in re.compile(rf"(\\*){quote}").finditer(s, start, end):
        after = s[m.end():m.end() + 1]
        if len(m.group(1)) <= depth and not (after.isalnum() or after == quote):
            return m.start()
    return end


def _closing_bracket(s: str, start: int, end: int) -> int:
    """The end of a list or object that opens at `start`, past its closing bracket; `end` if that is missing."""
    open_, pos = [_CLOSERS[s[start]]], start + 1
    while pos < end:
        quoted = _OPEN.match(s, pos, end)
        if quoted:
            pos = _closing_quote(s, quoted.end(), end, len(quoted[1]), quoted[2]) + len(quoted[1]) + 1
            continue
        if s[pos] in _CLOSERS:
            open_.append(_CLOSERS[s[pos]])
        elif s[pos] == open_[-1]:
            open_.pop()
            if not open_:
                return pos + 1
        pos += 1
    return end


def _value(s: str, at: int, name_at: int, header: bool) -> tuple[int, int]:
    """Start and end of the value written at `at`, quotes left out, for the name written at `name_at`."""
    newline = s.find("\n", at)
    end = len(s) if newline < 0 else newline
    line = s[s.rfind("\n", 0, name_at) + 1:name_at]
    if quoted := _OPEN.match(s, at, end):
        return quoted.end(), _closing_quote(s, quoted.end(), end, len(quoted[1]), quoted[2])
    if block := _BLOCK.match(s, at):
        indent, start, stop = len(line) - len(line.lstrip(" ")), block.end(), block.end()
        for row in s[start:].splitlines(keepends=True):
            if row.strip() and len(row) - len(row.lstrip(" ")) <= indent:
                break
            stop += len(row)
        text = s[start:stop]
        return start + len(text) - len(text.lstrip()), start + len(text.rstrip())
    if s.startswith(GONE, at) and not re.match(r"[^\s,;&%)\]}>\"'\\]", s[at + len(GONE):end]):
        return at, at + len(GONE)                                 # taken out already, with nothing stuck to it
    if at < end and s[at] in _CLOSERS and not s.startswith(GONE, at):
        return at, _closing_bracket(s, at, end)
    if header:
        return at, end
    m = (_TO_NEXT if _LINE_START.match(line) else _INLINE).match(s, at, end)
    return at, at + len(m[0].rstrip().rstrip(",;)]}") if m else "")


# -- shapes -----------------------------------------------------------------------------------------------------------

_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
                          r"|(?<![A-Za-z0-9+/=])(?:[A-Za-z0-9+/=]{16,}(?:\\n|\s)+)+-----END [A-Z ]*PRIVATE KEY-----",
                          re.S)
_JWT = re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}(?:\.[\w-]*)?")
_VENDOR = re.compile(r"\b(?:gh[oprsu]_|github_pat_|glpat-|sk-|[rs]k_(?:live|test)_|whsec_|xox[abeoprs]-|AKIA|ASIA|AIza"
                     r"|hf_|npm_|pypi-|dckr_pat_)[\w-]{10,}")
# Up to the last @: a password may hold "/" and "@" itself. Without a ":" before the first "/" it is only a user or a
# token, and a later @ belongs to the path.
_URL_LOGIN = re.compile(r"(\b[a-z][a-z0-9+.-]*://)(?:[^\s/?#@:\"'<>]{0,200}:[^\s\"'<>]{0,1000}|[^\s/?#@\"'<>]{1,1000})@",
                        re.I)
_SCHEME = re.compile(r"(\b(?:bearer\s+(?=\S*\d)|basic\s+(?=\S*(?:\d|=|(?-i:[a-z][A-Z])))))[\w.~+/=-]{8,}", re.I)
# A log's tail starts mid-line, and a secret there has lost its name; a token right before a cut has lost its end.
_CUT_LINE = re.compile(r"^…[^\s(][^\n]*", re.M)
_CUT_TOKEN = re.compile(r"(?<![\w+/=~.-])(?=[\w+/=~.-]*\d)[\w+/=~.-]{6,}…")
_FILE_END = re.compile(r"\.(?:jpe?g|png|heic|gif|webp|tiff?|raw(?!\.\w)|dng|nef|cr2|mp4|mov|avi|mkv|m4v|mp3|m4a|wav"
                       r"|flac|pdf|docx?|xlsx?|pptx?|odt|ods)\b", re.I)
_FILE_START = re.compile(r".*(?:[\n\"'=]|:\s+|\s(?=/|\w+://))", re.S)   # a path may hold spaces, so not any space
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:.])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])", re.I)
_MAC = re.compile(r"\b[0-9a-f]{2}(?::[0-9a-f]{2}){5}\b", re.I)
_HEX = re.compile(r"(?<![A-Za-z0-9])(?:0x)?[0-9a-f]{32,}(?![A-Za-z0-9])", re.I)
_LONG = re.compile(r"[A-Za-z0-9+/_=-]{20,}")

_WORDLIKE = re.compile(r"[A-Z]?[a-z]{3,}|[A-Z]{3,}|\d{4,}")
# No secret, though it may look like one: a quantity, a time, a UUID, a Kubernetes object (also as Kind/name or
# label=name), a CamelCase name or condition.
_ORDINARY = re.compile(r"(?:[\w.-]*=)?\d[\d.]*[A-Za-z]{0,3}|(?:[\w.-]*=|\d{1,2}m)?\d{4}-\d\d-\d\dT[\d.]*Z?"
                       r"|(?:[\w.-]*[-_/=])?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                       r"|(?:[A-Za-z_]{2,30}[/=])?[a-z0-9.]{1,14}(?:[-/_][a-z0-9.]{1,14})+"
                       r"|(?:[a-z_]+=)?(?:[A-Z]{1,5}[a-z]{2,}|No|To|Of|In|Is)+(?:=[A-Z][a-z]+)?")
_LEFTOVER = re.compile(r"[\w+/=~.-]{12,}")


def _oddness(token: str) -> float:
    """How much of a token is left once whatever could be a word or a number is gone: near 0 for names and paths,
    about a half for a key."""
    size = sum(c.isalnum() for c in token)
    return sum(c.isalnum() for c in _WORDLIKE.sub("", token)) / size if size else 0.0


def _has(token: str) -> tuple[bool, bool, bool]:
    """Lower case, upper case, digits."""
    return any(map(str.islower, token)), any(map(str.isupper, token)), any(map(str.isdigit, token))


def _runs(token: str) -> list[str]:
    return re.split(r"[^A-Za-z0-9]+", token)


def _random(token: str) -> bool:
    """A key, and not a name, a path or a date."""
    for run in _runs(token):
        if len(run) >= 16 and all(_has(run)):
            return True
        if len(run) >= 20 and len(re.findall(r"\d(?=[A-Za-z])|[A-Za-z](?=\d)", run)) >= 3:
            return True
    lower, upper, digit = _has(token)
    return (lower and upper and sum(map(str.isalnum, token)) >= (16 if digit else 20) and _oddness(token) >= 0.3
            and not _ORDINARY.fullmatch(token))


def _longest_first(values: Iterable[str]) -> list[str]:
    """So that one inside another doesn't break it up. Equal lengths go by alphabet: a set's own order changes from one
    process to the next, and with it the placeholders' numbers, which a reviewed run has to repeat."""
    return sorted({v for v in values if v}, key=lambda v: (-len(v), v))


def known_secrets(environ: Mapping[str, str]) -> list[str]:
    """This process's own credentials, which evidence could quote back: every variable named like one, and the
    passwords inside URLs, as written and decoded. Short values are left out: blanking every "dev" in a log would only
    damage it."""
    found = []
    for name, value in environ.items():
        if secret_name(name):
            found.append(value)
        for m in _URL_LOGIN.finditer(value):
            password = m[0][len(m[1]):-1].partition(":")[2]
            found += [password, unquote(password)]
    return _longest_first(v for v in found if len(v) >= 8)


class Redactor:
    """One per incident: a placeholder means the same thing in every prompt about it. `counts` is what was taken out."""

    def __init__(self, names: Iterable[str] = (), secrets: Iterable[str] = ()):
        self.names, self.secrets = _longest_first(names), _longest_first(secrets)
        self.counts: Counter[str] = Counter()
        self._seen: dict[tuple[str, str], str] = {}

    def _number(self, kind: str, value: str) -> str:
        self.counts[kind] += 1
        key = (kind, value.lower())
        if key not in self._seen:
            self._seen[key] = f"[{kind}-{sum(k == kind for k, _ in self._seen) + 1}]"
        return self._seen[key]

    def _gone(self, m: re.Match[str]) -> str:
        """Replace a match by [redacted], keeping its first group if the pattern has one."""
        out = (m[1] if m.re.groups else "") + GONE + ("@" if m.re is _URL_LOGIN else "")
        self.counts["secret"] += m[0] != out                      # not one already taken out
        return out

    def _named(self, s: str) -> str:
        """Take out the value of everything named like a credential."""
        out, done, pos = [], 0, 0
        while m := _KEY.search(s, pos):
            pos = m.end()
            name = m["env"] or m["flag"] or m["name"] or "password"
            if not secret_name(name):
                continue
            words = _words(name)
            start, end = _value(s, m.end(), m.start(), header=words[-1] in _HEADER)
            value = s[start:end].strip()
            if _NOT_A_VALUE.fullmatch(value) or value in ("[]", "{}", "()"):
                continue
            if re.fullmatch(r"[\d.,_]{1,9}", value) and ("token" in name.lower() or words == ["pass"]):
                continue                                          # max_tokens=1536, "pass: 12, fail: 0"
            if words == ["signature"] and start == m.end() and m[0].rstrip().endswith("signature:"):
                continue                                          # "The wedge signature: load above 2": prose
            self.counts["secret"] += 1
            out += [s[done:start], GONE]
            done = pos = end
        return "".join([*out, s[done:]])

    def _ip(self, m: re.Match[str]) -> str:
        try:
            ip = ipaddress.ip_address(m[0])
        except ValueError:                                        # a time, a version, a port range
            return m[0]
        return m[0] if ip.is_loopback or ip.is_unspecified else self._number("ip", str(ip))

    def _files(self, s: str) -> str:
        """Replace the whole path before each photo's, video's or document's ending, which stays."""
        out, done, last = [], 0, 0
        for m in _FILE_END.finditer(s):
            at, last = max(last, m.start() - 300), m.end()
            before = _FILE_START.match(s, at, m.start())
            start = before.end() if before else at
            path = s[start:m.start()]
            if path.strip() and not re.search(r"\[file-\d+\]$", path):
                out += [s[done:start], self._number("file", path)]
                done = m.start()
        return "".join([*out, s[done:]])

    def _long(self, m: re.Match[str]) -> str:
        if not _random(m[0]):
            return m[0]
        self.counts["secret"] += 1
        return GONE

    def _cut(self, m: re.Match[str]) -> str:
        self.counts["cut end"] += 1
        return "…"

    def text(self, s: str) -> str:
        for value in self.secrets:
            if value in s:
                self.counts["secret"] += s.count(value)
                s = s.replace(value, GONE)
        for pattern in (_CUT_LINE, _CUT_TOKEN):
            s = pattern.sub(self._cut, s)
        for pattern in (_PRIVATE_KEY, _JWT, _VENDOR, _URL_LOGIN):
            s = pattern.sub(self._gone, s)
        s = self._files(_SCHEME.sub(self._gone, self._named(s)))
        steps: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = [
            (_EMAIL, lambda m: self._number("email", m[0])), (_MAC, lambda m: self._number("mac", m[0])),
            (_IPV4, self._ip), (_IPV6, self._ip), (_HEX, lambda m: self._number("hex", m[0])), (_LONG, self._long)]
        for pattern, sub in steps:
            s = pattern.sub(sub, s)
        for name in self.names:
            s = re.sub(re.escape(name), lambda m: self._number("name", m[0]), s, flags=re.I)
        return s

    def messages(self, messages: list[dict]) -> list[dict]:
        return [{**m, "content": self.text(m.get("content") or "")} for m in messages]


def _suspect(token: str) -> bool:
    lower, upper, digit = _has(token)
    if _ORDINARY.fullmatch(token) or not (lower and upper or digit and (lower or upper)):
        return False
    if any(len(run) >= 16 and _has(run)[2] and not run.isdigit() for run in _runs(token)):
        return True
    return _oddness(token) >= (0.3 if digit else 0.15) and (digit or len(token) >= 20)


def leftovers(redacted: str, limit: int = 20) -> list[str]:
    """What still looks random after redaction, most suspicious (longest) first: for a person to read, not a gate. It
    asks for less than `_random` does, so what was nearly taken out is listed here."""
    return sorted(filter(_suspect, set(_LEFTOVER.findall(redacted))), key=len, reverse=True)[:limit]
