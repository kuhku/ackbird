"""ackbird wait: stateless, read-only outbox long-poll (spec/wait-protocol.md).

Usage: ackbird wait [--root DIR]        (request JSON on stdin)

stdin: one JSON object
  {"timeout_s":25, "poll_ms":500, "coalesce_ms":1000, "max_events":20,
   "watches":[{"relay_id":"...", "exclude":["<event_id>", ...]}]}
stdout: JSONL, one object per line, "type" in dir|event|bad|end.
  dir   {relay_id, exists}                       once per watch at start
  event {relay_id, event_id, size, mtime, sha256, envelope:{...}}
  bad   {relay_id, event_id, size, mtime, sha256, reason}
  end   {reason: events|timeout|limit, events, bad, elapsed_ms}   exactly once
Invalid input: message on stderr, exit 2, no end line (the caller treats a
missing end line as a transport failure).

Paths are always <root>/<relay_id>/outbox/<event_id>.json. The root comes from
the command line (default ~/relay), never from the request; ids are regex
validated, so the caller cannot name arbitrary paths. Never writes anything.
"""
import hashlib
import json
import os
import stat
import sys
import time

if __name__ == "__main__" and not __package__:
    # Run as a script (`python3 -I <lib>/ackbird/wait.py`, the boundary's
    # forced command): -I keeps the script's directory off sys.path, so add
    # the package's parent explicitly. It is the root-owned install dir.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ackbird.envelope import EVENT_ID_RE, RELAY_ID_RE  # noqa: E402

PROG = "ackbird wait"
BAD_AFTER_S = 10.0
MAX_STDIN = 1 << 20
MAX_EVENT_BYTES = 256 * 1024
MAX_WATCHES = 50
MAX_EXCLUDE = 10000
BOUNDS = {"timeout_s": (1, 60, 25), "poll_ms": (100, 5000, 500),
          "coalesce_ms": (0, 10000, 1000), "max_events": (1, 100, 20)}
USAGE = "usage: ackbird wait [--root DIR]  (request JSON on stdin)"


def die(msg):
    sys.stderr.write(PROG + ": " + msg + "\n")
    sys.exit(2)


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
    sys.stdout.flush()


def parse_request(raw):
    if len(raw) > MAX_STDIN:
        die("input too large")
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        die("input is not JSON: %s" % e)
    if not isinstance(req, dict):
        die("input must be an object")
    cfg = {}
    for k, (lo, hi, default) in BOUNDS.items():
        v = req.get(k, default)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            die("%s must be an integer in [%d, %d]" % (k, lo, hi))
        cfg[k] = v
    watches = req.get("watches")
    if not isinstance(watches, list) or not 1 <= len(watches) <= MAX_WATCHES:
        die("watches must be a list of 1..%d entries" % MAX_WATCHES)
    seen_relays = set()
    out = []
    for w in watches:
        if not isinstance(w, dict):
            die("watch must be an object")
        rid = w.get("relay_id")
        if not isinstance(rid, str) or not RELAY_ID_RE.match(rid):
            die("invalid relay_id: %r" % (rid,))
        if rid in seen_relays:
            die("duplicate relay_id: %s" % rid)
        seen_relays.add(rid)
        exc = w.get("exclude", [])
        if not isinstance(exc, list) or len(exc) > MAX_EXCLUDE:
            die("exclude must be a list (<=%d)" % MAX_EXCLUDE)
        for e in exc:
            if not isinstance(e, str) or not EVENT_ID_RE.match(e):
                die("invalid event_id in exclude: %r" % (e,))
        out.append((rid, set(exc)))
    cfg["watches"] = out
    return cfg


OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)


def open_regular(path):
    """Open path without following a final symlink and fstat the descriptor.
    Returns (fd, stat) for a regular file, else (None, None): missing, a
    symlink (O_NOFOLLOW fails with ELOOP), or not a regular file. The caller
    reads from the same descriptor, so a swap of the path between the check
    and the read cannot redirect the read. O_NONBLOCK keeps a FIFO from
    blocking the open (it is then rejected as non-regular); it has no effect
    on regular files."""
    try:
        fd = os.open(path, OPEN_FLAGS)
    except OSError:
        return None, None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, None
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None, None
    return fd, st


def read_fd(fd, limit):
    chunks = []
    while limit > 0:
        b = os.read(fd, limit)
        if not b:
            break
        chunks.append(b)
        limit -= len(b)
    return b"".join(chunks)


def scan(rid, outbox, exclude, done, sizes, now):
    """One poll over one outbox. Returns the list of lines to emit."""
    lines = []
    try:
        names = os.listdir(outbox)
    except OSError:
        return lines
    for name in sorted(names):
        if not name.endswith(".json"):
            continue
        eid = name[:-5]
        if not EVENT_ID_RE.match(eid) or eid in exclude or (rid, eid) in done:
            continue
        path = os.path.join(outbox, name)
        fd, st = open_regular(path)
        if fd is None:
            continue  # gone, a symlink, or not a regular file: skipped silently
        try:
            key = (rid, eid)
            prev = sizes.get(key)
            sizes[key] = st.st_size
            if prev is None or prev != st.st_size or st.st_size == 0:
                continue  # not yet stable across two polls
            try:
                data = read_fd(fd, MAX_EVENT_BYTES + 1)
            except OSError:
                continue
        finally:
            os.close(fd)
        too_large = st.st_size > MAX_EVENT_BYTES
        # The cap is checked on the (stable) fstat size BEFORE the length
        # comparison: a file over the cap is read only up to the cap + 1, so
        # the lengths can never agree and the file would be skipped forever.
        if not too_large and len(data) != st.st_size:
            continue  # changed under us; next poll
        # For too_large, sha256 covers only the bytes read (the first
        # MAX_EVENT_BYTES + 1); size is the full fstat size.
        meta = {"relay_id": rid, "event_id": eid, "size": st.st_size,
                "mtime": st.st_mtime, "sha256": hashlib.sha256(data).hexdigest()}
        reason = None
        env = None
        if too_large:
            reason = "too_large"
        else:
            try:
                env = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                env = None
            if not isinstance(env, dict):
                if now - st.st_mtime >= BAD_AFTER_S:
                    reason = "unparseable"
                else:
                    continue  # maybe still being written; retry
            elif env.get("relay_id") != rid:
                reason = "relay_id_mismatch"
            elif env.get("event_id") != eid:
                reason = "event_id_mismatch"
        done.add(key)
        if reason:
            lines.append(dict(meta, type="bad", reason=reason))
        else:
            lines.append(dict(meta, type="event", envelope=env))
    return lines


def parse_args(argv):
    root = None
    args = list(argv)
    while args:
        a = args.pop(0)
        if a in ("-h", "--help"):
            sys.stdout.write(USAGE + "\n")
            sys.exit(0)
        elif a == "--root":
            if not args:
                die("--root needs a directory")
            root = args.pop(0)
        elif a.startswith("--root="):
            root = a[len("--root="):]
        else:
            die("unknown argument: %r\n%s" % (a, USAGE))
    if root is None:
        root = os.path.join(os.path.expanduser("~"), "relay")
    if not root:
        die("--root must not be empty")
    return os.path.abspath(os.path.expanduser(root))


def main(argv=None):
    root = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = parse_request(sys.stdin.buffer.read(MAX_STDIN + 1))
    t0 = time.monotonic()
    deadline = t0 + cfg["timeout_s"]
    poll = cfg["poll_ms"] / 1000.0
    watches = [(rid, os.path.join(root, rid, "outbox"), exc)
               for rid, exc in cfg["watches"]]
    for rid, outbox, _ in watches:
        emit({"type": "dir", "relay_id": rid, "exists": os.path.isdir(outbox)})
    done, sizes = set(), {}
    n_events = n_bad = 0
    coalesce_until = None
    reason = "timeout"
    while True:
        now = time.time()
        for rid, outbox, exc in watches:
            for line in scan(rid, outbox, exc, done, sizes, now):
                if n_events >= cfg["max_events"]:
                    break
                emit(line)
                if line["type"] == "event":
                    n_events += 1
                    if coalesce_until is None:
                        coalesce_until = time.monotonic() + cfg["coalesce_ms"] / 1000.0
                else:
                    n_bad += 1
        mono = time.monotonic()
        if n_events >= cfg["max_events"]:
            reason = "limit"
            break
        if coalesce_until is not None and mono >= coalesce_until:
            reason = "events"
            break
        if mono >= deadline:
            reason = "events" if n_events else "timeout"
            break
        time.sleep(poll)
    emit({"type": "end", "reason": reason, "events": n_events, "bad": n_bad,
          "elapsed_ms": int((time.monotonic() - t0) * 1000)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
