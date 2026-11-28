"""ackbird reconcile: the daily backstop (docs/checks.md).

Usage: ackbird reconcile          (no arguments; run once a day)

Read-only against the state dir: opens nothing for writing, takes no lock,
writes no .reported markers. The only side effect is C1's one-shot wait
probes over each machine's restricted ssh alias (read-only on the sender).

Checks
  W1  watch file whose expires_at is past and that was never closed  -> wake, per relay
      (unreadable watch -> wake; closed and past the grace but still
      present -> log-only: run `ackbird relay close` again)
  P1  pending unclaimed > 60 min, or claimed and unacked > 40 min after
      the claim (resume wake at 20 min + 20 min slack)              -> wake, per event
  M1  (only with a secondary route configured) processed events of the
      last 7 days whose secondary copy never arrived; events processed
      in the last 30 min are not judged; >= 2 missing = ONE finding  -> wake
      (1 missing -> INFO; a listing failure -> inconclusive, never "0 missing")
  L1  manifests not closed and opened > 14 days ago                  -> log-only
  H1  current bad health: machine disabled (disabled_reason), or wake
      adapter failing for longer than health_incident_s              -> wake, every run while it lasts
  I1  incidents without a .reported marker, older than 15 min        -> wake for
      adapter-failing-*, watch-health-* and boundary-regression-*, listed (log-only) otherwise; every
      run while unreported. Reconcile never marks incidents reported:
      acknowledgement belongs to the human channel that runs reconcile.
  C1  relays closed within the last 24 h: one one-shot wait probe each;
      events not yet processed or pending = "late event after close" -> wake
      (probe failure -> inconclusive for that relay only)

Output: one "FINDING <check>: ..." line per finding (log-only ones say
"(log-only)"), "INFO <check>: ...", "INCONCLUSIVE <check>: ...", then
  reconcile <UTC date> result=clean|findings|inconclusive counts=W1:n,...,C1:n inconclusive=<checks> m1=<detail>
and a final JSON summary line.
Exit: 0 clean (log-only findings included), 1 a wake-worthy finding,
      2 inconclusive (a check could not run and nothing wake-worthy).

Test overrides: ACKBIRD_NOW (frozen now), ACKBIRD_SECONDARY_FIXTURE (a JSON
file used instead of the secondary list command: a list of {event_id, ...},
or {"data": [...]}); the fake ssh comes in through ssh_command in the config.
"""
import datetime
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time

from ackbird import config as cfgmod
from ackbird import probe
from ackbird import stateview as sv
from ackbird.envelope import EVENT_ID_RE, RELAY_ID_RE
from ackbird.manifest import CLOSE_GRACE_S

PROG = "ackbird reconcile"
UNCLAIMED_MAX_S = 60 * 60
CLAIMED_MAX_S = 40 * 60
M1_WINDOW_S = 7 * 86400
M1_GRACE_S = 30 * 60
M1_MIN_MISSING = 2
L1_MAX_AGE_DAYS = 14
I1_MIN_AGE_S = 15 * 60
I1_WAKE_PREFIXES = ("adapter-failing-", "watch-health-", "boundary-regression-")
C1_WINDOW_S = 24 * 3600
DEFAULT_HEALTH_INCIDENT_S = 300
SECONDARY_OUTPUT_CAP = 4 * 1024 * 1024
SECONDARY_MAX_ENTRIES = 100000
CHECKS = ("W1", "P1", "M1", "L1", "H1", "I1", "C1")
FIXTURE_ENV = "ACKBIRD_SECONDARY_FIXTURE"


def mins(sec):
    return "%d min" % (sec // 60)



class BoundExceeded(Exception):
    pass


def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)  # the command and anything it started
    except OSError:
        try:
            p.kill()
        except OSError:
            pass
    p.wait()


def bounded_run(argv, cap, timeout_s):
    """Run argv; read stdout incrementally and stop at cap + 1 bytes.
    Returns (rc, stdout, stderr head). Raises BoundExceeded (the process
    group is killed the moment the bound is crossed) or TimeoutExpired
    (wall clock over the whole run). stderr goes to a temp file and only
    its first 4 KiB are read back, so it cannot grow memory either."""
    deadline = time.monotonic() + timeout_s
    with tempfile.TemporaryFile() as errf:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf,
                             start_new_session=True)
        fd = p.stdout.fileno()
        chunks, total = [], 0
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    _kill(p)
                    raise subprocess.TimeoutExpired(argv, timeout_s)
                if not sel.select(left):
                    continue
                b = os.read(fd, 65536)
                if not b:
                    break
                total += len(b)
                if total > cap:
                    _kill(p)
                    raise BoundExceeded()
                chunks.append(b)
            left = deadline - time.monotonic()
            try:
                rc = p.wait(timeout=max(left, 0.01))
            except subprocess.TimeoutExpired:
                _kill(p)
                raise
        finally:
            sel.close()
            p.stdout.close()
            if p.poll() is None:
                _kill(p)
        errf.seek(0)
        return rc, b"".join(chunks), errf.read(4096)


class Reconcile(object):
    def __init__(self, view, cfg, cfg_error, now):
        self.v, self.cfg, self.cfg_error, self.now = view, cfg, cfg_error, now
        self.findings, self.infos, self.inconclusive = [], [], []
        self.counts = {}
        self.m1_detail = "not-configured"

    def finding(self, check, text, wake=True):
        self.findings.append((check, ("" if wake else "(log-only) ") + text, wake))

    def machine_cfg(self, label):
        return (self.cfg or {}).get("machines", {}).get(label)

    # ---- W1 -------------------------------------------------------------------------
    def check_w1(self):
        n = 0
        for path in self.v.files("watches"):
            rid = os.path.basename(path)[:-5]
            try:
                w = self.v.read_json(path)
                if not isinstance(w, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                self.finding("W1", "watch %s unreadable (%s): the watcher ignores it; fix or close it"
                             % (rid, type(e).__name__))
                n += 1
                continue
            closed = sv.ts(w.get("closed_at"))
            if closed is not None:
                if self.now >= closed + CLOSE_GRACE_S:
                    self.finding("W1", "watch %s closed %s ago and past the grace, but the watch file "
                                 "is still present: run `ackbird relay close %s` again"
                                 % (rid, mins(self.now - closed), rid), wake=False)
                    n += 1
                continue
            exp = sv.ts(w.get("expires_at"))
            if exp is None:
                self.finding("W1", "watch %s has no parseable expires_at (%r)" % (rid, w.get("expires_at")))
                n += 1
            elif exp < self.now:
                man = self.v.manifest(rid)
                status = "absent" if man is None else ("closed" if man.get("closed_at") else "open")
                self.finding("W1", "watch %s expired %s ago (expires_at %s, mode=%s) but not closed; "
                             "manifest status=%s" % (rid, mins(self.now - exp), w.get("expires_at"),
                                                     w.get("mode"), status))
                n += 1
        self.counts["W1"] = n

    # ---- P1 -------------------------------------------------------------------------
    def check_p1(self, processed_ids):
        n = 0
        for path in self.v.files("pending"):
            eid = os.path.basename(path)[:-5]
            try:
                rec = self.v.read_json(path)
                if not isinstance(rec, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                self.finding("P1", "pending %s unreadable (%s)" % (eid, type(e).__name__))
                n += 1
                continue
            tail = " [already processed: gc leftover]" if eid in processed_ids else ""
            claimed = rec.get("claimed_at")
            if claimed is None:
                disc, src = sv.ts(rec.get("discovered_at")), "discovered_at"
                if disc is None:
                    try:
                        disc, src = os.stat(path).st_mtime, "file mtime"
                    except OSError as e:
                        # e.g. acked (unlinked) between the listing and the stat
                        self.inconclusive.append(("P1", "pending %s: no usable discovered_at and "
                                                  "stat failed (%s)" % (eid, type(e).__name__)))
                        continue
                age = self.now - disc
                if age > UNCLAIMED_MAX_S:
                    self.finding("P1", "pending %s unclaimed for %s (%s %s, state=%s, source=%s, wakes=%d)%s"
                                 % (eid, mins(age), src, sv.utc_iso(disc), rec.get("state"),
                                    rec.get("source"), len(rec.get("wakes") or []), tail))
                    n += 1
            else:
                c = sv.ts(claimed)
                if c is None:
                    self.finding("P1", "pending %s claimed_at unparseable (%r)%s" % (eid, claimed, tail))
                    n += 1
                elif self.now - c > CLAIMED_MAX_S:
                    self.finding("P1", "pending %s claimed %s but unacked for %s (state=%s)%s"
                                 % (eid, sv.utc_iso(c), mins(self.now - c), rec.get("state"), tail))
                    n += 1
        self.counts["P1"] = n

    # ---- M1 -------------------------------------------------------------------------
    def secondary_ids(self, since):
        """(set of event_ids, None) or (None, reason)."""
        fixture = os.environ.get(FIXTURE_ENV)
        if fixture:
            try:
                data = self.v.read_json(fixture)
            except (OSError, ValueError) as e:
                return None, "secondary fixture %s unusable: %s" % (fixture, type(e).__name__), "fixture"
            return self._ids(data) + ("fixture",)
        sec = (self.cfg or {}).get("secondary")
        argv = [sec["list_command"], "list", "--since", sv.utc_iso(since)]
        try:
            rc, stdout, stderr = bounded_run(argv, SECONDARY_OUTPUT_CAP, sec["timeout_s"])
        except BoundExceeded:
            return None, "secondary list output over the %d-byte bound (command killed)" \
                % SECONDARY_OUTPUT_CAP, "secondary"
        except subprocess.TimeoutExpired:
            return None, "secondary list timed out after %ds" % sec["timeout_s"], "secondary"
        except OSError as e:
            return None, "secondary list failed: %s" % (e.strerror or e), "secondary"
        if rc != 0:
            return None, "secondary list rc=%d: %s" % (
                rc, stderr.decode("utf-8", "replace").strip()[:160]), "secondary"
        try:
            data = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, "secondary list output not understood: %s" % (
                stdout.decode("utf-8", "replace").strip()[:160]), "secondary"
        return self._ids(data) + ("secondary",)

    def _ids(self, data):
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None, "secondary list is not a list"
        if len(items) > SECONDARY_MAX_ENTRIES:
            return None, "secondary list over the %d-entry bound" % SECONDARY_MAX_ENTRIES
        ids = set()
        for it in items:
            eid = it.get("event_id") if isinstance(it, dict) else None
            if isinstance(eid, str) and EVENT_ID_RE.match(eid):
                ids.add(eid)
        return ids, None

    def check_m1(self, records):
        if not os.environ.get(FIXTURE_ENV) and not (self.cfg or {}).get("secondary"):
            if self.cfg_error:
                self.inconclusive.append(("M1", "config unusable: %s" % self.cfg_error))
                self.m1_detail = "inconclusive"
            return
        window = [r for r in records if sv.ts(r.get("processed_at")) is not None
                  and self.now - sv.ts(r["processed_at"]) <= M1_WINDOW_S]
        judged = [r for r in window if self.now - sv.ts(r["processed_at"]) > M1_GRACE_S]
        ids, err, source = self.secondary_ids(self.now - M1_WINDOW_S - 86400)
        if err:
            self.inconclusive.append(("M1", err))
            self.m1_detail = "inconclusive(window:%d)" % len(window)
            return
        missing = sorted({r["event_id"] for r in judged if isinstance(r.get("event_id"), str)} - ids)
        self.m1_detail = "window:%d,judged:%d,recent:%d,missing:%d,source:%s" % (
            len(window), len(judged), len(window) - len(judged), len(missing), source)
        if len(missing) >= M1_MIN_MISSING:
            self.finding("M1", "%d processed events in the last 7 days have no secondary copy "
                         "(>= %d = sender-side fault): %s" % (len(missing), M1_MIN_MISSING, ", ".join(missing)))
            self.counts["M1"] = 1
            return
        if missing:
            self.infos.append(("M1", "1 processed event without a secondary copy (below the threshold "
                                     "of %d): %s" % (M1_MIN_MISSING, missing[0])))
        self.counts["M1"] = 0

    # ---- L1 -------------------------------------------------------------------------
    def check_l1(self):
        today = datetime.datetime.fromtimestamp(self.now, datetime.timezone.utc).date()
        n = 0
        for path in self.v.files("relays"):
            rid = os.path.basename(path)[:-5]
            if not RELAY_ID_RE.match(rid):
                continue
            try:
                m = self.v.read_json(path)
                if not isinstance(m, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                self.finding("L1", "manifest %s unreadable (%s)" % (rid, type(e).__name__), wake=False)
                n += 1
                continue
            if m.get("closed_at"):
                continue
            opened = sv.ts(m.get("opened_at"))
            if opened is not None:
                d, src = datetime.datetime.fromtimestamp(opened, datetime.timezone.utc).date(), "opened_at"
            else:
                try:
                    d, src = datetime.date(int(rid[:4]), int(rid[4:6]), int(rid[6:8])), "relay-id date"
                except ValueError:
                    continue
            age = (today - d).days
            if age > L1_MAX_AGE_DAYS:
                exp = sv.ts(m.get("expires_at"))
                status = "expired" if exp is not None and exp <= self.now else "open"
                self.finding("L1", "manifest %s status=%s, %s %s (%d days): close it with "
                             "`ackbird relay close %s`" % (rid, status, src, d.isoformat(), age, rid),
                             wake=False)
                n += 1
        self.counts["L1"] = n

    # ---- H1 -------------------------------------------------------------------------
    def check_h1(self):
        n = 0
        for path in self.v.files("watch-health"):
            label = os.path.basename(path)[:-5]
            try:
                h = self.v.read_json(path)
                if not isinstance(h, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                self.finding("H1", "health file for %s unreadable (%s)" % (label, type(e).__name__))
                n += 1
                continue
            if h.get("disabled_reason"):
                self.finding("H1", "machine %s is disabled (%s since %s): the watcher no longer polls it; "
                             "a human must check, then clear disabled_reason in watch-health/%s.json"
                             % (label, h["disabled_reason"], h.get("last_error_at"), label))
                n += 1
            mc = self.machine_cfg(label)
            limit = mc["health_incident_s"] if mc else DEFAULT_HEALTH_INCIDENT_S
            ff = sv.ts(h.get("adapter_first_failure_at"))
            if ff is not None and self.now - ff > limit:
                self.finding("H1", "wake adapter for %s failing for %s (> %d s; last %s, rc %s): wakes "
                             "and incidents for this machine are not reaching anyone"
                             % (label, mins(self.now - ff), limit, h.get("adapter_last_status"),
                                h.get("adapter_last_rc")))
                n += 1
        self.counts["H1"] = n

    # ---- I1 -------------------------------------------------------------------------
    def check_i1(self):
        n = 0
        for iid, rec, reported, mtime in self.v.incidents():
            if reported:
                continue
            created = sv.ts((rec or {}).get("created_at"))
            if created is None:
                created = mtime
            if created is None or self.now - created < I1_MIN_AGE_S:
                continue
            wake = iid.startswith(I1_WAKE_PREFIXES)
            summary = (rec or {}).get("summary") if rec else "(unreadable incident file)"
            self.finding("I1", "incident %s unreported for %s (machine=%s): %s"
                         % (iid, mins(self.now - created), (rec or {}).get("machine"),
                            " ".join(str(summary)[:200].split())), wake=wake)
            n += 1
        self.counts["I1"] = n

    # ---- C1 -------------------------------------------------------------------------
    def check_c1(self, processed_ids):
        n = 0
        for path in self.v.files("relays"):
            rid = os.path.basename(path)[:-5]
            if not RELAY_ID_RE.match(rid):
                continue
            m = self.v.manifest(rid)
            closed = sv.ts((m or {}).get("closed_at"))
            if closed is None or not 0 <= self.now - closed <= C1_WINDOW_S:
                continue
            mc = self.machine_cfg(m.get("machine"))
            if mc is None:
                self.inconclusive.append(("C1", "relay %s: machine %r not in config%s"
                                          % (rid, m.get("machine"),
                                             " (%s)" % self.cfg_error if self.cfg_error else "")))
                continue
            known = {e for e in processed_ids if e.startswith(rid + ".")} | set(self.v.pending_ids(rid))
            err, lines, stderr, _ = probe.one_shot(mc, [(rid, known)])
            if err:
                self.inconclusive.append(("C1", "relay %s: probe failed (%s) %s"
                                          % (rid, err, " ".join(stderr.split())[:120])))
                continue
            late = sorted(l.get("event_id") for l in lines if l.get("type") in ("event", "bad")
                          and l.get("relay_id") == rid and l.get("event_id") not in known)
            if late:
                self.finding("C1", "late event after close: relay %s (closed %s) has %d event(s) not "
                             "processed or pending: %s" % (rid, sv.utc_iso(closed), len(late), ", ".join(late)))
                n += 1
        self.counts["C1"] = n

    # ---- run ------------------------------------------------------------------------
    def run(self):
        if not os.path.isdir(self.v.state):
            for c in ("W1", "P1", "M1", "H1", "I1", "C1"):
                self.inconclusive.append((c, "state dir %s missing" % self.v.state))
            self.m1_detail = "inconclusive"
        else:
            self.check_w1()
            try:
                records = self.v.processed()
            except (OSError, ValueError) as e:
                records = None
                self.inconclusive.append(("M1", "processed.jsonl unreadable: %s" % type(e).__name__))
                self.m1_detail = "inconclusive"
            ids = {r.get("event_id") for r in records or []}
            self.check_p1(ids)
            if records is not None:
                self.check_m1(records)
            self.check_l1()
            self.check_h1()
            self.check_i1()
            if records is None:
                self.inconclusive.append(("C1", "processed.jsonl unreadable"))
            else:
                self.check_c1(ids)
        inc = sorted({c for c, _ in self.inconclusive})
        wake = any(w for _, _, w in self.findings)
        rc = 1 if wake else (2 if inc else 0)
        return rc, inc

    def report(self, rc, inc, out):
        for check, text, _ in self.findings:
            out.write("FINDING %s: %s\n" % (check, text))
        for check, text in self.infos:
            out.write("INFO %s: %s\n" % (check, text))
        for check, reason in self.inconclusive:
            out.write("INCONCLUSIVE %s: %s\n" % (check, reason))
        result = {0: "clean", 1: "findings", 2: "inconclusive"}[rc]
        cstr = ",".join("%s:%s" % (c, "-" if self.counts.get(c) is None else self.counts[c]) for c in CHECKS)
        date = sv.utc_date(self.now)
        out.write("reconcile %s result=%s counts=%s inconclusive=%s m1=%s\n"
                  % (date, result, cstr, ",".join(inc), self.m1_detail))
        out.write(json.dumps({"date": date, "result": result, "rc": rc,
                              "counts": {c: self.counts.get(c) for c in CHECKS},
                              "inconclusive": [{"check": c, "reason": r} for c, r in self.inconclusive],
                              "findings": [{"check": c, "text": t, "wake": w} for c, t, w in self.findings],
                              "info": [{"check": c, "text": t} for c, t in self.infos],
                              "m1": self.m1_detail}, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    if argv:
        sys.stderr.write("%s: takes no arguments\n" % PROG)
        return 2
    try:
        now = sv.now()
    except sv.NowError as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    cfg, cfg_error = None, None
    path = cfgmod.default_path()
    if os.path.exists(path):
        try:
            cfg = cfgmod.load(path)
        except cfgmod.ConfigError as e:
            cfg_error = str(e)
    r = Reconcile(sv.View(), cfg, cfg_error, now)
    rc, inc = r.run()
    r.report(rc, inc, sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main())
