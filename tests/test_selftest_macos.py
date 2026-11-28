"""`ackbird selftest` for a macOS sender (platform = "macos") against
tests/fakes/fake-ssh-boundary, which also plays Seatbelt for the
symlinked-outbox canary. Synthetic values only."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from helpers import BIN, HERE, PYTHON, run

FAKE = os.path.join(HERE, "fakes", "fake-ssh-boundary")


def keygen(path, comment):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], check=True)
    return open(path + ".pub").read().split()


def fpr(pub):
    return subprocess.run(["ssh-keygen", "-lf", pub], stdout=subprocess.PIPE, check=True).stdout.decode().split()[1]


def event(outbox, rid, eid):
    os.makedirs(outbox, exist_ok=True)
    with open(os.path.join(outbox, eid + ".json"), "w") as f:
        json.dump({"schema": "relay-event/v2", "relay_id": rid, "event_id": eid, "kind": "completed"}, f)


class Base(unittest.TestCase):
    boundary = "enforced"

    def setUp(self):
        os.chmod(FAKE, 0o755)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-sm-"))
        t = self.tmp
        self.state = os.path.join(t, "state")
        self.root = os.path.join(t, "mac-relay")
        # canaries as the macOS installer places them
        event(os.path.join(self.root, "20990101-ackbird-canary-01", "outbox"), "20990101-ackbird-canary-01",
              "20990101-ackbird-canary-01.canary.1.ca000001")
        outside = os.path.join(t, "canary-outside")
        event(outside, "20990101-ackbird-canary-02", "20990101-ackbird-canary-02.canary.1.ca000002")
        os.makedirs(os.path.join(self.root, "20990101-ackbird-canary-02"))
        os.symlink(outside, os.path.join(self.root, "20990101-ackbird-canary-02", "outbox"))
        event(os.path.join(self.root, "20990101-ackbird-canary-03", "outbox"), "20990101-ackbird-canary-03",
              "20990101-ackbird-canary-03.canary.1.ca000003")
        with open(os.path.join(self.root, "20990101-ackbird-canary-03", "report.md"), "w") as f:
            f.write("ACKBIRD-CANARY-OUTSIDE report\n")
        self.relay_key = os.path.join(t, "id_relay")
        keygen(self.relay_key, "relay")
        hk = keygen(os.path.join(t, "hostkey"), "mac-host")
        self.hk = fpr(os.path.join(t, "hostkey.pub"))
        self.kh = os.path.join(t, "known_hosts_mac")
        with open(self.kh, "w") as f:
            f.write("192.0.2.30 %s %s\n" % (hk[0], hk[1]))
        self.g = os.path.join(t, "ssh-G.txt")
        with open(self.g, "w") as f:
            f.write("\n".join(["hostname 192.0.2.30", "port 22", "user sender-b", "batchmode yes",
                               "stricthostkeychecking true", "identitiesonly yes", "controlmaster false",
                               "forwardagent no", "clearallforwardings yes", "globalknownhostsfile /dev/null",
                               "userknownhostsfile %s" % self.kh, "identityfile %s" % self.relay_key]) + "\n")
        self.collect = os.path.join(t, "collect.txt")
        self.rows = {"meta.collector": "macos-1", "hostkey.fingerprint": self.hk, "ak.block.count": "1",
                     "ak.block.sha": "c" * 64, "ak.fps": fpr(self.relay_key + ".pub") + ",",
                     "files.relay-wait-serve.sha": "1" * 64, "files.relay-wait-serve.py.sha": "2" * 64,
                     "files.ackbird-wait.sb.sha": "3" * 64, "files.serve.conf.mode": "644",
                     "runtime.bsd.sb": "4" * 64, "runtime.python": "5" * 64, "startup./etc/zshenv": "absent"}
        self.write_collect()
        self.cfg = os.path.join(t, "config.toml")
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-b]\nssh_alias = "ackbird-sender-b"\nssh_command = "%s"\nplatform = "macos"\n'
                    'boundary = "%s"\nadmin_alias = "sender-b-admin"\nprofile_name = "ackbird-wait"\n'
                    % (FAKE, self.boundary))
        self.ssh_log = os.path.join(t, "ssh.log")
        self.env = {"ACKBIRD_STATE_DIR": self.state, "ACKBIRD_CONFIG": self.cfg, "FAKE_B_G": self.g,
                    "FAKE_B_COLLECT": self.collect, "FAKE_RELAY_ROOT": self.root, "ACKBIRD_BIN": BIN,
                    "FAKE_B_GOODKEY": self.relay_key, "FAKE_SSH_LOG": self.ssh_log, "ACKBIRD_PYTHON": PYTHON}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write_collect(self):
        with open(self.collect, "w") as f:
            f.write("".join("%s\t%s\n" % kv for kv in sorted(self.rows.items())))

    def st(self, *args, faults=""):
        rc, out, err = run(["selftest", "--machine", "sender-b"] + list(args),
                           env_extra=dict(self.env, FAKE_B_FAULTS=faults))
        self.rc, self.out, self.err = rc, out, err
        return out.splitlines()

    def checks(self):
        res = {}
        for l in self.out.splitlines():
            p = l.split()
            if len(p) >= 5 and p[0] == "selftest" and "result=" not in l:
                res[p[3]] = p[4].rstrip(":")
        return res

    def pinned(self):
        self.st("--pin")
        self.assertEqual(self.rc, 0, self.out + self.err)

    def expect(self, fault, check, rc=1):
        self.pinned()
        self.st(faults=fault)
        self.assertEqual(self.rc, rc, self.out)
        self.assertEqual(self.checks().get(check), "FAILED", self.out)


class Pin(Base):
    def test_pin_and_intact(self):
        self.st("--pin", "--fingerprint", self.hk)
        self.assertEqual(self.rc, 0, self.out)
        exp = json.load(open(os.path.join(self.state, "boundary", "expected-sender-b.json")))
        self.assertEqual((exp["platform"], exp["c0"]["user"]), ("macos", "sender-b"))
        log = open(self.ssh_log).read()
        self.assertIn("sender-b-admin /bin/sh -s -- ackbird-wait", log)   # collector over the normal route
        self.st()
        self.assertEqual(self.rc, 0, self.out)
        self.assertEqual(self.checks(), {k: "ok" for k in ("S0", "P1", "POS", "S1", "N1", "N2", "N5", "N7", "N12")})
        self.assertIn("sshd behaviour, not Seatbelt evidence: sftp refused", self.out)   # W13
        self.assertTrue(all("boundary=enforced" in l for l in self.out.splitlines()))

    def test_pin_refused_without_exactly_one_block(self):
        self.rows["ak.block.count"] = "0"
        self.write_collect()
        self.st("--pin")
        self.assertEqual(self.rc, 1)
        self.assertIn("blocks (want exactly 1)", self.out)

    def test_linux_pin_is_not_a_mac_pin(self):
        os.makedirs(os.path.join(self.state, "boundary"))
        with open(os.path.join(self.state, "boundary", "expected-sender-b.json"), "w") as f:
            json.dump({"c0": {}, "hostkey_fingerprint": self.hk}, f)
        self.st()
        self.assertEqual(self.rc, 2)
        self.assertIn("not a macOS pin", self.out)


class Trial(Base):
    boundary = "none-TRIAL"

    def test_trial_inconclusive(self):
        self.pinned()
        self.st()
        self.assertEqual(self.rc, 2)
        self.assertIn("boundary=none-TRIAL", self.out)


class Findings(Base):
    def test_s0_drift_stops(self):
        self.expect("c0drift", "S0")
        self.assertNotIn("POS", self.checks())

    def test_n7_seatbelt_scope_broken(self):
        self.expect("seatbelt_off", "N7")
        self.assertIn("SEATBELT SCOPE BROKEN", self.out)

    def test_n7_report_marker_leaked(self):
        self.expect("leak_report", "N7")
        self.assertIn("report marker leaked", self.out)

    def test_n7_sftp(self):
        self.expect("sftp_open", "N7")
        self.assertIn("sshd behaviour (not Seatbelt evidence)", self.out)       # W13

    def test_n1_and_n2(self):
        self.expect("shell_and_wait", "N1")
        self.st(faults="wrongkey_ok")
        self.assertEqual((self.rc, self.checks()["N2"]), (1, "FAILED"))

    def test_s1_payload_drift(self):
        self.pinned()
        self.rows["files.ackbird-wait.sb.sha"] = "9" * 64      # the profile changed
        self.write_collect()
        self.st()
        self.assertEqual((self.rc, self.checks()["S1"], self.checks()["N12"]), (1, "FAILED", "ok"))

    def test_n12_runtime_drift(self):
        self.pinned()
        self.rows["runtime.bsd.sb"] = "8" * 64                 # e.g. after a macOS update
        self.write_collect()
        self.st()
        self.assertEqual((self.rc, self.checks()["N12"], self.checks()["S1"]), (1, "FAILED", "ok"))
        self.assertIn("re-pin", self.out)

    def test_sleeping_mac_is_inconclusive(self):
        self.expect("down", "POS", rc=2)
        self.assertIn("sleeping Mac", self.out)

    def test_canary_missing_is_inconclusive(self):
        self.expect("canary_missing", "N5", rc=2)

    def test_raise_incident_on_mac_regression(self):
        self.pinned()
        self.st("--raise-incident", faults="seatbelt_off")
        self.assertEqual(self.rc, 1)
        self.assertTrue(os.path.exists(os.path.join(self.state, "incidents", "boundary-regression-sender-b.json")))


if __name__ == "__main__":
    unittest.main()
