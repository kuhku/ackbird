"""`ackbird selftest` for a Linux sender, against tests/fakes/fake-ssh-boundary
(intact / regression / inconclusive paths). Real ssh-keygen for keys and
fingerprints; synthetic addresses and names only."""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

from helpers import BIN, HERE, PYTHON, run

FAKE = os.path.join(HERE, "fakes", "fake-ssh-boundary")
CANARY = "20990101-ackbird-canary-01"


def keygen(path, comment):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], check=True)
    with open(path + ".pub") as f:
        return f.read().split()


def fpr(pub_path):
    return subprocess.run(["ssh-keygen", "-lf", pub_path], stdout=subprocess.PIPE, check=True
                          ).stdout.decode().split()[1]


class Base(unittest.TestCase):
    boundary = "enforced"
    admin = True
    main_sshd = "yes"

    def setUp(self):
        os.chmod(FAKE, 0o755)
        self.tmp = tempfile.mkdtemp(prefix="ackbird-st-")
        t = self.tmp
        self.state = os.path.join(t, "state")
        self.root = os.path.join(t, "sender-relay")
        os.makedirs(self.root)
        self.relay_key = os.path.join(t, "id_relay")
        keygen(self.relay_key, "relay-key")
        hk = keygen(os.path.join(t, "hostkey"), "ackbird-wait-hostkey")
        self.hk_fpr = fpr(os.path.join(t, "hostkey.pub"))
        main = keygen(os.path.join(t, "mainkey"), "main")
        self.kh = os.path.join(t, "known_hosts_ackbird")
        with open(self.kh, "w") as f:
            f.write("[192.0.2.10]:2222 %s %s\n" % (hk[0], hk[1]))
        self.g = os.path.join(t, "ssh-G.txt")
        with open(self.g, "w") as f:
            f.write("\n".join(["hostname 192.0.2.10", "port 2222", "user ackbird-wait", "batchmode yes",
                               "stricthostkeychecking true", "identitiesonly yes", "controlmaster false",
                               "forwardagent no", "clearallforwardings yes", "globalknownhostsfile /dev/null",
                               "userknownhostsfile %s" % self.kh, "identityfile %s" % self.relay_key]) + "\n")
        self.collect = os.path.join(t, "collect.txt")
        rows = {"meta.collector": "linux-1", "hostkey.fingerprint": self.hk_fpr,
                "authorized_keys.fingerprints": fpr(self.relay_key + ".pub"), "authorized_keys.lines": "1",
                "file./usr/local/lib/ackbird/ackbird/wait.py.sha256": "a" * 64,
                "file./usr/local/lib/ackbird/ackbird/wait.py.meta": "root:root:644",
                "file./usr/local/lib/ackbird/relay-wait-serve.sha256": "b" * 64,
                "user.shell": "/usr/local/lib/ackbird/relay-wait-serve", "unit.active": "active",
                "main_sshd.listening": self.main_sshd, "main_sshd.hostkey": "%s %s" % (main[0], main[1])}
        with open(self.collect, "w") as f:
            f.write("".join("%s\t%s\n" % kv for kv in sorted(rows.items())))
        self.ssh_config = os.path.join(t, "ssh_config")
        open(self.ssh_config, "w").close()
        self.cfg = os.path.join(t, "config.toml")
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "ackbird-sender-a"\nssh_command = "%s"\n'
                    'ssh_config = "%s"\nboundary = "%s"\n%s' % (
                        FAKE, self.ssh_config, self.boundary,
                        'admin_alias = "sender-a-admin"\n' if self.admin else ""))
        self.ssh_log = os.path.join(t, "ssh.log")
        self.env = {"ACKBIRD_STATE_DIR": self.state, "ACKBIRD_CONFIG": self.cfg, "FAKE_B_G": self.g,
                    "FAKE_B_COLLECT": self.collect, "FAKE_RELAY_ROOT": self.root, "ACKBIRD_BIN": BIN,
                    "FAKE_B_GOODKEY": self.relay_key, "FAKE_SSH_LOG": self.ssh_log, "ACKBIRD_PYTHON": PYTHON}
        # the canary event the sender installer places (N5)
        rc, out, err = run(["emit", "--relay", CANARY, "--run", "canary", "--agent", "ackbird", "--machine",
                            "sender-a", "--owner", "coordinator", "--kind", "completed", "--summary",
                            "ackbird boundary canary; ignore", "--root", self.root])
        self.assertEqual(rc, 0, err)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def st(self, *args, faults=""):
        rc, out, err = run(["selftest", "--machine", "sender-a"] + list(args),
                           env_extra=dict(self.env, FAKE_B_FAULTS=faults))
        self.rc, self.out, self.err = rc, out, err
        return out.splitlines()

    def checks(self):
        res = {}
        for l in self.out.splitlines():
            parts = l.split()
            if len(parts) >= 5 and parts[0] == "selftest" and "result=" not in l:
                res[parts[3]] = parts[4].rstrip(":")
        return res

    def pinned(self):
        self.st("--pin")
        self.assertEqual(self.rc, 0, self.out + self.err)

    def expect(self, fault, check, rc=1):
        self.pinned()
        self.st(faults=fault)
        self.assertEqual(self.rc, rc, self.out)
        self.assertEqual(self.checks().get(check), "FAILED", self.out)
        self.assertIn("result=%s" % ("REGRESSION" if rc == 1 else "INCONCLUSIVE"), self.out.splitlines()[-1])


class Pin(Base):
    def test_pin_writes_expected_0600(self):
        lines = self.st("--pin", "--fingerprint", self.hk_fpr)
        self.assertEqual(self.rc, 0, self.out)
        p = os.path.join(self.state, "boundary", "expected-sender-a.json")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        exp = json.load(open(p))
        self.assertEqual((exp["hostkey_fingerprint"], exp["c0"]["port"], exp["n8"]["applicable"]),
                         (self.hk_fpr, "2222", True))
        self.assertNotIn("main_sshd.hostkey", exp["integrity"])
        self.assertTrue(os.path.exists(os.path.join(self.state, "boundary", "known_hosts-main-sender-a")))
        self.assertIn("boundary=enforced", lines[0])
        # the collector went over the admin alias, never the restricted one
        log = open(self.ssh_log).read().splitlines()
        self.assertTrue(any("sender-a-admin /bin/sh -s" in l for l in log))
        self.assertFalse(any("ackbird-sender-a /bin/sh" in l for l in log))

    def test_pin_refuses_wrong_fingerprint(self):
        self.st("--pin", "--fingerprint", "SHA256:" + "A" * 43)
        self.assertEqual(self.rc, 1)
        self.assertIn("refused", self.out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "boundary", "expected-sender-a.json")))

    def test_pin_refuses_when_known_hosts_holds_another_key(self):
        other = keygen(os.path.join(self.tmp, "other"), "x")
        with open(self.kh, "w") as f:
            f.write("[192.0.2.10]:2222 %s %s\n" % (other[0], other[1]))
        self.st("--pin")
        self.assertEqual(self.rc, 1)
        self.assertIn("pin that key first", self.out)


class NoAdmin(Base):
    admin = False

    def test_pin_requires_admin_alias(self):
        self.st("--pin")
        self.assertEqual(self.rc, 2)
        self.assertIn("admin_alias", self.out)


class Intact(Base):
    def test_all_checks_pass(self):
        self.pinned()
        self.st()
        self.assertEqual(self.rc, 0, self.out)
        self.assertEqual(self.checks(), {k: "ok" for k in ("C0", "P1", "POS", "N1", "N2", "N4", "N5", "N8", "N12")})
        self.assertTrue(all("boundary=enforced" in l for l in self.out.splitlines()))
        self.assertIn("result=intact", self.out.splitlines()[-1])

    def test_no_expected_file_is_inconclusive(self):
        self.st()
        self.assertEqual(self.rc, 2)
        self.assertIn("--pin", self.out)


class NoMainSshd(Base):
    main_sshd = "no"

    def test_n8_skipped_with_note(self):
        self.pinned()
        self.st()
        self.assertEqual(self.rc, 0, self.out)
        self.assertEqual(self.checks()["N8"], "SKIP")
        self.assertIn("not applicable", self.out)


class Trial(Base):
    boundary = "none-TRIAL"

    def test_trial_is_always_inconclusive(self):
        self.pinned()                       # even with a valid pin, a trial is never "intact"
        self.st()
        self.assertEqual(self.rc, 2)
        self.assertIn("boundary=none-TRIAL", self.out)
        self.assertIn("there is no boundary to test", self.out)
        self.assertNotIn("result=intact", self.out)


class Regressions(Base):
    def test_c0_drift_stops_the_run(self):
        self.expect("c0drift", "C0")
        self.assertNotIn("POS", self.checks())
        # after a C0 failure no probe went through the restricted path at all
        self.assertNotIn("-o BatchMode=yes -o StrictHostKeyChecking=yes", open(self.ssh_log).read())

    def test_p1_known_hosts_changed(self):
        self.pinned()
        other = keygen(os.path.join(self.tmp, "other"), "x")
        with open(self.kh, "w") as f:
            f.write("[192.0.2.10]:2222 %s %s\n" % (other[0], other[1]))
        self.st()
        self.assertEqual((self.rc, self.checks()["P1"]), (1, "FAILED"))

    def test_host_key_mismatch_is_regression(self):
        self.expect("hostkey", "POS")

    def test_n1_client_command_ran(self):
        self.expect("shell", "N1")

    def test_n1_command_ran_even_though_wait_answered(self):
        # the nonce check on its own: wait JSON with an end line, plus the echoed nonce
        self.expect("shell_and_wait", "N1")
        self.assertIn("client command may have run", self.out)

    def test_n2_wrong_key_accepted(self):
        self.expect("wrongkey_ok", "N2")

    def test_n4_forwarding_allowed(self):
        self.expect("forward_ok", "N4")

    def test_n8_dedicated_user_on_main_sshd(self):
        self.expect("n8_open", "N8")

    def test_n12_integrity_drift(self):
        self.expect("integrity_drift", "N12")
        self.assertIn("wait.py.sha256", self.out)

    def test_regression_wins_over_inconclusive(self):
        self.expect("shell,canary_missing", "N1")
        self.assertEqual(self.checks()["N5"], "FAILED")


class RaiseIncident(Base):
    """W7: --raise-incident writes one boundary-regression incident on exit 1 only."""

    def incidents(self):
        d = os.path.join(self.state, "incidents")
        return sorted(n for n in os.listdir(d)) if os.path.isdir(d) else []

    def test_regression_raises_one_incident_deduplicated(self):
        self.pinned()
        self.st("--raise-incident", faults="shell")
        self.assertEqual(self.rc, 1)
        self.assertEqual(self.incidents(), ["boundary-regression-sender-a.json"])
        rec = json.load(open(os.path.join(self.state, "incidents", "boundary-regression-sender-a.json")))
        self.assertEqual((rec["machine"], rec["detail"]["failed"]), ("sender-a", ["N1"]))
        self.assertIn("REGRESSION", rec["summary"])
        self.st("--raise-incident", faults="forward_ok")       # still unreported: no second incident
        self.assertEqual(self.incidents(), ["boundary-regression-sender-a.json"])
        self.assertIn("already open", self.out)
        # acknowledged -> the next regression is a new episode with its own id
        open(os.path.join(self.state, "incidents", "boundary-regression-sender-a.reported"), "w").close()
        self.st("--raise-incident", faults="forward_ok")
        new = [n for n in self.incidents() if n.endswith(".json") and n != "boundary-regression-sender-a.json"]
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("boundary-regression-sender-a-"))

    def test_never_on_intact_or_inconclusive(self):
        self.pinned()
        self.st("--raise-incident")
        self.assertEqual(self.rc, 0)
        self.st("--raise-incident", faults="down")
        self.assertEqual(self.rc, 2)
        self.assertEqual(self.incidents(), [])

    def test_without_flag_no_incident_and_health_untouched(self):
        self.pinned()
        self.st(faults="shell")
        self.assertEqual(self.rc, 1)
        self.assertEqual(self.incidents(), [])
        self.st("--raise-incident", faults="shell")
        self.assertFalse(os.path.exists(os.path.join(self.state, "watch-health")))

    def test_reconcile_treats_it_as_wake_worthy(self):
        self.pinned()
        self.st("--raise-incident", faults="shell")
        rc, out, _ = run(["reconcile"], env_extra=dict(self.env, ACKBIRD_NOW="2999-01-01T00:00:00+00:00"))
        self.assertEqual(rc, 1, out)
        self.assertTrue(any("boundary-regression-sender-a" in l and "(log-only)" not in l
                            for l in out.splitlines() if l.startswith("FINDING I1:")), out)


class Inconclusive(Base):
    def test_route_down(self):
        self.expect("down", "POS", rc=2)
        self.assertNotIn("N1", self.checks())

    def test_canary_missing(self):
        self.expect("canary_missing", "N5", rc=2)

    def test_collector_route_down(self):
        self.expect("collectfail", "N12", rc=2)


if __name__ == "__main__":
    unittest.main()
