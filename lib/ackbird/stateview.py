"""Read-only views of the coordinator state dir, shared by mail-classify,
reconcile, watchdog and verify. Nothing here writes or locks: pending and
watch files are replaced atomically by their writers, processed.jsonl is
append-only and its trailing line is parsed tolerantly.

Test override: ACKBIRD_NOW (an ISO 8601 time with offset) freezes "now".
"""
import datetime
import glob
import json
import os
import re
import time

from ackbird.manifest import CLOSE_GRACE_S, parse_ts as parse_dt
from ackbird.state import default_state_dir

NOW_ENV = "ACKBIRD_NOW"


class NowError(ValueError):
    pass


def now():
    """Epoch seconds; ACKBIRD_NOW (tests) freezes it."""
    v = os.environ.get(NOW_ENV)
    if not v:
        return time.time()
    dt = parse_dt(v)
    if dt is None:
        raise NowError("%s must be an ISO 8601 time with an offset, got %r" % (NOW_ENV, v))
    return dt.timestamp()


def ts(s):
    dt = parse_dt(s)
    return dt.timestamp() if dt is not None else None


def utc_iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


def utc_date(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


class View(object):
    def __init__(self, state_dir=None):
        self.state = state_dir or default_state_dir()

    def p(self, *parts):
        return os.path.join(self.state, *parts)

    def files(self, sub, pattern="*.json"):
        """Sorted paths, skipping writers' temp files."""
        return sorted(p for p in glob.glob(self.p(sub, pattern))
                      if not os.path.basename(p).startswith(".tmp-"))

    def read_json(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def processed(self):
        """Records of processed.jsonl. An unparseable FINAL line is skipped
        (an append in progress); damage earlier raises ValueError."""
        path = self.p("processed.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            lines = [l for l in f.read().split("\n") if l.strip()]
        out = []
        for i, line in enumerate(lines):
            try:
                rec = json.loads(line)
            except ValueError:
                if i == len(lines) - 1:
                    break
                raise
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def processed_map(self):
        return {r.get("event_id"): r for r in self.processed() if isinstance(r.get("event_id"), str)}

    def pending(self, eid):
        try:
            rec = self.read_json(self.p("pending", eid + ".json"))
            return rec if isinstance(rec, dict) else {}
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {}

    def pending_ids(self, rid=None):
        out = [os.path.basename(p)[:-5] for p in self.files("pending")]
        return [e for e in out if rid is None or e.startswith(rid + ".")]

    def inbox(self, eid):
        try:
            env = self.read_json(self.p("inbox", eid + ".json"))
            return env if isinstance(env, dict) else None
        except (OSError, ValueError):
            return None

    def manifest(self, rid):
        try:
            m = self.read_json(self.p("relays", rid + ".json"))
            return m if isinstance(m, dict) else None
        except (OSError, ValueError):
            return None

    def watch(self, rid):
        try:
            w = self.read_json(self.p("watches", rid + ".json"))
            return w if isinstance(w, dict) else None
        except (OSError, ValueError):
            return None

    def incidents(self):
        """[(id, record_or_None, reported, mtime)]"""
        out = []
        for path in self.files("incidents"):
            iid = os.path.basename(path)[:-5]
            try:
                rec = self.read_json(path)
                if not isinstance(rec, dict):
                    rec = None
            except (OSError, ValueError):
                rec = None
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                mtime = None
            out.append((iid, rec, os.path.exists(path[:-5] + ".reported"), mtime))
        return out

    def incident_for_relay(self, rid):
        """True if any incident file names this relay (detail.relay_id or the id)."""
        # the relay id must stand alone in the incident id: followed by "." (an
        # event id), or at the very end; a plain substring test would let
        # 20990101-demo-010 match 20990101-demo-01
        pat = re.compile(r"(^|[^0-9])" + re.escape(rid) + r"(\.|$)")
        for iid, rec, _, _ in self.incidents():
            if pat.search(iid):
                return True
            if rec and isinstance(rec.get("detail"), dict) and rec["detail"].get("relay_id") == rid:
                return True
        return False


def active_window(w):
    """(start, end) epoch seconds during which a watch/manifest was active:
    opened_at .. min(expires_at, closed_at + close grace). None if unusable."""
    if not isinstance(w, dict) or w.get("mode") not in ("live", "shadow"):
        return None
    start = ts(w.get("opened_at"))
    end = ts(w.get("expires_at"))
    if end is None:
        return None
    closed = ts(w.get("closed_at"))
    if closed is not None:
        end = min(end, closed + CLOSE_GRACE_S)
    return (start if start is not None else float("-inf"), end)
