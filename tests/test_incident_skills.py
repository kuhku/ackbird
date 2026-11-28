"""`ackbird incident list|ack`, and the lint of the two sender skills."""
import json
import os
import re
import shutil
import tempfile
import unittest

import helpers
import scrub
from helpers import run
from reconlib import NOW_ISO, at, build_state, reconcile, wj

SKILLS = [os.path.join(helpers.ROOT, "skills", v, "SKILL.md") for v in ("claude-code", "codex")]


class Incident(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-inc-")
        self.st = os.path.join(self.tmp, "state")
        build_state(self.st)
        self.inc("bad-x-1", 90, "first line of bad-x\nsecond line")
        self.inc("adapter-failing-sender-a-t", 30, "adapter down")
        self.inc("watch-health-sender-a-t", 300, "ssh failing")
        self.inc("conflict-x-2", 600, "old and reported", reported=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def inc(self, iid, age_min, summary, reported=False):
        wj(os.path.join(self.st, "incidents", iid + ".json"),
           {"id": iid, "created_at": at(minutes=-age_min), "machine": "sender-a", "owner": "coordinator",
            "summary": summary, "detail": {}})
        if reported:
            wj(os.path.join(self.st, "incidents", iid + ".reported"), "reported_at x\n")

    def cli(self, *args):
        rc, out, err = run(["incident"] + list(args),
                           env_extra={"ACKBIRD_STATE_DIR": self.st, "ACKBIRD_NOW": NOW_ISO})
        self.rc, self.err = rc, err
        return out.splitlines()

    def test_list_unreported_oldest_first(self):
        out = self.cli("list")
        self.assertEqual(self.rc, 0)
        self.assertEqual([l.split()[0] for l in out],
                         ["watch-health-sender-a-t", "bad-x-1", "adapter-failing-sender-a-t"])
        self.assertIn("age=300m", out[0])
        self.assertTrue(out[1].endswith("first line of bad-x"))   # first line only
        self.assertNotIn("second line", "\n".join(out))

    def test_list_all_includes_reported(self):
        out = self.cli("list", "--all")
        self.assertEqual(out[0].split()[0], "conflict-x-2")
        self.assertIn("[reported]", out[0])
        self.assertEqual(len(out), 4)

    def test_ack_then_idempotent(self):
        self.assertEqual((self.cli("ack", "bad-x-1"), self.rc), (["ACKED"], 0))
        with open(os.path.join(self.st, "incidents", "bad-x-1.reported")) as f:
            text = f.read()
        self.assertRegex(text, r"^reported_at 2099-01-01T12:00:00\+00:00 ackbird incident ack\n$")
        self.assertEqual((self.cli("ack", "bad-x-1"), self.rc), (["ALREADY_REPORTED"], 0))
        self.assertEqual((self.cli("ack", "conflict-x-2"), self.rc), (["ALREADY_REPORTED"], 0))
        with open(os.path.join(self.st, "incidents", "bad-x-1.reported")) as f:
            self.assertEqual(f.read(), text)
        self.assertNotIn("bad-x-1", " ".join(self.cli("list")))

    def test_ack_silences_reconcile_i1(self):
        rc, out, _ = reconcile(self.st)
        self.assertEqual(rc, 1)
        self.cli("ack", "adapter-failing-sender-a-t")
        self.cli("ack", "watch-health-sender-a-t")
        rc, out, _ = reconcile(self.st)
        self.assertEqual(rc, 0, out)       # only the log-only bad-x-1 remains listed
        self.assertIn("I1:1", out)

    def test_unknown_id_exit_2(self):
        self.cli("ack", "no-such-incident")
        self.assertEqual(self.rc, 2)
        self.assertIn("unknown incident", self.err)

    def test_traversal_rejected(self):
        # decoys exactly where traversal would land: state/victim.json is
        # incidents/../victim, tmp/victim.json is incidents/../../victim
        for d in (self.st, self.tmp):
            wj(os.path.join(d, "victim.json"), {"id": "victim"})
        for bad in ("../victim", "../../victim", "..", ".hidden", "a/b", "/etc/passwd",
                    "bad-x-1/../../victim", "", "a..b", "x\ny"):
            self.cli("ack", bad)
            self.assertEqual(self.rc, 2, bad)
        for d in (self.st, self.tmp):
            self.assertFalse(os.path.exists(os.path.join(d, "victim.reported")), d)
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(self.st, "incidents"))
                                if n.endswith(".reported")), ["conflict-x-2.reported"])

    def test_usage(self):
        self.cli()
        self.assertEqual(self.rc, 2)
        self.cli("list", "--bogus")
        self.assertEqual(self.rc, 2)
        self.cli("ack")
        self.assertEqual(self.rc, 2)


class Skills(unittest.TestCase):
    def read(self, p):
        with open(p, encoding="utf-8") as f:
            return f.read()

    def test_both_exist_and_are_short(self):
        for p in SKILLS:
            self.assertTrue(os.path.isfile(p), p)
            self.assertLessEqual(len(self.read(p).splitlines()), 80, p)

    def test_frontmatter(self):
        for p in SKILLS:
            m = re.match(r"^---\nname: ([a-z0-9-]+)\ndescription: (.+)\n---\n", self.read(p))
            self.assertIsNotNone(m, p)
            self.assertLessEqual(len(m.group(2)), 1024)

    def test_contain_the_emit_command_form(self):
        for p in SKILLS:
            t = self.read(p)
            self.assertRegex(t, r"ackbird emit --relay <relay-id> --run <run-id> --agent <agent> \\\n\s+"
                                r"--machine <machine> --owner <owner> --kind completed", p)
            for kind in ("completed", "blocked", "decision", "error"):
                self.assertIn("`%s`" % kind, t, (p, kind))
            self.assertIn("--report", t)
            self.assertRegex(t, r"\| 3 \|.*cap", p)
            self.assertIn("Do **not**", t)

    def test_command_form_matches_the_cli(self):
        # every --option a skill mentions exists in emit's parser
        from ackbird import emit as EM
        known = {o for a in EM.parser()._actions for o in a.option_strings}
        for p in SKILLS:
            used = set(re.findall(r"(--[a-z][a-z-]+)", self.read(p)))
            self.assertEqual(used - known, set(), p)

    def test_no_live_values(self):
        for p in SKILLS:
            t = self.read(p)
            self.assertEqual(scrub.scan(t), [], p)
            self.assertIsNone(re.search(r"/(home|Users)/", t), p)

    def test_codex_variant_mentions_sandbox(self):
        t = self.read(SKILLS[1])
        self.assertIn("Sandbox and approvals", t)
        self.assertIn("Never claim", t)


class ScrubSelfTest(unittest.TestCase):
    """The pattern list must catch a seeded example of each category."""

    def test_seeds_caught(self):
        seeds = {"uuid": "id 0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
                 "cgnat-ipv4": "host 100.101.102.103",
                 "ts-net": "node.tail1234.ts.net",
                 "email": "mail someone@corp-mail.test.dev",
                 "ipv4": "10.1.2.3",
                 "home": "/home/realuser/x",
                 "real-relay-id": "20261130-real-01",
                 "users-home": "/Users/realuser",
                 "cjk": "あ"}
        for cat, text in seeds.items():
            self.assertIn(cat, [c for c, _ in scrub.scan(text)], cat)
        self.assertEqual(scrub.scan("192.0.2.10 127.0.0.1 a@example.org /home/sender-a 20990101-demo-01 "
                                    "example.ts.net"), [])


if __name__ == "__main__":
    unittest.main()
