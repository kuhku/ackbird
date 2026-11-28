"""ackbird selftest: the daily boundary self-test, run on the coordinator.

Usage:
  ackbird selftest --machine <label> [--raise-incident]   run the checks
  ackbird selftest --machine <label> --pin [--fingerprint SHA256:...]
                                                          collect expected-<label>.json

Exit: 0 intact, 1 regression, 2 inconclusive (also: usage/config errors and
trial machines). The per-platform checks live in selftest_<platform>.py.

--raise-incident (recommended for the daily scheduled run): on exit 1 ONLY,
write one incident boundary-regression-<machine> through the state incident
mechanism (first-come file). While an unreported one exists, repeats are
no-ops; once it is acknowledged, the next regression gets a new,
timestamp-suffixed id. Never on exit 0 or 2. The self-test never touches
watch-health (disabled_reason stays the watcher's business).
"""
import io
import os
import re
import sys

from ackbird import config as cfgmod
from ackbird import stateview as sv
from ackbird.state import default_state_dir, write_excl

PROG = "ackbird selftest"


class Tee(object):
    def __init__(self, out):
        self.out, self.buf = out, io.StringIO()

    def write(self, s):
        self.out.write(s)
        self.buf.write(s)

    def flush(self):
        self.out.flush()


def raise_incident(machine, mcfg, text, out):
    """One boundary-regression incident per regression episode."""
    base = "boundary-regression-%s" % machine
    d = os.path.join(default_state_dir(), "incidents")
    os.makedirs(d, mode=0o700, exist_ok=True)
    for n in sorted(os.listdir(d)):
        if n.endswith(".json") and (n[:-5] == base or n[:-5].startswith(base + "-")) \
                and not os.path.exists(os.path.join(d, n[:-5] + ".reported")):
            out.write("selftest %s boundary=%s incident %s already open (unreported): not raised again\n"
                      % (machine, mcfg["boundary"], n[:-5]))
            return
    now = sv.now()
    iid = base
    if os.path.exists(os.path.join(d, base + ".json")):
        iid = "%s-%s" % (base, sv.utc_iso(now)[:19].replace(":", "").replace("-", ""))
    failed = re.findall(r" (\S+) FAILED", text)
    summary = "boundary self-test REGRESSION on %s: %s" % (machine, ", ".join(sorted(set(failed))) or "see log")
    rec = {"id": iid, "created_at": sv.utc_iso(now), "machine": machine, "owner": None,
           "summary": summary, "detail": {"failed": sorted(set(failed)), "boundary": mcfg["boundary"],
                                          "platform": mcfg["platform"]}}
    if write_excl(os.path.join(d, iid + ".json"), rec):
        out.write("selftest %s boundary=%s incident %s raised\n" % (machine, mcfg["boundary"], iid))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    machine, pin, fpr, raise_inc = None, False, None, False
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--machine" and args:
            machine = args.pop(0)
        elif a == "--pin":
            pin = True
        elif a == "--raise-incident":
            raise_inc = True
        elif a == "--fingerprint" and args:
            fpr = args.pop(0)
        else:
            sys.stderr.write("%s: usage: ackbird selftest --machine <label> [--raise-incident] "
                             "| --pin [--fingerprint F]\n" % PROG)
            return 2
    if not machine:
        sys.stderr.write("%s: --machine is required\n" % PROG)
        return 2
    try:
        cfg = cfgmod.load()
    except cfgmod.ConfigError as e:
        sys.stderr.write("%s: config: %s\n" % (PROG, e))
        return 2
    mcfg = cfg["machines"].get(machine)
    if mcfg is None:
        sys.stderr.write("%s: machine %r is not configured\n" % (PROG, machine))
        return 2
    if mcfg["platform"] == "macos":
        from ackbird import selftest_macos as plat
    else:
        from ackbird import selftest_linux as plat
    if pin:
        return plat.pin(machine, mcfg, fpr, sys.stdout)
    tee = Tee(sys.stdout)
    rc = plat.run(machine, mcfg, tee)
    if rc == 1 and raise_inc:
        raise_incident(machine, mcfg, tee.buf.getvalue(), sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main())
