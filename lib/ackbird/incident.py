"""ackbird incident: list and acknowledge incidents (docs/checks.md §5).

Usage:
  ackbird incident list [--all]   unreported incidents, oldest first; --all
                                  includes reported ones
  ackbird incident ack <id>       create incidents/<id>.reported
                                  -> ACKED | ALREADY_REPORTED (exit 0)
                                  unknown or invalid id, or a non-regular
                                  object at the marker name: exit 2;
                                  I/O error: exit 1 (no partial marker left)

list prints one line per incident:
  <id>  age=<N>m  [reported]  <first line of the summary>
Acknowledging is what stops reconcile's I1 from repeating an incident, and
what the watcher's batch delivery also writes after a hand-off. ack writes
nothing but the marker. ACKBIRD_NOW freezes "now" (tests).
"""
import errno
import os
import re
import stat
import sys

from ackbird import stateview as sv

PROG = "ackbird incident"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}\Z")


def age_of(rec, mtime, now):
    created = sv.ts((rec or {}).get("created_at"))
    if created is None:
        created = mtime
    return None if created is None else max(0, now - created)


def first_line(rec):
    if not rec:
        return "(unreadable incident file)"
    s = str(rec.get("summary") or "")
    s = s.splitlines()[0] if s.splitlines() else ""
    return "".join(c if c.isprintable() else " " for c in s)[:200]


def cmd_list(view, args, now, out):
    if args not in ([], ["--all"]):
        raise ValueError("usage: ackbird incident list [--all]")
    rows = []
    for iid, rec, reported, mtime in view.incidents():
        if reported and not args:
            continue
        rows.append((age_of(rec, mtime, now), iid, rec, reported))
    rows.sort(key=lambda r: (-(r[0] if r[0] is not None else -1), r[1]))  # oldest first
    for age, iid, rec, reported in rows:
        out.write("%s  age=%s  %s%s\n" % (iid, "?" if age is None else "%dm" % (age // 60),
                                         "[reported]  " if reported else "", first_line(rec)))
    return 0


def cmd_ack(view, args, now, out):
    if len(args) != 1:
        raise ValueError("usage: ackbird incident ack <incident-id>")
    iid = args[0]
    if not ID_RE.match(iid) or "/" in iid or iid.startswith(".") or ".." in iid:
        raise ValueError("invalid incident id: %r" % (iid,))
    path = view.p("incidents", iid + ".json")
    if not os.path.isfile(path):
        raise ValueError("unknown incident: %s" % iid)
    marker = view.p("incidents", iid + ".reported")
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        # only a real marker counts: a symlink, directory or other object at
        # that name is not an acknowledgement and is left for a human
        st = os.lstat(marker)
        if stat.S_ISREG(st.st_mode):
            out.write("ALREADY_REPORTED\n")
            return 0
        raise ValueError("%s exists but is not a regular file; not treating it as an "
                         "acknowledgement (inspect and remove it)" % marker)
    data = ("reported_at %s ackbird incident ack\n" % sv.utc_iso(now)).encode("utf-8")
    try:
        try:
            view_ = memoryview(data)
            while view_:
                n = os.write(fd, view_)
                if n <= 0:
                    raise OSError(errno.EIO, "write wrote nothing")
                view_ = view_[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        # never leave a partial marker that could later pass for an ack
        try:
            os.unlink(marker)
        except OSError:
            pass
        raise
    # make the new directory entry durable before saying ACKED
    dfd = os.open(view.p("incidents"), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    out.write("ACKED\n")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    cmds = {"list": cmd_list, "ack": cmd_ack}
    if not argv or argv[0] not in cmds:
        sys.stderr.write("%s: usage: ackbird incident list [--all] | ack <incident-id>\n" % PROG)
        return 2
    try:
        return cmds[argv[0]](sv.View(), argv[1:], sv.now(), sys.stdout)
    except (ValueError, sv.NowError) as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2
    except OSError as e:
        sys.stderr.write("%s: I/O error: %s\n" % (PROG, e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
