"""ackbird verify: the worker's check of one event before it acts (spec/wake-adapter.md §5).

Usage: ackbird verify <event_id>

Reads inbox/<event_id>.json and the relay's manifest (relays/<relay_id>.json)
and prints one JSON object:
  {"ok": bool, "event_id": ..., "checks": [{"name", "ok", "detail"}, ...],
   "report": "verified" | "unverified" | "mismatch"}
Checks: the envelope is strict JSON and valid relay-event/v2; the manifest
exists; relay_id, machine, run_id and agent agree with the manifest (only
manifest values are trusted; the envelope's owner_chat_id is ignored).

Report (proposal Q4 (a)): only when the config gives the report's machine a
`report_fetch` command does verify measure the report. It runs
  <report_fetch> <machine> <absolute path>
(timeout 30 s), which must print {"sha256": "<64 hex>", "lines": <int>}, and
compares the values the envelope claims. Without report_fetch, with no
report_location, with no claimed values, or when the fetch fails, the
report is "unverified" and does not affect ok. Only "mismatch" makes ok false.
Exit 0 iff ok; 1 not ok; 2 usage or config error.
"""
import json
import os
import subprocess
import sys

from ackbird import config as cfgmod
from ackbird import stateview as sv
from ackbird.envelope import EVENT_ID_RE, MAX_ENVELOPE_BYTES, EnvelopeError, strict_loads, validate
from ackbird.manifest import verify_envelope

PROG = "ackbird verify"
FETCH_TIMEOUT_S = 30
FETCH_OUTPUT_CAP = 64 * 1024


def fetch_report(cmd, machine, path):
    """(sha256, lines) or raises ValueError with a reason."""
    try:
        r = subprocess.run([cmd, machine, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=FETCH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ValueError("report_fetch timed out after %ds" % FETCH_TIMEOUT_S)
    except OSError as e:
        raise ValueError("report_fetch failed: %s" % (e.strerror or e))
    if r.returncode != 0:
        raise ValueError("report_fetch rc=%d: %s" % (r.returncode,
                                                      r.stderr.decode("utf-8", "replace").strip()[:160]))
    if len(r.stdout) > FETCH_OUTPUT_CAP:
        raise ValueError("report_fetch output too large")
    try:
        d = json.loads(r.stdout.decode("utf-8"))
        sha, lines = d["sha256"], d["lines"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise ValueError("report_fetch output not understood")
    if not isinstance(sha, str) or not isinstance(lines, int) or isinstance(lines, bool):
        raise ValueError("report_fetch output has wrong types")
    return sha, lines


def verify(view, eid, cfg):
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "ok": ok, "detail": detail})

    report = "unverified"
    env = None
    try:
        with open(view.p("inbox", eid + ".json"), "rb") as f:
            env = strict_loads(f.read(MAX_ENVELOPE_BYTES + 1))
    except FileNotFoundError:
        check("inbox", False, "no inbox copy for %s" % eid)
    except (OSError, EnvelopeError) as e:
        check("inbox", False, "inbox copy unreadable: %s" % e)
    if env is not None:
        errs = validate(env)
        check("envelope", not errs, "; ".join(errs)[:500])
        if env.get("event_id") != eid:
            check("event_id", False, "inbox copy names %r" % (env.get("event_id"),))
        rid = eid.split(".", 1)[0]
        man = view.manifest(rid)
        if man is None:
            check("manifest", False, "no readable manifest relays/%s.json" % rid)
        else:
            check("manifest", True, "relays/%s.json" % rid)
            checks.extend(verify_envelope(man, env))
        rl = env.get("report_location") if isinstance(env, dict) else None
        if isinstance(rl, dict):
            mc = (cfg or {}).get("machines", {}).get(rl.get("machine"))
            cmd = (mc or {}).get("report_fetch")
            claimed = {k: rl[k] for k in ("sha256", "lines") if k in rl}
            if not cmd:
                check("report", None, "no report_fetch configured for %r: unverified" % rl.get("machine"))
            elif not claimed:
                check("report", None, "the envelope claims no sha256/lines: unverified")
            else:
                try:
                    sha, lines = fetch_report(cmd, rl.get("machine"), rl.get("path"))
                except ValueError as e:
                    check("report", None, "%s: unverified" % e)
                else:
                    bad = [k for k, v in (("sha256", sha), ("lines", lines)) if k in claimed and claimed[k] != v]
                    if bad:
                        report = "mismatch"
                        check("report", False, "measured %s differs from the envelope: %s"
                              % ("/".join(bad), json.dumps({"sha256": sha, "lines": lines})))
                    else:
                        report = "verified"
                        check("report", True, "sha256/lines match")
        else:
            check("report", None, "no report_location: unverified")
    ok = all(c["ok"] is not False for c in checks) and report != "mismatch"
    return {"ok": ok, "event_id": eid, "checks": checks, "report": report}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    if len(argv) != 1 or not EVENT_ID_RE.match(argv[0]):
        sys.stderr.write("%s: usage: ackbird verify <event_id>\n" % PROG)
        return 2
    cfg = None
    path = cfgmod.default_path()
    if os.path.exists(path):
        try:
            cfg = cfgmod.load(path)
        except cfgmod.ConfigError as e:
            sys.stderr.write("%s: config: %s\n" % (PROG, e))
            return 2
    res = verify(sv.View(), argv[0], cfg)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, sort_keys=True) + "\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
