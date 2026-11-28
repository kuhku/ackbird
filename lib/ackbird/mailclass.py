"""ackbird mail-classify: deterministic classifier for an envelope that
arrived by a secondary route (e.g. mail). Port of the live mail pre-filter,
minus the message fetch: the secondary-route adapter delivers the envelope
as a file; this decides what to do with it.

Usage: ackbird mail-classify <envelope.json>

Prints exactly one disposition (exit 0):
  NOT_RELAY         not a relay-event/v2 envelope (unreadable, not JSON,
                    too large, wrong schema, invalid ids)
  ABSORB_PROCESSED  event_id already in processed.jsonl
  ABSORB_PENDING    a pending record exists and is claimed, or was
                    discovered less than 10 min ago
  PASS_STALE        a pending record exists, unclaimed, older than 10 min
                    (the outbox path looks stuck)
  CANARY_PASS       neither processed nor pending, a watch for the relay is
                    or was active (at occurred_at or now), and the copy is
                    60 s or more ahead of any watcher discovery: the watcher
                    missed it (the caller processes it and raises an incident)
  PASS_NEW          neither processed nor pending otherwise (the caller
                    registers it with `ackbird state register secondary`)

A pure function of the state dir + the envelope: never mutates state. The
only write is one JSON line per call appended to
<state>/logs/mail-classify-<UTC YYYYMMDD>.jsonl. Usage errors exit 2.
ACKBIRD_NOW freezes "now" (tests).
"""
import json
import os
import sys

from ackbird.envelope import (EVENT_ID_RE, MAX_ENVELOPE_BYTES, RELAY_ID_RE, SCHEMA, EnvelopeError,
                              payload_hash, strict_loads)
from ackbird import stateview as sv

PROG = "ackbird mail-classify"
PENDING_FRESH_S = 600
CANARY_S = 60
DISPOSITIONS = ("NOT_RELAY", "ABSORB_PROCESSED", "ABSORB_PENDING", "PASS_STALE",
                "CANARY_PASS", "PASS_NEW")


def _no_dups(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise EnvelopeError("duplicate key: %r" % (k,))
        obj[k] = v
    return obj


def _no_const(name):
    raise EnvelopeError("nonstandard JSON constant: %s" % name)


def parse(data):
    """(envelope, lenient) or raises EnvelopeError. Strict JSON first; if that
    fails, one lenient re-parse that only tolerates raw control characters
    inside strings (a transport that line-wraps long bodies can put a raw
    newline inside a JSON string). NaN, duplicate keys and the size cap stay
    enforced either way."""
    try:
        return strict_loads(data), False
    except EnvelopeError as first:
        if len(data) > MAX_ENVELOPE_BYTES:
            raise
        try:
            text = data.decode("utf-8")
            return json.loads(text, strict=False, object_pairs_hook=_no_dups,
                              parse_constant=_no_const), True
        except (UnicodeDecodeError, ValueError):
            raise first


def classify(view, data, now, mtime=None):
    """(disposition, log record). data: the envelope file's bytes."""
    rec = {}
    try:
        env, lenient = parse(data)
    except EnvelopeError as e:
        rec["note"] = str(e)[:200]
        return "NOT_RELAY", rec
    if not isinstance(env, dict) or env.get("schema") != SCHEMA:
        rec["note"] = "not a %s envelope" % SCHEMA
        return "NOT_RELAY", rec
    eid, rid = env.get("event_id"), env.get("relay_id")
    if not (isinstance(eid, str) and EVENT_ID_RE.match(eid) and isinstance(rid, str)
            and RELAY_ID_RE.match(rid) and eid.startswith(rid + ".")):
        rec["note"] = "relay schema but no valid event_id/relay_id"
        return "NOT_RELAY", rec
    h = payload_hash(env)
    rec.update(event_id=eid, relay_id=rid, lenient_parse=lenient, payload_sha256=h)
    processed = view.processed_map()
    if eid in processed:
        rec["payload_match"] = processed[eid].get("payload_sha256") == h
        rec["processed_via"] = processed[eid].get("via")
        return "ABSORB_PROCESSED", rec
    p = view.pending(eid)
    if p is not None:
        rec["payload_match"] = p.get("payload_sha256") == h
        rec["pending_state"] = p.get("state")
        disc = sv.ts(p.get("discovered_at"))
        if p.get("claimed_at") or (disc is not None and now - disc < PENDING_FRESH_S):
            return "ABSORB_PENDING", rec
        return "PASS_STALE", rec
    occurred = sv.ts(env.get("occurred_at"))
    if occurred is None:
        occurred = mtime  # when the copy arrived, as a fallback
    rec["event_age_s"] = None if occurred is None else round(now - occurred, 1)
    w = view.watch(rid) or view.manifest(rid)
    win = sv.active_window(w)
    active_now = win is not None and win[0] <= now < win[1]
    active_then = win is not None and occurred is not None and win[0] <= occurred < win[1]
    rec["watch_mode"] = (w or {}).get("mode")
    rec["watch_active"] = active_now
    rec["watch_was_active"] = active_then
    if (active_now or active_then) and occurred is not None and now - occurred >= CANARY_S:
        return "CANARY_PASS", rec
    return "PASS_NEW", rec


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    if len(argv) != 1:
        sys.stderr.write("%s: usage: ackbird mail-classify <envelope.json>\n" % PROG)
        return 2
    try:
        now = sv.now()
    except sv.NowError as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    view = sv.View()
    path = argv[0]
    mtime = None
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_ENVELOPE_BYTES + 1)
            mtime = os.fstat(f.fileno()).st_mtime
        disp, rec = classify(view, data, now, mtime)
    except OSError as e:
        disp, rec = "NOT_RELAY", {"note": "unreadable: %s" % (e.strerror or e)}
    rec.update(at=sv.utc_iso(now), file=os.path.abspath(path), disposition=disp)
    logdir = view.p("logs")
    os.makedirs(logdir, mode=0o700, exist_ok=True)
    with open(os.path.join(logdir, "mail-classify-%s.jsonl" % sv.utc_date(now).replace("-", "")),
              "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    print(disp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
