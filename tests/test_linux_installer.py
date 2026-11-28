"""install/linux/install-boundary.sh and update-boundary.sh in MOCK mode
(ACKBIRD_INSTALL_MOCK=1): every absolute path under a scratch prefix, the
system commands replaced by tests/fakes/linux/fake.py via PATH. No root, and
nothing outside the scratch dir is touched. Synthetic values only."""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import sys
import time
import unittest

from helpers import HERE, ROOT

FAKE = os.path.join(HERE, "fakes", "linux", "fake.py")
FAKE_FLOCK = os.path.join(HERE, "fakes", "linux", "flock")
NAMES = ("systemctl", "ss", "sshd", "ssh-keygen", "getent", "useradd", "usermod", "userdel", "id", "ip",
         "journalctl", "systemd-analyze", "ackbird-tns-mock")
INSTALL = os.path.join(ROOT, "install", "linux", "install-boundary.sh")
UPDATE = os.path.join(ROOT, "install", "linux", "update-boundary.sh")
COLLECT = os.path.join(ROOT, "install", "linux", "collect-integrity.sh")
REAL_KEYGEN = shutil.which("ssh-keygen")
LINUX = sys.platform.startswith("linux")


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class World(unittest.TestCase):
    FAKE_FLOCK = False                         # True: use the fake flock(1) even where a real one exists

    def setUp(self):
        os.chmod(FAKE, 0o755)
        os.chmod(FAKE_FLOCK, 0o755)
        # canonical path: on macOS the temp dir sits under /var, a symlink to /private/var
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-li-"))
        t = self.tmp
        self.P = os.path.join(t, "prefix")
        self.bin = os.path.join(t, "bin")
        self.home = os.path.join(t, "home", "sender-a")
        self.relay = os.path.join(self.home, "relay")
        for d in (os.path.join(self.P, "mock"), self.bin, self.relay):
            os.makedirs(d)
        for n in NAMES:
            os.symlink(FAKE, os.path.join(self.bin, n))
        if self.FAKE_FLOCK or not shutil.which("flock"):   # macOS: no util-linux
            os.symlink(FAKE_FLOCK, os.path.join(self.bin, "flock"))
        with open(os.path.join(self.P, "mock", "users.json"), "w") as f:
            json.dump({"sender-a": {"uid": 1000, "home": self.home, "shell": "/bin/sh", "shadow": "*",
                                    "groups": ["sender-a"]}}, f)
        self.key = os.path.join(t, "id_relay")
        subprocess.run([REAL_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "relay-key", "-f", self.key],
                       check=True)
        self.fpr = subprocess.run([REAL_KEYGEN, "-lf", self.key + ".pub"], stdout=subprocess.PIPE,
                                  check=True).stdout.decode().split()[1]
        self.etc = os.path.join(self.P, "etc", "ackbird")
        self.lib = os.path.join(self.P, "usr", "local", "lib", "ackbird")
        self.unit = os.path.join(self.P, "etc", "systemd", "system", "ssh-ackbird-wait.service")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def env(self, **kw):
        e = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"], ACKBIRD_INSTALL_MOCK="1",
                 ACKBIRD_INSTALL_PREFIX=self.P)
        e.update(kw)
        return e

    def args(self, **over):
        a = {"--pubkey": self.key + ".pub", "--fingerprint": self.fpr, "--listen": "192.0.2.10:2222",
             "--allow-src": "192.0.2.50/32", "--sender-user": "sender-a", "--relay-root": self.relay}
        a.update(over)
        out = []
        for k, v in a.items():
            if v is not None:
                out += [k, v]
        return out

    def install(self, *extra, env=None, **over):
        p = subprocess.run(["bash", INSTALL] + self.args(**over) + list(extra), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=self.env(**(env or {})))
        self.rc, self.out, self.err = p.returncode, p.stdout.decode(), p.stderr.decode()
        return self.rc

    def uninstall(self):
        p = subprocess.run(["bash", INSTALL, "--uninstall"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=self.env())
        self.rc, self.out, self.err = p.returncode, p.stdout.decode(), p.stderr.decode()
        return self.rc

    def units(self):
        with open(os.path.join(self.P, "mock", "units.json")) as f:
            return json.load(f)

    def users(self):
        with open(os.path.join(self.P, "mock", "users.json")) as f:
            return json.load(f)

    def calls(self):
        try:
            return open(os.path.join(self.P, "mock", "calls.log")).read().splitlines()
        except OSError:
            return []

    def read(self, path):
        with open(path) as f:
            return f.read()

    def result(self):
        m = re.search(r"===== RESULT ackbird-boundary BEGIN.*?\n(.*?)===== RESULT ackbird-boundary END", self.out, re.S)
        self.assertIsNotNone(m, self.out + self.err)
        return m.group(1)


class Refusals(World):
    def test_fingerprint_mismatch_refused_before_any_change(self):
        self.assertEqual(self.install(**{"--fingerprint": "SHA256:" + "A" * 43}), 1)
        self.assertIn("fingerprint mismatch", self.err)
        self.assertFalse(os.path.exists(self.etc))
        self.assertFalse(os.path.exists(self.lib))
        self.assertNotIn("ackbird-wait", self.users())
        self.assertFalse(any(c.startswith(("useradd", "systemctl start")) for c in self.calls()))

    def test_pubkey_with_options_or_two_lines_refused(self):
        bad = os.path.join(self.tmp, "bad.pub")
        line = self.read(self.key + ".pub")
        for content in ('command="x" ' + line, line + line):
            with open(bad, "w") as f:
                f.write(content)
            self.assertEqual(self.install(**{"--pubkey": bad}), 1, content)
        self.assertFalse(os.path.exists(self.etc))

    def test_argument_validation(self):
        for over in ({"--listen": "192.0.2.10:22"}, {"--listen": "nowhere"}, {"--allow-src": "any"},
                     {"--relay-root": "relative/dir"}, {"--sender-user": "nobody-here"},
                     {"--relay-root": os.path.join(self.tmp, "missing")}):
            self.assertEqual(self.install(**over), 1, over)
        self.assertEqual(self.install("--slots", "0"), 1)
        self.assertEqual(self.install(**{"--pubkey": None}), 2)
        self.assertFalse(os.path.exists(self.etc))


class Success(World):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.install(), 0, self.out + self.err)
        self.res = self.result()

    def test_result_block_fields(self):
        r = self.res
        self.assertIn("unit: ssh-ackbird-wait.service ActiveState=active", r)
        hk = subprocess.run([REAL_KEYGEN, "-lf", os.path.join(self.etc, "ssh_host_ed25519_key.pub")],
                            stdout=subprocess.PIPE).stdout.decode().split()[1]
        self.assertIn("FINGERPRINT: %s\n" % hk, r)
        self.assertIn("authorized_key: %s" % self.fpr, r)
        for f in ("relay-wait-serve", "ackbird/wait.py", "ackbird/envelope.py"):
            p = os.path.join(self.lib, f)
            self.assertIn("sha256: %s  %s" % (sha(p), p), r)
        for p in (os.path.join(self.etc, n) for n in ("ackbird-wait.conf", "sshd_config", "authorized_keys")):
            self.assertIn("sha256: %s  %s" % (sha(p), p), r)
        self.assertIn("sha256: %s  %s" % (sha(self.unit), self.unit), r)
        self.assertIn("gates: G1=PASS G2=PASS G3=PASS G4=PASS G5=PASS G6=PASS G7=PASS", r)
        self.assertTrue(self.units()["ours"]["enabled"])

    def test_files_as_designed(self):
        c = self.read(os.path.join(self.etc, "sshd_config"))
        wrap = os.path.join(self.lib, "relay-wait-serve")
        for want in ("ListenAddress 192.0.2.10:2222", "ForceCommand " + wrap, "DisableForwarding yes",
                     "PermitTTY no", "UsePAM no", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                     "AllowUsers ackbird-wait", "AuthorizedKeysFile " + os.path.join(self.etc, "authorized_keys"),
                     "HostKey " + os.path.join(self.etc, "ssh_host_ed25519_key")):
            self.assertIn("\n" + want + "\n", "\n" + c)
        self.assertNotRegex(c, r"(?mi)^\s*(subsystem|acceptenv|include)\b")
        ak = self.read(os.path.join(self.etc, "authorized_keys")).splitlines()
        self.assertEqual(ak, ['restrict,from="192.0.2.50/32",command="%s" %s' % (wrap, self.read(self.key + ".pub").strip())])
        u = self.read(self.unit)
        self.assertTrue(u.startswith("# ackbird-managed-unit: ssh-ackbird-wait v1\n"))
        for want in ("IPAddressAllow=192.0.2.50/32", "IPAddressDeny=any", "ProtectHome=tmpfs",
                     "BindReadOnlyPaths=%s:%s" % (self.relay, os.path.join(self.P, "srv", "ackbird", "relay")),
                     "TemporaryFileSystem=/run:mode=0755", "NoNewPrivileges=yes", "PrivateTmp=yes",
                     "BindReadOnlyPaths=%s:/run/sshd" % os.path.join(self.lib, "privsep"), "Type=exec"):
            self.assertIn(want, u)
        conf = self.read(os.path.join(self.etc, "ackbird-wait.conf"))
        self.assertIn("ROOT=%s\n" % os.path.join(self.P, "srv", "ackbird", "relay"), conf)
        self.assertIn("SLOTS=4\n", conf)
        for f in ("wait.py", "envelope.py"):
            self.assertEqual(sha(os.path.join(self.lib, "ackbird", f)), sha(os.path.join(ROOT, "lib", "ackbird", f)))
        # only the wait module's imports, and no bytecode written by the gate run (wrapper uses -B)
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, "ackbird"))), ["envelope.py", "wait.py"])
        self.assertEqual(self.read(wrap).splitlines()[15], "CONF=%s" % os.path.join(self.etc, "ackbird-wait.conf"))

    def test_N1_shadow_star_not_a_lock(self):
        self.assertEqual(self.users()["ackbird-wait"]["shadow"], "*")   # fake useradd started with '!'
        self.assertTrue(any(c.startswith("usermod -p *") for c in self.calls()))
        self.assertFalse(any("passwd" in c.split()[0] for c in self.calls()))
        self.assertEqual(self.users()["ackbird-wait"]["shell"], os.path.join(self.lib, "relay-wait-serve"))
        self.assertEqual(self.users()["ackbird-wait"]["home"], "/nonexistent")

    def test_N2_dollar_dollar_in_unit(self):
        u = self.read(self.unit)
        self.assertIn("i=$$((i+1)); [ $$i -ge 60 ]", u)
        self.assertIn('[ -z "$$(ls -A', u)
        pre = [l for l in u.splitlines() if l.startswith("ExecStartPre=")]
        for l in pre:
            self.assertNotRegex(l, r"(?<!\$)\$(?!\$)[a-z(]", l)   # no single-$ shell variables
        self.assertIn("ExecReload=/bin/kill -HUP $MAINPID", u)    # systemd's own variable stays single

    def test_N5_fd_renumbering_does_not_trip_G1(self):
        ev = self.res.split("evidence: ")[1].split("\n")[0]
        before = self.read(os.path.join(ev, "g1-before", "listeners.txt"))
        self.assertEqual(before, self.read(os.path.join(ev, "g1-after", "listeners.txt")))
        self.assertGreaterEqual(self.units()["reloads"], 1)          # the fake renumbered fds on reload
        self.assertNotIn("fd=", before)
        # W3: the full listener set, both families, every port except our own
        self.assertIn("0.0.0.0:22 ", before)
        self.assertIn("[::]:8022 ", before)
        self.assertNotIn(":2222 ", self.read(os.path.join(ev, "g1-after", "listeners.txt")))

    def test_Y1_ss_column_repadding_does_not_trip_G1(self):
        # the fake ss pads columns to the widest row, like the real one: once our
        # wider listener exists, every main-sshd line is re-padded
        env = dict(os.environ, ACKBIRD_INSTALL_PREFIX=self.P)
        raw = subprocess.run([os.path.join(self.bin, "ss"), "-Htlnp"], stdout=subprocess.PIPE,
                             env=env).stdout.decode()
        main_now = [l for l in raw.splitlines() if ":2222 " not in l]
        units = self.units()
        units["ours"]["active"] = False
        with open(os.path.join(self.P, "mock", "units.json"), "w") as f:
            json.dump(units, f)
        raw0 = subprocess.run([os.path.join(self.bin, "ss"), "-Htlnp"], stdout=subprocess.PIPE,
                              env=env).stdout.decode().splitlines()
        self.assertNotEqual(sorted(raw0), sorted(main_now))                    # the raw lines DO differ...
        self.assertEqual(sorted(" ".join(l.split()) for l in raw0),
                         sorted(" ".join(l.split()) for l in main_now))        # ...only in padding
        # and G1 passed (the install succeeded); the stored snapshot is normalised
        ev = self.res.split("evidence: ")[1].split("\n")[0]
        for side in ("g1-before", "g1-after"):
            for line in self.read(os.path.join(ev, side, "listeners.txt")).splitlines():
                self.assertEqual(line, " ".join(line.split()), (side, line))

    def test_N6_mixed_drop_and_refuse_passes_G4(self):
        ev = self.res.split("evidence: ")[1].split("\n")[0]
        g4 = self.read(os.path.join(ev, "g4-egress.txt"))
        self.assertIn("TIMEOUT", g4)
        self.assertIn("ECONNREFUSED", g4)
        self.assertNotIn("CONNECTED", g4)

    def test_idempotent_rerun(self):
        hk = self.read(os.path.join(self.etc, "ssh_host_ed25519_key.pub"))
        starts = self.units()["ours"]["starts"]
        n_useradd = sum(c.startswith("useradd") for c in self.calls())
        self.assertEqual(self.install(), 0, self.err)
        self.assertNotIn("written:", self.out)
        self.assertIn("not restarting", self.out)
        self.assertEqual(self.read(os.path.join(self.etc, "ssh_host_ed25519_key.pub")), hk)
        self.assertEqual(self.units()["ours"]["starts"], starts)
        self.assertEqual(sum(c.startswith("useradd") for c in self.calls()), n_useradd)

    def test_changed_rerun_restarts_only_our_unit(self):
        starts = self.units()["ours"]["starts"]
        self.assertEqual(self.install("--slots", "6"), 0, self.err)
        self.assertIn("written: %s" % os.path.join(self.etc, "ackbird-wait.conf"), self.out)
        self.assertEqual(self.units()["ours"]["starts"], starts + 1)
        self.assertEqual(self.units()["main_restarts"], 0)
        self.assertTrue(os.path.exists(os.path.join(self.lib, "slots", "6")))

    def test_installed_wrapper(self):
        self.check_installed_wrapper()

    def check_installed_wrapper(self):
        wrap = os.path.join(self.lib, "relay-wait-serve")
        req = b'{"timeout_s":1,"watches":[{"relay_id":"20990101-demo-01"}]}'
        p = subprocess.run([wrap, "-c", "echo pwned"], input=req, stdout=subprocess.PIPE,
                           env={"SSH_ORIGINAL_COMMAND": "id", "PATH": "/usr/bin:/bin", "PYTHONPATH": "/x"})
        self.assertEqual(p.returncode, 0)
        self.assertNotIn(b"pwned", p.stdout)
        self.assertIn(b'"type": "end"', p.stdout)
        slots = [os.path.join(self.lib, "slots", str(i)) for i in range(1, 5)]
        import fcntl
        fds = [os.open(s, os.O_RDONLY) for s in slots]
        try:
            for fd in fds:
                fcntl.flock(fd, fcntl.LOCK_EX)
            p = subprocess.run([wrap], input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual((p.returncode, p.stdout, p.stderr.strip()), (75, b"", b"ackbird-wait: busy"))
        finally:
            for fd in fds:
                os.close(fd)
        for s in slots:
            os.unlink(s)
        p = subprocess.run([wrap], input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p.returncode, p.stderr.strip()), (70, b"ackbird-wait: slots unavailable"))

    @unittest.skipUnless(LINUX, "collect-integrity.sh is Linux-only (GNU stat/sha256sum); it runs on the Linux sender")
    def test_collector_reads_the_install(self):
        p = subprocess.run(["sh", COLLECT, self.P], stdout=subprocess.PIPE, env=self.env())
        vals = dict(l.split("\t", 1) for l in p.stdout.decode().splitlines())
        fp = self.res.split("FINGERPRINT: ")[1].split("\n")[0]
        self.assertEqual(vals["hostkey.fingerprint"], fp)
        self.assertEqual(vals["authorized_keys.fingerprints"], self.fpr)
        self.assertEqual(vals["file./usr/local/lib/ackbird/ackbird/wait.py.sha256"],
                         sha(os.path.join(self.lib, "ackbird", "wait.py")))
        self.assertEqual(vals["meta.collector"], "linux-1")
        self.assertNotIn("PRIVATE", p.stdout.decode())

    def test_uninstall_removes_ours_and_checks_G1(self):
        canary = os.path.join(self.home, ".ackbird-boundary-canary")
        self.assertTrue(os.path.exists(canary))
        self.assertEqual(self.uninstall(), 0, self.err)
        for p in (self.etc, self.lib, os.path.join(self.P, "srv", "ackbird"), self.unit, canary):
            self.assertFalse(os.path.exists(p), p)
        self.assertNotIn("ackbird-wait", self.users())
        self.assertIn("PASS: [G1] main sshd untouched", self.out)
        self.assertEqual(self.units()["main_restarts"], 0)

    def test_uninstall_refuses_a_foreign_unit(self):
        with open(self.unit, "w") as f:
            f.write("[Unit]\nDescription=someone else's sshd\n")
        self.assertEqual(self.uninstall(), 1)
        self.assertIn("not ours", self.err)
        self.assertTrue(os.path.exists(self.unit))
        self.assertTrue(os.path.exists(self.etc))

    def test_uninstall_refuses_a_foreign_user(self):
        db = self.users()
        db["ackbird-wait"]["shell"] = "/bin/bash"
        with open(os.path.join(self.P, "mock", "users.json"), "w") as f:
            json.dump(db, f)
        self.assertEqual(self.uninstall(), 1)
        self.assertIn("not ours", self.err)
        self.assertTrue(os.path.exists(self.unit))


class WrapperWithFakeFlock(World):
    """W8: on macOS the wrapper runs the fake flock(1) under the client's scrubbed
    environment. Forcing the fake here reproduces that on Linux too."""
    FAKE_FLOCK = True

    def test_installed_wrapper_serves_with_fake_flock(self):
        self.assertEqual(self.install(), 0, self.out + self.err)
        self.assertEqual(os.path.realpath(os.path.join(self.bin, "flock")), os.path.realpath(FAKE_FLOCK))
        Success.check_installed_wrapper(self)


class Portability(World):
    """W3-W6 and the lock."""

    def hold_lock(self):
        d = os.path.join(self.P, "root", "ackbird-setup")
        os.makedirs(d, exist_ok=True)
        fd = os.open(os.path.join(d, ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_W4_concurrent_install_refused(self):
        fd = self.hold_lock()
        try:
            self.assertEqual(self.install(), 2)
        finally:
            os.close(fd)
        self.assertIn("holds", self.err)
        self.assertIn("nothing was changed", self.err)
        self.assertFalse(os.path.exists(self.etc))
        self.assertNotIn("ackbird-wait", self.users())

    def test_W4_concurrent_uninstall_and_update_refused(self):
        self.assertEqual(self.install(), 0, self.err)
        fd = self.hold_lock()
        try:
            self.assertEqual(self.uninstall(), 2)
            p = subprocess.run(["bash", UPDATE, "--rollback"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=self.env())
            self.assertEqual(p.returncode, 2, p.stderr)
        finally:
            os.close(fd)
        self.assertTrue(os.path.exists(self.unit))
        self.assertEqual(self.uninstall(), 0, self.err)          # free again: works

    def test_W3_drift_on_another_port_fails_G1(self):
        self.assertEqual(self.install(env={"FAKE_FAIL_GATE": "G1b"}), 1)
        self.assertIn("FAIL [G1]", self.err)

    def test_Y1_real_changes_still_fail_G1(self):
        # whitespace is normalised, fields are not: port, address, owning process
        for fault in ("G1p", "G1a", "G1b"):
            with self.subTest(fault=fault):
                self.assertEqual(self.install(env={"FAKE_FAIL_GATE": fault}), 1, fault)
                self.assertIn("FAIL [G1]", self.err)

    def test_W5_quote_in_sender_home(self):
        home = os.path.join(self.tmp, "home", "o'neill")
        os.makedirs(home)
        relay = os.path.join(self.tmp, "relay-root")
        os.makedirs(relay)
        db = self.users()
        db["sender-a"]["home"] = home
        with open(os.path.join(self.P, "mock", "users.json"), "w") as f:
            json.dump(db, f)
        self.assertEqual(self.install(**{"--relay-root": relay}), 0, self.out + self.err)
        self.assertTrue(os.path.exists(os.path.join(home, ".ackbird-boundary-canary")))
        calls = [json.loads(l) for l in open(os.path.join(self.P, "mock", "tns.log"))]
        for tag, snippet, *args in calls:
            self.assertNotIn("o'neill", snippet, (tag, snippet))     # data never inside shell code
        g5 = [c[2] for c in calls if c[0] == "g5" and len(c) > 2]
        self.assertIn(os.path.join(home, ".ackbird-boundary-canary"), g5)
        self.assertEqual(self.uninstall(), 0, self.err)
        self.assertFalse(os.path.exists(os.path.join(home, ".ackbird-boundary-canary")))

    def tamper_env(self, key, value):
        p = os.path.join(self.etc, "install.env")
        lines = [l for l in open(p).read().splitlines() if not l.startswith(key + "=")]
        with open(p, "w") as f:
            f.write("\n".join(lines + ["%s=%s" % (key, value)]) + "\n")

    def test_W6_tampered_canary_path_not_removed(self):
        self.assertEqual(self.install(), 0, self.err)
        victim_dir = os.path.join(self.tmp, "elsewhere")
        os.makedirs(victim_dir)
        victim = os.path.join(victim_dir, ".ackbird-boundary-canary")   # right suffix, wrong place
        with open(victim, "w") as f:
            f.write("not ours\n")
        self.tamper_env("CANARY", victim)
        self.assertEqual(self.uninstall(), 0, self.err)
        self.assertTrue(os.path.exists(victim))
        self.assertIn("canary step refused", self.err)
        self.assertTrue(os.path.exists(os.path.join(self.home, ".ackbird-boundary-canary")))

    def test_W6_symlinked_canary_not_followed(self):
        self.assertEqual(self.install(), 0, self.err)
        canary = os.path.join(self.home, ".ackbird-boundary-canary")
        target = os.path.join(self.tmp, "precious")
        with open(target, "w") as f:
            f.write("keep me\n")
        os.unlink(canary)
        os.symlink(target, canary)
        self.assertEqual(self.uninstall(), 0, self.err)
        self.assertIn("the canary is a symlink", self.err)
        self.assertTrue(os.path.exists(target))
        self.assertTrue(os.path.islink(canary))


class Gates(World):
    ORDER = ["G1", "G2", "G3", "G4", "G5", "G6", "G7"]

    def test_each_gate_stops_the_run_at_first_failure(self):
        for g in self.ORDER + ["G2V"]:
            with self.subTest(gate=g):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.install(env={"FAKE_FAIL_GATE": g}), 1, self.out)
                gate = "G2" if g == "G2V" else g
                self.assertIn("FAIL [%s]" % gate, self.err)
                self.assertIn("evidence: ", self.err)
                ev = self.err.split("evidence: ")[1].split("\n")[0]
                self.assertTrue(os.path.isdir(ev), ev)
                idx = self.ORDER.index(gate)
                for earlier in self.ORDER[:idx]:
                    self.assertIn("PASS: [%s]" % earlier, self.out)
                for later in self.ORDER[idx:]:
                    self.assertNotIn("PASS: [%s]" % later, self.out)
                u = self.units()["ours"]
                self.assertEqual((u["active"], u["enabled"]), (False, False))
                self.assertNotIn("RESULT ackbird-boundary BEGIN", self.out)


class G6Property(World):
    """Z1: G6 asserts that nothing was written, not one errno spelling."""

    def run_g6_snippet(self, target, fault):
        # the snippet the installer actually sent, run again through the fake
        with open(os.path.join(self.P, "mock", "tns.log")) as f:
            calls = [json.loads(l) for l in f if l.startswith('["g6"')]
        snippet = calls[0][1]
        p = subprocess.run([os.path.join(self.bin, "ackbird-tns-mock"), "g6", snippet, target],
                           stdout=subprocess.PIPE, env=self.env(FAKE_FAIL_GATE=fault))
        return p.returncode, p.stdout.decode()

    def test_enoent_for_the_dir_target_passes_with_absence_confirmed(self):
        self.assertEqual(self.install(env={"FAKE_FAIL_GATE": "G6enoent"}), 0, self.out + self.err)
        self.assertIn("PASS: [G6]", self.out)
        self.assertIn("targets confirmed absent", self.out)
        # the dir target really surfaced ENOENT, and the snippet's own check said ABSENT
        dir_target = os.path.join(self.P, "srv", "ackbird", "relay", ".ackbird-gate-dir", "x")
        rc, out = self.run_g6_snippet(dir_target, "G6enoent")
        self.assertNotEqual(rc, 0)
        lines = out.splitlines()
        self.assertTrue(any(l.endswith("No such file or directory") for l in lines), out)
        self.assertFalse(any("Read-only file system" in l for l in lines if "touch" in l), out)
        self.assertEqual(lines[-1], "ABSENT")

    def test_a_file_that_appears_fails_G6_despite_an_accepted_error(self):
        self.assertEqual(self.install(env={"FAKE_FAIL_GATE": "G6appear"}), 1, self.out)
        self.assertIn("FAIL [G6]", self.err)
        self.assertIn("the write went through", self.err)
        self.assertIn("Read-only file system", self.err)          # the error string alone did not pass it
        self.assertNotIn("RESULT ackbird-boundary BEGIN", self.out)

    def test_update_gate_run_follows(self):
        self.assertEqual(self.install(), 0, self.err)
        upd = Update("test_identical_clone_is_a_no_op")
        upd.__dict__.update(self.__dict__)
        upd.clone = os.path.join(self.tmp, "clone")
        for d in ("lib/ackbird", "bin"):
            os.makedirs(os.path.join(upd.clone, d))
        for f in ("lib/ackbird/wait.py", "lib/ackbird/envelope.py", "bin/relay-wait-serve"):
            shutil.copy(os.path.join(ROOT, f), os.path.join(upd.clone, f))
        with open(os.path.join(upd.clone, "lib/ackbird/wait.py"), "a") as f:
            f.write("\n# z1 update\n")
        self.assertEqual(upd.update(*upd.pins(), env={"FAKE_FAIL_GATE": "G6enoent"}), 0, upd.out + upd.err)
        self.assertIn("G6=PASS", upd.out)
        with open(os.path.join(upd.clone, "lib/ackbird/wait.py"), "a") as f:
            f.write("\n# z1 update 2\n")
        self.assertEqual(upd.update(*upd.pins(), env={"FAKE_FAIL_GATE": "G6appear"}), 1)
        self.assertIn("FAIL [G6]", upd.err)
        self.assertIn("the write went through", upd.err)
        self.assertIn("rolled back", upd.err)


class Update(World):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.install(), 0, self.err)
        self.clone = os.path.join(self.tmp, "clone")
        for d in ("lib/ackbird", "bin"):
            os.makedirs(os.path.join(self.clone, d))
        for f in ("lib/ackbird/wait.py", "lib/ackbird/envelope.py", "bin/relay-wait-serve"):
            shutil.copy(os.path.join(ROOT, f), os.path.join(self.clone, f))

    def update(self, *extra, env=None):
        p = subprocess.run(["bash", UPDATE] + list(extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=self.env(**(env or {})))
        self.rc, self.out, self.err = p.returncode, p.stdout.decode(), p.stderr.decode()
        return self.rc

    def pins(self):
        c = self.clone
        return ["--from", c, "--sha-wait", sha(os.path.join(c, "lib/ackbird/wait.py")),
                "--sha-envelope", sha(os.path.join(c, "lib/ackbird/envelope.py")),
                "--sha-wrapper", sha(os.path.join(c, "bin/relay-wait-serve"))]

    def test_wrong_pin_refused_nothing_changed(self):
        before = sha(os.path.join(self.lib, "ackbird", "wait.py"))
        args = self.pins()
        args[args.index("--sha-wait") + 1] = "0" * 64
        self.assertEqual(self.update(*args), 1)
        self.assertIn("Nothing was changed", self.err)
        self.assertEqual(sha(os.path.join(self.lib, "ackbird", "wait.py")), before)

    def test_changed_clone_swapped_with_prev_and_gates(self):
        w = os.path.join(self.clone, "lib/ackbird/wait.py")
        with open(w, "a") as f:
            f.write("\n# update test\n")
        old = sha(os.path.join(self.lib, "ackbird", "wait.py"))
        self.assertEqual(self.update(*self.pins()), 0, self.out + self.err)
        self.assertEqual(sha(os.path.join(self.lib, "ackbird", "wait.py")), sha(w))
        self.assertEqual(sha(os.path.join(self.lib, "ackbird", "wait.py.prev")), old)
        self.assertIn("gates: G2=PASS G3=PASS G5=PASS G6=PASS", self.out)
        self.assertIn("swapped: %s" % os.path.join(self.lib, "ackbird", "wait.py"), self.out)
        self.assertEqual(self.update("--rollback"), 0, self.err)
        self.assertEqual(sha(os.path.join(self.lib, "ackbird", "wait.py")), old)

    def test_gate_failure_rolls_back_automatically(self):
        w = os.path.join(self.clone, "lib/ackbird/wait.py")
        with open(w, "a") as f:
            f.write("\n# update test\n")
        old = sha(os.path.join(self.lib, "ackbird", "wait.py"))
        self.assertEqual(self.update(*self.pins(), env={"FAKE_FAIL_GATE": "G5"}), 1)
        self.assertIn("FAIL [G5]", self.err)
        self.assertIn("rolled back", self.err)
        self.assertEqual(sha(os.path.join(self.lib, "ackbird", "wait.py")), old)

    def test_identical_clone_is_a_no_op(self):
        self.assertEqual(self.update(*self.pins()), 0, self.err)
        self.assertIn("swapped: none", self.out)


class FakeKeygenMatchesReal(World):
    def test_fingerprint_math(self):
        p = subprocess.run([os.path.join(self.bin, "ssh-keygen"), "-lf", self.key + ".pub"],
                           stdout=subprocess.PIPE, env=self.env())
        self.assertEqual(p.stdout.decode().split()[1], self.fpr)


if __name__ == "__main__":
    unittest.main()
