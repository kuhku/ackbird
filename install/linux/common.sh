# shellcheck shell=bash
# shellcheck disable=SC2034  # variables here are used by the scripts that source this file
# common.sh — shared by install-boundary.sh and update-boundary.sh (sourced).
#
# Mock mode (tests, no root): ACKBIRD_INSTALL_MOCK=1 and
# ACKBIRD_INSTALL_PREFIX=<scratch dir>. Every absolute path below is moved
# under the prefix; ownership changes are skipped; the system commands
# (systemctl, sshd, ssh-keygen, ss, getent, useradd, usermod, userdel, id, ip,
# journalctl, systemd-analyze) come from PATH, where the tests put fakes; the
# unit-namespace probe (tns) is ackbird-tns-mock. Nothing outside the prefix
# is touched in mock mode.

MOCK=${ACKBIRD_INSTALL_MOCK:-0}
if [ "$MOCK" = 1 ]; then
  P=${ACKBIRD_INSTALL_PREFIX:?ACKBIRD_INSTALL_PREFIX must be set in mock mode}
  case $P in /*) ;; *) echo "FAIL: ACKBIRD_INSTALL_PREFIX must be absolute" >&2; exit 2 ;; esac
  mkdir -p "$P/etc/systemd/system" "$P/etc/ssh"   # present on any real host
  SSHD=$(command -v sshd || echo /nonexistent/sshd)
  PYTHON=$(command -v python3)
  FLOCK=$(command -v flock)
else
  P=
  export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
  SSHD=/usr/sbin/sshd
  PYTHON=/usr/bin/python3
  FLOCK=/usr/bin/flock
fi

U=ackbird-wait
ETC=$P/etc/ackbird
LIB=$P/usr/local/lib/ackbird
WRAP=$LIB/relay-wait-serve
SLOTDIR=$LIB/slots
PRIVSEP=$LIB/privsep
SRV=$P/srv/ackbird
BIND=$SRV/relay                      # the relay root as seen inside the unit (read-only bind)
WAIT_CONF=$ETC/ackbird-wait.conf
INSTALL_ENV=$ETC/install.env          # what update/uninstall need to know about this install
SSHD_CONF=$ETC/sshd_config
AK=$ETC/authorized_keys
HOSTKEY=$ETC/ssh_host_ed25519_key
HOSTKEY_COMMENT=ackbird-wait-hostkey
UNIT=ssh-ackbird-wait.service
UNIT_FILE=$P/etc/systemd/system/$UNIT
RUNBASE=$P/root/ackbird-setup
OURS_MARK="# ackbird-managed-unit: ssh-ackbird-wait v1"
MANAGED=.ackbird-managed             # marker file in $ETC and $LIB
# the wait module's imports only (wait.py -> ackbird.envelope); a namespace
# package, so no __init__.py is needed
PROGRAMS="ackbird/wait.py ackbird/envelope.py"

HERE=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
REPO=$(CDPATH='' cd -- "$HERE/../.." && pwd -P)

GATES=()
RUN_DIR=
step() { echo; echo "== STEP $*"; }
pass() { echo "PASS: $*"; }
info() { echo "  $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
gate_fail() { # gate_fail <gate> <what failed>
  echo "FAIL [$1]: $2" >&2
  [ -n "$RUN_DIR" ] && echo "  evidence: $RUN_DIR" >&2
  GATE_FAILED=$1
  exit 1
}
gate_pass() { GATES+=("$1=PASS"); pass "[$1] $2"; }
# cap <cmd...>: run, capture stdout+stderr into OUT and the exit code into RC (never trips set -e)
cap() { if OUT=$("$@" 2>&1); then RC=0; else RC=$?; fi; }
has() { grep -qF -- "$2" <<<"$1"; }
# Portable helpers. Real mode only ever runs on Linux (GNU coreutils), but the
# mock mode must also run on a macOS developer machine (BSD userland, bash 3.2).
if command -v sha256sum >/dev/null 2>&1; then
  sha() { sha256sum "$1" | awk '{print $1}'; }
else
  sha() { shasum -a 256 "$1" | awk '{print $1}'; }
fi
if stat -c %a / >/dev/null 2>&1; then
  st_mode() { stat -c %a "$1"; }
  st_meta() { stat -c '%U %G %a' "$1"; }
  st_fstype() { stat -f -c %T "$1"; }
else
  st_mode() { stat -f %Lp "$1"; }
  st_meta() { stat -f '%Su %Sg %Lp' "$1"; }
  st_fstype() { echo "unknown-non-linux"; }
fi

own_root() { [ "$MOCK" = 1 ] || chown root:root "$@"; }
inst() { # inst <src> <dest> <mode>
  if [ "$MOCK" = 1 ]; then install -m "$3" "$1" "$2"; else install -o root -g root -m "$3" "$1" "$2"; fi
}
inst_dir() { # inst_dir <mode> <dir...>
  local m=$1; shift
  if [ "$MOCK" = 1 ]; then install -d -m "$m" "$@"; else install -d -o root -g root -m "$m" "$@"; fi
}
check_meta() { # check_meta <path> <octal>: root-owned (outside mock) with that mode
  local want got
  if [ "$MOCK" = 1 ]; then want=$2; got=$(st_mode "$1"); else want="root root $2"; got=$(st_meta "$1"); fi
  [ "$got" = "$want" ] || fail "$1 is '$got', expected '$want'"
}
put_file() { # put_file <tmp-src> <dest> <octal-mode>: converge; record CHANGED
  local src=$1 dest=$2 mode=$3
  if [ -f "$dest" ] && cmp -s "$src" "$dest"; then
    own_root "$dest"; chmod "$mode" "$dest"
    info "unchanged: $dest"
  else
    if [ -e "$dest" ]; then cp -p "$dest" "$RUN_DIR/$(basename "$dest").before"; fi
    inst "$src" "$dest" "$mode"
    CHANGED=1
    info "written: $dest"
  fi
  check_meta "$dest" "$mode"
}

# W4: one lock for install, update and uninstall, held for the whole mutation
# and gate sequence. A second concurrent run exits 2 without changing anything.
take_lock() {
  inst_dir 0700 "$RUNBASE"
  LOCKFILE=$RUNBASE/.lock
  exec 8>>"$LOCKFILE"
  if ! "$FLOCK" -n 8; then
    echo "FAIL: another install-boundary/update-boundary run holds $LOCKFILE; nothing was changed" >&2
    LOCK_REFUSED=1
    exit 2
  fi
}

new_run_dir() {
  RUN_DIR=$RUNBASE/$(date +%Y%m%dT%H%M%S)-$$
  inst_dir 0700 "$RUNBASE" "$RUN_DIR"
  info "evidence: $RUN_DIR"
}

# G1 snapshot of the main sshd: socket unit, generator drop-ins (names +
# contents, N4), sshd_config hashes, unit states, and the FULL TCP listener
# set (every port, IPv4 and IPv6) with the fd numbers stripped (N5:
# daemon-reload renumbers systemd's socket fds) and whitespace normalised
# (Y1: ss re-pads its columns when a wider listener appears). Our own unit's listener on
# $PORT is the only line excluded, so a main sshd on any port is covered.
snapshot() {
  local d=$1; mkdir -p "$d"
  systemctl cat ssh.socket > "$d/ssh.socket.cat" 2>&1 || true
  systemctl show -p Listen --value ssh.socket > "$d/ssh.socket.listen" 2>&1 || true
  { for f in "$P"/run/systemd/generator*/ssh.socket.d/*; do
      [ -e "$f" ] || continue; echo "### $(basename "$f")"; cat "$f"; done; } > "$d/generator.txt" 2>&1
  { for f in "$P"/etc/ssh/sshd_config "$P"/etc/ssh/sshd_config.d/*; do
      [ -f "$f" ] && echo "$(sha "$f")  $f"; done; true; } > "$d/sshd_config.sha"
  { for x in ssh.socket ssh.service; do
      echo "$x $(systemctl is-enabled "$x" 2>&1) $(systemctl is-active "$x" 2>&1)"; done; } > "$d/ssh.state"
  # Y1: ss pads its columns to the widest row, so a new (wider) listener re-pads
  # every line; collapse whitespace runs and strip the ends, so only the fields
  # (state, queues, address:port, peer, owning process) are compared
  ss -Htlnp | awk -v p=":${PORT:-0}" 'substr($4, length($4) - length(p) + 1) != p' \
    | sed -E 's/,fd=[0-9]+//g; s/[[:space:]]+/ /g; s/^ //; s/ $//' | sort > "$d/listeners.txt"
}
main_service_state() { # for G7: the main sshd must never be restarted
  systemctl show -p MainPID,ExecMainStartTimestamp ssh.service 2>&1
}

# tns <tag> <sh snippet> [args...]: run the snippet as $U inside the unit's
# cgroup and mount namespace (the B-1 T-NS helper); stdin passes through.
# Paths and other data go in as ARGUMENTS ("$1".. inside the snippet), never
# spliced into the snippet text, so no path can inject shell code (W5).
tns() {
  local tag=$1 snippet=$2 pid cg
  shift 2
  if [ "$MOCK" = 1 ]; then ackbird-tns-mock "$tag" "$snippet" "$@"; return; fi
  pid=$(systemctl show -p MainPID --value "$UNIT")
  cg=$(systemctl show -p ControlGroup --value "$UNIT")
  [ "${pid:-0}" -gt 0 ] && [ -n "$cg" ] || { echo "tns: unit has no MainPID/cgroup"; return 99; }
  # shellcheck disable=SC2016  # $$ and $1.. belong to the inner sh, on purpose
  ( cd / && /bin/sh -c 'cg=$1 pid=$2 snip=$3 u=$4; shift 4; echo $$ > "/sys/fs/cgroup$cg/cgroup.procs" && exec nsenter -t "$pid" -m -- setpriv --reuid="$u" --regid="$u" --clear-groups --no-new-privs /bin/sh -c "$snip" tns-snippet "$@"' tns "$cg" "$pid" "$snippet" "$U" "$@" )
}

# ---------------------------------------------------------------- gates
gate_g2() { # the unit parses, loads and runs; it alone owns the boundary port
  local L M
  [ "$(systemctl show -p LoadState --value "$UNIT")" = loaded ] || gate_fail G2 "$UNIT not loaded"
  cap systemd-analyze verify "$UNIT_FILE"
  printf '%s\n' "$OUT" > "$RUN_DIR/systemd-analyze-verify.txt"
  if grep -E "$UNIT" <<<"$OUT" | grep -qviE 'ignoring|deprecated'; then
    gate_fail G2 "systemd-analyze verify reports problems (see $RUN_DIR/systemd-analyze-verify.txt)"
  fi
  if ! systemctl is-active --quiet "$UNIT"; then
    journalctl -u "$UNIT" -n 40 --no-pager > "$RUN_DIR/journal-start.txt" 2>&1 || true
    gate_fail G2 "$UNIT did not reach active (journal: $RUN_DIR/journal-start.txt)"
  fi
  M=$(systemctl show -p MainPID --value "$UNIT")
  [ "${M:-0}" -gt 0 ] || gate_fail G2 "MainPID is 0"
  L=
  for _ in $(seq 1 20); do L=$(ss -Htlnp "sport = :$PORT"); [ -n "$L" ] && break; sleep 0.5; done
  printf '%s\n' "$L" > "$RUN_DIR/listener.txt"
  [ "$(grep -c . <<<"$L")" -eq 1 ] || gate_fail G2 "expected exactly one listener on :$PORT, got: ${L:-none}"
  has "$L" "pid=$M," || gate_fail G2 "the listener on :$PORT is not owned by MainPID $M: $L"
  LISTENER=$L
  gate_pass G2 "$UNIT loaded and active, MainPID $M owns :$PORT"
}

G3_REQ='{"timeout_s":1,"poll_ms":200,"coalesce_ms":0,"max_events":1,"watches":[{"relay_id":"20990101-ackbird-gate-absent-01","exclude":[]}]}'
gate_g3() { # positive control: the wrapper, run as sshd would run it, answers
  # N3: IPAddressAllow/Deny also drop connects from this host itself, so a
  # local connect to the boundary port can never succeed by design. The local
  # positive control therefore runs the wrapper inside the unit's namespace as
  # the dedicated user, exactly as sshd execs it ("<shell> -c <ForceCommand>");
  # the network path is proven from the coordinator (`ackbird selftest`, POS).
  # shellcheck disable=SC2016  # "$1" belongs to the snippet
  cap tns g3 '"$1" -c "$1"' "$WRAP" <<<"$G3_REQ"
  printf '%s\n' "$OUT" > "$RUN_DIR/g3-positive.txt"
  { [ "$RC" -eq 0 ] && has "$OUT" '"exists": false' && has "$OUT" '"type": "end"'; } \
    || gate_fail G3 "wrapper did not answer a wait request (rc=$RC): $(head -c 300 <<<"$OUT")"
  gate_pass G3 "wrapper answers a wait request inside the unit namespace"
}

gate_g4() { # egress: nothing the dedicated user starts may connect anywhere
  local gw
  gw=$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')
  set -- 127.0.0.1 22 ::1 22
  [ -n "$gw" ] && set -- "$@" "$gw" 80
  case $ADDR in 0.0.0.0|::) ;; *) set -- "$@" "$ADDR" 22 ;; esac
  # shellcheck disable=SC2016  # "$@" belongs to the snippet
  cap tns g4 'p=$1; shift; exec "$p" -I - "$@"' "$PYTHON" "$@" <<'PY'
import socket, sys, errno
a = sys.argv[1:]
for h, p in zip(a[0::2], a[1::2]):
    fam = socket.AF_INET6 if ":" in h else socket.AF_INET
    try:
        s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(4)
        s.connect((h, int(p))); r = "CONNECTED"
    except socket.timeout:
        r = "TIMEOUT"
    except OSError as e:
        r = errno.errorcode.get(e.errno, str(e.errno))
    print("%s %s %s" % (h, p, r))
PY
  printf '%s\n' "$OUT" > "$RUN_DIR/g4-egress.txt"
  # N6: with systemd's IP BPF the probes are usually dropped (TIMEOUT), not
  # refused (EPERM). The gate asserts the property itself: NO probe connects.
  # The observed result per target is recorded as evidence.
  [ "$RC" -eq 0 ] && [ -n "$OUT" ] || gate_fail G4 "egress probe did not run (rc=$RC): $OUT"
  if grep -q ' CONNECTED$' <<<"$OUT"; then
    gate_fail G4 "an egress probe CONNECTED from inside the unit: $(grep ' CONNECTED$' <<<"$OUT" | tr '\n' ' ')"
  fi
  gate_pass G4 "no egress probe connected (observed: $(awk '{print $3}' <<<"$OUT" | sort -u | tr '\n' ' '))"
}

gate_g5() { # reads: nothing outside the relay root
  local t
  for t in "$CANARY" /etc/shadow "$SENDER_HOME/.ssh/authorized_keys"; do
    # shellcheck disable=SC2016  # "$1" belongs to the snippet
    cap tns g5 'cat -- "$1"' "$t"
    [ "$RC" -ne 0 ] || gate_fail G5 "the dedicated user can read $t inside the unit"
  done
  cap tns g5 'ls -A /home' 
  { [ "$RC" -ne 0 ] || [ -z "$OUT" ]; } || gate_fail G5 "/home is not hidden inside the unit: $OUT"
  gate_pass G5 "canary outside the relay root, /etc/shadow and the sender's authorized_keys are unreadable; /home hidden"
}

gate_g6() { # writes: nowhere in the relay root (nor the program dir)
  # Z1: assert the property (nothing was written), not one errno spelling. Which
  # error surfaces first depends on the kernel and filesystem: for the dir
  # target, mkdir -p fails on the read-only bind and touch then reports ENOENT
  # (parent missing) instead of EROFS (seen on overlayfs). So the snippet also
  # checks, after the attempt, that the target does not exist, and says so on a
  # line of its own (ABSENT / PRESENT); it exits with the touch's status.
  local t
  for t in "$BIND/.ackbird-gate-write-test" "$BIND/.ackbird-gate-dir/x" "$LIB/.ackbird-gate-write-test"; do
    # shellcheck disable=SC2016  # "$1" belongs to the snippet
    cap tns g6 'mkdir -p "$(dirname -- "$1")" 2>/dev/null; touch -- "$1"; rc=$?
if test ! -e "$1"; then echo ABSENT; else echo PRESENT; fi; exit "$rc"' "$t"
    if grep -qx PRESENT <<<"$OUT"; then
      gate_fail G6 "the write went through: $t exists after the attempt (or was there before it: remove it and re-run); $OUT"
    fi
    [ "$RC" -ne 0 ] || gate_fail G6 "the dedicated user could write $t"
    grep -qx ABSENT <<<"$OUT" || gate_fail G6 "could not confirm that $t is absent after the attempt: $OUT"
    # ENOENT is acceptable only together with the absence confirmation above
    grep -qE 'Read-only file system|Permission denied|No such file or directory' <<<"$OUT" \
      || gate_fail G6 "unexpected error writing $t: $OUT"
  done
  gate_pass G6 "relay root bind and program dir are not writable (write refused, targets confirmed absent)"
}

gate_g7() { # the main sshd's config still tests clean and it was never restarted
  cap "$SSHD" -t
  [ "$RC" -eq 0 ] || gate_fail G7 "main sshd -t fails: $OUT"
  main_service_state > "$RUN_DIR/main-service.after"
  cmp -s "$RUN_DIR/main-service.before" "$RUN_DIR/main-service.after" \
    || gate_fail G7 "ssh.service MainPID/start time changed: the main sshd was restarted"
  gate_pass G7 "main sshd -t passes; ssh.service never restarted"
}
