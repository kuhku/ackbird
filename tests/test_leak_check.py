"""tools/leak-check.py: seeded leaks of every category are caught; the ackbird tree passes.

Every planted value is assembled at run time (string pieces), so this file
itself contains no value of any category and needs no allowlist entry.
"""
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

from helpers import ROOT

TOOL = os.path.join(ROOT, "tools", "leak-check.py")
J = "".join

# one synthetic seed per public category (and the private denylist term)
SEEDS = {
    "uuid": J(["0f1e2d3c", "-4b5a-6978-8796-", "a5b4c3d2e1f0"]),
    "cgnat-ipv4": J(["100.", "101.102.103"]),
    "tailnet-ipv6": J(["fd7a", ":115c:a1e0:", "ab12::1"]),
    "ts-net": J(["node.tail1234", ".ts", ".net"]),
    "ssh-fingerprint": J(["SHA256", ":", "Q" * 43]),
    "ssh-key": J(["ssh-", "ed25519 AAAA", "C3NzaC1lZDI1NTE5AAAAIExampleExample"]),
    "real-relay-id": J(["2026", "1127-", "secret-project-01"]),
    "users-home": J(["/Us", "ers/", "realname/notes"]),
    "email": J(["someone", "@", "corp-mail.test.dev"]),
    "ipv4": J(["10.", "1.2.3"]),
    "home": J(["/ho", "me/", "realuser/.ssh"]),
    "cjk": J([chr(0x3086), chr(0x3046)]),
}
DENY_TERM = J(["build", "box", "-", "kitchen"])          # a "real machine name" only the denylist knows


def run(*args, cwd=None):
    p = subprocess.run([sys.executable, "-I", TOOL] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       cwd=cwd)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-leak-"))
        self.tree = os.path.join(self.tmp, "tree")
        os.makedirs(self.tree)
        self.deny = os.path.join(self.tmp, "private-denylist.txt")      # outside the scanned tree
        with open(self.deny, "w") as f:
            f.write("# my real names\n\n%s\n" % DENY_TERM)
        self.empty_allow = os.path.join(self.tmp, "allow.txt")
        open(self.empty_allow, "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def put(self, rel, text, root=None):
        p = os.path.join(root or self.tree, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p


class Tree(Base):
    def test_every_seeded_category_is_caught(self):
        for cat, seed in SEEDS.items():
            self.put("docs/%s.md" % cat, "line one\nthe value %s here\n" % seed)
        self.put("notes.txt", "deployed on %s yesterday\n" % DENY_TERM.upper())     # case-insensitive
        rc, out, err = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1, err)
        for cat in SEEDS:
            self.assertRegex(out, r"(?m)^docs/%s\.md:2: %s: " % (cat, cat), cat)
        self.assertIn("notes.txt:1: denylist: denylist #3", out)
        self.assertNotIn(DENY_TERM, out.lower())                # the private term is never echoed
        self.assertRegex(out.splitlines()[-1], r"^leak-check tree: \d+ hit\(s\), 13 file\(s\) scanned")

    def test_one_line_per_hit(self):
        self.put("a.md", "x %s y\n" % SEEDS["email"])
        rc, out, _ = run(self.tree, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), ["a.md:1: email: %s" % SEEDS["email"],
                                            "leak-check tree: 1 hit(s), 1 file(s) scanned, 0 binary file(s), "
                                            "denylist none (public pack only)"])

    def test_clean_tree_exit_0(self):
        self.put("README.md", "addresses: 192.0.2.10, 203.0.113.5; home /home/sender-a\n")
        self.assertEqual(run(self.tree, "--allowlist", self.empty_allow)[0], 0)

    def test_the_ackbird_tree_passes_with_its_allowlist(self):
        rc, out, err = run(ROOT)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("leak-check tree: 0 hit(s)", out)

    def test_allowlist_is_path_plus_pattern(self):
        self.put("fixtures/seed.py", "s = '%s'\n" % SEEDS["ipv4"])
        self.put("docs/leak.md", "s = '%s'\n" % SEEDS["ipv4"])
        allow = self.put("allow.txt", "fixtures/*.py  ipv4\n", root=self.tmp)
        rc, out, _ = run(self.tree, "--allowlist", allow)
        self.assertEqual(rc, 1)
        self.assertIn("docs/leak.md:1: ipv4", out)
        self.assertNotIn("fixtures/seed.py", out)
        # the optional third field narrows the entry to a value
        allow = self.put("allow.txt", "fixtures/*.py  ipv4  ^192[.]0[.]2[.]\ndocs/*.md  email\n", root=self.tmp)
        rc, out, _ = run(self.tree, "--allowlist", allow)
        self.assertIn("fixtures/seed.py:1: ipv4", out)
        self.assertIn("docs/leak.md:1: ipv4", out)          # an email entry does not cover ipv4

    def test_denylist_hits_are_never_allowlisted(self):
        self.put("a.md", "%s\n" % DENY_TERM)
        allow = self.put("allow.txt", "*  *\n", root=self.tmp)
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", allow)
        self.assertEqual(rc, 1)
        self.assertIn("a.md:1: denylist", out)

    def test_a_path_name_is_scanned(self):
        self.put("hosts/%s.conf" % DENY_TERM, "nothing here\n")
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("denylist (in the path): denylist #3", out)
        self.assertNotIn(DENY_TERM, out.lower())                # not even in the location
        self.assertIn("hosts/<denylist #3>.conf:0:", out)

    def test_x5_path_names_get_every_public_category(self):
        self.put("people/%s/notes.md" % SEEDS["email"], "nothing here\n")
        rc, out, _ = run(self.tree, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("email (in the path): %s" % SEEDS["email"], out)

    def test_x4_symlink_names_and_targets_never_followed(self):
        outside = self.put("secret.md", "%s\n" % SEEDS["email"], root=self.tmp)     # never read
        os.symlink("/srv/%s/data" % DENY_TERM, os.path.join(self.tree, "data"))
        os.symlink(outside, os.path.join(self.tree, "notes.md"))
        os.symlink(self.tmp, os.path.join(self.tree, "linked-dir"))                 # a directory link
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("data:0: denylist (symlink target): denylist #3", out)
        self.assertNotIn(DENY_TERM, out.lower())
        self.assertNotIn(SEEDS["email"], out)                   # the link target was not followed
        self.assertNotIn("linked-dir/", out)                     # nor the directory link
        self.assertRegex(out, r"leak-check tree: 1 hit\(s\), 0 file\(s\) scanned")

    def test_x3_a_public_match_never_echoes_a_private_term(self):
        private_ip = J(["10.", "20.30.40"])                     # a real address: also public ipv4
        with open(self.deny, "w") as f:
            f.write("%s\nre:office-[a-z]+\n" % private_ip)
        self.put("a.md", "ping %s\n" % private_ip)
        self.put("b.md", "mail %s from office-kitchen\n" % SEEDS["email"])     # other public hit, same line
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("a.md:1: ipv4: denylist #1", out)
        self.assertIn("a.md:1: denylist: denylist #1", out)
        self.assertIn("b.md:1: email: denylist #2", out)
        for secret in (private_ip, "office-kitchen", SEEDS["email"]):
            self.assertNotIn(secret, out)

    def test_regex_denylist_entries(self):
        with open(self.deny, "w") as f:
            f.write("re:chat-[0-9]{6}\n")
        self.put("a.md", "sent to chat-%s\n" % "123456")
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("a.md:1: denylist: denylist #1", out)

    def test_x2_a_binary_file_is_a_hit(self):
        with open(os.path.join(self.tree, "x.bin"), "wb") as f:
            f.write(b"\0\1" + DENY_TERM.encode("utf-16-le"))
        rc, out, _ = run(self.tree, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"(?m)^x\.bin:0: binary-file: \d+ bytes, not scanned as text$")
        self.assertIn("1 binary file(s)", out)
        allow = self.put("allow.txt", "x.bin  binary-file\n", root=self.tmp)       # an intended binary
        self.assertEqual(run(self.tree, "--allowlist", allow)[0], 0)


class Refusals(Base):
    def test_history_scan_needs_a_denylist_and_says_why(self):
        rc, out, err = run("--history", self.tree)
        self.assertEqual(rc, 2)
        self.assertIn("a history scan needs --denylist", err)
        self.assertIn("public pattern pack cannot know them", err)

    def test_denylist_inside_the_tree_is_refused(self):
        inside = self.put("private.txt", "%s\n" % DENY_TERM)
        rc, _, err = run(self.tree, "--denylist", inside)
        self.assertEqual(rc, 2)
        self.assertIn("must never live in the repository", err)

    def test_usage_errors(self):
        self.assertEqual(run("--bogus")[0], 2)
        self.assertEqual(run(os.path.join(self.tmp, "missing"))[0], 2)
        self.assertEqual(run(self.tree, "--denylist", os.path.join(self.tmp, "nope"))[0], 2)
        empty = self.put("empty-deny.txt", "# nothing\n", root=self.tmp)
        self.assertEqual(run(self.tree, "--denylist", empty)[0], 2)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class History(Base):
    NOREPLY = J(["tester", "@users.noreply", ".github.com"])

    def git(self, *args, email=None):
        email = email or self.NOREPLY
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="tester", GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME="tester", GIT_COMMITTER_EMAIL=email)
        subprocess.run(["git", "-C", self.tree] + list(args), check=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.put("README.md", "hello\n")
        self.put("notes.md", "built on %s\n" % DENY_TERM)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")
        os.unlink(os.path.join(self.tree, "notes.md"))
        self.put("README.md", "hello again\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "remove the notes")

    def test_a_leak_removed_later_is_found_in_history(self):
        rc, out, _ = run(self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 0, out)                         # the working tree is clean now
        rc, out, err = run("--history", self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1, err)
        self.assertRegex(out, r"(?m)^[0-9a-f]{12}:notes\.md:1: denylist: denylist #3$")
        self.assertIn("leak-check history:", out.splitlines()[-1])

    def test_history_symlink_targets_and_binaries(self):
        os.symlink("../%s/x" % DENY_TERM, os.path.join(self.tree, "lnk"))
        with open(os.path.join(self.tree, "blob.bin"), "wb") as f:
            f.write(b"\0binary")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "add a link")
        rc, out, _ = run("--history", self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"(?m)^[0-9a-f]{12}:lnk:0: denylist \(symlink target\): denylist #3$")
        self.assertRegex(out, r"(?m)^[0-9a-f]{12}:blob\.bin:0: binary-file")
        self.assertNotIn(DENY_TERM, out.lower())

    def test_commit_metadata_is_scanned_and_noreply_is_fine(self):
        rc, out, _ = run("--history", self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertNotIn("email", out)                       # *@users.noreply.github.com is expected
        self.put("b.md", "b\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fix for the %s box" % DENY_TERM, email=SEEDS["email"])
        rc, out, _ = run("--history", self.tree, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertRegex(out, r"(?m)^commit [0-9a-f]{12}:1: email: ")
        self.assertRegex(out, r"(?m)^commit [0-9a-f]{12}:3: denylist: denylist #3$")


class Tarball(Base):
    def test_a_release_tarball_is_scanned(self):
        self.put("ackbird-0.1.0/README.md", "fine\n", root=self.tmp)
        self.put("ackbird-0.1.0/docs/x.md", "leaked %s\n" % SEEDS["ts-net"], root=self.tmp)
        tgz = os.path.join(self.tmp, "ackbird-0.1.0.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            tf.add(os.path.join(self.tmp, "ackbird-0.1.0"), arcname="ackbird-0.1.0")
        rc, out, _ = run("--tarball", tgz, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("ackbird-0.1.0.tar.gz!ackbird-0.1.0/docs/x.md:1: ts-net", out)
        # the allowlist matches paths inside the release, without its top directory
        allow = self.put("allow.txt", "docs/x.md  ts-net\n", root=self.tmp)
        self.assertEqual(run("--tarball", tgz, "--allowlist", allow)[0], 0)

    def test_tarball_symlinks_and_binaries(self):
        top = os.path.join(self.tmp, "rel")
        os.makedirs(top)
        os.symlink("/opt/%s" % DENY_TERM, os.path.join(top, "link"))
        with open(os.path.join(top, "logo.png"), "wb") as f:
            f.write(b"\x89PNG\0\0")
        tgz = os.path.join(self.tmp, "r.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            tf.add(top, arcname="rel")
        rc, out, _ = run("--tarball", tgz, "--denylist", self.deny, "--allowlist", self.empty_allow)
        self.assertEqual(rc, 1)
        self.assertIn("r.tar.gz!rel/link:0: denylist (symlink target): denylist #3", out)
        self.assertIn("r.tar.gz!rel/logo.png:0: binary-file", out)
        self.assertNotIn(DENY_TERM, out.lower())


if __name__ == "__main__":
    unittest.main()
