"""install/sender.sh and install/coordinator.sh in a scratch HOME (no root)."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

from helpers import PYTHON, ROOT

SENDER = os.path.join(ROOT, "install", "sender.sh")
COORD = os.path.join(ROOT, "install", "coordinator.sh")


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-home-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def sh(self, script, *args):
        env = {"HOME": self.home, "PATH": os.environ["PATH"], "ACKBIRD_PYTHON": PYTHON}
        p = subprocess.run(["sh", script] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=env)
        self.rc, self.out, self.err = p.returncode, p.stdout.decode(), p.stderr.decode()
        return self.rc

    def h(self, *p):
        return os.path.join(self.home, *p)


class Sender(Home):
    def test_full_install_with_both_tools(self):
        os.makedirs(self.h(".claude"))
        os.makedirs(self.h(".codex"))
        self.assertEqual(self.sh(SENDER, "--machine", "sender-a", "--yes"), 0, self.err)
        link = self.h(".local", "bin", "ackbird")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), self.h(".local", "lib", "ackbird", "bin", "ackbird"))
        p = subprocess.run([link, "incident", "list"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env={"HOME": self.home, "PATH": os.environ["PATH"], "ACKBIRD_PYTHON": PYTHON,
                                "ACKBIRD_STATE_DIR": self.h("st")})
        self.assertEqual(p.returncode, 0, p.stderr)
        lib = self.h(".local", "lib", "ackbird")
        # every source module is installed (bytecode may appear later: the
        # installer itself runs ackbird for --help and the canary)
        src = os.path.join(ROOT, "lib", "ackbird")
        for d, dirs, fs in os.walk(src):
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for n in fs:
                if n.endswith(".py"):
                    rel = os.path.relpath(os.path.join(d, n), os.path.join(ROOT, "lib"))
                    self.assertTrue(os.path.isfile(os.path.join(lib, "lib", rel)), rel)
        self.assertTrue(os.path.isfile(os.path.join(lib, "install", "linux", "collect-integrity.sh")))
        self.assertTrue(os.path.isfile(os.path.join(lib, "install", "macos", "collect-integrity.sh")))
        self.assertTrue(os.path.isfile(os.path.join(lib, "lib", "ackbird", "adapters", "wake.py")))
        outbox = self.h("relay", "20990101-ackbird-canary-01", "outbox")
        self.assertEqual(len([n for n in os.listdir(outbox) if n.endswith(".json")]), 1)
        for tool, src in ((".claude", "claude-code"), (".codex", "codex")):
            dest = self.h(tool, "skills", "ackbird-emit", "SKILL.md")
            with open(dest) as a, open(os.path.join(ROOT, "skills", src, "SKILL.md")) as b:
                self.assertEqual(a.read(), b.read())
        self.assertIn("LOCAL filesystem", self.out)
        self.assertIn("machine label for this sender is sender-a", self.out)

    def test_cli_only_installs_every_path_the_cli_resolves_from_its_layout(self):
        # AA1: the installed CLI resolves some files relative to its own tree; each must
        # be staged. Ask the INSTALLED modules for those paths, do not hard-code them.
        self.assertEqual(self.sh(SENDER, "--cli-only"), 0, self.err)
        lib = self.h(".local", "lib", "ackbird")
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from ackbird import selftest_linux as L, selftest_macos as M, doctor as D, watch as W, bench as B; "
                "print(L.COLLECTOR); print(M.COLLECTOR); print(D.LIB); print(W.LIB); print(B.LIB)")
        p = subprocess.run([PYTHON, "-I", "-c", code, os.path.join(lib, "lib")], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        linux_c, mac_c, *libs = p.stdout.decode().split()
        real_lib = os.path.realpath(lib)
        for path in (linux_c, mac_c):
            self.assertTrue(os.path.isfile(path), path)
            self.assertTrue(os.path.realpath(path).startswith(real_lib + os.sep), path)
        self.assertEqual(linux_c, os.path.join(lib, "install", "linux", "collect-integrity.sh"))
        self.assertEqual(mac_c, os.path.join(lib, "install", "macos", "collect-integrity.sh"))
        self.assertEqual(stat.S_IMODE(os.stat(mac_c).st_mode), stat.S_IMODE(os.stat(linux_c).st_mode))
        with open(mac_c, "rb") as a, open(os.path.join(ROOT, "install", "macos", "collect-integrity.sh"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        for d in libs:                                            # doctor/watch/bench import from here
            self.assertEqual(d, os.path.join(lib, "lib"))
            self.assertTrue(os.path.isfile(os.path.join(d, "ackbird", "watch.py")), d)

    def test_rerun_is_idempotent(self):
        os.makedirs(self.h(".claude"))
        self.sh(SENDER, "--machine", "sender-a", "--yes")
        self.assertEqual(self.sh(SENDER, "--machine", "sender-a", "--yes"), 0, self.err)
        self.assertIn("canary already present", self.out)
        self.assertIn("unchanged: %s" % self.h(".claude", "skills", "ackbird-emit", "SKILL.md"), self.out)
        outbox = self.h("relay", "20990101-ackbird-canary-01", "outbox")
        self.assertEqual(len([n for n in os.listdir(outbox) if n.endswith(".json")]), 1)

    def test_no_tool_dirs_means_no_skills(self):
        self.assertEqual(self.sh(SENDER, "--yes"), 0, self.err)
        self.assertFalse(os.path.exists(self.h(".claude")))
        self.assertFalse(os.path.exists(self.h(".codex")))
        self.assertIn("pass --machine", self.out)

    def test_no_terminal_without_yes_skips_skills(self):
        os.makedirs(self.h(".claude"))
        self.assertEqual(self.sh(SENDER), 0, self.err)
        self.assertIn("will write:", self.out)
        self.assertIn("skills NOT installed", self.out)
        self.assertFalse(os.path.exists(self.h(".claude", "skills")))

    def test_cli_only(self):
        self.assertEqual(self.sh(SENDER, "--cli-only"), 0, self.err)
        self.assertTrue(os.path.islink(self.h(".local", "bin", "ackbird")))
        self.assertFalse(os.path.exists(self.h("relay")))

    def test_refuses_to_replace_a_foreign_binary_or_prefix(self):
        os.makedirs(self.h(".local", "bin"))
        with open(self.h(".local", "bin", "ackbird"), "w") as f:
            f.write("something else\n")
        self.assertEqual(self.sh(SENDER, "--cli-only"), 1)
        self.assertIn("not a symlink", self.err)
        shutil.rmtree(self.h(".local"))
        os.makedirs(self.h(".local", "lib", "ackbird"))
        self.assertEqual(self.sh(SENDER, "--cli-only"), 1)
        self.assertIn("not an ackbird install", self.err)

    def test_bad_machine_label(self):
        self.assertEqual(self.sh(SENDER, "--machine", "Sender A"), 1)


class Coordinator(Home):
    def cfg(self):
        return self.h(".config", "ackbird", "config.toml")

    def parses(self):
        p = subprocess.run([PYTHON, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                            "from ackbird import config; print(config.load(sys.argv[2])['wake']['adapter'])",
                            os.path.join(ROOT, "lib"), self.cfg()], stdout=subprocess.PIPE)
        return p.stdout.decode().strip()

    def test_default_jsonl(self):
        self.assertEqual(self.sh(COORD), 0, self.err)
        st = self.h(".local", "state", "ackbird")
        self.assertEqual(stat.S_IMODE(os.stat(st).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.cfg())).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg()).st_mode), 0o600)
        self.assertEqual(self.parses(), "jsonl")
        self.assertIn(os.path.join(st, "wakes.jsonl"), open(self.cfg()).read())
        self.assertIn("selftest --machine <label> --pin", self.out)
        self.assertIn("Never accept it on first connect", self.out)

    def test_other_adapters(self):
        self.assertEqual(self.sh(COORD, "--wake", "exec", "--wake-command", "/opt/example/notify"), 0, self.err)
        self.assertEqual(self.parses(), "exec")
        self.assertEqual(self.sh(COORD, "--force", "--wake", "webhook", "--wake-url", "https://example.org/h",
                                 "--wake-secret-file", self.h("secret")), 0, self.err)
        self.assertEqual(self.parses(), "webhook")
        self.assertNotIn("secret =", open(self.cfg()).read())
        self.assertEqual(self.sh(COORD, "--force", "--wake", "decision"), 0, self.err)
        self.assertEqual(self.parses(), "decision")

    def test_existing_config_kept_without_force(self):
        self.sh(COORD)
        with open(self.cfg(), "a") as f:
            f.write("# mine\n")
        self.assertEqual(self.sh(COORD, "--wake", "decision"), 0)
        self.assertIn("left unchanged", self.out)
        self.assertTrue(open(self.cfg()).read().endswith("# mine\n"))

    def test_bad_input_refused(self):
        self.assertEqual(self.sh(COORD, "--wake", "exec"), 1)
        self.assertEqual(self.sh(COORD, "--wake", "pigeon"), 1)
        self.assertEqual(self.sh(COORD, "--wake", "exec", "--wake-command", 'x "y"'), 1)
        self.assertFalse(os.path.exists(self.cfg()))


if __name__ == "__main__":
    unittest.main()
