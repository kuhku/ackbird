"""ackbird configuration: a small, documented TOML subset (docs/config.md).

No tomllib (3.11+) and no third-party parser: Python 3.9 has neither, and the
accepted subset is deliberately tiny, so a strict hand-written reader is
easier to audit than a general one.

Accepted:
  - blank lines and comments (# to end of line, outside strings)
  - table headers  [wake]  and  [machine.<label>]   (bare keys, dot-separated)
  - key = value     with a bare key  [A-Za-z0-9_-]+
  - values: basic strings "..." (escapes \\" \\\\ \\uXXXX), literal strings
            '...', decimal integers, true / false
  - no control characters (U+0000-U+001F, U+007F) in any string, raw or
    escaped; the file itself is at most MAX_CONFIG_BYTES
Rejected with a line number: everything else (arrays, inline tables,
multi-line strings, floats, dates, dotted keys, duplicate keys or tables).

Path: $ACKBIRD_CONFIG, else ~/.config/ackbird/config.toml.
"""
import os
import re

from ackbird.envelope import MACHINE_RE

BARE_KEY = r"[A-Za-z0-9_-]+"
KEY_RE = re.compile(r"^(" + BARE_KEY + r")[ \t]*=[ \t]*(.*)$")
TABLE_RE = re.compile(r"^\[[ \t]*(" + BARE_KEY + r"(?:\." + BARE_KEY + r")*)[ \t]*\][ \t]*(#.*)?$")
INT_RE = re.compile(r"^[+-]?(0|[1-9][0-9]*)$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

BOUNDARIES = ("enforced", "none-TRIAL")
ADAPTERS = ("jsonl", "exec", "webhook", "decision")

# key: (type, required, default)
MACHINE_KEYS = {
    "ssh_alias": (str, True, None),
    "boundary": (str, True, None),
    "ssh_config": (str, False, None),
    "ssh_command": (str, False, "ssh"),
    "health_incident_s": (int, False, 300),
    "wait_timeout_s": (int, False, 25),
    "ssh_cap_s": (int, False, 40),
    "ack_trial": (bool, False, False),
    "admin_alias": (str, False, None),
    "platform": (str, False, "linux"),
    "profile_name": (str, False, "ackbird-wait"),
    "report_fetch": (str, False, None),
}
SECONDARY_KEYS = {
    "list_command": (str, True, None),
    "timeout_s": (int, False, 30),
}
WAKE_KEYS = {
    "adapter": (str, True, None),
    "timeout_s": (int, False, 10),
    "path": (str, False, None),
    "command": (str, False, None),
    "url": (str, False, None),
    "secret_file": (str, False, None),
}


class ConfigError(ValueError):
    pass


def default_path():
    p = os.environ.get("ACKBIRD_CONFIG")
    if p:
        return os.path.abspath(os.path.expanduser(p))
    return os.path.join(os.path.expanduser("~"), ".config", "ackbird", "config.toml")


# ---- reader ---------------------------------------------------------------------

_ESCAPES = {'"': '"', "\\": "\\"}
MAX_CONFIG_BYTES = 256 * 1024


def _is_control(c):
    return ord(c) < 0x20 or ord(c) == 0x7F


def _basic_string(s, lineno):
    """s starts after the opening quote. Returns (value, rest)."""
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == '"':
            return "".join(out), s[i + 1:]
        if c == "\\":
            if i + 1 >= len(s):
                break
            e = s[i + 1]
            if e in _ESCAPES:
                out.append(_ESCAPES[e])
                i += 2
                continue
            if e == "u" and re.match(r"^[0-9A-Fa-f]{4}$", s[i + 2:i + 6] or ""):
                cp = int(s[i + 2:i + 6], 16)
                if 0xD800 <= cp <= 0xDFFF:
                    raise ConfigError("line %d: surrogate escape not allowed" % lineno)
                if _is_control(chr(cp)):
                    raise ConfigError("line %d: control character escape not allowed" % lineno)
                out.append(chr(cp))
                i += 6
                continue
            raise ConfigError("line %d: unsupported escape \\%s" % (lineno, e))
        if _is_control(c):
            raise ConfigError("line %d: control character in string" % lineno)
        out.append(c)
        i += 1
    raise ConfigError("line %d: unterminated string" % lineno)


def _value(raw, lineno):
    raw = raw.strip()
    if raw.startswith('"""') or raw.startswith("'''"):
        raise ConfigError("line %d: multi-line strings are not supported" % lineno)
    if raw.startswith('"'):
        v, rest = _basic_string(raw[1:], lineno)
    elif raw.startswith("'"):
        end = raw.find("'", 1)
        if end < 0:
            raise ConfigError("line %d: unterminated string" % lineno)
        v, rest = raw[1:end], raw[end + 1:]
        if any(_is_control(c) for c in v):
            raise ConfigError("line %d: control character in string" % lineno)
    else:
        m = re.match(r"^([^\s#]+)(.*)$", raw)
        if not m:
            raise ConfigError("line %d: missing value" % lineno)
        tok, rest = m.group(1), m.group(2)
        if tok in ("true", "false"):
            v = tok == "true"
        elif INT_RE.match(tok):
            v = int(tok)
        elif tok.startswith("[") or tok.startswith("{"):
            raise ConfigError("line %d: arrays and inline tables are not supported" % lineno)
        else:
            raise ConfigError("line %d: unsupported value %r (strings, integers and booleans only)"
                              % (lineno, tok))
    rest = rest.strip()
    if rest and not rest.startswith("#"):
        raise ConfigError("line %d: unexpected text after value: %r" % (lineno, rest))
    return v


def parse(text):
    """Parse the subset into {table_name: {key: value}}; top-level keys go to ""."""
    tables = {"": {}}
    cur = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("["):
            if s.startswith("[["):
                raise ConfigError("line %d: arrays of tables are not supported" % lineno)
            m = TABLE_RE.match(s)
            if not m:
                raise ConfigError("line %d: invalid table header" % lineno)
            cur = m.group(1)
            if cur in tables:
                raise ConfigError("line %d: duplicate table [%s]" % (lineno, cur))
            tables[cur] = {}
            continue
        m = KEY_RE.match(s)
        if not m:
            raise ConfigError("line %d: expected key = value" % lineno)
        key = m.group(1)
        if key in tables[cur]:
            raise ConfigError("line %d: duplicate key %r" % (lineno, key))
        tables[cur][key] = _value(m.group(2), lineno)
    return tables


# ---- schema -----------------------------------------------------------------------

def _apply(spec, raw, where):
    out = {}
    for k, v in raw.items():
        if k not in spec:
            raise ConfigError("%s: unknown key %r" % (where, k))
        typ = spec[k][0]
        if typ is int and (not isinstance(v, int) or isinstance(v, bool)):
            raise ConfigError("%s: %s must be an integer" % (where, k))
        if typ is str and not isinstance(v, str):
            raise ConfigError("%s: %s must be a string" % (where, k))
        if typ is bool and not isinstance(v, bool):
            raise ConfigError("%s: %s must be true or false" % (where, k))
        out[k] = v
    for k, (typ, required, default) in spec.items():
        if k not in out:
            if required:
                raise ConfigError("%s: %s is required" % (where, k))
            out[k] = default
    return out


def _check_machine(label, m):
    where = "[machine.%s]" % label
    for k in ("ssh_alias", "admin_alias"):
        if m[k] is not None and not ALIAS_RE.match(m[k]):
            raise ConfigError("%s: %s must match %s" % (where, k, ALIAS_RE.pattern))
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,40}\Z", m["profile_name"]):
        raise ConfigError("%s: profile_name must match ^[a-z0-9][a-z0-9-]*$" % where)
    if m["platform"] not in ("linux", "macos"):
        raise ConfigError("%s: platform must be linux|macos" % where)
    if m["boundary"] not in BOUNDARIES:
        raise ConfigError("%s: boundary must be one of %s" % (where, "|".join(BOUNDARIES)))
    for k in ("ssh_command", "report_fetch"):
        if k == "report_fetch" and m[k] is None:
            continue
        if not single_token(m[k]):
            raise ConfigError("%s: %s must be a single program path (no arguments, no whitespace)"
                              % (where, k))
    if not 1 <= m["wait_timeout_s"] <= 60:
        raise ConfigError("%s: wait_timeout_s must be in [1, 60]" % where)
    if not m["wait_timeout_s"] < m["ssh_cap_s"] <= 600:
        raise ConfigError("%s: ssh_cap_s must be > wait_timeout_s and <= 600" % where)
    if not 1 <= m["health_incident_s"] <= 86400:
        raise ConfigError("%s: health_incident_s must be in [1, 86400]" % where)
    m["label"] = label
    return m


def single_token(v):
    return bool(v) and not re.search(r"\s", v) and not v.startswith("-")


def _check_secondary(sec):
    if not single_token(sec["list_command"]):
        raise ConfigError("[secondary]: list_command must be a single program path "
                          "(no arguments, no whitespace)")
    if not 1 <= sec["timeout_s"] <= 300:
        raise ConfigError("[secondary]: timeout_s must be in [1, 300]")
    return sec


def _check_wake(w):
    where = "[wake]"
    a = w["adapter"]
    if a not in ADAPTERS:
        raise ConfigError("%s: adapter must be one of %s" % (where, "|".join(ADAPTERS)))
    if not 1 <= w["timeout_s"] <= 300:
        raise ConfigError("%s: timeout_s must be in [1, 300]" % where)
    need = {"jsonl": ("path",), "exec": ("command",), "webhook": ("url", "secret_file"),
            "decision": ()}[a]
    for k in need:
        if not w.get(k):
            raise ConfigError("%s: adapter %s needs %s" % (where, a, k))
    return w


def load_text(text):
    """Parse and validate. Returns {"machines": {label: {...}}, "wake": {...} or None}."""
    tables = parse(text)
    if tables[""]:
        raise ConfigError("top-level keys are not allowed (found %s)" % ", ".join(sorted(tables[""])))
    machines, wake, secondary = {}, None, None
    for name, raw in tables.items():
        if name == "":
            continue
        if name == "wake":
            wake = _check_wake(_apply(WAKE_KEYS, raw, "[wake]"))
        elif name == "secondary":
            secondary = _check_secondary(_apply(SECONDARY_KEYS, raw, "[secondary]"))
        elif name.startswith("machine.") and name.count(".") == 1:
            label = name.split(".", 1)[1]
            if not MACHINE_RE.match(label):
                raise ConfigError("[%s]: machine label must match ^[a-z0-9-]+$" % name)
            machines[label] = _check_machine(label, _apply(MACHINE_KEYS, raw, "[%s]" % name))
        else:
            raise ConfigError("unknown table [%s] (allowed: [wake], [secondary], [machine.<label>])"
                              % name)
    return {"machines": machines, "wake": wake, "secondary": secondary}


def load(path=None):
    path = path or default_path()
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_CONFIG_BYTES + 1)
    except OSError as e:
        raise ConfigError("cannot read config %s: %s" % (path, e.strerror or e))
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError("config %s is larger than %d bytes" % (path, MAX_CONFIG_BYTES))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError("config %s is not UTF-8" % path)
    cfg = load_text(text)
    cfg["path"] = path
    return cfg
