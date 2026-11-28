"""ackbird doctor: read-only health check of the coordinator side.

Usage: ackbird doctor

One line per check, "OK|WARN|FAIL <check>: <text>", then a summary line.
Exit 0 if there is no FAIL, 1 otherwise. Nothing is written; the only
external calls are `ssh -G` (local config evaluation, no connection) and
`ssh-keygen -lf` on the pinned known_hosts files.

Checks:
  config        the config file parses (otherwise FAIL and stop)
  state-dir     $ACKBIRD_STATE_DIR exists with mode 0700
  watcher       the watcher core and the wake adapters import
  wake          the configured adapter is usable: exec command exists and is
                executable; jsonl directory exists; webhook secret file is a
                0600 regular file owned by you; none configured -> WARN
  <m>:boundary  WARN for a none-TRIAL machine
  <m>:ssh-G     the restricted alias's `ssh -G` has the self-test's hardening
                options (and, when pinned, the pinned values)
  <m>:hostkey   the alias's known_hosts holds exactly the pinned host key;
                not pinned yet -> WARN
  pending       oldest pending record (WARN when older than 60 min)
  processed     number of processed events
  incidents     unreported incidents (WARN when any)
"""
import json
import os
import shlex
import stat
import subprocess
import sys

from ackbird import config as cfgmod
from ackbird import stateview as sv

LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PENDING_WARN_S = 3600


class Doc(object):
    def __init__(self, out):
        self.out = out
        self.n = {"OK": 0, "WARN": 0, "FAIL": 0}

    def line(self, level, check, text):
        self.n[level] += 1
        self.out.write("%s %s: %s\n" % (level, check, text))

    def ok(self, c, t):
        self.line("OK", c, t)

    def warn(self, c, t):
        self.line("WARN", c, t)

    def fail(self, c, t):
        self.line("FAIL", c, t)


def check_wake(d, w):
    if not w:
        d.warn("wake", "no [wake] adapter configured: live watches cannot deliver")
        return
    a = w["adapter"]
    if a == "exec":
        try:
            argv = shlex.split(w["command"])
        except ValueError as e:
            d.fail("wake", "exec command does not parse: %s" % e)
            return
        p = argv[0] if argv else ""
        if not (os.path.isfile(p) and os.access(p, os.X_OK)):
            d.fail("wake", "exec command %r does not exist or is not executable" % p)
        else:
            d.ok("wake", "exec %s" % p)
    elif a == "jsonl":
        if w["path"] == "-":
            d.ok("wake", "jsonl to stdout (watch --loop only)")
        elif not os.path.isdir(os.path.dirname(os.path.abspath(os.path.expanduser(w["path"])))):
            d.fail("wake", "jsonl directory for %s does not exist" % w["path"])
        else:
            d.ok("wake", "jsonl %s" % w["path"])
    elif a == "webhook":
        p = os.path.expanduser(w["secret_file"])
        try:
            st = os.lstat(p)
        except OSError:
            d.fail("wake", "webhook secret_file %s missing" % p)
            return
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
            d.fail("wake", "webhook secret_file %s must be a 0600 regular file owned by you" % p)
        else:
            d.ok("wake", "webhook %s" % w["url"])
    else:
        d.ok("wake", "decision adapter (watch --once inside a host runtime)")


def check_machine(d, label, mcfg):
    from ackbird import selftest_linux as L
    if mcfg["boundary"] == "none-TRIAL":
        d.warn(label + ":boundary", "none-TRIAL: no boundary installed (ack_trial=%s)" % mcfg["ack_trial"])
    rc, raw, g = L.ssh_G(mcfg)
    if rc != 0:
        d.fail(label + ":ssh-G", "ssh -G failed: %s" % L.one(raw))
        return
    if mcfg["platform"] == "macos":
        from ackbird.selftest_macos import HARDENING_MAC as hard, PINNED_MAC as pinned
    else:
        hard, pinned = L.HARDENING, L.PINNED_C0
    if mcfg["boundary"] == "none-TRIAL":
        # no boundary, so no dedicated or pinned user: the alias logs in as whoever runs the trial
        hard = tuple(w for w in hard if not w.startswith("user "))
    missing = [w for w in hard if g.get(w.split(" ", 1)[0]) != w.split(" ", 1)[1]]
    if g.get("controlpath") not in (None, "none"):
        missing.append("controlpath none")
    exp = None
    try:
        with open(L.expected_path(label), encoding="utf-8") as f:
            exp = json.load(f)
    except (OSError, ValueError):
        pass
    if exp:
        missing += ["%s %s (got %s)" % (k, exp["c0"].get(k), g.get(k)) for k in pinned
                    if exp.get("c0", {}).get(k) != g.get(k)]
    if missing:
        d.fail(label + ":ssh-G", "differs from the self-test expectations: %s" % "; ".join(missing))
    else:
        d.ok(label + ":ssh-G", "hardening options%s present" % (" and pinned values" if exp else ""))
    # AB1: every known_hosts file ssh would consult; if none exists, ssh refuses at connect
    # time (StrictHostKeyChecking), so no OK may be printed about it
    kh = g.get("userknownhostsfile") or ""
    files = [os.path.expanduser(x) for x in kh.split() if x != "none"]
    if not any(os.path.isfile(f) for f in files):
        where = " ".join(files) or "(none configured)"
        if mcfg["boundary"] == "none-TRIAL":
            fix = ("compare the host's key fingerprint, then add it with ssh-keyscan into that file "
                   "(README quickstart step 3)")
        else:
            fix = ("put the boundary's host key there after comparing it with the installer's FINGERPRINT "
                   "(docs/setup.md section 4.1), then run `ackbird selftest --machine %s --pin`" % label)
        d.fail(label + ":hostkey", "known_hosts file missing: %s; ssh will refuse to connect. Fix: %s"
               % (where, fix))
        return
    if not exp:
        if mcfg["boundary"] == "none-TRIAL":
            # a trial has no boundary to pin (selftest refuses trial machines): ssh itself
            # still refuses an unknown or changed host key (StrictHostKeyChecking, checked above)
            d.ok(label + ":hostkey", "trial machine: no self-test pin; ssh checks the key in %s"
                 % (g.get("userknownhostsfile") or "?"))
        else:
            d.warn(label + ":hostkey", "not pinned yet: run `ackbird selftest --machine %s --pin`" % label)
        return
    fps = L.fingerprints(files[0]) if files else None
    if fps == [exp.get("hostkey_fingerprint")]:
        d.ok(label + ":hostkey", "known_hosts holds exactly the pinned key %s" % exp["hostkey_fingerprint"])
    else:
        d.fail(label + ":hostkey", "known_hosts holds %s, pinned %s" % (fps, exp.get("hostkey_fingerprint")))


def check_state(d, view, now):
    pend = []
    for p in view.files("pending"):
        try:
            rec = view.read_json(p)
            t = sv.ts(rec.get("discovered_at")) or os.stat(p).st_mtime
        except (OSError, ValueError, AttributeError):
            t = None
        if t is not None:
            pend.append(now - t)
    if not pend:
        d.ok("pending", "none")
    elif max(pend) > PENDING_WARN_S:
        d.warn("pending", "%d pending, oldest %d min (reconcile P1 territory)" % (len(pend), max(pend) // 60))
    else:
        d.ok("pending", "%d pending, oldest %d min" % (len(pend), max(pend) // 60))
    try:
        d.ok("processed", "%d events" % len(view.processed()))
    except (OSError, ValueError) as e:
        d.fail("processed", "processed.jsonl unreadable: %s" % type(e).__name__)
    unrep = [i for i, _, reported, _ in view.incidents() if not reported]
    if unrep:
        d.warn("incidents", "%d unreported: %s" % (len(unrep), ", ".join(unrep[:5])))
    else:
        d.ok("incidents", "none unreported")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv:
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0 if argv[0] in ("-h", "--help") else 2
    d = Doc(sys.stdout)
    try:
        cfg = cfgmod.load()
        d.ok("config", "%s (%d machine(s))" % (cfg["path"], len(cfg["machines"])))
    except cfgmod.ConfigError as e:
        d.fail("config", str(e))
        cfg = None
    view = sv.View()
    try:
        m = stat.S_IMODE(os.stat(view.state).st_mode)
        if m == 0o700:
            d.ok("state-dir", "%s (0700)" % view.state)
        else:
            d.fail("state-dir", "%s has mode %o, want 0700" % (view.state, m))
    except OSError:
        d.fail("state-dir", "%s missing: run install/coordinator.sh" % view.state)
    r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                        "import ackbird.watch, ackbird.adapters.wake", LIB],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode == 0:
        d.ok("watcher", "watcher core and wake adapters import")
    else:
        d.fail("watcher", "import failed: %s" % " ".join(r.stdout.decode("utf-8", "replace").split())[-200:])
    if cfg is not None:
        check_wake(d, cfg.get("wake"))
        for label in sorted(cfg["machines"]):
            check_machine(d, label, cfg["machines"][label])
    if os.path.isdir(view.state):
        check_state(d, view, sv.now())
    sys.stdout.write("doctor: %d ok, %d warn, %d fail\n" % (d.n["OK"], d.n["WARN"], d.n["FAIL"]))
    return 1 if d.n["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
