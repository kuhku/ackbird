"""ackbird emit: the sender side. Writes one relay-event/v2 envelope into the
relay's outbox, where the coordinator's watcher picks it up.

Usage:
  ackbird emit --relay <rid> --run <run_id> --agent <label> --machine <label>
               --owner <owner-ref> --kind <completed|blocked|decision|error>
               --summary <text> [--report <path>] [--needs-user-action]
               [--brief-version <v>] [--root <dir>] [--secondary <command>]
               [--question <q>] [--option <o> ...] [--recommendation <r>]
               [--blocked-on <b>] [--force] [--dry-run]

Exit: 0 published (event_id on stdout; with --dry-run the envelope JSON),
      2 usage or validation error (nothing written), 3 the relay's outbox
      already holds CAP envelopes (refused; --force overrides), 1 I/O error.

Steps (docs/protocol.md §4.1):
  1. Build the envelope and validate it (envelope.py) before touching disk.
     source = ackbird-emit/1, occurred_at = now, local offset, whole seconds.
     --report: the file must exist; sha256 of its bytes and its line count
     (number of newline bytes, like `wc -l`) go into report_location.
  2. Under an exclusive fcntl lock on <outbox>/.lock:
     seq = 1 + the highest seq among envelope files and .reserved markers;
     refuse at CAP envelopes unless --force; reserve <event_id>.reserved;
     publish: temp file in the outbox -> fsync -> chmod 0644 -> rename ->
     fsync the directory; append to <outbox>/delivery.jsonl; drop the marker.
  3. --secondary: attempt_started is appended BEFORE the command runs (with
     the envelope JSON on stdin, 60 s timeout); its outcome (accepted /
     failed / unknown) is appended after. A failed secondary never fails
     the emit: the outbox is the record. It is never retried by emit.
ACKBIRD_NOW freezes "now" (tests).
"""
import argparse
import datetime
import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys

from ackbird import config as cfgmod
from ackbird import envelope as E
from ackbird import stateview as sv

PROG = "ackbird emit"
CAP = 6
SECONDARY_TIMEOUT_S = 60
ENVELOPE_MODE = 0o644   # readable by the boundary's dedicated reader
PRIVATE_MODE = 0o600    # lock, markers, delivery log


class Usage(Exception):
    pass


class CapReached(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(message)


def parser():
    p = Parser(prog=PROG, add_help=True)
    p.add_argument("--relay", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--agent", required=True)
    p.add_argument("--machine", required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--kind", required=True, choices=E.KINDS)
    p.add_argument("--summary", required=True)
    p.add_argument("--report")
    p.add_argument("--needs-user-action", action="store_true")
    p.add_argument("--brief-version", default="1")
    p.add_argument("--root", default=os.path.join("~", "relay"))
    p.add_argument("--secondary")
    p.add_argument("--question")
    p.add_argument("--option", action="append")
    p.add_argument("--recommendation")
    p.add_argument("--blocked-on")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    return p


# ---- envelope ------------------------------------------------------------------------

def occurred_at(now):
    return datetime.datetime.fromtimestamp(int(now)).astimezone().isoformat()


def report_location(path, machine):
    """{machine, path, sha256, lines}. The path is absolute in the envelope
    (ruling 3): a relative --report is joined to the current directory, not
    otherwise rewritten (no symlink resolution, no normalisation)."""
    full = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
    h, lines = hashlib.sha256(), 0
    try:
        fd = os.open(full, os.O_RDONLY)
    except OSError as e:
        raise Usage("--report %s: %s" % (path, e.strerror or e))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Usage("--report %s: not a regular file" % path)
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            h.update(b)
            lines += b.count(b"\n")
    finally:
        os.close(fd)
    return {"machine": machine, "path": full, "sha256": h.hexdigest(), "lines": lines}


def build(a, seq, rand, now, report):
    env = {"schema": E.SCHEMA, "relay_id": a.relay, "event_id": "%s.%s.%d.%s" % (a.relay, a.machine, seq, rand),
           "owner_chat_id": a.owner, "machine": a.machine, "agent": a.agent, "run_id": a.run,
           "brief_version": a.brief_version, "kind": a.kind, "occurred_at": occurred_at(now),
           "source": E.SOURCE, "state_seq": seq, "report_location": report,
           "summary": a.summary, "needs_user_action": bool(a.needs_user_action)}
    if a.kind in E.ACTION_KINDS:
        env["action"] = {"question": a.question if a.question is not None else a.summary,
                         "options": a.option, "recommendation": a.recommendation,
                         "blocked_on": a.blocked_on}
    elif any(v is not None for v in (a.question, a.option, a.recommendation, a.blocked_on)):
        raise Usage("--question/--option/--recommendation/--blocked-on are only for --kind blocked|decision")
    return env


def check(env):
    errs = E.validate(env)
    data = encode(env)
    if len(data) > E.MAX_ENVELOPE_BYTES:
        errs.append("envelope is %d bytes (limit %d)" % (len(data), E.MAX_ENVELOPE_BYTES))
    if errs:
        raise Usage("invalid envelope: " + "; ".join(errs))
    return data


def encode(env):
    return (json.dumps(env, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


# ---- outbox ----------------------------------------------------------------------------

def scan(outbox):
    """({(event_id, seq)} of envelope files, {(event_id, seq)} of .reserved markers)."""
    env_seqs, res_seqs = set(), set()
    try:
        names = os.listdir(outbox)
    except FileNotFoundError:
        return env_seqs, res_seqs
    for n in names:
        for suffix, bucket in ((".json", env_seqs), (".reserved", res_seqs)):
            if n.endswith(suffix) and not n.startswith("."):
                eid = n[:-len(suffix)]
                if E.EVENT_ID_RE.match(eid):
                    bucket.add((eid, int(eid.split(".")[2])))
    return env_seqs, res_seqs


def next_seq(outbox):
    envs, res = scan(outbox)
    seqs = [s for _, s in envs | res]
    return (max(seqs) + 1 if seqs else 1), len(envs)


class locked(object):
    def __init__(self, outbox):
        self.path = os.path.join(outbox, ".lock")

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, PRIVATE_MODE)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def fsync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_all(fd, data):
    """os.write until every byte is written; raise on a zero-length write."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, "write wrote nothing")
        view = view[n:]


def write_new(path, data, mode):
    """Exclusive create + fsync."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(outbox, eid, data):
    final = os.path.join(outbox, eid + ".json")
    tmp = os.path.join(outbox, ".tmp-%s.%s" % (eid, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_MODE)
    try:
        try:
            write_all(fd, data)
            # mode first, then fsync, then rename: a crash can never persist
            # the rename of a file whose 0644 mode was not yet on disk
            os.fchmod(fd, ENVELOPE_MODE)
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.path.exists(final):
            raise OSError(errno.EEXIST, "envelope already exists", final)
        os.rename(tmp, final)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(outbox)
    return final


def delivery(outbox, rec):
    path = os.path.join(outbox, "delivery.jsonl")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, PRIVATE_MODE)
    try:
        # the whole line or an exception: a truncated attempt_started must
        # stop the emit before the secondary route is called
        write_all(fd, (json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def run_secondary(cmd, data):
    try:
        p = subprocess.run([cmd], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=SECONDARY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "unknown", None, "timed out after %ds" % SECONDARY_TIMEOUT_S
    except OSError as e:
        return "failed", None, "cannot run: %s" % (e.strerror or e)
    tail = p.stderr.decode("utf-8", "replace").strip()[-200:]
    return ("accepted" if p.returncode == 0 else "failed"), p.returncode, tail


# ---- main -------------------------------------------------------------------------------

def emit(a, out):
    if a.secondary is not None and not cfgmod.single_token(a.secondary):
        raise Usage("--secondary must be a single program path (no arguments, no whitespace)")
    now = sv.now()
    report = report_location(a.report, a.machine) if a.report else None
    # 1. validate with a provisional seq before anything touches the disk
    check(build(a, 1, "000000", now, report))
    root = os.path.abspath(os.path.expanduser(a.root))
    outbox = os.path.join(root, a.relay, "outbox")
    if a.dry_run:
        seq, count = next_seq(outbox)
        env = build(a, seq, secrets.token_hex(4), now, report)
        check(env)
        out.write(json.dumps(env, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
        if count >= CAP and not a.force:
            sys.stderr.write("%s: note: outbox already holds %d envelopes; a real emit would be refused "
                             "(cap %d)\n" % (PROG, count, CAP))
        return 0
    os.makedirs(outbox, mode=0o755, exist_ok=True)
    with locked(outbox):
        seq, count = next_seq(outbox)
        if count >= CAP and not a.force:
            raise CapReached("relay %s outbox already holds %d envelopes (cap %d); not emitting. "
                             "Mention this in a later event instead of forcing." % (a.relay, count, CAP))
        env = build(a, seq, secrets.token_hex(4), now, report)
        data = check(env)
        eid = env["event_id"]
        marker = os.path.join(outbox, eid + ".reserved")
        write_new(marker, (json.dumps({"event_id": eid, "at": sv.utc_iso(now), "pid": os.getpid()})
                           + "\n").encode("utf-8"), PRIVATE_MODE)
        publish(outbox, eid, data)
        delivery(outbox, {"event_id": eid, "relay_id": a.relay, "seq": seq, "at": sv.utc_iso(now),
                          "state": "published", "route": "outbox", "forced": bool(a.force and count >= CAP)})
        os.unlink(marker)
        fsync_dir(outbox)
        if a.secondary:
            delivery(outbox, {"event_id": eid, "relay_id": a.relay, "seq": seq, "at": sv.utc_iso(sv.now()),
                              "state": "attempt_started", "route": "secondary"})
    if a.secondary:
        # outside the lock: a slow route must not block other emits
        state, rc, detail = run_secondary(a.secondary, data)
        with locked(outbox):
            delivery(outbox, {"event_id": eid, "relay_id": a.relay, "seq": seq, "at": sv.utc_iso(sv.now()),
                              "state": state, "route": "secondary", "rc": rc, "detail": detail})
        if state != "accepted":
            sys.stderr.write("%s: warning: secondary route %s (%s); the outbox copy %s is published and "
                             "is the record\n" % (PROG, state, detail or "rc=%s" % rc, eid))
    out.write(eid + "\n")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        a = parser().parse_args(argv)
        return emit(a, sys.stdout)
    except SystemExit as e:  # --help
        return e.code if isinstance(e.code, int) else 0
    except Usage as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    except sv.NowError as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    except CapReached as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 3
    except OSError as e:
        sys.stderr.write("%s: I/O error: %s\n" % (PROG, e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
