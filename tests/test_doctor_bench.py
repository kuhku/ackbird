"""`ackbird doctor` (each FAIL path produced exactly once) and `ackbird bench`."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import helpers
from helpers import BIN, HERE, PYTHON, run

FAKE = os.path.join(HERE, "fakes", "fake-ssh-boundary")


class Doctor(unittest.TestCase):
    def setUp(self):
        os.chmod(FAKE, 0o755)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-doc-"))
        t = self.tmp
        self.state = os.path.join(t, "state")
        os.makedirs(self.state, mode=0o700)
        os.chmod(self.state, 0o700)
        hk = os.path.join(t, "hk")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "h", "-f", hk], check=True)
        self.hk_fpr = subprocess.run(["ssh-keygen", "-lf", hk + ".pub"], stdout=subprocess.PIPE
                                     ).stdout.decode().split()[1]
        self.kh = os.path.join(t, "kh")
        with open(self.kh, "w") as f:
            f.write("[192.0.2.10]:2222 %s\n" % " ".join(open(hk + ".pub").read().split()[:2]))
        self.g = os.path.join(t, "G")
        with open(self.g, "w") as f:
            f.write("\n".join(["hostname 192.0.2.10", "port 2222", "user ackbird-wait", "batchmode yes",
                               "stricthostkeychecking true", "identitiesonly yes", "controlmaster false",
                               "forwardagent no", "clearallforwardings yes", "globalknownhostsfile /dev/null",
                               "userknownhostsfile %s" % self.kh, "identityfile %s/id" % t]) + "\n")
        os.makedirs(os.path.join(self.state, "boundary"))
        self.exp = os.path.join(self.state, "boundary", "expected-sender-a.json")
        self.pin(self.hk_fpr)
        self.cfg = os.path.join(t, "config.toml")
        self.write_cfg('[wake]\nadapter = "jsonl"\npath = "%s/wakes.jsonl"\n' % t)
        self.env = {"ACKBIRD_STATE_DIR": self.state, "ACKBIRD_CONFIG": self.cfg, "FAKE_B_G": self.g,
                    "FAKE_SSH_LOG": os.path.join(t, "ssh.log"), "ACKBIRD_PYTHON": PYTHON}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def pin(self, fp):
        with open(self.exp, "w") as f:
            json.dump({"c0": {"hostname": "192.0.2.10", "port": "2222", "userknownhostsfile": self.kh,
                              "identityfile": "%s/id" % self.tmp}, "hostkey_fingerprint": fp}, f)

    def write_cfg(self, wake, boundary="enforced"):
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "ackbird-sender-a"\nssh_command = "%s"\nboundary = "%s"\n%s\n%s'
                    % (FAKE, boundary, "ack_trial = true" if boundary == "none-TRIAL" else "", wake))

    def doctor(self, faults=""):
        rc, out, err = run(["doctor"], env_extra=dict(self.env, FAKE_B_FAULTS=faults))
        self.rc, self.out = rc, out
        return [l for l in out.splitlines() if l.startswith("FAIL ")]

    def test_healthy(self):
        self.assertEqual(self.doctor(), [], self.out)
        self.assertEqual(self.rc, 0)
        for c in ("config", "state-dir", "watcher", "wake", "sender-a:ssh-G", "sender-a:hostkey",
                  "pending", "processed", "incidents"):
            self.assertRegex(self.out, r"(?m)^OK %s:" % re.escape(c))
        self.assertTrue(self.out.splitlines()[-1].startswith("doctor: "))

    def test_config_fail_once(self):
        with open(self.cfg, "w") as f:
            f.write("[machine.sender-a\n")
        fails = self.doctor()
        self.assertEqual(len(fails), 1, self.out)
        self.assertTrue(fails[0].startswith("FAIL config:"))
        self.assertEqual(self.rc, 1)

    def test_state_dir_mode_fail_once(self):
        os.chmod(self.state, 0o755)
        fails = self.doctor()
        self.assertEqual([f.split(":")[0] for f in fails], ["FAIL state-dir"], self.out)

    def test_exec_adapter_missing_fail_once(self):
        self.write_cfg('[wake]\nadapter = "exec"\ncommand = "%s/no-such-notifier --x"\n' % self.tmp)
        fails = self.doctor()
        self.assertEqual([f.split(":")[0] for f in fails], ["FAIL wake"], self.out)

    def test_ssh_G_drift_fail_once(self):
        fails = self.doctor(faults="c0drift")
        self.assertEqual([f.split(":")[0] + ":" + f.split(":")[1] for f in fails], ["FAIL sender-a:ssh-G"],
                         self.out)
        self.assertIn("batchmode yes", fails[0])

    def test_hostkey_mismatch_fail_once(self):
        self.pin("SHA256:" + "B" * 43)
        fails = self.doctor()
        self.assertEqual([f.split(":")[0] + ":" + f.split(":")[1] for f in fails], ["FAIL sender-a:hostkey"],
                         self.out)

    def test_watcher_import_fail_once(self):
        from ackbird import doctor as D
        broken = os.path.join(self.tmp, "broken-lib")
        shutil.copytree(helpers.LIB, broken)
        os.unlink(os.path.join(broken, "ackbird", "watch.py"))
        old_lib, out, old_env = D.LIB, io.StringIO(), dict(os.environ)
        os.environ.update(self.env)
        real = sys.stdout
        try:
            D.LIB, sys.stdout = broken, out
            rc = D.main([])
        finally:
            D.LIB, sys.stdout = old_lib, real
            os.environ.clear()
            os.environ.update(old_env)
        fails = [l for l in out.getvalue().splitlines() if l.startswith("FAIL ")]
        self.assertEqual([f.split(":")[0] for f in fails], ["FAIL watcher"], out.getvalue())
        self.assertEqual(rc, 1)

    def test_warnings_do_not_fail(self):
        self.write_cfg("", boundary="none-TRIAL")
        os.makedirs(os.path.join(self.state, "pending"))
        with open(os.path.join(self.state, "pending", "20990101-demo-01.sender-a.1.aaaa0001.json"), "w") as f:
            json.dump({"discovered_at": "2000-01-01T00:00:00+00:00"}, f)
        os.makedirs(os.path.join(self.state, "incidents"))
        with open(os.path.join(self.state, "incidents", "bad-x-1.json"), "w") as f:
            json.dump({"id": "bad-x-1"}, f)
        self.assertEqual(self.doctor(), [], self.out)
        self.assertEqual(self.rc, 0)
        for c in ("wake", "sender-a:boundary", "pending", "incidents"):
            self.assertRegex(self.out, r"(?m)^WARN %s:" % re.escape(c))

    def hostkey_line(self):
        lines = [l for l in self.out.splitlines() if " sender-a:hostkey:" in l]
        self.assertEqual(len(lines), 1, self.out)
        return lines[0]

    def test_ab1_trial_with_missing_known_hosts_fails(self):
        os.unlink(self.exp)
        os.unlink(self.kh)
        self.write_cfg("", boundary="none-TRIAL")
        self.doctor()
        line = self.hostkey_line()
        self.assertTrue(line.startswith("FAIL sender-a:hostkey: known_hosts file missing: %s" % self.kh), line)
        self.assertIn("ssh-keyscan", line)
        self.assertEqual(self.rc, 1)

    def test_ab1_trial_with_known_hosts_present_is_ok(self):
        os.unlink(self.exp)
        self.write_cfg("", boundary="none-TRIAL")
        self.doctor()
        self.assertTrue(self.hostkey_line().startswith("OK sender-a:hostkey: trial machine: no self-test pin"))
        self.assertEqual(self.rc, 0)

    def test_ab1_enforced_with_missing_known_hosts_fails(self):
        for pinned in (True, False):
            with self.subTest(pinned=pinned):
                if not pinned and os.path.exists(self.exp):
                    os.unlink(self.exp)
                if os.path.exists(self.kh):
                    os.unlink(self.kh)
                self.doctor()
                line = self.hostkey_line()
                self.assertTrue(line.startswith("FAIL sender-a:hostkey: known_hosts file missing: %s" % self.kh),
                                line)
                self.assertIn("FINGERPRINT", line)
                self.assertIn("ackbird selftest --machine sender-a --pin", line)
                self.assertEqual(self.rc, 1)

    def test_ab1_enforced_with_known_hosts_present_keeps_the_pin_check(self):
        self.doctor()
        self.assertTrue(self.hostkey_line().startswith("OK sender-a:hostkey: known_hosts holds exactly the pinned key"))
        os.unlink(self.exp)
        self.doctor()
        self.assertTrue(self.hostkey_line().startswith("WARN sender-a:hostkey: not pinned yet"))

    def test_trial_alias_may_use_any_user(self):
        # a trial machine has no dedicated user: the operator's own login must not FAIL doctor
        with open(self.g) as f:
            g = f.read().replace("user ackbird-wait", "user operator")
        with open(self.g, "w") as f:
            f.write(g)
        os.unlink(self.exp)
        self.write_cfg("", boundary="none-TRIAL")
        self.assertEqual(self.doctor(), [], self.out)
        # no pin advice a trial machine cannot follow (selftest refuses trial machines)
        self.assertRegex(self.out, r"(?m)^OK sender-a:hostkey: trial machine: no self-test pin")
        self.assertNotIn("--pin", self.out)
        self.write_cfg("")                                     # enforced: the dedicated user is required
        self.assertEqual([f.split(":")[0] + ":" + f.split(":")[1] for f in self.doctor()], ["FAIL sender-a:ssh-G"])
        self.assertIn("user ackbird-wait", self.out)

    def test_read_only(self):
        before = sorted(os.walk(self.state))
        self.doctor()
        self.assertEqual(sorted(os.walk(self.state)), before)


class Bench(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-bench-t-")
        self.cfg = os.path.join(self.tmp, "c.toml")
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "a"\nboundary = "enforced"\nwait_timeout_s = 2\nssh_cap_s = 15\n')
        self.env = {"ACKBIRD_CONFIG": self.cfg, "ACKBIRD_STATE_DIR": os.path.join(self.tmp, "st")}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_three_events_all_discovered(self):
        rc, out, err = run(["bench", "--machine", "sender-a", "--events", "3"], env_extra=self.env)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("LOCAL", out)
        self.assertIn("no ssh, no network, no boundary", out)
        m = re.search(r"events=3 discovered=3 p50=(\d+)ms p95=(\d+)ms max=(\d+)ms", out)
        self.assertIsNotNone(m, out)
        self.assertTrue(all(int(x) > 0 for x in m.groups()))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "st")))   # the real state dir is untouched

    def test_usage(self):
        self.assertEqual(run(["bench"], env_extra=self.env)[0], 2)
        self.assertEqual(run(["bench", "--machine", "sender-z"], env_extra=self.env)[0], 2)
        self.assertEqual(run(["bench", "--machine", "sender-a", "--events", "0"], env_extra=self.env)[0], 2)


if __name__ == "__main__":
    unittest.main()
