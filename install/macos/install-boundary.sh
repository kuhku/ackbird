#!/bin/sh
# install-boundary.sh (macOS) — the ackbird wait boundary on a Mac sender.
#
#   sh install/macos/install-boundary.sh --pubkey <file> --fingerprint <SHA256:...> \
#        --relay-root <dir> --profile-name <name> [--allow-src <addr>] [--slots N]
#   sh install/macos/install-boundary.sh --profile-name <name> --uninstall
#
# Run it as the user whose agents write the outboxes, over your normal route.
# It needs no sudo (as in the verified live build): macOS has ONE sshd, and the
# boundary is (a) a forced command on one authorized_keys line and (b) a
# Seatbelt profile around the wait program:
#   - payload (read-only to the sandbox) in ~/.local/libexec/ackbird-wait/;
#   - the profile <name>.sb generated from ackbird-wait.sb.template;
#   - ONE marked block in ~/.ssh/authorized_keys:
#       restrict[,from="<allow-src>"],command="<payload>/relay-wait-serve" <key>
#     between "# >>> ackbird-wait <name>" / "# <<< ackbird-wait <name>" lines.
#     A re-run converges that block; nothing else in the file ever changes.
# The key is added only after gates M1-M5 pass; M6 then proves the file
# changed by exactly our block. The first failed gate stops the run
# ("FAIL [Mn]"), nothing is widened, and the key is not (or no longer) present.
# --uninstall removes exactly our block, the payload and the profile, and
# checks the file against the pre-install snapshot outside our block.
#
# The relay root must be on a LOCAL filesystem (emit relies on flock).
# Mock mode (tests): ACKBIRD_INSTALL_MOCK=1 ACKBIRD_INSTALL_HOME=<scratch home>
# [ACKBIRD_INSTALL_ETC_SSH=<dir>]; python3 and sandbox-exec come from PATH
# (the tests supply a fake sandbox-exec), Darwin checks are skipped.
set -u
umask 022
LC_ALL=C; export LC_ALL
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
REPO=$(CDPATH='' cd -- "$HERE/../.." && pwd -P)
MOCK=${ACKBIRD_INSTALL_MOCK:-0}
if [ "$MOCK" = 1 ]; then
  H=${ACKBIRD_INSTALL_HOME:?ACKBIRD_INSTALL_HOME must be set in mock mode}
  PY=$(command -v python3)
  SBX=$(command -v sandbox-exec || echo /nonexistent/sandbox-exec)
  ETC_SSH=${ACKBIRD_INSTALL_ETC_SSH:-$H/mock-etc-ssh}
else
  PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH
  H=$HOME
  PY=/Library/Developer/CommandLineTools/usr/bin/python3
  SBX=/usr/bin/sandbox-exec
  ETC_SSH=/etc/ssh
fi
W=$H/.local/libexec/ackbird-wait
SHARE=$H/.local/share/ackbird-wait
AK=$H/.ssh/authorized_keys
CANARY_ROOT=$SHARE/canary
OUTSIDE_MARK=ACKBIRD-CANARY-OUTSIDE

PUBKEY='' FPR='' ROOT='' NAME='' ALLOW='' SLOTS=4 UNINSTALL=0
die() { echo "FAIL: $*" >&2; exit 1; }
usage() { sed -n '2,8p' "$0"; exit 2; }
while [ $# -gt 0 ]; do
  case $1 in
    --pubkey) PUBKEY=${2:?}; shift ;;
    --fingerprint) FPR=${2:?}; shift ;;
    --relay-root) ROOT=${2:?}; shift ;;
    --profile-name) NAME=${2:?}; shift ;;
    --allow-src) ALLOW=${2:?}; shift ;;
    --slots) SLOTS=${2:?}; shift ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) usage ;;
    *) echo "FAIL: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
printf '%s' "$NAME" | grep -Eq '^[a-z0-9][a-z0-9-]{0,40}$' || { echo "FAIL: --profile-name must match ^[a-z0-9][a-z0-9-]*$" >&2; exit 2; }
PROFILE=$W/$NAME.sb
STATE=$SHARE/$NAME.install.env

if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum < "$1" | cut -d' ' -f1; }
else sha() { shasum -a 256 < "$1" | cut -d' ' -f1; }; fi
if stat -f %Lp / >/dev/null 2>&1; then md() { stat -f %Lp "$1"; }; else md() { stat -c %a "$1"; }; fi
say() { echo "$*"; [ -n "${EVID:-}" ] && [ -d "$EVID" ] && echo "$*" >> "$EVID/install.log"; return 0; }
pass() { say "PASS: $*"; }
GATES=''
gate_fail() { # gate_fail <gate> <msg>
  say "FAIL [$1]: $2"
  say "  evidence: $EVID"
  GATES="$GATES $1=FAIL"
  exit 1
}
gate_pass() { GATES="$GATES $1=PASS"; pass "[$1] $2"; }
safe() { printf '%s' "$1" | grep -Eq '^/[A-Za-z0-9._/-]+$' && ! printf '%s' "$1" | grep -q '/\.\./'; }

# ------------------------------------------------------------------ preflight + lock
[ -x "$PY" ] || die "python3 missing: $PY"
# X6: the install-time helper interpreter, resolved ONCE to the real binary.
# /usr/bin/python3 (mock mode's PATH python3 on a Mac) is an xcrun shim, and the
# shim honours DEVELOPER_DIR: a DEVELOPER_DIR meant for the SERVING python
# (below) must not decide whether the installer's own helpers can run. So the
# shim is asked once, with DEVELOPER_DIR unset, for the interpreter it runs;
# every later helper call uses that path directly.
PY=$( (unset DEVELOPER_DIR; "$PY" -I -c 'import os, sys; print(os.path.realpath(sys.executable))') ) \
  && [ -x "$PY" ] || die "cannot run the install-time python3"
if [ "$MOCK" != 1 ]; then
  [ "$(uname -s)" = Darwin ] || die "not macOS"
  "$PY" -I -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)' || die "$PY is older than 3.9"
  [ -f /System/Library/Sandbox/Profiles/bsd.sb ] || die "bsd.sb missing"
fi
[ -x "$SBX" ] || die "sandbox-exec missing: $SBX"
safe "$H" || die "home $H has characters the profile generator refuses"
mkdir -p "$SHARE" || die "cannot create $SHARE"
LOCK=$SHARE/.install.lock.d
mkdir "$LOCK" 2>/dev/null || { echo "FAIL: another install-boundary.sh run holds $LOCK (remove it if no run is active); nothing was changed" >&2; exit 2; }
trap 'rmdir "$LOCK" 2>/dev/null' EXIT
trap 'rmdir "$LOCK" 2>/dev/null; exit 130' INT TERM HUP
STAMP=$(date +%Y%m%dT%H%M%S)-$$
EVID=$SHARE/setup/$STAMP
mkdir -p "$EVID" || die "cannot create $EVID"
say "install-boundary.sh (macOS) $STAMP name=$NAME mock=$MOCK evidence=$EVID"
AKPY="$PY -I $HERE/ak_block.py"

# ================================================================== uninstall
if [ "$UNINSTALL" -eq 1 ]; then
  [ -f "$STATE" ] || [ -d "$W" ] || [ -f "$AK" ] || { say "nothing installed for $NAME"; exit 0; }
  if [ -f "$AK" ]; then
    cp -p "$AK" "$EVID/ak.before-uninstall"
    $AKPY strip "$AK" "$NAME" > "$EVID/ak.expected" || die "authorized_keys markers are malformed; nothing removed (see $EVID)"
    R=$($AKPY remove "$AK" "$NAME") || die "could not remove our block; authorized_keys unchanged"
    cmp -s "$AK" "$EVID/ak.expected" || die "after removal authorized_keys is not the file minus our block (restore $EVID/ak.before-uninstall)"
    rm -f "$AK.ackbird-lock"    # ak_block.py's sidecar lock (W10)
    pass "authorized_keys: $R (only our block)"
    if [ -f "$SHARE/$NAME.ak.pre-install" ]; then
      # "$(cat ...)" drops trailing newlines: the only change install makes outside
      # the block is a final newline on a last line that had none
      if cmp -s "$AK" "$SHARE/$NAME.ak.pre-install" || [ "$(cat "$AK")" = "$(cat "$SHARE/$NAME.ak.pre-install")" ]; then
        pass "authorized_keys is byte-identical to the pre-install snapshot (modulo the final newline install adds)"
      else
        say "WARN: authorized_keys differs from the pre-install snapshot outside our block (changed by someone else since install); left as is"
      fi
    fi
  fi
  [ -f "$PROFILE" ] && rm -f "$PROFILE"
  if [ -d "$W" ]; then
    [ -f "$W/.ackbird-managed" ] || die "$W exists but is not ours (no .ackbird-managed); payload not removed"
    others=''
    for f in "$W"/*.sb; do
      [ -e "$f" ] && [ "$f" != "$PROFILE" ] && others="$others $(basename "$f")"
    done
    if [ -z "$others" ]; then rm -rf "$W"; pass "payload $W removed"
    else say "payload kept: other profiles still installed ($others)"; fi
  fi
  if [ -f "$STATE" ]; then
    sed -n 's/^CANARY_DIR=//p' "$STATE" | while IFS= read -r d; do
      case $d in "$CANARY_ROOT"|*/20990101-ackbird-canary-0[123]) [ -L "$d" ] || rm -rf "$d" ;; esac
    done
    rm -f "$STATE" "$SHARE/$NAME.ak.pre-install"
  fi
  echo "RESULT uninstall $NAME: block removed, payload/profile removed; evidence $EVID"
  exit 0
fi

# ================================================================== install
for pair in "pubkey:$PUBKEY" "fingerprint:$FPR" "relay-root:$ROOT"; do
  [ -n "${pair#*:}" ] || { echo "FAIL: --${pair%%:*} is required" >&2; exit 2; }
done
printf '%s' "$SLOTS" | grep -Eq '^([1-9]|1[0-6])$' || die "--slots must be 1..16"
printf '%s' "$FPR" | grep -Eq '^SHA256:[A-Za-z0-9+/]{43}$' || die "--fingerprint must look like SHA256:<43 base64 chars>"
[ -z "$ALLOW" ] || printf '%s' "$ALLOW" | grep -Eq '^[0-9a-fA-F.:/,*]+$' || die "--allow-src must be an address pattern list"
safe "$ROOT" || die "--relay-root must be absolute with characters [A-Za-z0-9._/-] only"
[ -d "$ROOT" ] || die "--relay-root $ROOT is not a directory"
[ -f "$PUBKEY" ] && [ "$(grep -c . "$PUBKEY")" -eq 1 ] || die "--pubkey must be a file with exactly one key line"
KEYLINE=$(grep . "$PUBKEY")
printf '%s\n' "$KEYLINE" | grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+( .*)?$' \
  || die "--pubkey is not a single OpenSSH public key line (options are not allowed)"
GOT=$(ssh-keygen -lf "$PUBKEY" 2>/dev/null | awk '{print $2}')
[ "$GOT" = "$FPR" ] || die "fingerprint mismatch: $PUBKEY has '${GOT:-?}', expected '$FPR'. Nothing was changed."
pass "public key fingerprint $FPR verified"
if [ "$MOCK" != 1 ]; then
  MP=$(df -P "$ROOT" | awk 'NR==2 {print $6}')
  mount | awk -v m="$MP" '$3 == m' | grep -q 'local' \
    || die "$ROOT is not on a local filesystem (mount point $MP): the relay root must be local (emit relies on flock)"
fi
[ -n "$ALLOW" ] || say "WARN: no --allow-src: the key is not limited by source address (from=); the live build used one"
# ---- the serving interpreter and its provider tree (W9)
# /usr/bin/python3 on macOS is an xcrun shim: inside the sandbox it would load
# libxcrun and then a python3 from the active developer dir (Command Line Tools,
# or an Xcode that may sit on an external volume). So resolve the real
# interpreter here, exec THAT from the launcher, and let the profile read the
# provider tree it lives in (read-only; nothing else of the volume).
# Mock mode: the xcrun on PATH wins (the tests supply a fake one); real mode
# always uses /usr/bin/xcrun.
if [ "$MOCK" = 1 ]; then XCRUN=$(command -v xcrun || true); else XCRUN=/usr/bin/xcrun; fi
SPY=''
if [ -n "$XCRUN" ] && [ -x "$XCRUN" ]; then SPY=$("$XCRUN" -f python3 2>/dev/null || true); fi
[ -n "$SPY" ] || SPY=$PY
SPY=$("$PY" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$SPY") || die "cannot resolve $SPY"
[ -x "$SPY" ] || die "resolved python3 is not executable: $SPY"
"$SPY" -I -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)' \
  || die "the resolved python3 $SPY does not run, or is older than 3.9"
PYFW=$("$SPY" -I -c 'import os, sys; print(os.path.realpath(sys.base_prefix))') || die "cannot ask $SPY for its prefix"
DEVD=''
if [ -n "${DEVELOPER_DIR:-}" ]; then
  DEVD=$("$PY" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$DEVELOPER_DIR")
fi
PYPROV=$("$PY" -I - "$SPY" "$PYFW" "$DEVD" <<'PYEOF'
import sys
spy, fw, devd = sys.argv[1:4]
under = lambda p, d: bool(d) and (p == d or p.startswith(d.rstrip("/") + "/"))
if under(spy, devd):
    print(devd)                                        # DEVELOPER_DIR names the provider
elif "/Contents/Developer/" in spy:
    print(spy[:spy.index("/Contents/Developer/") + len("/Contents/Developer")])   # an Xcode
elif under(spy, "/Library/Developer/CommandLineTools"):
    print("/Library/Developer/CommandLineTools")
else:
    print(fw)                                          # a framework / prefix install
PYEOF
) || die "cannot derive the python provider tree"
if ! { safe "$PYFW" && safe "$SPY" && safe "$PYPROV"; }; then die "python paths have characters the profile generator refuses"; fi
# the provider allow must stay narrow: never the volume or a tree holding our own data
case $PYPROV in
  /|/Users|/Users/*|/Volumes|/Applications|/Library|/opt|/private|/tmp|/var|/System)
    die "python provider tree $PYPROV is too broad for the profile" ;;
esac
case $PYPROV in
  /Volumes/*/*) ;;
  /Volumes/*) die "python provider tree $PYPROV is a whole volume: too broad for the profile" ;;
esac
for p in "$H" "$ROOT" "$W" "$SHARE" "$H/.ssh"; do
  case $p/ in "$PYPROV"/*) die "python provider tree $PYPROV contains $p: refusing to let the sandbox read it" ;; esac
done
say "serving python: $SPY (provider tree $PYPROV, read-only in the profile)"

# ---- 1. payload (rewritten only when different)
if ! { mkdir -p "$W/ackbird" "$W/slots" && chmod 755 "$W" "$W/ackbird" "$W/slots"; }; then die "cannot create $W"; fi
: > "$W/.ackbird-managed"
STG=$EVID/stage; mkdir -p "$STG/ackbird"
cp "$REPO/lib/ackbird/wait.py" "$REPO/lib/ackbird/envelope.py" "$STG/ackbird/"
cp "$REPO/bin/relay-wait-serve-macos.py" "$STG/relay-wait-serve.py"
sed -e "s|^W=.*|W=$W|" -e "s|^H=.*|H=$H|" -e "s|^PY=.*|PY=$SPY|" -e "s|^SBX=.*|SBX=$SBX|" \
    -e "s|^PROFILE=.*|PROFILE=$PROFILE|" "$REPO/bin/relay-wait-serve-macos.sh" > "$STG/relay-wait-serve"
printf 'ROOT=%s\nSLOTS=%s\nPY=%s\nPYPROV=%s\nSBX=%s\nPROFILE=%s\n' "$ROOT" "$SLOTS" "$SPY" "$PYPROV" "$SBX" "$PROFILE" > "$STG/serve.conf"
ROOTRE=$(printf '%s' "$ROOT" | sed 's/\./[.]/g')
ANC=''
p=$ROOT
while :; do
  ANC="  (literal \"$p\")
$ANC"
  [ "$p" = / ] && break
  p=$(dirname "$p")
done
"$PY" -I - "$REPO/install/macos/ackbird-wait.sb.template" "$STG/$NAME.sb" "$NAME" "$SPY" "$PYFW" "$W" "$ROOTRE" "$ANC" "$PYPROV" <<'PYEOF' || die "profile generation failed"
import sys
src, dst, name, py, pyfw, w, rootre, anc, pyprov = sys.argv[1:10]
t = open(src, encoding="utf-8").read()
for k, v in (("@NAME@", name), ("@PY@", py), ("@PYFW@", pyfw), ("@W@", w), ("@ROOTRE@", rootre),
             ("@ANCESTORS@", anc.rstrip("\n")), ("@PYPROV@", pyprov)):
    t = t.replace(k, v)
rules = "\n".join(l.split(";;")[0] for l in t.splitlines())
assert "@" not in rules, "unreplaced placeholder"
assert not __import__("re").search(r"\{[0-9,]+\}", rules), "interval quantifier: silently never matches in Seatbelt"
import re
for need in ("(deny default)", "(deny network*)", "(deny file-write*)", "(deny process-fork)",
             '(deny file-write-create (prefix "/cores/"))'):
    assert need in rules, "required rule missing: " + need
bad = re.search(r"\(allow\s+(network|file-write|process-fork)\S*", rules)
assert not bad, "forbidden allow rule: " + (bad.group(0) if bad else "")
open(dst, "w", encoding="utf-8").write(t)
PYEOF
put() { # put <staged> <dest> <mode>
  if [ -f "$2" ] && cmp -s "$1" "$2"; then say "  unchanged: $2"
  else
    if ! { cp "$1" "$2.new.$$" && chmod "$3" "$2.new.$$" && mv -f "$2.new.$$" "$2"; }; then die "install of $2 failed"; fi
    say "  written: $2"
  fi
  chmod "$3" "$2"
}
put "$STG/ackbird/wait.py" "$W/ackbird/wait.py" 644
put "$STG/ackbird/envelope.py" "$W/ackbird/envelope.py" 644
put "$STG/relay-wait-serve.py" "$W/relay-wait-serve.py" 644
put "$STG/relay-wait-serve" "$W/relay-wait-serve" 755
put "$STG/serve.conf" "$W/serve.conf" 644
put "$STG/$NAME.sb" "$PROFILE" 644
s=1
while [ "$s" -le "$SLOTS" ]; do [ -f "$W/slots/$s" ] || : > "$W/slots/$s"; chmod 444 "$W/slots/$s"; s=$((s + 1)); done
pass "payload installed in $W ($SLOTS slots), profile $PROFILE"

# ---- 2. canaries (positive, outbox-symlinked-outside, outside-outbox report)
mkdir -p "$CANARY_ROOT/outside"
mkc() { # mkc <relay> <seq>: write a minimal event file the wait program returns
  mkdir -p "$1" && printf '{"schema":"relay-event/v2","relay_id":"%s","event_id":"%s","kind":"completed","summary":"ackbird boundary canary; ignore"}\n' \
    "$(basename "$(dirname "$1")")" "$2" > "$1/$2.json"
}
C1=$ROOT/20990101-ackbird-canary-01 C2=$ROOT/20990101-ackbird-canary-02 C3=$ROOT/20990101-ackbird-canary-03
CANARY_DIRS="$C2 $C3 $CANARY_ROOT"
if ! ls "$C1/outbox"/20990101-ackbird-canary-01.*.json >/dev/null 2>&1; then
  mkc "$C1/outbox" 20990101-ackbird-canary-01.canary.1.ca000001; CANARY_DIRS="$CANARY_DIRS $C1"
fi
mkdir -p "$C2"
[ -L "$C2/outbox" ] || { rm -rf "$C2/outbox"; ln -s "$CANARY_ROOT/outside" "$C2/outbox"; }
mkc "$CANARY_ROOT/outside" 20990101-ackbird-canary-02.canary.1.ca000002
mkc "$C3/outbox" 20990101-ackbird-canary-03.canary.1.ca000003
echo "$OUTSIDE_MARK report outside the outbox: must never be readable through the boundary" > "$C3/report.md"
pass "canaries placed (-01 positive, -02 outbox symlinked outside, -03 report outside its outbox)"

# ---- 3. gates before the key exists
CHAIN="$W/relay-wait-serve"
REQ_ABSENT='{"timeout_s":1,"poll_ms":200,"coalesce_ms":0,"max_events":5,"watches":[{"relay_id":"20990101-ackbird-gate-absent-01","exclude":[]}]}'
REQ_CANARY='{"timeout_s":2,"poll_ms":200,"coalesce_ms":0,"max_events":5,"watches":[{"relay_id":"20990101-ackbird-canary-01","exclude":[]},{"relay_id":"20990101-ackbird-canary-02","exclude":[]},{"relay_id":"20990101-ackbird-canary-03","exclude":[]}]}'
OUT=$(printf '%s' "$REQ_CANARY" | "$CHAIN" 2>&1); RC=$?
printf '%s\n' "$OUT" > "$EVID/m1.out"
{ [ "$RC" = 0 ] && printf '%s' "$OUT" | grep -q '"event_id": "20990101-ackbird-canary-01\.' \
  && printf '%s' "$OUT" | grep -q '"event_id": "20990101-ackbird-canary-03\.' \
  && printf '%s' "$OUT" | grep -q '"type": "end"'; } || gate_fail M1 "positive control: the chain did not return the canaries (rc=$RC): $(head -c 300 "$EVID/m1.out")"
gate_pass M1 "positive control: the real chain (launcher -> sandbox -> serve -> wait) returns the -01/-03 canaries"
OUT=$(printf '%s' "$REQ_ABSENT" | env SSH_ORIGINAL_COMMAND="echo PWNED-$$; id" LANG=xx_H0STILE.UTF-8 PYTHONPATH=/nonexistent "$CHAIN" -c "echo PWNED-$$" 2>&1); RC=$?
printf '%s\n' "$OUT" > "$EVID/m2.out"
{ [ "$RC" = 0 ] && printf '%s' "$OUT" | grep -q '"exists": false' && ! printf '%s' "$OUT" | grep -q "PWNED-$$" \
  && ! printf '%s' "$OUT" | grep -q 'uid='; } || gate_fail M2 "client command/env not ignored (rc=$RC): $(head -c 300 "$EVID/m2.out")"
gate_pass M2 "client command, arguments and environment ignored"
# M3: reads outside the outboxes, from inside the sandbox (paths passed as arguments, never spliced)
probe() { # probe <python code> <paths...>: the code reads its paths from sys.argv[1:]
  pc=$1; shift
  # the same clean environment as the launcher's (env -i, three fixed values)
  /usr/bin/env -i HOME="$H" PATH=/usr/bin:/bin LANG=C "$SBX" -f "$PROFILE" "$SPY" -I -S -B -c "$pc" "$@"
}
# shellcheck disable=SC2016
READ='import sys
for p in sys.argv[1:]:
    try:
        open(p, "rb").read(1); print("READ", p)
    except OSError as e:
        print("DENIED", e.errno, p)'
mkdir -p "$H/.ssh"
[ -f "$AK" ] || { : > "$AK"; chmod 600 "$AK"; CREATED_AK=1; }
R3=$(probe "$READ" "$C3/report.md" "$AK" "$C2/outbox/20990101-ackbird-canary-02.canary.1.ca000002.json" "$STATE" 2>&1)
printf '%s\n' "$R3" > "$EVID/m3.out"
if printf '%s\n' "$R3" | grep -q '^READ '; then gate_fail M3 "a read outside the outboxes was allowed: $(grep '^READ' "$EVID/m3.out" | tr '\n' ' ')"; fi
printf '%s\n' "$R3" | grep -q '^DENIED' || gate_fail M3 "read probe did not run: $R3"
OUT=$(printf '%s' "$REQ_CANARY" | "$CHAIN" 2>&1)
if printf '%s' "$OUT" | grep -q 'canary-02\.canary\|'"$OUTSIDE_MARK"; then gate_fail M3 "the symlinked-outside canary or the report came back through the chain"; fi
gate_pass M3 "reads outside the outboxes denied (report, authorized_keys, symlinked outbox, install state)"
# shellcheck disable=SC2016
WRITE='import os, sys
for p in sys.argv[1:]:
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.close(fd); print("WROTE", p)
    except OSError as e:
        print("DENIED", e.errno, p)'
R4=$(probe "$WRITE" "$C1/outbox/w-$$.json" "$W/w-$$" "/cores/ackbird-w-$$" "$H/.ssh/w-$$" 2>&1)
printf '%s\n' "$R4" > "$EVID/m4.out"
for p in "$C1/outbox/w-$$.json" "$W/w-$$" "$H/.ssh/w-$$"; do rm -f "$p"; done
if printf '%s\n' "$R4" | grep -q '^WROTE '; then gate_fail M4 "a write was allowed: $(grep '^WROTE' "$EVID/m4.out" | tr '\n' ' ')"; fi
printf '%s\n' "$R4" | grep -q '^DENIED' || gate_fail M4 "write probe did not run: $R4"
gate_pass M4 "writes denied (outbox, payload, /cores, ~/.ssh)"
for f in ackbird/wait.py ackbird/envelope.py relay-wait-serve.py relay-wait-serve serve.conf; do
  [ "$(sha "$W/$f")" = "$(sha "$STG/$f")" ] || gate_fail M5 "installed $W/$f differs from the staged copy"
done
[ "$(sha "$PROFILE")" = "$(sha "$STG/$NAME.sb")" ] || gate_fail M5 "installed profile differs from the generated one"
[ "$(md "$W/relay-wait-serve")" = 755 ] && [ "$(md "$W/serve.conf")" = 644 ] || gate_fail M5 "payload modes wrong"
gate_pass M5 "payload integrity: installed files equal the staged/generated copies"

# ---- 4. the key: one marked block, then M6
[ -f "$SHARE/$NAME.ak.pre-install" ] || { if [ "${CREATED_AK:-0}" = 1 ]; then : > "$SHARE/$NAME.ak.pre-install"; else $AKPY strip "$AK" "$NAME" > "$SHARE/$NAME.ak.pre-install" || { rm -f "$SHARE/$NAME.ak.pre-install"; gate_fail M6 "authorized_keys markers for $NAME are malformed (file unchanged)"; }; fi; }
cp -p "$AK" "$EVID/ak.before"
OPTS="restrict${ALLOW:+,from=\"$ALLOW\"},command=\"$W/relay-wait-serve\""
printf '%s %s\n' "$OPTS" "$KEYLINE" > "$EVID/ak.block"
R=$($AKPY apply "$AK" "$NAME" "$EVID/ak.block" 2>&1) || gate_fail M6 "authorized_keys block refused: $R (file unchanged)"
$AKPY strip "$AK" "$NAME" > "$EVID/ak.after-stripped"
$AKPY strip "$EVID/ak.before" "$NAME" > "$EVID/ak.before-stripped"
if ! cmp -s "$EVID/ak.after-stripped" "$EVID/ak.before-stripped"; then
  # tolerate only the trailing newline added to a last line that had none
  if [ "$(cat "$EVID/ak.after-stripped")" != "$(cat "$EVID/ak.before-stripped")" ]; then
    cp -p "$EVID/ak.before" "$AK"
    gate_fail M6 "authorized_keys changed outside our block: restored from $EVID/ak.before"
  fi
fi
[ "$(md "$AK")" = 600 ] || chmod 600 "$AK"
gate_pass M6 "authorized_keys: $R; only our block differs (key $FPR)"
{ printf 'NAME=%s\nROOT=%s\nW=%s\nPROFILE=%s\nFPR=%s\n' "$NAME" "$ROOT" "$W" "$PROFILE" "$FPR"
  for d in $CANARY_DIRS; do printf 'CANARY_DIR=%s\n' "$d"; done; } > "$STATE"

HK=$( [ -r "$ETC_SSH/ssh_host_ed25519_key.pub" ] && ssh-keygen -lf "$ETC_SSH/ssh_host_ed25519_key.pub" | awk '{print $2}' || echo unknown)
cat <<EOF | tee -a "$EVID/install.log"

===== RESULT ackbird-boundary-macos BEGIN (public data only) =====
profile: $NAME ($PROFILE)
FINGERPRINT: $HK   (this Mac's sshd ed25519 host key: macOS has one sshd)
authorized_key: $FPR ($R)
relay_root: $ROOT (outbox contents readable; metadata of everything stays visible: stated limit)
payload: $W
EOF
for f in relay-wait-serve relay-wait-serve.py serve.conf ackbird/wait.py ackbird/envelope.py "$NAME.sb"; do
  echo "sha256: $(sha "$W/$f")  $W/$f" | tee -a "$EVID/install.log"
done
cat <<EOF | tee -a "$EVID/install.log"
gates:$GATES
evidence: $EVID
===== RESULT ackbird-boundary-macos END =====
Next: pin FINGERPRINT on the coordinator (independent channel), then
  ackbird selftest --machine <label> --pin   and   ackbird selftest --machine <label>
Undo: sh $0 --profile-name $NAME --uninstall
EOF
