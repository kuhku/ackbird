"""Port of the live reconcile wrapper checks (W, 12) to the Muse example hook
adapters/wake-muse-hooks/reconcile-daily.sh.template, rendered against a
fake hook runtime and the real `ackbird reconcile`."""
import json
import os
import shutil
import tempfile
import unittest

import helpers
from reconlib import NOW_ISO, copies_fixture, scenario_a, scenario_b

TEMPLATE = os.path.join(helpers.ROOT, "adapters", "wake-muse-hooks", "reconcile-daily.sh.template")
RUNTIME = '''wake() { printf 'RESULT\\twake\\t%s\\t%s\\n' "$1" "$2"; exit 0; }
silent() { printf 'RESULT\\tsilent\\t%s\\t%s\\n' "$1" "$2"; exit 0; }
'''


class W_Daily(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ackbird-daily-")
        cls.rt = os.path.join(cls.tmp, "runtime.sh")
        with open(cls.rt, "w") as f:
            f.write(RUNTIME)
        cls.stA, cls.stB, cls.stC = (os.path.join(cls.tmp, n) for n in ("stateA", "stateB", "stateC"))
        scenario_a(cls.stA)
        scenario_b(cls.stB)                 # L1 log-only + 1 missing copy INFO
        scenario_b(cls.stC, with_l1=False)  # fully clean
        cls.fix = os.path.join(cls.tmp, "copies.json")
        copies_fixture(cls.fix)
        cls.bad_fix = os.path.join(cls.tmp, "nope.json")
        cls.state_file = os.path.join(cls.tmp, "hookstate", "reconcile.json")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def daily(self, today, state_dir, fixture, dry="0", ackbird=helpers.BIN):
        with open(TEMPLATE) as f:
            t = f.read()
        for k, v in {"HOOK_RUNTIME_LIB": self.rt, "ACKBIRD_BIN": ackbird, "ACKBIRD_STATE_DIR": state_dir,
                     "ACKBIRD_CONFIG": os.path.join(self.tmp, "no-config.toml"),
                     "RECONCILE_STATE_FILE": self.state_file, "TZ": "UTC"}.items():
            t = t.replace("{{%s}}" % k, v)
        self.assertNotIn("{{", t)
        hook = os.path.join(self.tmp, "hook.sh")
        with open(hook, "w") as f:
            f.write(t)
        env = dict(os.environ, ACKBIRD_TODAY=today, ACKBIRD_DRY_RUN=dry, ACKBIRD_NOW=NOW_ISO,
                   ACKBIRD_SECONDARY_FIXTURE=fixture, ACKBIRD_PYTHON=helpers.PYTHON)
        import subprocess
        p = subprocess.run(["sh", hook], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        res = [l.split("\t") for l in p.stdout.decode().splitlines() if l.startswith("RESULT\t")]
        dec = {"decision": res[0][1], "reason": res[0][2], "payload": json.loads(res[0][3])} \
            if len(res) == 1 else None
        return dec, res, p.stdout.decode() + p.stderr.decode()

    def state(self):
        try:
            with open(self.state_file) as f:
                return json.load(f)
        except OSError:
            return None

    def test_W01_clean_one_silent_decision(self):
        d, res, raw = self.daily("2099-01-01", self.stC, self.fix)
        self.assertEqual((len(res), d["decision"]), (1, "silent"), raw)

    def test_W02_clean_state_saved(self):
        self.assertEqual((self.state()["last_run"], self.state()["inconsec_days"]), ("2099-01-01", 0))

    def test_W03_second_run_same_day_silent(self):
        d, _, raw = self.daily("2099-01-01", self.stA, self.fix)
        self.assertEqual(d["decision"], "silent", raw)
        self.assertIn("already ran", d["reason"])

    def test_W04_findings_wake(self):
        d, _, raw = self.daily("2099-01-02", self.stA, self.fix)
        type(self).w4 = d
        self.assertEqual(d["decision"], "wake", raw)

    def test_W05_wake_payload_summary_and_finding_lines(self):
        d = self.w4
        self.assertTrue(d["payload"]["summary"].startswith("reconcile 2099-01-01 result=findings"))
        self.assertEqual(sum(1 for l in d["payload"]["findings"] if l.startswith("FINDING ")), 10)

    def test_W06_log_only_silent(self):
        d, _, raw = self.daily("2099-01-03", self.stB, self.fix)
        self.assertEqual(d["decision"], "silent", raw)
        self.assertTrue(any(l.startswith("INFO M1:") for l in d["payload"]["detail"]))

    def test_W07_inconclusive_days_1_2_silent_day_3_wake(self):
        seq = [self.daily(day, self.stC, self.bad_fix)[0]["decision"]
               for day in ("2099-01-04", "2099-01-05", "2099-01-06")]
        self.assertEqual(seq, ["silent", "silent", "wake"])

    def test_W08_streak_counted_3(self):
        self.assertEqual(self.state()["inconsec_days"], 3)

    def test_W09_gap_resets_streak(self):
        d, _, raw = self.daily("2099-01-08", self.stC, self.bad_fix)  # gap on 01-07
        self.assertEqual((d["decision"], self.state()["inconsec_days"]), ("silent", 1), raw)

    def test_W10_clean_resets_streak(self):
        self.daily("2099-01-09", self.stC, self.fix)
        self.assertEqual(self.state()["inconsec_days"], 0)

    def test_W11_dry_run_leaves_state(self):
        before = open(self.state_file).read()
        d, _, raw = self.daily("2099-01-10", self.stA, self.fix, dry="1")
        self.assertEqual(d["decision"], "wake", raw)
        self.assertEqual(open(self.state_file).read(), before)

    def test_W12_crash_is_inconclusive_never_clean(self):
        d, _, raw = self.daily("2099-01-11", self.stC, self.fix,
                               ackbird=os.path.join(self.tmp, "missing-ackbird"))
        self.assertEqual(d["decision"], "silent", raw)
        self.assertIn("inconclusive", d["reason"])
        self.assertIn("result=crash", self.state()["last_summary"])


if __name__ == "__main__":
    unittest.main()
