"""Config reader (lib/ackbird/config.py): the documented TOML subset."""
import os
import re
import shutil
import tempfile
import unittest

import helpers
from ackbird import config as C

GOOD = '''# synthetic example
[machine.sender-a]
ssh_alias = "ackbird-sender-a"   # trailing comment
boundary = "enforced"
ssh_config = '~/.ssh/ackbird_config'
health_incident_s = 600

[machine.sender-b]
ssh_alias = "ackbird-sender-b"
boundary = "none-TRIAL"

[wake]
adapter = "jsonl"
path = "/home/coordinator/ackbird-wakes.jsonl"
timeout_s = 10
'''


class Reader(unittest.TestCase):
    def test_good_file(self):
        cfg = C.load_text(GOOD)
        a = cfg["machines"]["sender-a"]
        self.assertEqual((a["ssh_alias"], a["boundary"], a["ssh_config"], a["health_incident_s"]),
                         ("ackbird-sender-a", "enforced", "~/.ssh/ackbird_config", 600))
        self.assertEqual((a["ssh_command"], a["wait_timeout_s"], a["ssh_cap_s"]), ("ssh", 25, 40))
        self.assertEqual(cfg["machines"]["sender-b"]["boundary"], "none-TRIAL")
        self.assertEqual(cfg["wake"]["adapter"], "jsonl")

    def test_values(self):
        t = C.parse('[wake]\na = "x\\"y\\\\z\\u00e9"\nb = \'c:\\\\raw # not a comment\'\n'
                    'c = -12\nd = true\ne = false\nf = "has # hash" # real comment\n')["wake"]
        self.assertEqual(t, {"a": 'x"y\\z\u00e9', "b": "c:\\\\raw # not a comment", "c": -12,
                             "d": True, "e": False, "f": "has # hash"})

    def test_rejections(self):
        cases = [
            ('[wake]\na = [1, 2]\n', "arrays"),
            ('[wake]\na = {x = 1}\n', "arrays and inline tables"),
            ('[wake]\na = 1.5\n', "unsupported value"),
            ('[wake]\na = 2099-01-01\n', "unsupported value"),
            ('[wake]\na = 012\n', "unsupported value"),
            ('[wake]\na = """x"""\n', "multi-line"),
            ('[wake]\na = "x\n', "unterminated"),
            ('[wake]\na = "\\q"\n', "unsupported escape"),
            ('[wake]\na = "\\ud800"\n', "surrogate"),
            # X4: control characters, raw or escaped, in both string kinds
            ('[wake]\na = "\\u0000"\n', "control character escape"),
            ('[wake]\na = "\\u001b[31m"\n', "control character escape"),
            ('[wake]\na = "\\u007f"\n', "control character escape"),
            ('[wake]\na = "\\n"\n', "unsupported escape"),
            ('[wake]\na = "\\t"\n', "unsupported escape"),
            ('[wake]\na = "x\x00y"\n', "control character"),
            ('[wake]\na = "x\ty"\n', "control character"),
            ('[wake]\na = "x\x1by"\n', "control character"),
            ("[wake]\na = 'x\x00y'\n", "control character"),
            ("[wake]\na = 'x\ty'\n", "control character"),
            ("[wake]\na = 'x\x7fy'\n", "control character"),
            ('[wake]\na = 1\na = 2\n', "duplicate key"),
            ('[wake]\n[wake]\n', "duplicate table"),
            ('[[wake]]\n', "arrays of tables"),
            ('[wake]\na.b = 1\n', "expected key = value"),
            ('[wake]\n"a" = 1\n', "expected key = value"),
            ('[wake]\na = 1 2\n', "unexpected text"),
            ('[wake\n', "invalid table header"),
            ('[wake]\njust words\n', "expected key = value"),
        ]
        for text, needle in cases:
            with self.assertRaises(C.ConfigError, msg=text) as cm:
                C.parse(text)
            self.assertIn(needle, str(cm.exception), text)
            self.assertRegex(str(cm.exception), r"^line \d+: ")

    def test_schema_rejections(self):
        base = '[machine.sender-a]\nssh_alias = "a"\nboundary = "enforced"\n'
        cases = [
            ("top = 1\n" + base, "top-level keys"),
            (base + "[other]\nx = 1\n", "unknown table"),
            (base.replace("sender-a", "Sender_A"), "machine label"),
            ("[machine.a.b]\nssh_alias = \"a\"\nboundary = \"enforced\"\n", "unknown table"),
            (base + "colour = \"red\"\n", "unknown key"),
            ('[machine.sender-a]\nboundary = "enforced"\n', "ssh_alias is required"),
            ('[machine.sender-a]\nssh_alias = "a"\n', "boundary is required"),
            (base.replace('"enforced"', '"none"'), "boundary must be"),
            (base.replace('"a"', '"-a"'), "ssh_alias must match"),
            (base.replace('"a"', '"a b"'), "ssh_alias must match"),
            (base + "wait_timeout_s = \"25\"\n", "must be an integer"),
            (base + "wait_timeout_s = true\n", "must be an integer"),
            (base + "wait_timeout_s = 61\n", "wait_timeout_s"),
            (base + "ssh_cap_s = 20\n", "ssh_cap_s"),
            (base + "[wake]\nadapter = \"smoke-signal\"\n", "adapter must be"),
            (base + "[wake]\nadapter = \"jsonl\"\n", "needs path"),
            (base + "[wake]\nadapter = \"exec\"\n", "needs command"),
            (base + "[wake]\nadapter = \"webhook\"\nurl = \"https://example.org/h\"\n", "needs secret_file"),
            (base + "[wake]\nadapter = \"decision\"\ntimeout_s = 0\n", "timeout_s"),
            # X1: ssh_command is one program path, nothing that could carry options
            (base + "ssh_command = \"ssh -o StrictHostKeyChecking=no\"\n", "single program path"),
            (base + "ssh_command = \"/usr/bin/ssh -F /tmp/x\"\n", "single program path"),
            (base + "ssh_command = \"ssh\u00a0-oProxyCommand=x\"\n", "single program path"),
            (base + "ssh_command = \"-oProxyCommand=x\"\n", "single program path"),
            (base + "ssh_command = \"\"\n", "single program path"),
        ]
        for text, needle in cases:
            with self.assertRaises(C.ConfigError, msg=text) as cm:
                C.load_text(text)
            self.assertIn(needle, str(cm.exception), text)

    def test_single_token_ssh_command_accepted(self):
        cfg = C.load_text('[machine.sender-a]\nssh_alias = "a"\nboundary = "enforced"\n'
                          'ssh_command = "/usr/local/bin/ssh"\n')
        self.assertEqual(cfg["machines"]["sender-a"]["ssh_command"], "/usr/local/bin/ssh")

    def test_wake_optional(self):
        cfg = C.load_text('[machine.sender-a]\nssh_alias = "a"\nboundary = "enforced"\n')
        self.assertIsNone(cfg["wake"])


class Path(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-config-")
        self.old = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)
        shutil.rmtree(self.tmp)

    def test_env_then_default(self):
        os.environ["ACKBIRD_CONFIG"] = os.path.join(self.tmp, "c.toml")
        self.assertEqual(C.default_path(), os.path.join(self.tmp, "c.toml"))
        del os.environ["ACKBIRD_CONFIG"]
        os.environ["HOME"] = self.tmp
        self.assertEqual(C.default_path(), os.path.join(self.tmp, ".config", "ackbird", "config.toml"))

    def test_load_file_and_errors(self):
        p = os.path.join(self.tmp, "c.toml")
        with open(p, "w") as f:
            f.write(GOOD)
        self.assertEqual(C.load(p)["path"], p)
        with self.assertRaises(C.ConfigError):
            C.load(os.path.join(self.tmp, "missing.toml"))
        with open(p, "wb") as f:
            f.write(b"[wake]\na = \"\xff\"\n")
        with self.assertRaises(C.ConfigError):
            C.load(p)

    def test_size_cap(self):
        # X4: a config larger than 256 KiB is refused before parsing
        p = os.path.join(self.tmp, "big.toml")
        with open(p, "w") as f:
            f.write(GOOD + "# " + "x" * (C.MAX_CONFIG_BYTES - len(GOOD) - 3) + "\n")
        self.assertEqual(os.path.getsize(p), C.MAX_CONFIG_BYTES)
        C.load(p)  # exactly at the cap: fine
        with open(p, "a") as f:
            f.write("#\n")
        with self.assertRaises(C.ConfigError) as cm:
            C.load(p)
        self.assertIn("larger than", str(cm.exception))

    def test_docs_example_parses(self):
        """The fully synthetic example in docs/config.md is valid."""
        with open(os.path.join(helpers.ROOT, "docs", "config.md"), encoding="utf-8") as f:
            text = f.read()
        m = re.search(r"<!-- example:begin -->\s*```toml\n(.*?)```\s*<!-- example:end -->", text, re.S)
        self.assertIsNotNone(m, "example block missing in docs/config.md")
        cfg = C.load_text(m.group(1))
        self.assertTrue(cfg["machines"])
        self.assertIsNotNone(cfg["wake"])


if __name__ == "__main__":
    unittest.main()
