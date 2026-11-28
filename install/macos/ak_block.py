"""Edit exactly one marked block in an authorized_keys file (macOS installer).

  python3 -I ak_block.py apply  <authorized_keys> <name> <block-body-file>
      -> ADDED | UNCHANGED | REPLACED            (exit 0)
  python3 -I ak_block.py remove <authorized_keys> <name>
      -> REMOVED | ABSENT                        (exit 0)
  python3 -I ak_block.py strip  <authorized_keys> <name>
      prints the file with our block (markers included) removed
Refusals (exit 3, file untouched): more than one block with our marker, a
BEGIN without END (or the reverse), END before BEGIN, any line that LOOKS like
one of our markers for this name without being exactly it (CRLF, trailing
whitespace, missing suffix, extra spaces), and a file that changed while we
were editing it.

The block is
  # >>> ackbird-wait <name> (managed by install/macos/install-boundary.sh; do not edit)
  <body lines>
  # <<< ackbird-wait <name>
Invariant: nothing outside the block changes, except a single terminating
newline added when the file lacks one (only on add).

Concurrency: apply and remove hold an exclusive flock on a sidecar lock file
"<authorized_keys>.ackbird-lock" (created 0600) across the whole
read-modify-write, which serialises our own runs. Other writers (ssh-copy-id,
an editor) do not take that lock. So just before the rename the target is
read again, and the edit is abandoned (exit 3, file untouched) if it no
longer matches the snapshot taken at the start. A concurrent append is
therefore never lost.

Writes are atomic: a temp file in the same directory, fsync, mode 0600,
rename. They are also verified after the rename: the file with our block
stripped must equal the original with our block stripped. Python 3.9 stdlib
only.
"""
import contextlib
import fcntl
import os
import re
import sys
import tempfile

# test hook: called (with the path) after the new content is staged and just
# before the target is re-read and compared with the snapshot
_before_commit = None
LOOKALIKE = re.compile(r"^#\s*(>>>|<<<)\s*ackbird-wait\s+(\S+)")


def markers(name):
    return ("# >>> ackbird-wait %s (managed by install/macos/install-boundary.sh; do not edit)" % name,
            "# <<< ackbird-wait %s" % name)


class Refuse(Exception):
    pass


def find(lines, name):
    """(start, end) indexes of our block (inclusive), or None."""
    begin, end = markers(name)
    for i, l in enumerate(lines):
        exact = l.rstrip("\n")
        m = LOOKALIKE.match(l.rstrip())
        if m and m.group(2) == name and exact not in (begin, end):
            raise Refuse("line %d looks like an ackbird-wait marker for %r but is not exact: %r"
                         % (i + 1, name, exact))
    b = [i for i, l in enumerate(lines) if l.rstrip("\n") == begin]
    e = [i for i, l in enumerate(lines) if l.rstrip("\n") == end]
    if not b and not e:
        return None
    if len(b) != 1 or len(e) != 1:
        raise Refuse("expected exactly one BEGIN and one END marker for %r (found %d/%d)" % (name, len(b), len(e)))
    if e[0] < b[0]:
        raise Refuse("END marker before BEGIN marker for %r" % name)
    return b[0], e[0]


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def lines_of(data):
    return None if data is None else data.decode("utf-8", "surrogateescape").splitlines(True)


def read(path):
    return lines_of(read_bytes(path))


@contextlib.contextmanager
def locked(path):
    """Exclusive flock on <path>.ackbird-lock (0600, never through a symlink), held for the block."""
    fd = os.open(path + ".ackbird-lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def strip(lines, name):
    loc = find(lines, name)
    if loc is None:
        return list(lines)
    return lines[:loc[0]] + lines[loc[1] + 1:]


def write(path, lines, snapshot):
    """Stage, then commit only if the target still equals `snapshot` (bytes, or None = absent)."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".ak-ackbird.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write("".join(lines).encode("utf-8", "surrogateescape"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        if _before_commit is not None:
            _before_commit(path)
        if read_bytes(path) != snapshot:
            raise Refuse("%s changed while it was being edited: nothing written (run again)" % path)
        os.rename(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def apply(path, name, body_file):
    with open(body_file, encoding="utf-8") as f:
        body = [l if l.endswith("\n") else l + "\n" for l in f.read().splitlines(True) if l.strip()]
    begin, end = markers(name)
    block = [begin + "\n"] + body + [end + "\n"]
    with locked(path):
        return _apply(path, name, block)


def _apply(path, name, block):
    snap = read_bytes(path)
    old = lines_of(snap) or []
    loc = find(old, name)
    if loc is not None:
        if old[loc[0]:loc[1] + 1] == block:
            return "UNCHANGED"
        new = old[:loc[0]] + block + old[loc[1] + 1:]
        verdict = "REPLACED"
    else:
        base = list(old)
        if base and not base[-1].endswith("\n"):
            base[-1] += "\n"
        new = base + block
        verdict = "ADDED"
    # verify: nothing outside our block changed (modulo the final newline on add)
    want = strip(old, name)
    if want and not want[-1].endswith("\n"):
        want[-1] += "\n"
    if strip(new, name) != want:
        raise Refuse("internal check failed: lines outside the block would change")
    write(path, new, snap)
    if strip(read(path), name) != want or find(read(path), name) is None:
        raise Refuse("post-write verification failed")
    return verdict


def remove(path, name):
    if not os.path.exists(path):
        return "ABSENT"
    with locked(path):
        return _remove(path, name)


def _remove(path, name):
    snap = read_bytes(path)
    old = lines_of(snap)
    if old is None or find(old, name) is None:
        return "ABSENT"
    new = strip(old, name)
    write(path, new, snap)
    if read(path) != new:
        raise Refuse("post-write verification failed")
    return "REMOVED"


def main(argv):
    try:
        if len(argv) == 4 and argv[0] == "apply":
            print(apply(argv[1], argv[2], argv[3]))
        elif len(argv) == 3 and argv[0] == "remove":
            print(remove(argv[1], argv[2]))
        elif len(argv) == 3 and argv[0] == "strip":
            lines = read(argv[1]) or []
            sys.stdout.write("".join(strip(lines, argv[2])))
        else:
            sys.stderr.write(__doc__)
            return 2
    except Refuse as e:
        sys.stderr.write("ak_block: refused: %s\n" % e)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
