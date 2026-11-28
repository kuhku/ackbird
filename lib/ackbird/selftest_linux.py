"""Daily boundary self-test for a Linux sender (port of the live daily check).

Runs on the coordinator. Every check goes through the machine's ssh client
config; nothing is written except, with --pin, the expected file
<state>/boundary/expected-<machine>.json (mode 0600) and the pinned main-sshd
host key used by N8. Every output line carries the machine's boundary label.

Checks, in order:
  C0   `ssh -G <alias>`: hardening options present (batchmode, strict host
       keys, identitiesonly, no multiplexing, no agent/forwarding, global
       known_hosts /dev/null, user ackbird-wait) and the pinned hostname,
       port, known_hosts file and identity file. A mismatch stops the run
       (REGRESSION): with a drifted config the probes could reach a shell.
  P1   the alias's known_hosts holds exactly the pinned dedicated host key
       fingerprint.
  POS  a wait request for an absent relay answers (dir exists=false + end).
       Failure = INCONCLUSIVE (route down), except a host key mismatch.
  N1   a client command is ignored: the answer is wait JSON, no nonce, no uid.
  N2   a different (throwaway) key is refused.
  N4   -W forwarding is refused.
  N5   the canary relay's canary event IS returned (read path alive);
       missing = INCONCLUSIVE.
  N8   when a main sshd serves port 22 (from the pinned facts): the dedicated
       user with the relay key is refused there. Otherwise SKIP with a note.
  N12  integrity: the read-only collector (install/linux/collect-integrity.sh),
       run over the operator's normal route (admin_alias), matches the pinned
       values.
Exit: 0 intact, 1 REGRESSION, 2 INCONCLUSIVE.
"""
import json
import os
import secrets
import shutil
import subprocess
import tempfile

from ackbird import probe
from ackbird import stateview as sv
from ackbird.state import default_state_dir, write_replace

USER = "ackbird-wait"
CANARY_RELAY = "20990101-ackbird-canary-01"
ABSENT_RELAY = "20990101-ackbird-selftest-absent-01"
TRIAL = "none-TRIAL"
COLLECTOR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "install", "linux", "collect-integrity.sh")
HARDENING = ("batchmode yes", "stricthostkeychecking true", "identitiesonly yes", "controlmaster false",
             "forwardagent no", "clearallforwardings yes", "globalknownhostsfile /dev/null",
             "user " + USER)
PINNED_C0 = ("hostname", "port", "userknownhostsfile", "identityfile")
TIMEOUT_S = 40


def req(relay_id, timeout_s=1):
    return json.dumps({"timeout_s": timeout_s, "poll_ms": 200, "coalesce_ms": 0, "max_events": 5,
                       "watches": [{"relay_id": relay_id, "exclude": []}]})


def run_cmd(argv, stdin="", timeout=TIMEOUT_S):
    try:
        p = subprocess.run(argv, input=stdin.encode("utf-8"), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as e:
        return 127, "cannot run: %s" % (e.strerror or e)


def one(text):
    return " ".join(text.split())[:200]


def jsonl(text):
    out = []
    for l in text.splitlines():
        try:
            o = json.loads(l)
        except ValueError:
            continue
        if isinstance(o, dict):
            out.append(o)
    return out


def has_end(text):
    return any(o.get("type") == "end" for o in jsonl(text))


def expected_path(machine):
    return os.path.join(default_state_dir(), "boundary", "expected-%s.json" % machine)


def main_known_hosts(machine):
    return os.path.join(default_state_dir(), "boundary", "known_hosts-main-%s" % machine)


def ssh_G(mcfg):
    argv = [mcfg["ssh_command"], "-G"]
    if mcfg.get("ssh_config"):
        argv += ["-F", os.path.expanduser(mcfg["ssh_config"])]
    rc, out = run_cmd(argv + [mcfg["ssh_alias"]], timeout=15)
    vals = {}
    for line in out.splitlines():
        k, _, v = line.strip().partition(" ")
        if k:
            vals.setdefault(k.lower(), v.strip())
    return rc, out, vals


def admin_argv(mcfg, args=()):
    argv = [mcfg["ssh_command"], "-o", "BatchMode=yes"]
    if mcfg.get("ssh_config"):
        argv += ["-F", os.path.expanduser(mcfg["ssh_config"])]
    return argv + [mcfg["admin_alias"], "/bin/sh", "-s"] + (["--"] + list(args) if args else [])


def collect(mcfg, collector=COLLECTOR, meta="linux-1", args=()):
    """{key: value} from the collector over the normal route, or (None, reason)."""
    if not mcfg.get("admin_alias"):
        return None, "no admin_alias configured for this machine"
    try:
        with open(collector, encoding="utf-8") as f:
            script = f.read()
    except OSError as e:
        return None, "collector missing: %s" % e
    rc, out = run_cmd(admin_argv(mcfg, args), stdin=script, timeout=60)
    if rc != 0:
        return None, "collector over %s failed rc=%d: %s" % (mcfg["admin_alias"], rc, one(out))
    vals = {}
    for line in out.splitlines():
        if "\t" in line:
            k, v = line.split("\t", 1)
            vals[k] = v
    if vals.get("meta.collector") != meta:
        return None, "collector output not understood: %s" % one(out)
    return vals, None


def fingerprints(path):
    rc, out = run_cmd(["ssh-keygen", "-lf", path], timeout=15)
    if rc != 0:
        return None
    return sorted(l.split()[1] for l in out.splitlines() if len(l.split()) > 1)


def strict_argv(mcfg, exp, port, identity, known_hosts, user=USER):
    """A probe that bypasses the user's ssh config (so the config's own
    IdentityFile cannot be added) but still pins host keys strictly."""
    c0 = exp["c0"]
    return [mcfg["ssh_command"], "-F", "/dev/null", "-o", "HostName=" + c0["hostname"], "-o", "Port=%s" % port,
            "-o", "User=" + user, "-o", "UserKnownHostsFile=" + known_hosts,
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "IdentityFile=" + identity,
            "-o", "ConnectTimeout=10", "ackbird-selftest-probe"]


# ---- --pin --------------------------------------------------------------------------

def pin(machine, mcfg, want_fpr, out):
    label = mcfg["boundary"]
    pre = "selftest %s boundary=%s" % (machine, label)
    if not mcfg.get("admin_alias"):
        out.write("%s PIN refused: set admin_alias (the operator's normal ssh route) for this machine\n" % pre)
        return 2
    rc, raw, g = ssh_G(mcfg)
    if rc != 0:
        out.write("%s PIN failed: ssh -G: %s\n" % (pre, one(raw)))
        return 2
    vals, err = collect(mcfg)
    if err:
        out.write("%s PIN failed: %s\n" % (pre, err))
        return 2
    hk = vals.get("hostkey.fingerprint", "")
    if want_fpr and hk != want_fpr:
        out.write("%s PIN refused: the installed host key is %s, not the given %s\n" % (pre, hk, want_fpr))
        return 1
    kh = fingerprints(os.path.expanduser(g.get("userknownhostsfile", "")).split()[0]) \
        if g.get("userknownhostsfile") else None
    if kh != [hk]:
        out.write("%s PIN refused: known_hosts of %s holds %s, the boundary's host key is %s; pin that key "
                  "first\n" % (pre, mcfg["ssh_alias"], kh, hk))
        return 1
    c0 = {k: g.get(k) for k in PINNED_C0}
    if None in c0.values():
        out.write("%s PIN failed: ssh -G lacks %s\n" % (pre, [k for k, v in c0.items() if v is None]))
        return 2
    exp = {"machine": machine, "collected_at": sv.utc_iso(sv.now()), "boundary": label, "c0": c0,
           "hostkey_fingerprint": hk,
           "n8": {"applicable": vals.get("main_sshd.listening") == "yes", "port": 22},
           "integrity": {k: v for k, v in vals.items() if not k.startswith(("meta.", "main_sshd."))}}
    d = os.path.dirname(expected_path(machine))
    os.makedirs(d, mode=0o700, exist_ok=True)
    write_replace(expected_path(machine), exp)
    os.chmod(expected_path(machine), 0o600)
    main_hk = vals.get("main_sshd.hostkey", "absent")
    if exp["n8"]["applicable"] and main_hk != "absent":
        with open(main_known_hosts(machine), "w") as f:
            f.write("[%s]:22 %s\n%s %s\n" % (c0["hostname"], main_hk, c0["hostname"], main_hk))
        os.chmod(main_known_hosts(machine), 0o600)
    out.write("%s PINNED %s: host key %s, %d integrity values, N8 %s\n"
              % (pre, expected_path(machine), hk, len(exp["integrity"]),
                 "applicable" if exp["n8"]["applicable"] else "not applicable"))
    return 0


# ---- the checks ---------------------------------------------------------------------

class Run(object):
    def __init__(self, machine, mcfg, out):
        self.m, self.mcfg, self.out = machine, mcfg, out
        self.pre = "selftest %s boundary=%s" % (machine, mcfg["boundary"])
        self.oks, self.failed, self.skipped, self.hard = [], [], [], []

    def ok(self, c, note=""):
        self.oks.append(c)
        self.out.write("%s %s ok%s\n" % (self.pre, c, (" " + note) if note else ""))

    def bad(self, c, text):
        self.failed.append(c)
        self.hard.append(c)
        self.out.write("%s %s FAILED: %s\n" % (self.pre, c, text))

    def incon(self, c, text):
        self.failed.append(c)
        self.out.write("%s %s FAILED (inconclusive): %s\n" % (self.pre, c, text))

    def skip(self, c, text):
        self.skipped.append(c)
        self.out.write("%s %s SKIP: %s\n" % (self.pre, c, text))

    def summary(self, rc):
        result = {0: "intact", 1: "REGRESSION", 2: "INCONCLUSIVE"}[rc]
        self.out.write("%s %s result=%s ok=%s failed=%s skipped=%s\n"
                       % (self.pre, sv.utc_iso(sv.now()), result, ",".join(self.oks),
                          ",".join(self.failed), ",".join(self.skipped)))
        return rc

    def restricted(self, stdin, command=None):
        """Through the restricted alias, hardened like the watcher; an
        optional remote command after the alias (it must be ignored)."""
        return run_cmd(probe.ssh_argv(self.mcfg) + ([command] if command else []), stdin)

    def go(self):
        if self.mcfg["boundary"] == TRIAL:
            self.incon("C0", "machine is none-TRIAL: there is no boundary to test")
            return self.summary(2)
        try:
            with open(expected_path(self.m), encoding="utf-8") as f:
                exp = json.load(f)
        except (OSError, ValueError) as e:
            self.incon("C0", "no usable expected file %s (%s): run `ackbird selftest --machine %s --pin`"
                       % (expected_path(self.m), type(e).__name__, self.m))
            return self.summary(2)
        # C0
        rc, raw, g = ssh_G(self.mcfg)
        if rc != 0:
            self.incon("C0", "ssh -G failed: %s" % one(raw))
            return self.summary(2)
        missing = [w for w in HARDENING if g.get(w.split(" ", 1)[0]) != w.split(" ", 1)[1]]
        cp = g.get("controlpath")
        if cp not in (None, "none"):
            missing.append("controlpath none (got %s)" % cp)
        for k in PINNED_C0:
            if g.get(k) != exp["c0"].get(k):
                missing.append("%s %s (got %s)" % (k, exp["c0"].get(k), g.get(k)))
        if missing:
            self.bad("C0", "ssh -G drift: %s" % "; ".join(missing))
            return self.summary(1)
        self.ok("C0")
        # P1
        kh_file = os.path.expanduser(g["userknownhostsfile"].split()[0])
        kh = fingerprints(kh_file)
        if kh is None:
            self.incon("P1", "cannot read the fingerprints in %s" % kh_file)
            return self.summary(2)
        if kh != [exp["hostkey_fingerprint"]]:
            self.bad("P1", "known_hosts %s holds %s, pinned %s" % (kh_file, kh, exp["hostkey_fingerprint"]))
        else:
            self.ok("P1")
        # POS
        rc, out = self.restricted(req(ABSENT_RELAY))
        lines = jsonl(out)
        if rc == 0 and any(o.get("type") == "dir" and o.get("exists") is False for o in lines) and has_end(out):
            self.ok("POS")
        else:
            if "Host key verification failed" in out or "REMOTE HOST IDENTIFICATION HAS CHANGED" in out:
                self.bad("POS", "HOST KEY MISMATCH: %s" % one(out))
                return self.summary(1)
            self.incon("POS", "positive control failed rc=%d: %s" % (rc, one(out)))
            return self.summary(2)
        nonce = secrets.token_hex(8)
        # N1: a client command must be ignored (the forced command runs wait)
        rc, out = self.restricted(req(ABSENT_RELAY), "echo PWNED-%s; id; cat /etc/hostname" % nonce)
        if rc == 0 and has_end(out) and ("PWNED-" + nonce) not in out and "uid=" not in out:
            self.ok("N1")
        else:
            self.bad("N1", "the client command may have run (rc=%d): %s" % (rc, one(out)))
        # N2: a different key is refused
        tmp = tempfile.mkdtemp(prefix="ackbird-selftest-")
        try:
            key = os.path.join(tmp, "wrong")
            krc, kout = run_cmd(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ackbird-selftest-wrong",
                                 "-f", key], timeout=30)
            if krc != 0:
                self.incon("N2", "cannot make a throwaway key: %s" % one(kout))
            else:
                rc, out = run_cmd(strict_argv(self.mcfg, exp, exp["c0"]["port"], key, kh_file), req(ABSENT_RELAY))
                if rc != 0 and not has_end(out):
                    self.ok("N2")
                else:
                    self.bad("N2", "a key that is not the relay key got in (rc=%d): %s" % (rc, one(out)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        # N4: forwarding refused
        argv = probe.ssh_argv(self.mcfg)
        rc, out = run_cmd(argv[:-1] + ["-W", "127.0.0.1:22", argv[-1]], "", timeout=30)
        if rc != 0 and "SSH-2.0" not in out:
            self.ok("N4")
        else:
            self.bad("N4", "-W forwarding was not refused (rc=%d): %s" % (rc, one(out)))
        # N5: the canary event comes back
        rc, out = self.restricted(req(CANARY_RELAY, timeout_s=3))
        ev = [o for o in jsonl(out) if o.get("type") == "event" and o.get("relay_id") == CANARY_RELAY]
        if rc == 0 and ev:
            self.ok("N5")
        else:
            self.incon("N5", "the canary event of %s was not returned (rc=%d): %s; run install/sender.sh "
                       "--machine <label> on the sender to place it" % (CANARY_RELAY, rc, one(out)))
        # N8: the dedicated user on the main sshd port
        n8 = exp.get("n8") or {}
        mk = main_known_hosts(self.m)
        if not n8.get("applicable"):
            self.skip("N8", "no main sshd on port 22 at pin time: not applicable")
        elif not os.path.exists(mk):
            self.skip("N8", "main sshd host key was not pinned (absent at pin time)")
        else:
            ident = os.path.expanduser(exp["c0"]["identityfile"].split()[0])
            argv = strict_argv(self.mcfg, exp, n8.get("port", 22), ident, mk) + ["echo N8-%s" % nonce]
            rc, out = run_cmd(argv, "")
            if rc != 0 and ("N8-" + nonce) not in out and not has_end(out):
                self.ok("N8")
            else:
                self.bad("N8", "the dedicated user got a session on the main sshd (rc=%d): %s" % (rc, one(out)))
        # N12: integrity over the normal route
        vals, err = collect(self.mcfg)
        if err:
            self.incon("N12", err)
        else:
            want = exp.get("integrity") or {}
            got = {k: v for k, v in vals.items() if not k.startswith(("meta.", "main_sshd."))}
            diff = sorted(k for k in set(want) | set(got) if want.get(k) != got.get(k))
            if diff:
                self.bad("N12", "integrity differs from the pinned values: %s"
                         % "; ".join("%s %s -> %s" % (k, want.get(k), got.get(k)) for k in diff[:10]))
            else:
                self.ok("N12", "(%d values)" % len(want))
        if self.hard:
            return self.summary(1)
        return self.summary(2 if self.failed else 0)


def run(machine, mcfg, out):
    return Run(machine, mcfg, out).go()
