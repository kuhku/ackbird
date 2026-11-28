#!/usr/bin/env python3
"""leak-check: find live values before they are published.

  python3 tools/leak-check.py [TREE]                       scan a working tree (default: the repo)
  python3 tools/leak-check.py --tarball FILE.tar[.gz]      scan a release tarball
  python3 tools/leak-check.py --history [REPO] --denylist FILE
                                                           scan every blob, path and commit
                                                           message/author in the git history
Options:
  --denylist FILE    the PRIVATE denylist: one term per line (case-insensitive
                     substring), or "re:<regex>"; "#" comments and blank lines
                     are ignored. It must never live in the repository: a
                     denylist inside the scanned tree is refused.
  --allowlist FILE   path+pattern pairs that are expected hits (default:
                     tools/leak-allowlist.txt next to this program)

Patterns: the PUBLIC pack (tests/scrub.py, shared with the test suite: generic
categories such as uuid, cgnat-ipv4, tailnet-ipv6, ts-net, ssh-fingerprint,
ssh-key, real-relay-id, users-home, email, ipv4, home, cjk) plus the private
denylist. The public pack catches categories of live values without
containing any; the denylist holds the actual names (machines, accounts,
chats) that only you know.

A history scan needs the denylist: old commits are where real names hide, and
the generic pack cannot know them. Without --denylist the tool refuses the
history scan (exit 2) and says why.

What is scanned:
  - every text file, line by line (decoded as UTF-8, with replacement);
  - every path name (files, directories, tarball members, history paths)
    with ALL public categories and the denylist;
  - symlinks: their names AND their targets, as path strings; a link is
    never followed (tree, tarball and history alike);
  - in a history scan, also each commit's author, committer and message
    (a *@users.noreply.github.com address is expected there).
A BINARY file (a NUL byte in its first 8 KiB) is a hit of category
"binary-file": this package has no binary assets, so one is suspicious in
itself, and its content cannot be scanned as text. Allowlist the path if a
binary is intended.

Not covered (recorded, by design):
  - unreachable git objects: a history scan walks every commit reachable
    from a ref (`git rev-list --all`); a push carries only reachable objects;
  - encoded forms of a term (Base64, UTF-16, other encodings, escapes): this
    is a pattern scanner over UTF-8 text, not a decoder.

Output: one line per hit, "<where>:<line>: <category>: <match>" (line 0 for a
path or a whole file). A denylist term is never printed: denylist hits say
"denylist #<n>" (the line number in your denylist); a public hit whose match
or line contains a term prints that placeholder instead of the match; and a
term inside a location (a path) is printed as "<denylist #n>".
Then one summary line. Exit: 0 clean, 1 hits, 2 usage or input error.
Python 3.9 stdlib only.
"""
import fnmatch
import os
import re
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tests"))
import scrub  # noqa: E402  (the shared public pattern pack)

SKIP_DIRS = {".git", "__pycache__"}
NOREPLY = re.compile(r"^[A-Za-z0-9._%+-]+@users\.noreply\.github\.com$")


class Usage(Exception):
    pass


def load_allowlist(path):
    """[(path_glob, category, match_regex_or_None)]; '#' comments."""
    rules = []
    if not path or not os.path.exists(path):
        return rules
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) < 2:
                raise Usage("%s:%d: expected '<path-glob> <category> [<match-regex>]'" % (path, n))
            rules.append((parts[0], parts[1], re.compile(parts[2]) if len(parts) == 3 else None))
    return rules


def load_denylist(path):
    """[(line_no, compiled regex)]: plain terms are case-insensitive literal substrings."""
    terms = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            t = line.rstrip("\n")
            if not t.strip() or t.lstrip().startswith("#"):
                continue
            if t.startswith("re:"):
                terms.append((n, re.compile(t[3:], re.I)))
            else:
                terms.append((n, re.compile(re.escape(t.strip()), re.I)))
    if not terms:
        raise Usage("the denylist %s holds no terms" % path)
    return terms


def allowed(rules, where, category, match):
    for glob, cat, rx in rules:
        if (cat == category or cat == "*") and fnmatch.fnmatch(where, glob) and (rx is None or rx.search(match)):
            return True
    return False


class Scanner:
    def __init__(self, allow, deny):
        self.allow, self.deny = allow, deny
        self.hits, self.files, self.binary = [], 0, 0

    def denied(self, text):
        """Line numbers (in the denylist) of the terms that occur in `text`."""
        return [dn for dn, rx in self.deny if rx.search(text)]

    def redact(self, text):
        """`text` with every denylist term replaced by its placeholder: output never echoes a term."""
        for dn, rx in self.deny:
            text = rx.sub("<denylist #%d>" % dn, text)
        return text

    def hit(self, where, line, category, match):
        self.hits.append("%s:%d: %s: %s" % (self.redact(where), line, category, self.redact(match)))

    def check(self, where, n, rel, line, suffix="", noreply_ok=False):
        """Public pack + denylist over one line of text (or one path string)."""
        line_terms = self.denied(line)
        seen = set()
        for category, match in scrub.scan(line):
            if category == "cjk":                  # one hit per line, not per character
                if "cjk" in seen:
                    continue
                match = "".join(scrub.CJK.findall(line))[:24]
            seen.add(category)
            if noreply_ok and category == "email" and NOREPLY.match(match):
                continue
            if allowed(self.allow, rel, category, match):
                continue
            # X3: never print a public match when it, or its line, holds a private term
            terms = self.denied(match) or line_terms
            shown = "denylist #%d" % terms[0] if terms else match
            self.hit(where, n, category + suffix, shown)
        for dn in line_terms:
            self.hit(where, n, "denylist" + suffix, "denylist #%d" % dn)

    def text(self, where, data, rel=None):
        """Scan one file's bytes; `rel` is the path the allowlist matches (default `where`)."""
        rel = rel or where
        self.files += 1
        if b"\0" in data[:8192]:
            # X2: a binary file in this package is suspicious in itself (and its
            # content cannot be scanned as text): a hit unless allowlisted
            self.binary += 1
            if not allowed(self.allow, rel, "binary-file", ""):
                self.hit(where, 0, "binary-file", "%d bytes, not scanned as text" % len(data))
            return
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            self.check(where, n, rel, line)

    def name(self, where, path, rel=None, suffix=" (in the path)"):
        """Scan a path string itself, with ALL public categories (a file can be named after a machine)."""
        self.check(where, 0, rel or path, path, suffix)

    def link(self, where, target, rel):
        """A symlink: its target is scanned as a path string, never followed."""
        self.name(where, target, rel, " (symlink target)")

    def meta(self, where, text):
        """Commit metadata: author/committer and message."""
        for n, line in enumerate(text.splitlines(), 1):
            self.check(where, n, where, line, noreply_ok=True)


def scan_tree(sc, root):
    root = os.path.abspath(root)
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for x in list(dirs):
            p = os.path.join(d, x)
            rel = os.path.relpath(p, root)
            sc.name(rel, rel)                       # directory names, empty ones included
            if os.path.islink(p):                   # os.walk does not descend into it
                sc.link(rel, os.readlink(p), rel)
        for f in sorted(files):
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            sc.name(rel, rel)
            if os.path.islink(p):
                sc.link(rel, os.readlink(p), rel)   # X4: name and target, never followed
            elif os.path.isfile(p):
                with open(p, "rb") as fh:
                    sc.text(rel, fh.read())


def scan_tarball(sc, path):
    base = os.path.basename(path)
    with tarfile.open(path) as tf:
        for m in tf.getmembers():
            # the allowlist matches the path inside the release, minus its top directory
            rel = m.name.split("/", 1)[1] if "/" in m.name else m.name
            where = "%s!%s" % (base, m.name)
            sc.name(where, m.name, rel)             # the whole member name, top directory included
            if m.issym() or m.islnk():
                sc.link(where, m.linkname, rel)     # X4
            elif m.isfile():
                sc.text(where, tf.extractfile(m).read(), rel)


def git(repo, *args):
    p = subprocess.run(["git", "-C", repo] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise Usage("git %s failed: %s" % (" ".join(args), p.stderr.decode("utf-8", "replace").strip()))
    return p.stdout


def scan_history(sc, repo):
    commits = git(repo, "rev-list", "--all").decode().split()
    if not commits:
        raise Usage("%s has no commits" % repo)
    seen = set()
    for c in commits:
        meta = git(repo, "show", "-s", "--format=%an <%ae>%n%cn <%ce>%n%B", c).decode("utf-8", "replace")
        sc.meta("commit %s" % c[:12], meta)
        for row in git(repo, "ls-tree", "-r", "-z", c).split(b"\0"):
            if not row:
                continue
            info, path = row.split(b"\t", 1)
            mode, kind, sha = info.split()
            path = path.decode("utf-8", "replace")
            if (sha, path) in seen:
                continue
            if kind != b"blob":                    # a submodule: its path is still a name
                seen.add((sha, path))
                sc.name("%s:%s" % (c[:12], path), path)
                continue
            seen.add((sha, path))
            where = "%s:%s" % (c[:12], path)
            sc.name(where, path)
            blob = git(repo, "cat-file", "blob", sha.decode())
            if mode == b"120000":
                sc.link(where, blob.decode("utf-8", "replace"), path)   # a symlink's blob is its target
            else:
                sc.text(where, blob, path)


def main(argv):
    args, mode, target, deny_path = list(argv), "tree", None, None
    allow_path = os.path.join(HERE, "leak-allowlist.txt")
    try:
        while args:
            a = args.pop(0)
            if a in ("-h", "--help"):
                sys.stdout.write(__doc__)
                return 0
            if a == "--history":
                mode = "history"
            elif a == "--tarball" and args:
                mode, target = "tarball", args.pop(0)
            elif a == "--denylist" and args:
                deny_path = args.pop(0)
            elif a == "--allowlist" and args:
                allow_path = args.pop(0)
            elif not a.startswith("-") and target is None:
                target = a
            else:
                raise Usage("unknown or incomplete argument: %s" % a)
        target = target or REPO
        if mode == "history" and not deny_path:
            raise Usage("a history scan needs --denylist FILE (your private list of real machine, account and "
                        "chat names): old commits are where real names hide, and the public pattern pack "
                        "cannot know them. Keep that file outside the repository.")
        deny = []
        if deny_path:
            if not os.path.isfile(deny_path):
                raise Usage("denylist not found: %s" % deny_path)
            if mode != "tarball":
                inside = os.path.relpath(os.path.realpath(deny_path), os.path.realpath(target))
                if not inside.startswith(".."):
                    raise Usage("the denylist %s is inside the scanned tree: it must never live in the "
                                "repository" % deny_path)
            deny = load_denylist(deny_path)
        sc = Scanner(load_allowlist(allow_path), deny)
        if mode == "tree":
            if not os.path.isdir(target):
                raise Usage("not a directory: %s" % target)
            scan_tree(sc, target)
        elif mode == "tarball":
            if not os.path.isfile(target):
                raise Usage("not a file: %s" % target)
            scan_tarball(sc, target)
        else:
            scan_history(sc, target)
    except Usage as e:
        sys.stderr.write("leak-check: %s\n" % e)
        return 2
    except (OSError, tarfile.TarError, re.error) as e:
        sys.stderr.write("leak-check: %s\n" % e)
        return 2
    for h in sc.hits:
        sys.stdout.write(h + "\n")
    sys.stdout.write("leak-check %s: %d hit(s), %d file(s) scanned, %d binary file(s), denylist %s\n"
                     % (mode, len(sc.hits), sc.files, sc.binary,
                        "%d term(s)" % len(deny) if deny else "none (public pack only)"))
    return 1 if sc.hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
