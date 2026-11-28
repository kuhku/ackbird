"""`ackbird emit`: envelope building, report hash/lines, sequencing across
concurrent processes, the per-relay cap, atomic publish, dry-run, the
secondary route and delivery.jsonl. Synthetic fixtures only."""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

import helpers
from helpers import BIN, PYTHON, jsonl, run
from ackbird import emit as EM
from ackbird import envelope as E

RID = "20990101-demo-01"
EID_RE = re.compile(r"^%s\.sender-a\.([1-9][0-9]*)\.([0-9a-f]{8})$" % re.escape(RID))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-emit-")
        self.root = os.path.join(self.tmp, "relay")
        self.outbox = os.path.join(self.root, RID, "outbox")
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def args(self, *extra, kind="completed", summary="Built the parser; report in report.md"):
        return ["emit", "--relay", RID, "--run", "demo-run-01", "--agent", "agent-a", "--machine", "sender-a",
                "--owner", "coordinator", "--kind", kind, "--summary", summary, "--root", self.root] + list(extra)

    def emit(self, *extra, **kw):
        env = kw.pop("env", None)
        p = subprocess.run([BIN] + self.args(*extra, **kw), cwd=self.work, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=dict(os.environ, ACKBIRD_PYTHON=PYTHON, **(env or {})))
        self.rc, self.out, self.err = p.returncode, p.stdout.decode().strip(), p.stderr.decode()
        return self.out

    def envelopes(self):
        if not os.path.isdir(self.outbox):
            return []
        return sorted(n for n in os.listdir(self.outbox) if n.endswith(".json") and not n.startswith("."))

    def load(self, eid):
        with open(os.path.join(self.outbox, eid + ".json"), "rb") as f:
            return E.strict_loads(f.read())

    def delivery(self):
        p = os.path.join(self.outbox, "delivery.jsonl")
        return jsonl(open(p).read()) if os.path.exists(p) else []

    def report(self, name, data):
        p = os.path.join(self.work, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def leftovers(self):
        return [n for n in os.listdir(self.outbox) if n.startswith(".tmp-") or n.endswith(".reserved")]


class Envelope(Base):
    def test_published_envelope_is_valid_and_readable(self):
        eid = self.emit()
        self.assertEqual(self.rc, 0, self.err)
        m = EID_RE.match(eid)
        self.assertIsNotNone(m, eid)
        env = self.load(eid)
        self.assertEqual(E.validate(env), [])
        self.assertEqual((env["source"], env["state_seq"], env["report_location"], env["needs_user_action"]),
                         ("ackbird-emit/1", 1, None, False))
        self.assertRegex(env["occurred_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        st = os.stat(os.path.join(self.outbox, eid + ".json"))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o644)

    def test_wait_returns_the_emitted_event(self):
        eid = self.emit()
        rc, out, _ = run(["wait", "--root", self.root],
                         stdin=json.dumps({"timeout_s": 3, "watches": [{"relay_id": RID}]}))
        events = [l for l in jsonl(out) if l["type"] == "event"]
        self.assertEqual([e["event_id"] for e in events], [eid])

    def test_decision_carries_action(self):
        eid = self.emit("--option", "A", "--option", "B", "--recommendation", "A", "--needs-user-action",
                        kind="decision", summary="Pick the storage backend; details in report.md")
        env = self.load(eid)
        self.assertEqual(env["action"], {"question": "Pick the storage backend; details in report.md",
                                         "options": ["A", "B"], "recommendation": "A", "blocked_on": None})
        self.assertTrue(env["needs_user_action"])

    def test_blocked_with_question(self):
        eid = self.emit("--question", "May I use the staging key?", "--blocked-on", "credentials",
                        kind="blocked", summary="Blocked: no staging credentials")
        a = self.load(eid)["action"]
        self.assertEqual((a["question"], a["options"], a["blocked_on"]),
                         ("May I use the staging key?", None, "credentials"))

    def test_brief_version(self):
        self.assertEqual(self.load(self.emit("--brief-version", "3"))["brief_version"], "3")


class Report(Base):
    def check(self, data, expect_lines):
        path = self.report("report.md", data)
        env = self.load(self.emit("--report", path))
        rl = env["report_location"]
        self.assertEqual(rl, {"machine": "sender-a", "path": path,
                              "sha256": hashlib.sha256(data).hexdigest(), "lines": expect_lines})

    def test_fixtures_hash_and_wc_l_lines(self):
        self.check(b"alpha\nbeta\ngamma\n", 3)
        shutil.rmtree(self.root)
        self.check(b"alpha\nbeta\ngamma", 2)          # no trailing newline: wc -l says 2
        shutil.rmtree(self.root)
        self.check(b"", 0)
        shutil.rmtree(self.root)
        self.check(b"a\r\nb\r\n\xe3\x81\x82\n", 3)    # CRLF and UTF-8 count by newline bytes
        shutil.rmtree(self.root)
        self.check(b"\x00\xff" * 40000 + b"\n", 1)

    def test_known_digest(self):
        path = self.report("r.txt", b"ackbird\n")
        rl = self.load(self.emit("--report", path))["report_location"]
        # pinned from `printf 'ackbird\n' | sha256sum` (independent of Python)
        self.assertEqual(rl["sha256"], "6c043d2ad41d0eb2dca515a2faf3bd2a4669efae92f9887e08f535051b10bf76")
        self.assertEqual(rl["lines"], 1)

    def test_relative_path_made_absolute_against_cwd(self):
        self.report("report.md", b"x\n")
        rl = self.load(self.emit("--report", "report.md"))["report_location"]
        # canonicalise both sides: on macOS the temp dir is under /var, a symlink to /private/var
        self.assertEqual(os.path.realpath(rl["path"]), os.path.realpath(os.path.join(self.work, "report.md")))
        self.assertTrue(os.path.isabs(rl["path"]))

    def test_missing_report_writes_nothing(self):
        self.emit("--report", "nope.md")
        self.assertEqual(self.rc, 2)
        self.assertIn("nope.md", self.err)
        self.assertFalse(os.path.exists(self.root))

    def test_directory_as_report_rejected(self):
        self.emit("--report", self.work)
        self.assertEqual(self.rc, 2)


class Validation(Base):
    def test_invalid_input_writes_nothing(self):
        cases = [dict(summary="two\nlines"), dict(summary="x" * 201), dict(summary="")]
        for kw in cases:
            self.emit(**kw)
            self.assertEqual(self.rc, 2, kw)
        for extra in (["--relay", "../etc"], ["--machine", "Sender A"], ["--run", "bad run"],
                      ["--brief-version", ""], ["--secondary", "notify --all"],
                      ["--option", "A"], ["--kind", "progress"]):
            argv = self.args()
            i = argv.index(extra[0]) if extra[0] in argv else None
            if i is not None:
                argv[i + 1] = extra[1]
            else:
                argv += extra
            p = subprocess.run([BIN] + argv, cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=dict(os.environ, ACKBIRD_PYTHON=PYTHON))
            self.assertEqual(p.returncode, 2, (extra, p.stderr))
        self.assertFalse(os.path.exists(self.root))

    def test_missing_required_argument(self):
        rc, _, err = run(["emit", "--relay", RID])
        self.assertEqual(rc, 2)
        self.assertIn("required", err)


class Sequencing(Base):
    def test_four_parallel_emits_get_unique_seqs(self):
        procs = [subprocess.Popen([BIN] + self.args(summary="parallel %d" % i), cwd=self.work,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=dict(os.environ, ACKBIRD_PYTHON=PYTHON)) for i in range(4)]
        outs = [(p.wait(), p.stdout.read().decode().strip(), p.stderr.read().decode()) for p in procs]
        for p in procs:
            p.stdout.close()
            p.stderr.close()
        self.assertEqual([rc for rc, _, _ in outs], [0, 0, 0, 0], outs)
        seqs = sorted(int(EID_RE.match(o).group(1)) for _, o, _ in outs)
        self.assertEqual(seqs, [1, 2, 3, 4])
        self.assertEqual(len(self.envelopes()), 4)
        self.assertEqual(sorted(d["seq"] for d in self.delivery()), [1, 2, 3, 4])
        self.assertEqual(self.leftovers(), [])

    def test_seq_follows_envelopes_and_reserved_markers(self):
        os.makedirs(self.outbox)
        with open(os.path.join(self.outbox, RID + ".sender-a.5.abcdef12.json"), "w") as f:
            f.write("{}")
        open(os.path.join(self.outbox, RID + ".sender-a.7.0badf00d.reserved"), "w").close()
        open(os.path.join(self.outbox, RID + ".sender-a.99.zz.txt"), "w").close()    # ignored
        open(os.path.join(self.outbox, ".tmp-" + RID + ".sender-a.50.x.json"), "w").close()  # ignored
        self.assertEqual(int(EID_RE.match(self.emit()).group(1)), 8)

    def test_crash_before_rename_leaves_marker_and_no_temp(self):
        real = os.rename
        calls = []

        def boom(src, dst):
            calls.append(dst)
            raise OSError(5, "simulated crash")
        a = EM.parser().parse_args(self.args()[1:])
        os.rename = boom
        try:
            with self.assertRaises(OSError):
                EM.emit(a, io.StringIO())
        finally:
            os.rename = real
        names = os.listdir(self.outbox)
        self.assertFalse(any(n.startswith(".tmp-") for n in names), names)
        self.assertEqual(self.envelopes(), [])
        self.assertEqual(len([n for n in names if n.endswith(".reserved")]), 1)  # seq 1 stays reserved
        self.assertEqual(int(EID_RE.match(self.emit()).group(1)), 2)

    def test_no_temp_or_0600_leftovers(self):
        for _ in range(3):
            self.emit()
        self.assertEqual(self.leftovers(), [])
        for n in self.envelopes():
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.outbox, n)).st_mode), 0o644, n)


class Cap(Base):
    def test_cap_refuses_seventh_unless_forced(self):
        for _ in range(6):
            self.emit()
            self.assertEqual(self.rc, 0)
        self.emit()
        self.assertEqual(self.rc, 3)
        self.assertIn("cap 6", self.err)
        self.assertEqual(len(self.envelopes()), 6)
        self.assertEqual(len(self.delivery()), 6)
        eid = self.emit("--force")
        self.assertEqual((self.rc, int(EID_RE.match(eid).group(1))), (0, 7))
        self.assertTrue(self.delivery()[-1]["forced"])

    def test_dry_run_notes_cap_but_writes_nothing(self):
        for _ in range(6):
            self.emit()
        before = sorted(os.listdir(self.outbox))
        self.emit("--dry-run")
        self.assertEqual(self.rc, 0)
        self.assertIn("would be refused", self.err)
        self.assertEqual(sorted(os.listdir(self.outbox)), before)


class DryRun(Base):
    def test_dry_run_prints_envelope_and_writes_nothing(self):
        path = self.report("report.md", b"a\nb\n")
        out = self.emit("--report", path, "--dry-run")
        self.assertEqual(self.rc, 0)
        env = json.loads(out)
        self.assertEqual(E.validate(env), [])
        self.assertEqual((env["state_seq"], env["report_location"]["lines"]), (1, 2))
        self.assertFalse(os.path.exists(self.root))

    def test_dry_run_on_existing_outbox_changes_nothing(self):
        self.emit()
        snap = {n: os.stat(os.path.join(self.outbox, n)).st_mtime_ns for n in os.listdir(self.outbox)}
        env = json.loads(self.emit("--dry-run"))
        self.assertEqual(env["state_seq"], 2)
        self.assertEqual({n: os.stat(os.path.join(self.outbox, n)).st_mtime_ns
                          for n in os.listdir(self.outbox)}, snap)


SECONDARY = '''#!/bin/sh
cat > "%s"
exit %d
'''


class Secondary(Base):
    def script(self, rc, body=None):
        p = os.path.join(self.tmp, "route-%d" % rc)
        with open(p, "w") as f:
            f.write(body or SECONDARY % (os.path.join(self.tmp, "route-stdin"), rc))
        os.chmod(p, 0o700)
        return p

    def test_accepted_route_recorded_in_order(self):
        eid = self.emit("--secondary", self.script(0))
        self.assertEqual(self.rc, 0, self.err)
        self.assertEqual(self.err, "")
        d = self.delivery()
        self.assertEqual([(x["state"], x["route"]) for x in d],
                         [("published", "outbox"), ("attempt_started", "secondary"), ("accepted", "secondary")])
        self.assertTrue(all(x["event_id"] == eid and x["relay_id"] == RID and x["seq"] == 1 for x in d))
        with open(os.path.join(self.tmp, "route-stdin"), "rb") as f:
            sent = f.read()
        with open(os.path.join(self.outbox, eid + ".json"), "rb") as f:
            self.assertEqual(sent, f.read())

    def test_failed_route_keeps_exit_0_with_warning(self):
        eid = self.emit("--secondary", self.script(5))
        self.assertEqual(self.rc, 0)
        self.assertTrue(EID_RE.match(eid))
        self.assertIn("warning: secondary route failed", self.err)
        last = self.delivery()[-1]
        self.assertEqual((last["state"], last["rc"]), ("failed", 5))
        self.assertEqual(len(self.envelopes()), 1)

    def test_missing_route_command_is_failed_not_fatal(self):
        self.emit("--secondary", os.path.join(self.tmp, "absent"))
        self.assertEqual(self.rc, 0)
        self.assertEqual(self.delivery()[-1]["state"], "failed")

    def test_timeout_is_unknown(self):
        slow = self.script(0, body="#!/bin/sh\ncat >/dev/null\nsleep 10\n")
        a = EM.parser().parse_args(self.args("--secondary", slow)[1:])
        old = EM.SECONDARY_TIMEOUT_S
        EM.SECONDARY_TIMEOUT_S = 1
        err = io.StringIO()
        import sys
        real_err, sys.stderr = sys.stderr, err
        try:
            out = io.StringIO()
            self.assertEqual(EM.emit(a, out), 0)
        finally:
            sys.stderr = real_err
            EM.SECONDARY_TIMEOUT_S = old
        self.assertEqual(self.delivery()[-1]["state"], "unknown")
        self.assertIn("unknown", err.getvalue())


if __name__ == "__main__":
    unittest.main()
