"""ackbird bench: LOCAL timing of the wait path, discover -> pending.

Usage: ackbird bench --machine <label> [--events N]

What it measures, honestly: on THIS host, with a scratch state dir and a
scratch relay root, it writes N synthetic events one at a time into a local
outbox and runs the watcher core's own poll + register steps until each event
has a pending record. The transport is a local shim that runs `ackbird wait`
directly: there is no ssh, no network, no boundary and no wake adapter in the
measurement. The numbers therefore show the cost of the wait protocol's
stability rule (two equal-size polls), coalescing and registration, i.e. the
floor under any real end-to-end latency, not that latency itself.
The machine label only selects the wait timing settings and labels the
output. Exit 0 when every event was discovered, 1 otherwise, 2 usage.
"""
import json
import os
import shutil
import sys
import tempfile
import time

from ackbird import config as cfgmod

PROG = "ackbird bench"
RELAY = "20990101-ackbird-bench-01"
LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pct(vals, p):
    v = sorted(vals)
    k = max(0, min(len(v) - 1, int(round(p / 100.0 * len(v) + 0.5)) - 1))
    return v[k]


def bench(machine, mcfg, n, out):
    from ackbird import watch as W
    tmp = tempfile.mkdtemp(prefix="ackbird-bench-")
    try:
        state, root = os.path.join(tmp, "state"), os.path.join(tmp, "relay")
        outbox = os.path.join(root, RELAY, "outbox")
        os.makedirs(outbox)
        os.makedirs(state, mode=0o700)
        shim = os.path.join(tmp, "local-wait")
        with open(shim, "w") as f:      # stands in for ssh: ignores its arguments, runs wait locally
            f.write("#!%s -I\nimport sys\nsys.path.insert(0, %r)\nfrom ackbird import wait\n"
                    "sys.exit(wait.main(['--root', %r]))\n" % (sys.executable, LIB, root))
        os.chmod(shim, 0o700)
        m = dict(mcfg, ssh_command=shim, ssh_config=None, wait_timeout_s=min(mcfg["wait_timeout_s"], 5),
                 ssh_cap_s=30, boundary=mcfg["boundary"])
        cfg = {"machines": {machine: m}, "wake": None, "path": None}
        w = W.Watcher(state, cfg, machine, "bench")
        w.now = time.time()
        w.health = w.load_health()
        active = {RELAY: {"relay_id": RELAY, "mode": "shadow"}}
        lat, missed = [], 0
        for i in range(1, n + 1):
            eid = "%s.%s.%d.bench%04d" % (RELAY, machine, i, i)
            env = {"schema": "relay-event/v2", "relay_id": RELAY, "event_id": eid, "run_id": "bench",
                   "machine": machine, "kind": "completed", "summary": "ackbird bench event %d" % i}
            tmpf = os.path.join(outbox, ".tmp-%d" % i)
            with open(tmpf, "w") as f:
                json.dump(env, f)
            t0 = time.monotonic()
            os.rename(tmpf, os.path.join(outbox, eid + ".json"))
            found = False
            for _ in range(5):
                w.now = time.time()
                err, lines, stderr, _ = w.poll(active)
                if err:
                    out.write("%s: transport error %s: %s\n" % (PROG, err, stderr[-200:]))
                    break
                w.handle_lines(lines, active, [], {"events": 0, "created": 0, "bad": 0})
                if os.path.exists(os.path.join(state, "pending", eid + ".json")):
                    lat.append((time.monotonic() - t0) * 1000.0)
                    found = True
                    break
            missed += 0 if found else 1
        label = "bench %s boundary=%s LOCAL (wait protocol + register on this host; no ssh, no network, " \
                "no boundary)" % (machine, mcfg["boundary"])
        if lat:
            out.write("%s events=%d discovered=%d p50=%.0fms p95=%.0fms max=%.0fms\n"
                      % (label, n, len(lat), pct(lat, 50), pct(lat, 95), max(lat)))
        else:
            out.write("%s events=%d discovered=0\n" % (label, n))
        return 0 if missed == 0 else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    machine, n = None, 10
    while argv:
        a = argv.pop(0)
        if a == "--machine" and argv:
            machine = argv.pop(0)
        elif a == "--events" and argv and argv[0].isdigit() and 1 <= int(argv[0]) <= 1000:
            n = int(argv.pop(0))
        elif a in ("-h", "--help"):
            sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
            return 0
        else:
            sys.stderr.write("%s: usage: ackbird bench --machine <label> [--events 1..1000]\n" % PROG)
            return 2
    if not machine:
        sys.stderr.write("%s: --machine is required\n" % PROG)
        return 2
    try:
        cfg = cfgmod.load()
    except cfgmod.ConfigError as e:
        sys.stderr.write("%s: config: %s\n" % (PROG, e))
        return 2
    if machine not in cfg["machines"]:
        sys.stderr.write("%s: machine %r is not configured\n" % (PROG, machine))
        return 2
    return bench(machine, cfg["machines"][machine], n, sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
