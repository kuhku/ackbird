"""ackbird watch: the host-independent watcher core (docs/protocol.md, spec/wake-adapter.md).

Usage:
  ackbird watch --once --machine M --owner O [--dry-run]
      one run; prints the decision JSON on stdout
  ackbird watch --loop --machine M --owner O [--interval S] [--max-runs N]
      the same run, repeated (daemon; supervise it with systemd/launchd)

One run, for one (machine, owner):
  1. Active watches: watches/*.json for this machine and owner, mode
     live|shadow, not expired, not past the close grace. None -> silent, with
     no SSH call and no adapter call (expired watches raise one incident).
  2. Health/backoff gate (watch-health/<machine>.json): a machine disabled by
     a host-key or auth failure is never polled again until a human clears
     it; after other failures, back off 5 s -> 300 s.
  3. One long-poll: `<ssh_command> -o BatchMode=yes -o StrictHostKeyChecking=yes
     [-F ssh_config] <ssh_alias>` with the wait request on stdin (the forced
     command on the sender runs `ackbird wait`). exclude = processed ∪
     pending-with-inbox ∪ rejected.
  4. Each event -> `state register outbox`. Shadow: note-wake shadow + log
     would_wake. Live: the wake is owed. bad lines and rejected envelopes are
     quarantined with one incident each.
  5. gc, then the re-wake pass over this owner's pending records: unclaimed
     re-wake at +180 s and +600 s (3 wakes max), then escalate; claimed but
     unacked: one resume wake 20 min after claim, then escalate. Escalation
     raises one incident (first-come file) in live mode.
  6. Live delivery: owed wakes + unreported incidents of this machine/owner go
     to the wake adapter as one batch. note-wake is recorded ONLY after the
     adapter handed off (exit 0); otherwise the wake stays owed and no wake
     budget is consumed.
Every log line and the health file carry "boundary":"none-TRIAL" when the
machine is configured as a trial (no boundary).
"""
import datetime
import errno
import fcntl
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback

from ackbird import config as cfgmod
from ackbird import probe as probemod
from ackbird.adapters import wake as wakemod
from ackbird.envelope import EVENT_ID_RE, KINDS, RELAY_ID_RE, TOKEN_RE
from ackbird.manifest import CLOSE_GRACE_S, parse_ts as parse_dt
from ackbird.state import default_state_dir, write_excl as _write_excl, write_replace

PROG = "ackbird watch"
LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REWAKE_2_S, REWAKE_3_S, ESCALATE_S = 180, 600, 600
CLAIM_RESUME_S = 1200
MAX_WAKES = 3
BACKOFF = [5, 10, 20, 40, 80, 160, 300]
POLL_MS, COALESCE_MS, MAX_EVENTS = 500, 1000, 20
MAX_INCIDENTS_PER_BATCH = 50
TRIAL = "none-TRIAL"


def parse_ts(s):
    dt = parse_dt(s)
    return dt.timestamp() if dt is not None else None


classify = probemod.classify  # re-exported for callers of the build-2 API


class TrialRefused(Exception):
    """Live watches on a none-TRIAL machine without ack_trial = true."""


class Watcher(object):
    def __init__(self, state_dir, cfg, machine, owner, dry=False, out=None):
        self.state = state_dir
        self.cfg = cfg
        self.mcfg = cfg["machines"][machine]
        self.wcfg = cfg.get("wake")
        self.machine = machine
        self.owner = owner
        self.dry = dry
        self.out = out or sys.stdout
        self.trial = self.mcfg["boundary"] == TRIAL
        self.health_incident_s = self.mcfg["health_incident_s"]

    # ---- small helpers ------------------------------------------------------------
    def p(self, *parts):
        return os.path.join(self.state, *parts)

    def iso(self, t=None):
        return datetime.datetime.fromtimestamp(self.now if t is None else t,
                                               datetime.timezone.utc).isoformat()

    def log(self, event, **kw):
        if self.dry:
            return
        rec = dict(kw, at=self.iso(time.time()), run_at=self.iso(), event=event,
                   machine=self.machine, owner=self.owner)
        if self.trial:
            rec["boundary"] = TRIAL
        os.makedirs(self.p("logs"), mode=0o700, exist_ok=True)
        day = datetime.datetime.fromtimestamp(self.now, datetime.timezone.utc).strftime("%Y%m%d")
        with open(self.p("logs", "watch-%s-%s.jsonl" % (self.machine, day)), "a",
                  encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")

    def write_excl(self, path, obj):
        if self.dry:
            return False
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        return _write_excl(path, obj)

    def incident(self, key, summary, **detail):
        key = re.sub(r"[^A-Za-z0-9._-]", "_", key)
        rec = {"id": key, "created_at": self.iso(), "machine": self.machine, "owner": self.owner,
               "summary": summary, "detail": detail}
        if self.trial:
            rec["boundary"] = TRIAL
        if self.write_excl(self.p("incidents", key + ".json"), rec):
            self.log("incident", id=key, summary=summary)

    def st(self, *args, stdin=None):
        """Run `ackbird state ...` (the only writer of pending/processed)."""
        if self.dry:
            return 0, "DRY"
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from ackbird import state; "
                "sys.exit(state.main(sys.argv[2:]))")
        r = subprocess.run([sys.executable, "-I", "-c", code, LIB] + list(args),
                           input=(stdin or "").encode("utf-8"), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=dict(os.environ, ACKBIRD_STATE_DIR=self.state))
        out = r.stdout.decode("utf-8", "replace").strip()
        if r.returncode not in (0, 1):
            self.log("state_error", args=list(args), rc=r.returncode,
                     stderr=r.stderr.decode("utf-8", "replace")[-400:])
        return r.returncode, out

    def read_processed_ids(self):
        try:
            with open(self.p("processed.jsonl"), encoding="utf-8") as f:
                lines = [l for l in f.read().split("\n") if l.strip()]
        except OSError:
            return set()
        out = set()
        for i, line in enumerate(lines):
            try:
                out.add(json.loads(line)["event_id"])
            except (ValueError, KeyError, TypeError):
                if i == len(lines) - 1:
                    break
                raise
        return out

    # ---- 1. watches ------------------------------------------------------------------
    def active_watches(self):
        active = {}
        for path in sorted(glob.glob(self.p("watches", "*.json"))):
            rid = os.path.basename(path)[:-5]
            try:
                with open(path, encoding="utf-8") as f:
                    w = json.load(f)
                if not isinstance(w, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError):
                self.incident("watch-unreadable-%s" % rid, "watch file unreadable: %s" % path)
                continue
            if w.get("machine") != self.machine or w.get("owner") != self.owner:
                continue
            if not RELAY_ID_RE.match(rid) or w.get("relay_id", rid) != rid:
                self.incident("watch-invalid-%s" % rid,
                              "watch file relay_id invalid/mismatch: %s" % path)
                continue
            if w.get("mode") not in ("live", "shadow"):
                continue
            closed = parse_ts(w.get("closed_at"))
            if closed is not None and self.now >= closed + CLOSE_GRACE_S:
                continue  # closed and past the grace: no longer polled
            exp = parse_ts(w.get("expires_at"))
            if exp is None or exp <= self.now:
                self.incident("watch-expired-%s" % rid,
                              "watch %s expired (expires_at %s) but not closed"
                              % (rid, w.get("expires_at")),
                              relay_id=rid, expires_at=w.get("expires_at"))
                continue
            active[rid] = w
        return active

    # ---- health ----------------------------------------------------------------------
    def load_health(self):
        try:
            with open(self.p("watch-health", self.machine + ".json"), encoding="utf-8") as f:
                h = json.load(f)
            if not isinstance(h, dict):
                h = {}
        except (OSError, ValueError):
            h = {}
        h.setdefault("consecutive_failures", 0)
        h["last_run_at"] = self.iso()
        if self.trial:
            h["boundary"] = TRIAL
        else:
            h.pop("boundary", None)
        return h

    def save_health(self):
        if self.dry:
            return
        os.makedirs(self.p("watch-health"), mode=0o700, exist_ok=True)
        write_replace(self.p("watch-health", self.machine + ".json"), self.health)

    # ---- 3. long-poll ---------------------------------------------------------------
    def exclude_set(self):
        excl = self.read_processed_ids()
        for p in glob.glob(self.p("pending", "*.json")):
            name = os.path.basename(p)
            if os.path.exists(self.p("inbox", name)):
                excl.add(name[:-5])
        for p in glob.glob(self.p("quarantine", "*.rejected.*.json")):
            excl.add(os.path.basename(p).split(".rejected.", 1)[0])
        return {e for e in excl if EVENT_ID_RE.match(e)}

    def ssh_argv(self):
        return probemod.ssh_argv(self.mcfg)

    def poll(self, active):
        excl = self.exclude_set()
        req = probemod.request([(rid, {e for e in excl if e.startswith(rid + ".")})
                                for rid in sorted(active)],
                               self.mcfg["wait_timeout_s"], POLL_MS, COALESCE_MS, MAX_EVENTS)
        return probemod.run(self.mcfg, req, self.mcfg["ssh_cap_s"])

    def update_health(self, err_class, stderr):
        h = self.health
        if err_class is None:
            h.update(last_ok_at=self.iso(), consecutive_failures=0, last_error_class=None,
                     next_attempt_at=None, first_failure_at=None)
            return
        n = h["consecutive_failures"] = h["consecutive_failures"] + 1
        h["last_error_class"] = err_class
        h["last_error_at"] = self.iso()
        if not h.get("first_failure_at"):
            h["first_failure_at"] = self.iso()
        if err_class in ("hostkey", "auth"):
            h["disabled_reason"] = err_class
            h["next_attempt_at"] = None
            self.incident("watch-disabled-%s-%s" % (self.machine, err_class),
                          "watch %s stopped: SSH %s failure; a human must check "
                          "(host keys are never accepted automatically)" % (self.machine, err_class),
                          stderr=stderr[-300:])
        else:
            h["next_attempt_at"] = self.iso(self.now + BACKOFF[min(n, len(BACKOFF)) - 1])
        ff = parse_ts(h["first_failure_at"]) or self.now
        if time.time() - ff >= self.health_incident_s:
            self.incident("watch-health-%s-%s" % (self.machine, h["first_failure_at"][:19]),
                          "watch %s failing for >= %d s with active watches (last %s)"
                          % (self.machine, self.health_incident_s, err_class),
                          consecutive_failures=n)

    # ---- 4. events -------------------------------------------------------------------
    def handle_lines(self, lines, active, owed, counts):
        for obj in lines:
            t, rid = obj.get("type"), obj.get("relay_id")
            if t not in ("event", "bad") or rid not in active:
                continue
            eid = obj.get("event_id")
            if not isinstance(eid, str) or not EVENT_ID_RE.match(eid) \
                    or not eid.startswith(rid + "."):
                continue  # wait only returns valid ids; anything else is ignored
            mode = active[rid]["mode"]
            sha12 = re.sub(r"[^0-9a-f]", "", str(obj.get("sha256") or ""))[:12]
            if t == "bad":
                counts["bad"] += 1
                if self.write_excl(self.p("quarantine", "%s.bad.%s.json" % (eid, sha12)),
                                   dict(obj, quarantined_at=self.iso(), machine=self.machine)):
                    self.log("bad", relay_id=rid, event_id=eid, reason=obj.get("reason"))
                self.incident("bad-%s-%s" % (eid, sha12),
                              "unreadable outbox event %s on %s (%s)"
                              % (eid, self.machine, obj.get("reason")),
                              relay_id=rid, event_id=eid)
                continue
            counts["events"] += 1
            body = json.dumps(obj.get("envelope"), ensure_ascii=False)
            rc, res = self.st("register", "outbox", stdin=body)
            self.log("register", relay_id=rid, event_id=eid, result=res, rc=rc, mode=mode)
            if rc == 2 and not self.dry:
                # rejected by register (not strict JSON, oversize, bad ids):
                # quarantine once, exclude from later polls, one incident.
                self.write_excl(self.p("quarantine", "%s.rejected.%s.json" % (eid, sha12)),
                                dict(obj, quarantined_at=self.iso(), machine=self.machine,
                                     reason="register_rejected"))
                self.incident("rejected-%s-%s" % (eid, sha12),
                              "outbox event %s on %s rejected by register" % (eid, self.machine),
                              relay_id=rid, event_id=eid)
                continue
            if res == "DRY":
                if mode == "live":
                    owed.append((eid, "initial", 0))  # reported as would_wake only
                continue
            if res == "CREATED":
                counts["created"] += 1
                if mode == "shadow":
                    self.st("note-wake", eid, "initial", "shadow")
                    self.log("would_wake", event_id=eid, kind="initial")
                else:
                    owed.append((eid, "initial", 0))
            elif res == "CONFLICT":
                self.incident("conflict-%s" % eid,
                              "same event_id with different payload: %s (quarantined)" % eid,
                              relay_id=rid, event_id=eid)

    # ---- 5. re-wake pass ---------------------------------------------------------------
    def rewake_pass(self, active, owed):
        self.st("gc")
        fresh = {e for e, _, _ in owed}
        for path in sorted(glob.glob(self.p("pending", "*.json"))):
            try:
                with open(path, encoding="utf-8") as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            eid, rid = rec.get("event_id"), rec.get("relay_id")
            if rid not in active or eid in fresh or rec.get("state") == "escalated":
                continue
            mode = active[rid]["mode"]
            wakes = rec.get("wakes") or []
            n = len(wakes)
            last = parse_ts(wakes[-1].get("at")) if wakes else parse_ts(rec.get("discovered_at"))
            last = last or self.now
            action = None
            claimed = parse_ts(rec.get("claimed_at"))
            if claimed is None:
                if n == 0:
                    action = "initial"  # owed: adapter failed, other route, or crash
                elif n == 1 and self.now - last >= REWAKE_2_S:
                    action = "rewake"
                elif n == 2 and self.now - last >= REWAKE_3_S:
                    action = "rewake"
                elif n >= MAX_WAKES and self.now - last >= ESCALATE_S:
                    action = "escalate"
            else:
                resumes = [w for w in wakes if w.get("kind") == "resume"]
                if not resumes and self.now - claimed >= CLAIM_RESUME_S:
                    action = "resume" if n < MAX_WAKES else "escalate"
                elif resumes and self.now - (parse_ts(resumes[-1].get("at")) or self.now) \
                        >= CLAIM_RESUME_S:
                    action = "escalate"
            if action is None:
                continue
            if action == "escalate":
                self.st("set-state", eid, "escalated")
                if mode == "shadow":
                    self.log("would_escalate", event_id=eid, wakes=n)
                else:
                    self.log("escalate", event_id=eid, wakes=n)
                    self.incident("escalated-%s" % eid,
                                  "event %s (%s) not acked after %d wake(s)" % (eid, rid, n),
                                  relay_id=rid, event_id=eid, owner=self.owner)
                continue
            if mode == "shadow":
                self.st("note-wake", eid, action, "shadow")
                self.log("would_wake", event_id=eid, kind=action, wake_no=n + 1)
            else:
                owed.append((eid, action, n))

    # ---- 6. delivery ---------------------------------------------------------------------
    def wake_entry(self, eid, kind, n):
        ip = self.p("inbox", eid + ".json")
        env = {}
        try:
            with open(ip, encoding="utf-8") as f:
                env = json.load(f)
            if not isinstance(env, dict):
                env = {}
        except (OSError, ValueError):
            pass
        ek = env.get("kind")
        return {"type": "event", "event_id": eid, "relay_id": eid.split(".", 1)[0],
                "run_id": env.get("run_id") if isinstance(env.get("run_id"), str) else None,
                "kind": kind, "wake_no": n + 1,
                "event_kind": ek if ek in KINDS else None,
                "summary": wakemod.clean_summary(env.get("summary")), "inbox_path": ip}

    def unreported_incidents(self):
        out = []
        for path in sorted(glob.glob(self.p("incidents", "*.json"))):
            if os.path.exists(path[:-5] + ".reported"):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("machine") != self.machine \
                    or rec.get("owner") != self.owner:
                continue
            out.append({"type": "incident", "id": os.path.basename(path)[:-5],
                        "summary": wakemod.clean_summary(rec.get("summary")),
                        "created_at": rec.get("created_at")})
            if len(out) >= MAX_INCIDENTS_PER_BATCH:
                break
        return out

    def mark_reported(self, incidents):
        for i in incidents:
            path = self.p("incidents", i["id"] + ".reported")
            with open(path, "a", encoding="utf-8") as f:
                f.write("reported_at %s\n" % self.iso(time.time()))

    def adapter_failed(self, result):
        h = self.health
        n = h["adapter_consecutive_failures"] = h.get("adapter_consecutive_failures", 0) + 1
        h["adapter_last_status"] = result.status
        h["adapter_last_rc"] = result.rc
        if not h.get("adapter_first_failure_at"):
            h["adapter_first_failure_at"] = self.iso()
        if result.status == wakemod.FAILED:
            h["adapter_next_attempt_at"] = self.iso(self.now + BACKOFF[min(n, len(BACKOFF)) - 1])
        else:
            h["adapter_next_attempt_at"] = None
        ff = parse_ts(h["adapter_first_failure_at"]) or self.now
        if time.time() - ff >= self.health_incident_s:
            self.incident("adapter-failing-%s-%s" % (self.machine, h["adapter_first_failure_at"][:19]),
                          "wake adapter for %s failing for >= %d s (last %s, rc %s)"
                          % (self.machine, self.health_incident_s, result.status, result.rc),
                          consecutive_failures=n)

    def adapter_ok(self):
        for k in ("adapter_consecutive_failures", "adapter_first_failure_at",
                  "adapter_next_attempt_at", "adapter_last_status", "adapter_last_rc"):
            self.health.pop(k, None)

    def commit_wakes(self, owed, incidents):
        """After a hand-off: consume wake budget and mark incidents reported."""
        for eid, kind, n in owed:
            self.st("note-wake", eid, kind, "live")
            self.log("wake", event_id=eid, kind=kind, wake_no=n + 1)
        self.mark_reported(incidents)

    # ---- one run ----------------------------------------------------------------------------
    def decision(self, decision, reason, **kw):
        d = {"decision": decision, "reason": reason, "machine": self.machine, "owner": self.owner}
        d.update(kw)
        if self.trial:
            d["boundary"] = TRIAL
        return d

    def trial_guard(self, active):
        """Proposal 6.3: a machine without a boundary (none-TRIAL) runs live
        watches only if the config says ack_trial = true. Shadow is unaffected."""
        if not self.trial or self.mcfg.get("ack_trial"):
            return
        live = sorted(r for r, w in active.items() if w.get("mode") == "live")
        if not live:
            return
        msg = ("live watch(es) %s refused: machine %s is configured boundary = \"none-TRIAL\" "
               "(the polling key is not confined); set ack_trial = true in [machine.%s] to accept "
               "that, or install the boundary" % (", ".join(live), self.machine, self.machine))
        self.log("trial_refused", relays=live)
        if not self.dry:
            self.health = self.load_health()
            self.health["trial_refused_at"] = self.iso()
            self.health["note"] = msg
            self.save_health()
        raise TrialRefused(msg)

    def run_lock(self):
        if not self.dry:
            os.makedirs(self.p("watch-locks"), mode=0o700, exist_ok=True)
        path = self.p("watch-locks", "%s-%s.lock" % (
            self.machine, hashlib.sha256(self.owner.encode("utf-8")).hexdigest()[:12]))
        flags = os.O_RDWR | (0 if self.dry else os.O_CREAT)
        try:
            fd = os.open(path, flags, 0o600)
        except OSError:
            return -1  # dry run before any real run: nothing to lock against
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return None
            raise
        return fd

    def run_once(self):
        self.now = time.time()
        active = self.active_watches()
        if not active:
            return self.decision("silent", "no active watch for %s/%s" % (self.machine, self.owner))
        self.trial_guard(active)
        lock = self.run_lock()
        if lock is None:
            return self.decision("silent", "another run for %s/%s is in progress"
                                 % (self.machine, self.owner))
        try:
            return self._run(active)
        finally:
            if lock >= 0:
                os.close(lock)

    def _run(self, active):
        self.health = self.load_health()
        skip = None
        if self.health.get("disabled_reason"):
            skip = "disabled:" + self.health["disabled_reason"]
        elif self.health.get("next_attempt_at") and \
                (parse_ts(self.health["next_attempt_at"]) or 0) > self.now:
            skip = "backoff"
        owed, counts = [], {"events": 0, "created": 0, "bad": 0}
        if skip is None:
            err, lines, stderr, ms = self.poll(active)
            self.update_health(err, stderr)
            self.save_health()
            self.log("run", ok=err is None, error_class=err, elapsed_ms=ms, relays=sorted(active),
                     stderr=stderr[-200:] if err else None)
            if err is None:
                self.handle_lines(lines, active, owed, counts)
        else:
            self.save_health()
            self.log("skip", reason=skip)
        self.rewake_pass(active, owed)

        modes = ",".join(sorted({w["mode"] for w in active.values()}))
        summary = "%s: %s; events %d, created %d, bad %d, mode(s) %s" % (
            self.machine, skip or "polled", counts["events"], counts["created"], counts["bad"], modes)
        if self.dry:
            return self.decision("silent", summary, dry_run=True,
                                 would_wake=[e for e, _, _ in owed])
        any_live = any(w["mode"] == "live" for w in active.values())
        incidents = self.unreported_incidents() if any_live else []
        if not owed and not incidents:
            return self.decision("silent", summary, counts=counts)
        nat = parse_ts(self.health.get("adapter_next_attempt_at"))
        if nat is not None and nat > self.now:
            self.log("adapter_backoff", owed=[e for e, _, _ in owed])
            return self.decision("silent", summary + "; wake adapter in backoff",
                                 counts=counts, owed=[e for e, _, _ in owed])
        batch = wakemod.build_batch(self.iso(), self.machine, self.owner,
                                    [self.wake_entry(e, k, n) for e, k, n in owed], incidents,
                                    boundary=TRIAL if self.trial else None)
        ids = [w["event_id"] for w in batch["wakes"]]
        reason = "relay events on %s: %s" % (self.machine, ", ".join(ids)) if ids else \
            "relay incidents on %s: %d new" % (self.machine, len(incidents))
        adapter = self.wcfg["adapter"] if self.wcfg else None
        if adapter == "decision":
            # The decision JSON is the hand-off (a host runtime that consumes
            # stdout synchronously, e.g. adapters/wake-muse-hooks/): print first,
            # then record the wakes.
            d = self.decision("wake", reason, adapter="decision", handed_off=True,
                              counts=counts, batch=batch)
            self.out.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n")
            self.out.flush()
            d["_printed"] = True
            self.commit_wakes(owed, incidents)
            self.adapter_ok()
            self.save_health()
            self.log("handed_off", batch_id=batch["batch_id"], adapter="decision", events=ids,
                     incidents=[i["id"] for i in incidents])
            return d
        res = wakemod.run(self.wcfg, batch, self.state, self.cfg.get("path"))
        self.log("adapter", batch_id=batch["batch_id"], adapter=adapter, events=ids,
                 incidents=[i["id"] for i in incidents], **res.as_log())
        if res.status == wakemod.HANDED_OFF:
            self.commit_wakes(owed, incidents)
            self.adapter_ok()
            self.save_health()
            return self.decision("wake", reason, adapter=adapter, handed_off=True,
                                 counts=counts, batch=batch)
        self.adapter_failed(res)
        self.save_health()
        return self.decision("silent", summary + "; wake adapter %s (rc %s), wake still owed"
                             % (res.status, res.rc), adapter=adapter, handed_off=False,
                             counts=counts, owed=ids, batch=batch)


# ---- CLI ------------------------------------------------------------------------------

USAGE = ("usage: ackbird watch --once --machine M --owner O [--dry-run]\n"
         "       ackbird watch --loop --machine M --owner O [--interval S] [--max-runs N]")


def fail(msg, code=2):
    sys.stderr.write(PROG + ": " + msg + "\n")
    return code


def parse_args(argv):
    o = {"once": False, "loop": False, "machine": None, "owner": None, "dry": False,
         "interval": 5, "max_runs": None}
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--once":
            o["once"] = True
        elif a == "--loop":
            o["loop"] = True
        elif a == "--dry-run":
            o["dry"] = True
        elif a in ("--machine", "--owner", "--interval", "--max-runs"):
            if not args:
                raise ValueError("%s needs a value" % a)
            v = args.pop(0)
            if a in ("--interval", "--max-runs"):
                if not re.match(r"^[0-9]{1,6}\Z", v) or int(v) < 1:
                    raise ValueError("%s must be a positive integer" % a)
                o[a[2:].replace("-", "_")] = int(v)
            else:
                o[a[2:]] = v
        elif a in ("-h", "--help"):
            o["help"] = True
            return o
        else:
            raise ValueError("unknown argument %r" % (a,))
    if o["once"] == o["loop"]:
        raise ValueError("exactly one of --once / --loop is required")
    if not o["machine"] or not o["owner"]:
        raise ValueError("--machine and --owner are required")
    if not TOKEN_RE.match(o["owner"]):
        raise ValueError("--owner must match %s" % TOKEN_RE.pattern)
    if o["dry"] and o["loop"]:
        raise ValueError("--dry-run is only valid with --once")
    return o


def main(argv=None):
    try:
        o = parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as e:
        return fail("%s\n%s" % (e, USAGE))
    if o.get("help"):
        sys.stdout.write(USAGE + "\n")
        return 0
    try:
        cfg = cfgmod.load()
    except cfgmod.ConfigError as e:
        return fail("config: %s" % e)
    if o["machine"] not in cfg["machines"]:
        return fail("machine %r is not configured in %s" % (o["machine"], cfg["path"]))
    if o["loop"] and cfg.get("wake") and cfg["wake"]["adapter"] == "decision":
        return fail("the decision adapter only works with --once (the decision is the hand-off)")
    if o["once"] and cfg.get("wake") and cfg["wake"]["adapter"] == "jsonl" \
            and cfg["wake"]["path"] == "-":
        return fail("jsonl path \"-\" (stdout) is only valid with --loop: with --once, stdout "
                    "is reserved for the decision JSON")
    w = Watcher(default_state_dir(), cfg, o["machine"], o["owner"], dry=o["dry"])
    if o["once"]:
        return run_and_print(w)
    stop = []
    signal.signal(signal.SIGTERM, lambda *a: stop.append(1))
    signal.signal(signal.SIGINT, lambda *a: stop.append(1))
    runs = 0
    while not stop:
        try:
            d = w.run_once()
            if d.get("decision") == "wake":
                sys.stderr.write("%s: %s\n" % (PROG, d["reason"]))
        except TrialRefused as e:
            sys.stderr.write("%s: %s\n" % (PROG, e))
            return 2
        except Exception:
            sys.stderr.write(traceback.format_exc())
        runs += 1
        if o["max_runs"] and runs >= o["max_runs"]:
            break
        t_end = time.time() + o["interval"]
        while not stop and time.time() < t_end:
            time.sleep(0.1)
    return 0


def run_and_print(w):
    try:
        d = w.run_once()
    except TrialRefused as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    except Exception as e:
        try:
            w.log("internal_error", error="%s: %s" % (type(e).__name__, e),
                  traceback=traceback.format_exc()[-2000:])
        except Exception:
            pass
        d = w.decision("silent", "watch internal error: %s" % type(e).__name__)
        sys.stdout.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n")
        return 1
    if not d.pop("_printed", False):
        sys.stdout.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
