"""Wake adapter contract: batch builder and runner (spec/wake-adapter.md).

An adapter gets one wake batch (spec/wake-batch.schema.json) and reports one
of three outcomes:
  HANDED_OFF  exit 0: the host accepted the batch durably or queued it
  RETRY       exit 75 (EX_TEMPFAIL), or killed on timeout
  FAILED      any other exit status
Only HANDED_OFF lets the watcher record note-wake (consume wake budget).
Nothing an adapter prints is parsed; at most OUTPUT_CAP bytes are kept for
the log. Adapters never write ackbird state.

Built-ins: jsonl, exec, webhook. ("decision" is handled by the watcher
itself: the batch travels in the decision JSON that `watch --once` prints.)
"""
import hashlib
import hmac
import ipaddress
import json
import os
import shlex
import signal
import socket
import threading
import time
import ssl
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

BATCH_SCHEMA = "wake-batch/1"
HANDED_OFF, RETRY, FAILED = "handed_off", "retry", "failed"
EX_TEMPFAIL = 75
OUTPUT_CAP = 1024
SUMMARY_CAP = 200
LOOPBACK_NAMES = ("localhost",)


class Result(object):
    def __init__(self, status, rc, output=b"", detail=""):
        self.status, self.rc, self.detail = status, rc, detail
        if isinstance(output, str):
            output = output.encode("utf-8", "replace")
        self.output = output[:OUTPUT_CAP].decode("utf-8", "replace")

    def as_log(self):
        return {"status": self.status, "rc": self.rc, "output": self.output, "detail": self.detail}


def status_for_rc(rc):
    if rc == 0:
        return HANDED_OFF
    if rc == EX_TEMPFAIL:
        return RETRY
    return FAILED


# ---- batch ----------------------------------------------------------------------------

def batch_id(run_at, wakes, incidents):
    key = {"run_at": run_at,
           "wakes": sorted([w["event_id"], w["kind"], w["wake_no"]] for w in wakes),
           "incidents": sorted(i["id"] for i in incidents)}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf-8")).hexdigest()


def clean_summary(s):
    """Untrusted agent text: kept as data, forced to one line and capped."""
    if not isinstance(s, str):
        return ""
    s = "".join(" " if (ord(c) < 0x20 or ord(c) == 0x7f) else c for c in s)
    return s[:SUMMARY_CAP]


def build_batch(run_at, machine, owner, wakes, incidents, boundary=None):
    wakes = sorted(wakes, key=lambda w: (w["event_id"], w["kind"]))
    incidents = sorted(incidents, key=lambda i: i["id"])
    b = {"schema": BATCH_SCHEMA, "batch_id": batch_id(run_at, wakes, incidents),
         "run_at": run_at, "machine": machine, "owner": owner, "mode": "live",
         "wakes": wakes, "incidents": incidents}
    if boundary:
        b["boundary"] = boundary
    return b


def encode(batch):
    return json.dumps(batch, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


# ---- built-ins ---------------------------------------------------------------------------

def run_jsonl(wcfg, body, env):
    line = body + b"\n"
    if wcfg["path"] == "-":
        try:
            out = sys.stdout.buffer
            out.write(line)
            out.flush()
        except (OSError, ValueError) as e:
            return Result(FAILED, 1, detail="stdout: %s" % e)
        return Result(HANDED_OFF, 0)
    path = os.path.expanduser(wcfg["path"])
    try:
        # Never follow a symlink at the final component, and write only to a
        # regular file (same pattern as wait's read side). O_NONBLOCK keeps a
        # FIFO from blocking the open; it is then refused as non-regular.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0), 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return Result(FAILED, 1, detail="%s: not a regular file" % path)
            n = os.write(fd, line)
            if n != len(line):
                return Result(FAILED, 1, detail="short write %d/%d" % (n, len(line)))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        return Result(FAILED, 1, detail="%s: %s" % (path, e.strerror or e))
    return Result(HANDED_OFF, 0)


def run_exec(wcfg, body, env):
    try:
        argv = shlex.split(wcfg["command"])
    except ValueError as e:
        return Result(FAILED, 1, detail="command: %s" % e)
    if not argv:
        return Result(FAILED, 1, detail="empty command")
    try:
        p = subprocess.run(argv, input=body, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=env, timeout=wcfg["timeout_s"])
    except subprocess.TimeoutExpired as e:
        return Result(RETRY, EX_TEMPFAIL, e.output or b"",
                      detail="killed after %ds timeout" % wcfg["timeout_s"])
    except OSError as e:
        return Result(FAILED, 127, detail="%s: %s" % (argv[0], e.strerror or e))
    return Result(status_for_rc(p.returncode), p.returncode, p.stdout)


def read_secret(path):
    """The webhook secret: a regular file, owned by us, mode 0600 or stricter."""
    path = os.path.expanduser(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("secret_file is not a regular file")
        if st.st_uid != os.getuid():
            raise ValueError("secret_file is not owned by the current user")
        if st.st_mode & 0o077:
            raise ValueError("secret_file must be mode 0600 (is %o)" % (st.st_mode & 0o777))
        data = os.read(fd, 4097)
    finally:
        os.close(fd)
    secret = data.strip()
    if not secret or len(data) > 4096:
        raise ValueError("secret_file must hold 1..4096 bytes")
    return secret


def is_loopback(host):
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def signature(secret, body):
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A signed batch must reach exactly the configured URL: never follow a
    redirect. urllib then raises HTTPError with the 3xx code (-> retry)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Deadline(Exception):
    pass


class wall_clock(object):
    """Hard wall-clock limit around a block, via SIGALRM (POSIX, main thread
    only). Socket timeouts bound each read, not the whole exchange: a peer
    that drips one byte at a time could otherwise hold the watcher far past
    timeout_s. Outside the main thread it is a no-op and only the socket
    timeouts apply."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.armed = False

    def _fire(self, *a):
        raise Deadline()

    def __enter__(self):
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
            # Save the caller's timer (remaining time and interval) and
            # handler, so a timer that was already running is not lost.
            self.old_timer = signal.getitimer(signal.ITIMER_REAL)
            self.t0 = time.monotonic()
            self.old = signal.signal(signal.SIGALRM, self._fire)
            signal.setitimer(signal.ITIMER_REAL, self.seconds)
            self.armed = True
        return self

    def __exit__(self, *a):
        if self.armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self.old)
            remaining, interval = self.old_timer
            if remaining > 0:
                # Re-arm with what is left of the caller's timer. If it ran
                # out while we held SIGALRM, fire it (almost) immediately
                # rather than dropping it.
                left = remaining - (time.monotonic() - self.t0)
                signal.setitimer(signal.ITIMER_REAL, max(left, 0.001), interval)
        return False


def run_webhook(wcfg, body, env, batch_id_value):
    url = wcfg["url"]
    u = urllib.parse.urlsplit(url)
    if u.scheme == "http" and not is_loopback(u.hostname or ""):
        return Result(FAILED, 1, detail="plain http is only allowed to a loopback host")
    if u.scheme not in ("https", "http") or not u.hostname:
        return Result(FAILED, 1, detail="url must be https://host/...")
    try:
        secret = read_secret(wcfg["secret_file"])
    except (OSError, ValueError) as e:
        return Result(FAILED, 1, detail="secret_file: %s" % (getattr(e, "strerror", None) or e))
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Ackbird-Signature": signature(secret, body),
        "X-Ackbird-Batch": batch_id_value,
        "User-Agent": "ackbird-wake/1"})
    ctx = ssl.create_default_context()  # certificate and hostname verification on
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ctx))
    try:
        with wall_clock(wcfg["timeout_s"]):
            try:
                with opener.open(req, timeout=wcfg["timeout_s"]) as r:
                    out = r.read(OUTPUT_CAP)
                    code = r.status
            except urllib.error.HTTPError as e:
                code, out = e.code, b""
                try:
                    out = e.read(OUTPUT_CAP) if e.fp else b""
                except (OSError, ValueError):
                    pass
    except Deadline:
        return Result(RETRY, EX_TEMPFAIL, detail="killed after %ds wall-clock deadline" % wcfg["timeout_s"])
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        return Result(RETRY, EX_TEMPFAIL, detail="transport: %s" % (getattr(e, "reason", None) or e))
    if 300 <= code < 400:
        return Result(RETRY, EX_TEMPFAIL, out, detail="http %d redirect not followed" % code)
    if 200 <= code < 300:
        return Result(HANDED_OFF, 0, out, detail="http %d" % code)
    if code >= 500 or code in (408, 429):
        return Result(RETRY, EX_TEMPFAIL, out, detail="http %d" % code)
    return Result(FAILED, 1, out, detail="http %d" % code)


def run(wcfg, batch, state_dir, config_path=None):
    """Hand one batch to the configured adapter. Never raises."""
    if not wcfg:
        return Result(FAILED, 78, detail="no [wake] adapter configured")
    body = encode(batch)
    env = dict(os.environ, ACKBIRD_STATE_DIR=state_dir)
    if config_path:
        env["ACKBIRD_CONFIG"] = config_path
    a = wcfg["adapter"]
    try:
        if a == "jsonl":
            return run_jsonl(wcfg, body, env)
        if a == "exec":
            return run_exec(wcfg, body, env)
        if a == "webhook":
            return run_webhook(wcfg, body, env, batch["batch_id"])
    except Exception as e:  # an adapter bug must not crash the watcher
        return Result(FAILED, 70, detail="adapter error: %s: %s" % (type(e).__name__, e))
    return Result(FAILED, 78, detail="adapter %r is not runnable here" % (a,))
