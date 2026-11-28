"""ackbird watchdog: the per-relay silence check (docs/checks.md).

Usage: ackbird watchdog --relay <relay_id>

The watcher works per event; the watchdog looks only for the ABSENCE of a
completion, per relay, once the manifest's expires_at has passed. It is
meant to be run by a scheduler at (or after) expires_at.

  not yet expired, or the relay is closed          -> SILENT (exit 0)
  (1) every run in the manifest has a terminal event (completed|error)
      in processed.jsonl                            -> SILENT (exit 0)
  (2) a pending record exists for the relay         -> one DELAYED finding,
      unless an incident for this relay already exists (the watcher's
      escalation, or this check's own earlier notice)
  (3) neither: one one-shot wait probe over the machine's ssh alias
      - an event not yet processed/pending          -> FOUND_UNPROCESSED
        (the normal wake path owns it from here: the watchdog neither
        registers nor wakes)
      - nothing                                     -> NO_COMPLETION_NOTICE,
        once per relay (first-come incident file)
      - probe failure                               -> PROBE_FAILED finding
Output: one line "<RESULT> <relay_id>: <text>". Exit 0 silent, 1 finding
printed, 2 usage / no manifest / config error. Incidents carry the
manifest's machine and owner, so the watcher's batch delivery and
reconcile I1 both see them.
ACKBIRD_NOW freezes "now" (tests).
"""
import os
import sys

from ackbird import config as cfgmod
from ackbird import probe
from ackbird import stateview as sv
from ackbird.envelope import RELAY_ID_RE
from ackbird.state import write_excl

PROG = "ackbird watchdog"
TERMINAL_KINDS = ("completed", "error")


def say(result, rid, text):
    sys.stdout.write("%s %s: %s\n" % (result, rid, text))


def incident(view, key, man, summary, now, **detail):
    os.makedirs(view.p("incidents"), mode=0o700, exist_ok=True)
    detail["relay_id"] = man["relay_id"]
    return write_excl(view.p("incidents", key + ".json"),
                      {"id": key, "created_at": sv.utc_iso(now), "machine": man.get("machine"),
                       "owner": man.get("owner"), "summary": summary, "detail": detail})


def terminal_runs(view, rid, processed):
    """run_ids that have a processed terminal event for this relay."""
    done = set()
    for eid, rec in processed.items():
        if not eid.startswith(rid + "."):
            continue
        env = view.inbox(eid)
        if env and env.get("kind") in TERMINAL_KINDS:
            done.add(rec.get("run_id") or env.get("run_id"))
    return done


def check(view, rid, cfg, now):
    man = view.manifest(rid)
    if man is None:
        sys.stderr.write("%s: no readable manifest for %s\n" % (PROG, rid))
        return 2
    if man.get("closed_at"):
        say("SILENT", rid, "relay closed")
        return 0
    exp = sv.ts(man.get("expires_at"))
    if exp is not None and now < exp:
        say("SILENT", rid, "not due until %s" % man.get("expires_at"))
        return 0
    processed = view.processed_map()
    runs = [r.get("run_id") for r in man.get("runs") or [] if isinstance(r, dict)]
    done = terminal_runs(view, rid, processed)
    if runs and all(r in done for r in runs):
        say("SILENT", rid, "all %d run(s) have a processed terminal event" % len(runs))
        return 0
    missing = [r for r in runs if r not in done]
    pend = view.pending_ids(rid)
    if pend:
        if view.incident_for_relay(rid):
            say("SILENT", rid, "pending %s; an incident for this relay already exists" % ", ".join(pend))
            return 0
        incident(view, "watchdog-delayed-%s" % rid, man,
                 "relay %s past expires_at with pending event(s) %s; runs without a terminal event: %s"
                 % (rid, ", ".join(pend), ", ".join(missing)), now, pending=pend, runs=missing)
        say("FINDING delayed", rid, "past expires_at %s; pending %s; runs without a terminal event: %s"
            % (man.get("expires_at"), ", ".join(pend), ", ".join(missing)))
        return 1
    mc = (cfg or {}).get("machines", {}).get(man.get("machine"))
    if mc is None:
        say("FINDING probe-failed", rid, "machine %r is not in the config: cannot probe" % man.get("machine"))
        return 1
    known = {e for e in processed if e.startswith(rid + ".")}
    err, lines, stderr, _ = probe.one_shot(mc, [(rid, known)])
    if err:
        say("FINDING probe-failed", rid, "one-shot probe failed (%s) %s"
            % (err, " ".join(stderr.split())[:160]))
        return 1
    found = sorted(l.get("event_id") for l in lines if l.get("type") in ("event", "bad")
                   and l.get("relay_id") == rid and l.get("event_id") not in known)
    if found:
        say("FINDING found-unprocessed", rid, "event(s) in the outbox not yet processed: %s "
            "(left to the normal wake path)" % ", ".join(found))
        return 1
    key = "watchdog-no-completion-%s" % rid
    if incident(view, key, man, "no completion notice for relay %s by expires_at %s (runs: %s)"
                % (rid, man.get("expires_at"), ", ".join(missing)), now, runs=missing):
        say("FINDING no-completion-notice", rid, "nothing in processed, pending or the outbox for run(s) %s "
            "after expires_at %s" % (", ".join(missing), man.get("expires_at")))
        return 1
    say("SILENT", rid, "no completion notice already reported (%s)" % key)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    if len(argv) != 2 or argv[0] != "--relay" or not RELAY_ID_RE.match(argv[1]):
        sys.stderr.write("%s: usage: ackbird watchdog --relay <relay_id>\n" % PROG)
        return 2
    try:
        now = sv.now()
    except sv.NowError as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    cfg = None
    path = cfgmod.default_path()
    if os.path.exists(path):
        try:
            cfg = cfgmod.load(path)
        except cfgmod.ConfigError as e:
            sys.stderr.write("%s: config: %s\n" % (PROG, e))
            return 2
    return check(sv.View(), argv[1], cfg, now)


if __name__ == "__main__":
    sys.exit(main())
