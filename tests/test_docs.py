"""The documentation set: every command shown exists, and no live values.

Extends the skills lint (test_incident_skills.Skills): for every `ackbird <verb>`
shown in code (fenced blocks and inline code) of the reader-facing docs,
the verb is in the CLI usage, the sub-verb exists for verbs that have them,
and every --option on that command line appears in the verb's module. Role
scripts shown as `install/....sh --opt` must accept the options shown.
"""
import glob
import os
import re
import unittest

import helpers
import scrub

R = helpers.ROOT
DOCS = (["README.md", "README.ja.md"]
        + ["docs/%s.md" % n for n in ("concept", "setup", "operations", "adapters", "config", "checks",
                                       "security-model", "protocol")]
        + ["spec/wait-protocol.md", "spec/wake-adapter.md", "adapters/wake-muse-hooks/README.md"])
MODULE = {"relay": "manifest", "mail-classify": "mailclass"}      # as bin/ackbird dispatches
SUBVERBS = {"state": {"register", "claim", "ack", "set-state", "note-wake", "gc"},
            "relay": {"open", "close", "list"},
            "incident": {"list", "ack"}}
CMD = re.compile(r"(?:^|[\s/(`$])ackbird ([a-z][a-z-]*)((?:[ \t]+[^\s`|]+)*)")
SCRIPT = re.compile(r"(install/[a-z/-]+\.sh)((?:[ \t]+[^\s`|]+)*)")


def read(rel):
    with open(os.path.join(R, rel), encoding="utf-8") as f:
        return f.read()


def code_lines(text):
    """Logical lines of code: fenced blocks (backslash continuations joined) and inline spans."""
    out = []
    for block in re.findall(r"^```[^\n]*\n(.*?)^```", text, re.S | re.M):
        out += block.replace("\\\n", " ").splitlines()
    prose = re.sub(r"^```[^\n]*\n.*?^```", "", text, flags=re.S | re.M)
    out += re.findall(r"`([^`\n]+)`", prose)
    return out


def cli_verbs():
    usage = read("bin/ackbird").split("usage: ackbird <command> [args...]", 1)[1].split("EOF", 1)[0]
    return {l.split()[0] for l in usage.splitlines() if l.strip()}


class Docs(unittest.TestCase):
    def test_the_set_exists(self):
        for rel in DOCS + ["LICENSE", "CHANGELOG.md", ".gitignore"]:
            self.assertTrue(os.path.isfile(os.path.join(R, rel)), rel)

    def test_every_ackbird_command_shown_exists(self):
        verbs, seen, bad = cli_verbs(), 0, []
        for rel in DOCS:
            for line in code_lines(read(rel)):
                for m in CMD.finditer(line):
                    verb, rest = m.group(1), m.group(2).split()
                    seen += 1
                    if verb not in verbs:
                        bad.append("%s: `ackbird %s` is not a CLI command: %r" % (rel, verb, line))
                        continue
                    if verb in SUBVERBS and rest and not rest[0].startswith(("<", "-")):
                        if not set(rest[0].replace("\\", "").split("|")) <= SUBVERBS[verb]:
                            bad.append("%s: `ackbird %s %s` is not a sub-command: %r" % (rel, verb, rest[0], line))
                    src = read("lib/ackbird/%s.py" % MODULE.get(verb, verb).replace("-", "_"))
                    for opt in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", " ".join(rest)):
                        if opt not in src:
                            bad.append("%s: `ackbird %s` has no option %s: %r" % (rel, verb, opt, line))
        self.assertEqual(bad, [])
        self.assertGreater(seen, 60)          # the lint actually looked at something

    def test_role_scripts_shown_accept_their_options(self):
        bad = []
        for rel in DOCS:
            for line in code_lines(read(rel)):
                for m in SCRIPT.finditer(line):
                    if not os.path.isfile(os.path.join(R, m.group(1))):
                        bad.append("%s: %s does not exist" % (rel, m.group(1)))
                        continue
                    src = read(m.group(1))
                    for opt in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", m.group(2)):
                        if opt + ")" not in src:
                            bad.append("%s: %s has no option %s" % (rel, m.group(1), opt))
        self.assertEqual(bad, [])

    def test_lint_catches_a_made_up_command(self):
        line = code_lines("```\nackbird frobnicate --now\n```\n")[0]
        self.assertEqual(CMD.search(line).group(1), "frobnicate")
        self.assertNotIn("frobnicate", cli_verbs())

    def test_no_live_values(self):
        for rel in DOCS + ["CHANGELOG.md"]:
            t = read(rel)
            # README.md: the language switch is its one Japanese word; docs/protocol.md shows
            # a non-ASCII summary as an example of what envelopes may carry
            if rel == "README.md":
                t = t.replace("[日本語版](README.ja.md)", "")
            self.assertEqual(scrub.scan(t, allow_cjk=rel.endswith(".ja.md") or rel == "docs/protocol.md"), [], rel)
            for home in re.findall(r"/(?:home|Users)/([A-Za-z0-9._-]+)", t):
                self.assertIn(home, scrub.ALLOWED_HOMES + ("example",), (rel, home))

    def test_japanese_readme_is_a_faithful_version(self):
        en, ja = read("README.md"), read("README.ja.md")
        blocks = lambda t: re.findall(r"^```[^\n]*\n(.*?)^```", t, re.S | re.M)
        # every command block identical (the diagram, block 0, is translated)
        self.assertEqual(blocks(en)[1:], blocks(ja)[1:])
        heads = lambda t: re.findall(r"^#{1,3} ", t, re.M)
        self.assertEqual(len(heads(en)), len(heads(ja)))
        rows = lambda t: len(re.findall(r"^\|", t, re.M))
        self.assertEqual(rows(en), rows(ja))
        bullets = lambda t: len(re.findall(r"^- ", t, re.M))
        self.assertEqual(bullets(en), bullets(ja))
        for doc in re.findall(r"docs/[a-z-]+\.md", en):
            self.assertIn(doc, ja)

    def test_markdown_links_resolve(self):
        for rel in DOCS:
            for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", read(rel)):
                if "://" in target:
                    continue
                p = os.path.normpath(os.path.join(R, os.path.dirname(rel), target))
                self.assertTrue(os.path.exists(p), "%s: link to %s" % (rel, target))

    def test_referenced_repo_paths_exist(self):
        for rel in DOCS:
            for p in set(re.findall(r"(?<![\w/.~-])((?:docs|spec|install|adapters|tools|tests|bin|lib)/[A-Za-z0-9_./-]+"
                                    r"\.(?:md|json|sh|py|template))", read(rel))):
                self.assertTrue(glob.glob(os.path.join(R, p)), "%s: %s" % (rel, p))


if __name__ == "__main__":
    unittest.main()
