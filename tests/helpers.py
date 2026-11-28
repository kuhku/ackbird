"""Shared helpers for the ackbird test suites. Synthetic fixtures only:
relay ids 2099..., machine labels sender-a / sender-b, placeholder owners."""
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BIN = os.path.join(ROOT, "bin", "ackbird")
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

PYTHON = os.environ.get("ACKBIRD_PYTHON") or sys.executable


def run(args, stdin="", env_extra=None, home=None, timeout=90):
    """Run bin/ackbird; returns (rc, stdout, stderr). A hang fails the test
    (subprocess.TimeoutExpired) instead of hanging the suite."""
    env = dict(os.environ)
    env["ACKBIRD_PYTHON"] = PYTHON
    if home is not None:
        env["HOME"] = home
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([BIN] + list(args), input=stdin.encode("utf-8"),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")


def jsonl(text):
    return [json.loads(l) for l in text.splitlines() if l.strip()]


def canonical_hash(env):
    """Independent re-statement of the canonical payload hash (docs/protocol.md)."""
    return hashlib.sha256(json.dumps(env, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def tree_digest(path):
    """sha256 over (relative path, content) of every regular file below path."""
    h = hashlib.sha256()
    for d, dirs, files in sorted(os.walk(path)):
        dirs.sort()
        for name in sorted(files):
            p = os.path.join(d, name)
            h.update(os.path.relpath(p, path).encode("utf-8") + b"\0")
            with open(p, "rb") as f:
                h.update(f.read())
    return h.hexdigest()
