"""Build 4 Part 0 (Codex review of build 3): Y1 reconcile P1 stat failure,
Y2 bounded read of the secondary list output, Y3 wall_clock restores the
previous ITIMER_REAL state."""
import io
import os
import shutil
import signal
import tempfile
import time
import unittest

import helpers  # noqa: F401  (lib/ on sys.path)
from reconlib import NOW, build_state, reconcile, summary_line
from ackbird import reconcile as R
from ackbird import stateview as sv
from ackbird.adapters import wake as W


class Y1_P1StatFailure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-y1-")
        self.st = os.path.join(self.tmp, "state")
        eid = "20990101-demo-01.sender-a.1.aaaa0001"
        build_state(self.st, pendings=[(eid, {"event_id": eid, "claimed_at": None})])  # no discovered_at
        self.victim = os.path.join(self.st, "pending", eid + ".json")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_stat_failure_is_inconclusive_not_a_crash(self):
        real_stat = os.stat

        def flaky_stat(p, *a, **kw):
            if os.fspath(p) == self.victim:
                raise FileNotFoundError(2, "vanished", p)  # e.g. acked between glob and stat
            return real_stat(p, *a, **kw)
        r = R.Reconcile(sv.View(self.st), None, None, NOW.timestamp())
        os.stat = flaky_stat
        try:
            rc, inc = r.run()
        finally:
            os.stat = real_stat
        out = io.StringIO()
        r.report(rc, inc, out)
        text = out.getvalue()
        self.assertEqual(rc, 2)
        self.assertIn("P1", inc)
        self.assertIn("INCONCLUSIVE P1:", text)
        self.assertIn("result=inconclusive", summary_line(text))

    def test_missing_discovered_at_still_uses_mtime(self):
        old = time.time() - 7200
        os.utime(self.victim, (old, old))
        rc, out, _ = reconcile(self.st, {"ACKBIRD_NOW": sv.utc_iso(time.time())})
        self.assertEqual(rc, 1)
        self.assertIn("file mtime", out)


class Y2_BoundedSecondaryRead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-y2-")
        self.st = os.path.join(self.tmp, "state")
        build_state(self.st)
        self.cmd = os.path.join(self.tmp, "endless")
        with open(self.cmd, "w") as f:
            # never-ending output: must be cut off at the bound, not slurped until timeout
            f.write('#!/bin/sh\nprintf "["\nwhile :; do printf "%%01024d" 0; done\n')
        os.chmod(self.cmd, 0o700)
        self.cfg = os.path.join(self.tmp, "config.toml")
        with open(self.cfg, "w") as f:
            f.write('[secondary]\nlist_command = "%s"\ntimeout_s = 20\n' % self.cmd)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_overflow_killed_while_reading(self):
        t0 = time.monotonic()
        rc, out, err = reconcile(self.st, cfg=self.cfg)
        took = time.monotonic() - t0
        self.assertEqual(rc, 2, out + err)
        self.assertIn("bound", out)
        self.assertNotIn("timed out", out)
        self.assertLess(took, 10)

    def test_slow_command_still_times_out(self):
        with open(self.cmd, "w") as f:
            f.write("#!/bin/sh\nsleep 30\n")
        with open(self.cfg, "w") as f:
            f.write('[secondary]\nlist_command = "%s"\ntimeout_s = 1\n' % self.cmd)
        t0 = time.monotonic()
        rc, out, _ = reconcile(self.st, cfg=self.cfg)
        self.assertEqual(rc, 2)
        self.assertIn("timed out", out)
        self.assertLess(time.monotonic() - t0, 10)


class Y3_TimerRestored(unittest.TestCase):
    def test_previous_timer_and_handler_restored(self):
        fired = []

        def outer(*a):
            fired.append(1)
        old_handler = signal.signal(signal.SIGALRM, outer)
        signal.setitimer(signal.ITIMER_REAL, 30, 5)
        try:
            with W.wall_clock(2):
                time.sleep(0.2)
            remaining, interval = signal.getitimer(signal.ITIMER_REAL)
            self.assertIs(signal.getsignal(signal.SIGALRM), outer)
            self.assertGreater(remaining, 25)
            self.assertLessEqual(remaining, 30)
            self.assertAlmostEqual(interval, 5, places=3)
            self.assertEqual(fired, [])
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)

    def test_overdue_outer_timer_fires_soon_after_restore(self):
        fired = []
        old_handler = signal.signal(signal.SIGALRM, lambda *a: fired.append(1))
        signal.setitimer(signal.ITIMER_REAL, 0.3)
        try:
            with W.wall_clock(2):
                time.sleep(0.5)   # the outer timer's time ran out inside the block
            deadline = time.time() + 1
            while not fired and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(fired, [1])
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)

    def test_no_previous_timer_stays_off(self):
        signal.setitimer(signal.ITIMER_REAL, 0)
        with W.wall_clock(1):
            pass
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_deadline_still_fires(self):
        t0 = time.monotonic()
        with self.assertRaises(W.Deadline):
            with W.wall_clock(1):
                time.sleep(5)
        self.assertLess(time.monotonic() - t0, 3)


if __name__ == "__main__":
    unittest.main()
