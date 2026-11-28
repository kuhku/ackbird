"""ackbird state: the coordinator's claim/ack state machine (docs/protocol.md).

Usage:
  ackbird state register <outbox|secondary|probe>    (envelope JSON on stdin)
      -> EXISTS_PROCESSED | EXISTS_PENDING | CONFLICT | CREATED
  ackbird state claim <event_id>      -> ALREADY_PROCESSED | CLAIMED | NO_PENDING
  ackbird state ack <event_id> <run_id> <outbox|secondary|probe>
      -> DUPLICATE | PROCESSED | NOT_CLAIMED / NO_RECORD / RUN_MISMATCH (exit 1)
      an invalid via exits 1 with no output; the pending record must be claimed.
  ackbird state set-state <event_id> <state>          -> OK | NO_PENDING
  ackbird state note-wake <event_id> <kind> <mode>    -> OK | NO_PENDING
  ackbird state gc     drop pending whose event_id is processed -> {"removed":[...]}

register reads strict JSON (envelope.strict_loads: UTF-8, no NaN/Infinity, no
duplicate keys, at most 16 KiB); anything else exits 2 and writes nothing.
register: an existing pending whose inbox copy is missing is healed from the
envelope; another route's copy with equal identity fields (event_id, relay_id,
run_id, agent, machine) but a different payload hash is EXISTS_PENDING and its
hash is kept in pending.alt_hashes[source]; otherwise CONFLICT (quarantined).

Pending records are only ever written by this module. All paths derive from
$ACKBIRD_STATE_DIR (default ~/.local/state/ackbird). Every mutation is
serialised with flock on <state>/.lock. Usage errors exit 2.
"""
import datetime
import fcntl
import json
import os
import sys
import tempfile

from ackbird.envelope import (EVENT_ID_RE, MAX_ENVELOPE_BYTES, RELAY_ID_RE, EnvelopeError,
                              payload_hash, strict_loads)

PROG = "ackbird state"
SOURCES = ("outbox", "secondary", "probe")
STATES = ("discovered", "shadow", "woken", "claimed", "escalated")
WAKE_KINDS = ("initial", "rewake", "resume")
WAKE_MODES = ("live", "shadow")
# Cross-route identity: a copy of the same event arriving by another route
# must agree on all of these, or it is a conflict.
IDENTITY = ("event_id", "relay_id", "run_id", "agent", "machine")


class Paths(object):
    def __init__(self, state_dir):
        self.state = state_dir
        self.processed = os.path.join(state_dir, "processed.jsonl")
        self.pending = os.path.join(state_dir, "pending")
        self.inbox = os.path.join(state_dir, "inbox")
        self.quarantine = os.path.join(state_dir, "quarantine")
        self.lock = os.path.join(state_dir, ".lock")


def default_state_dir():
    d = os.environ.get("ACKBIRD_STATE_DIR")
    if d:
        return os.path.abspath(os.path.expanduser(d))
    return os.path.join(os.path.expanduser("~"), ".local", "state", "ackbird")


P = None  # set by main()


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def fail(msg, code=2):
    sys.stderr.write(PROG + ": " + msg + "\n")
    sys.exit(code)


class state_lock(object):
    def __enter__(self):
        os.makedirs(P.state, mode=0o700, exist_ok=True)
        self.f = open(P.lock, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def check_eid(eid):
    if not isinstance(eid, str) or not EVENT_ID_RE.match(eid):
        fail("invalid event_id: %r" % (eid,))
    return eid


def read_processed(path=None):
    """Records of processed.jsonl. A final line that does not parse (a reader
    racing an in-progress append, or a crashed writer) is skipped; damage
    earlier in the file raises."""
    path = path or P.processed
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [l for l in f.read().split("\n") if l.strip()]
    out = []
    for i, line in enumerate(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            if i == len(lines) - 1:
                break
            raise
    return out


def processed_ids():
    return {r["event_id"]: r["payload_sha256"] for r in read_processed()}


def terminate_partial_line(f):
    """Called under the lock before appending: if a crashed writer left an
    unterminated last line, end it so the new record stays on its own line."""
    if f.tell() > 0:
        with open(P.processed, "rb") as r:
            r.seek(-1, os.SEEK_END)
            if r.read(1) != b"\n":
                f.write("\n")


def append_processed(rec):
    with open(P.processed, "a", encoding="utf-8") as f:
        terminate_partial_line(f)
        f.write(json.dumps(rec) + "\n")
        f.flush()
        os.fsync(f.fileno())


def pending_path(eid):
    return os.path.join(P.pending, eid + ".json")


def inbox_path(eid):
    return os.path.join(P.inbox, eid + ".json")


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _tmp_write(dirpath, obj):
    fd, tmp = tempfile.mkstemp(dir=dirpath, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True, indent=1)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    return tmp


def write_excl(path, obj):
    """Create path atomically; return False if it already exists (link publish)."""
    tmp = _tmp_write(os.path.dirname(path), obj)
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(tmp)


def write_replace(path, obj):
    os.replace(_tmp_write(os.path.dirname(path), obj), path)


# ---- subcommands -----------------------------------------------------------------

def cmd_register(source):
    if source not in SOURCES:
        fail("source must be one of %s" % "|".join(SOURCES))
    # Strict JSON with the envelope size cap (no NaN/Infinity, no duplicate
    # keys, UTF-8, <= MAX_ENVELOPE_BYTES). Rejected before anything is written.
    raw = sys.stdin.buffer.read(MAX_ENVELOPE_BYTES + 1)
    try:
        env = strict_loads(raw)
    except EnvelopeError as e:
        fail("envelope rejected: %s" % e)
    if not isinstance(env, dict):
        fail("envelope must be an object")
    eid = check_eid(env.get("event_id"))
    rid = env.get("relay_id")
    if not isinstance(rid, str) or not RELAY_ID_RE.match(rid) or not eid.startswith(rid + "."):
        fail("invalid relay_id for event: %r" % (rid,))
    h = payload_hash(env)
    for d in (P.pending, P.inbox, P.quarantine):
        os.makedirs(d, mode=0o700, exist_ok=True)
    with state_lock():
        if eid in processed_ids():
            print("EXISTS_PROCESSED")
            return
        pp = pending_path(eid)
        ip = inbox_path(eid)
        rec = {"event_id": eid, "relay_id": rid, "run_id": env.get("run_id"),
               "agent": env.get("agent"), "machine": env.get("machine"),
               "owner_chat_id": env.get("owner_chat_id"),
               "source": source, "discovered_at": now_iso(), "payload_sha256": h,
               "wakes": [], "claimed_at": None, "state": "discovered"}
        if not write_excl(pp, rec):
            cur = read_json(pp)
            verdict = compare_existing(cur, env, h, source, ip)
            if verdict == "CONFLICT":
                write_excl(os.path.join(P.quarantine, "%s.conflict.%s.json" % (eid, h[:12])),
                           {"event_id": eid, "reason": "conflict", "source": source,
                            "pending_payload_sha256": cur.get("payload_sha256"),
                            "payload_sha256": h, "quarantined_at": now_iso(), "envelope": env})
                print("CONFLICT")
                return
            changed = False
            if verdict == "ALT" and (cur.get("alt_hashes") or {}).get(source) != h:
                cur.setdefault("alt_hashes", {})[source] = h
                changed = True
            if not os.path.exists(ip):
                # A crash between pending creation and the inbox write left the
                # event without its envelope; heal it from this (matching) copy.
                write_replace(ip, env)
                cur["inbox_healed"] = {"at": now_iso(), "source": source, "payload_sha256": h}
                changed = True
            if changed:
                write_replace(pp, cur)
            print("EXISTS_PENDING")
            return
        write_replace(ip, env)
    print("CREATED")


def compare_existing(cur, env, h, source, ip):
    """Classify a re-registration against an existing pending record.
    SAME      identical payload hash (or this source's recorded alternative hash)
    ALT       another route's copy: identity fields agree, payload differs
              (e.g. transport line-wrapping) -> recorded under alt_hashes[source]
    CONFLICT  identity mismatch, or the same source sending different content."""
    alt = cur.get("alt_hashes") or {}
    if cur.get("payload_sha256") == h or alt.get(source) == h:
        return "SAME"
    if source == cur.get("source") or source in alt:
        return "CONFLICT"
    ref = dict(cur)
    if ref.get("agent") is None and os.path.exists(ip):
        ref["agent"] = read_json(ip).get("agent")
    if all(env.get(k) == ref.get(k) for k in IDENTITY):
        return "ALT"
    return "CONFLICT"


def cmd_claim(eid):
    check_eid(eid)
    with state_lock():
        if eid in processed_ids():
            print("ALREADY_PROCESSED")
            return
        pp = pending_path(eid)
        if not os.path.exists(pp):
            print("NO_PENDING")
            return
        rec = read_json(pp)
        if rec.get("claimed_at") is None:
            rec["claimed_at"] = now_iso()
            rec["state"] = "claimed"
            write_replace(pp, rec)
    print("CLAIMED")


def cmd_ack(eid, run_id, via):
    check_eid(eid)
    if via not in SOURCES:
        fail("via must be one of %s" % "|".join(SOURCES), 1)
    with state_lock():
        if eid in processed_ids():
            print("DUPLICATE")
            return
        pp = pending_path(eid)
        if not os.path.exists(pp):
            # Only a claimed pending record can be acked (worker: claim first).
            print("NOT_CLAIMED" if os.path.exists(inbox_path(eid)) else "NO_RECORD")
            sys.exit(1)
        rec = read_json(pp)
        if rec.get("claimed_at") is None:
            print("NOT_CLAIMED")
            sys.exit(1)
        if rec.get("run_id") not in (None, run_id):
            print("RUN_MISMATCH")
            sys.exit(1)
        # Order matters: append to processed (fsync) first, then drop pending.
        # A crash in between leaves a pending that gc removes.
        append_processed({"event_id": eid, "payload_sha256": rec["payload_sha256"],
                          "run_id": run_id, "via": via, "processed_at": now_iso()})
        if os.path.exists(pp):
            os.unlink(pp)
    print("PROCESSED")


def cmd_set_state(eid, state):
    check_eid(eid)
    if state not in STATES:
        fail("state must be one of %s" % "|".join(STATES))
    with state_lock():
        pp = pending_path(eid)
        if not os.path.exists(pp):
            print("NO_PENDING")
            return
        rec = read_json(pp)
        rec["state"] = state
        write_replace(pp, rec)
    print("OK")


def cmd_note_wake(eid, kind, mode):
    check_eid(eid)
    if kind not in WAKE_KINDS or mode not in WAKE_MODES:
        fail("kind must be %s, mode %s" % ("|".join(WAKE_KINDS), "|".join(WAKE_MODES)))
    with state_lock():
        pp = pending_path(eid)
        if not os.path.exists(pp):
            print("NO_PENDING")
            return
        rec = read_json(pp)
        rec.setdefault("wakes", []).append({"at": now_iso(), "kind": kind, "mode": mode})
        if rec.get("claimed_at") is None and rec.get("state") in ("discovered", "shadow", "woken"):
            rec["state"] = "woken" if mode == "live" else "shadow"
        write_replace(pp, rec)
    print("OK")


def cmd_gc():
    """Drop pending records whose event_id is already processed (an ack
    interrupted between its two steps, or completion via another route)."""
    removed = []
    with state_lock():
        seen = processed_ids()
        if os.path.isdir(P.pending):
            for name in sorted(os.listdir(P.pending)):
                if name.endswith(".json") and name[:-5] in seen:
                    os.unlink(os.path.join(P.pending, name))
                    removed.append(name[:-5])
    print(json.dumps({"removed": removed}))


SUBCOMMANDS = {"register": (cmd_register, 1), "claim": (cmd_claim, 1),
               "ack": (cmd_ack, 3), "set-state": (cmd_set_state, 2),
               "note-wake": (cmd_note_wake, 3), "gc": (cmd_gc, 0)}


def usage():
    return ("usage: ackbird state register <%s> < envelope.json\n"
            "       ackbird state claim <event_id>\n"
            "       ackbird state ack <event_id> <run_id> <%s>\n"
            "       ackbird state set-state <event_id> <%s>\n"
            "       ackbird state note-wake <event_id> <%s> <%s>\n"
            "       ackbird state gc"
            % ("|".join(SOURCES), "|".join(SOURCES), "|".join(STATES),
               "|".join(WAKE_KINDS), "|".join(WAKE_MODES)))


def main(argv=None):
    global P
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(usage() + "\n")
        return 0
    if not argv or argv[0] not in SUBCOMMANDS:
        fail("unknown subcommand: %r\n%s" % (argv[0] if argv else "", usage()))
    fn, n = SUBCOMMANDS[argv[0]]
    if len(argv) != n + 1:
        fail("%s takes %d argument(s)\n%s" % (argv[0], n, usage()))
    P = Paths(default_state_dir())
    fn(*argv[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
