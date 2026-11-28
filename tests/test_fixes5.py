"""Build 5 Part 0 (Codex review of build 4): Z1 emit fsync after fchmod,
Z2 incident ack fsyncs the directory, Z3 emit delivery writes the whole
line, Z4 incident ack trusts only a regular, non-symlink marker and removes
a partial one."""
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

import helpers  # noqa: F401
from reconlib import NOW_ISO, build_state, wj
from ackbird import emit as EM
from ackbird import incident as INC
from ackbird import stateview as sv

RID = "20990101-demo-01"


class Patched(object):
    """Temporarily replace os.<name> functions."""

    def __init__(self, **fns):
        self.fns = fns

    def __enter__(self):
        self.old = {k: getattr(os, k) for k in self.fns}
        for k, v in self.fns.items():
            setattr(os, k, v)

    def __exit__(self, *a):
        for k, v in self.old.items():
            setattr(os, k, v)


def emit_args(root, *extra):
    return EM.parser().parse_args(["--relay", RID, "--run", "demo-run-01", "--agent", "agent-a",
                                   "--machine", "sender-a", "--owner", "coordinator", "--kind", "completed",
                                   "--summary", "done", "--root", root] + list(extra))


class Z1_FsyncAfterChmod(unittest.TestCase):
    def test_envelope_fsynced_after_fchmod(self):
        tmp = tempfile.mkdtemp(prefix="ackbird-z1-")
        try:
            log, real_fchmod, real_fsync, real_rename = [], os.fchmod, os.fsync, os.rename

            def ino(fd):
                st = os.fstat(fd)
                return (st.st_dev, st.st_ino)

            def fchmod(fd, mode):
                log.append(("fchmod", ino(fd), mode))
                return real_fchmod(fd, mode)

            def fsync(fd):
                log.append(("fsync", ino(fd), None))
                return real_fsync(fd)

            def rename(a, b):
                log.append(("rename", None, b))
                return real_rename(a, b)
            with Patched(fchmod=fchmod, fsync=fsync, rename=rename):
                EM.emit(emit_args(os.path.join(tmp, "relay")), io.StringIO())
            ch = [i for i, e in enumerate(log) if e[0] == "fchmod" and e[2] == EM.ENVELOPE_MODE]
            rn = [i for i, e in enumerate(log) if e[0] == "rename"]
            self.assertEqual((len(ch), len(rn)), (1, 1))
            env_ino = log[ch[0]][1]
            between = log[ch[0] + 1:rn[0]]
            self.assertIn(("fsync", env_ino, None), between,
                          "the envelope is not fsynced between its fchmod and the rename: %r" % log)
        finally:
            shutil.rmtree(tmp)


class Z3_DeliveryFullLine(unittest.TestCase):
    def test_short_writes_still_produce_whole_lines(self):
        tmp = tempfile.mkdtemp(prefix="ackbird-z3-")
        try:
            real_write = os.write

            def short_write(fd, data):
                # every write to delivery.jsonl lands only partly
                try:
                    target = os.readlink("/proc/self/fd/%d" % fd)
                except OSError:
                    target = ""
                if target.endswith("delivery.jsonl") and len(data) > 1:
                    return real_write(fd, bytes(data[:len(data) // 2]))
                return real_write(fd, data)
            route = os.path.join(tmp, "route")
            with open(route, "w") as f:
                f.write("#!/bin/sh\ncat >/dev/null\nexit 0\n")
            os.chmod(route, 0o700)
            with Patched(write=short_write):
                EM.emit(emit_args(os.path.join(tmp, "relay"), "--secondary", route), io.StringIO())
            with open(os.path.join(tmp, "relay", RID, "outbox", "delivery.jsonl")) as f:
                lines = [json.loads(l) for l in f.read().splitlines()]
            self.assertEqual([l["state"] for l in lines], ["published", "attempt_started", "accepted"])
        finally:
            shutil.rmtree(tmp)

    def test_write_returning_zero_raises_and_secondary_not_called(self):
        tmp = tempfile.mkdtemp(prefix="ackbird-z3b-")
        try:
            real_write = os.write
            calls = os.path.join(tmp, "route-called")
            route = os.path.join(tmp, "route")
            with open(route, "w") as f:
                f.write("#!/bin/sh\ntouch '%s'\ncat >/dev/null\n" % calls)
            os.chmod(route, 0o700)
            seen = []

            def zero_on_attempt(fd, data):
                if b'"attempt_started"' in bytes(data):
                    seen.append(1)
                    return 0
                return real_write(fd, data)
            with Patched(write=zero_on_attempt):
                with self.assertRaises(OSError):
                    EM.emit(emit_args(os.path.join(tmp, "relay"), "--secondary", route), io.StringIO())
            self.assertTrue(seen)
            self.assertFalse(os.path.exists(calls), "secondary ran after a failed attempt_started write")
        finally:
            shutil.rmtree(tmp)


class IncidentBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-z4-")
        self.st = os.path.join(self.tmp, "state")
        build_state(self.st)
        wj(os.path.join(self.st, "incidents", "bad-x-1.json"),
           {"id": "bad-x-1", "created_at": NOW_ISO, "summary": "s"})
        self.marker = os.path.join(self.st, "incidents", "bad-x-1.reported")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def ack(self, iid="bad-x-1"):
        out = io.StringIO()
        old = sys.stderr
        sys.stderr = io.StringIO()
        try:
            rc = self._ack(iid, out)
        finally:
            self.stderr, sys.stderr = sys.stderr.getvalue(), old
        return rc, out.getvalue().strip()

    def _ack(self, iid, out):
        try:
            return INC.cmd_ack(sv.View(self.st), [iid], sv.ts(NOW_ISO), out)
        except ValueError as e:
            sys.stderr.write(str(e))
            return 2
        except OSError as e:
            sys.stderr.write(str(e))
            return 1


class Z2_DirFsync(IncidentBase):
    def test_incidents_dir_fsynced_after_marker(self):
        log, real_fsync = [], os.fsync

        def fsync(fd):
            log.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return real_fsync(fd)
        with Patched(fsync=fsync):
            rc, out = self.ack()
        self.assertEqual((rc, out), (0, "ACKED"))
        self.assertIn(True, log, "the incidents directory was never fsynced")
        self.assertEqual(log[-1], True, "the directory fsync must come after the marker's own fsync")


class Z4_MarkerTrust(IncidentBase):
    def test_symlink_marker_is_not_an_acknowledgement(self):
        target = os.path.join(self.tmp, "elsewhere")
        open(target, "w").close()
        os.symlink(target, self.marker)
        rc, out = self.ack()
        self.assertNotEqual(out, "ALREADY_REPORTED")
        self.assertEqual(rc, 2)
        self.assertIn("not a regular file", self.stderr)

    def test_directory_marker_is_not_an_acknowledgement(self):
        os.mkdir(self.marker)
        rc, out = self.ack()
        self.assertNotEqual(out, "ALREADY_REPORTED")
        self.assertEqual(rc, 2)

    def test_regular_marker_is_already_reported(self):
        with open(self.marker, "w") as f:
            f.write("reported_at x\n")
        self.assertEqual(self.ack(), (0, "ALREADY_REPORTED"))

    def test_failed_write_leaves_no_marker(self):
        real_write = os.write

        def failing(fd, data):
            if b"ackbird incident ack" in bytes(data):
                real_write(fd, bytes(data[:5]))   # partial, then the disk "fails"
                raise OSError(28, "No space left on device")
            return real_write(fd, data)
        with Patched(write=failing):
            rc, out = self.ack()
        self.assertEqual(rc, 1)
        self.assertNotEqual(out, "ACKED")
        self.assertFalse(os.path.lexists(self.marker), "a partial marker was left behind")
        rc, out = self.ack()                 # a later ack works normally
        self.assertEqual((rc, out), (0, "ACKED"))


if __name__ == "__main__":
    unittest.main()
