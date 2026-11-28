#!/usr/bin/env bash
# install-boundary.sh — the ackbird wait boundary on a Linux sender (systemd).
#
#   sudo bash install/linux/install-boundary.sh --pubkey <file> --fingerprint <SHA256:...> \
#        --listen <addr:port> --allow-src <cidr> --sender-user <user> --relay-root <dir> [--slots N]
#   sudo bash install/linux/install-boundary.sh --uninstall
#
# What it builds: a second, dedicated sshd (unit ssh-ackbird-wait.service, its
# own config and host key under /etc/ackbird) that accepts ONE key, for ONE
# system user (ackbird-wait), whose only possible program is the root-owned
# wrapper relay-wait-serve -> wait.py, reading the relay root through a
# read-only bind, with no egress and ingress only from --allow-src. The main
# sshd (port 22, /etc/ssh, ssh.service/ssh.socket) is never edited, reloaded
# or restarted. Run it as root through sudo; it never calls sudo itself.
#
# The relay root (and therefore every outbox) must be on a LOCAL filesystem:
# ackbird emit serialises with flock, which network/sync filesystems may not
# honour. The installer refuses nfs/cifs/smb/fuse/sshfs relay roots.
#
# ================================ NOTES (carried from the B-1 build) ==========
#  N1 The dedicated user gets the shadow hash "*", NOT `passwd -l`: with
#     UsePAM no, OpenSSH refuses accounts whose hash starts with "!" even for
#     public-key logins. "*" matches no password and is not a lock.
#  N2 systemd expands $VAR in unit files itself. Shell variables in
#     ExecStartPre are written $$i / $$((i+1)) so the shell gets them.
#  N3 IPAddressAllow + IPAddressDeny=any also drop connects from this host to
#     the boundary port. A local banner/positive check over the port is
#     impossible by design; gate G3 runs the wrapper inside the unit namespace
#     instead, and the network path is proven from the coordinator (selftest POS).
#  N4 The G1 snapshot compares generator drop-ins by name and content, not
#     `ls -la`: daemon-reload rewrites their timestamps.
#  N5 daemon-reload renumbers the fds systemd holds for ssh.socket; the G1
#     listener snapshot strips ",fd=N" before comparing.
#  Y1 ss pads its columns to the widest row: when our (wider) listener appears,
#     every line is re-padded. The G1 snapshot collapses whitespace runs and
#     strips the line ends, so only the fields are compared (found on a real
#     install; the old byte comparison failed with nothing changed).
#  N6 Egress probes inside the unit usually come back TIMEOUT (BPF drop), not
#     EPERM. Gate G4 asserts the property itself: no probe may CONNECT.
# The unit is started first and enabled only after every gate passes. On a
# gate failure the unit is stopped again: no half-verified listener remains.
# Re-running converges: unchanged files are left alone, the user and the host
# key are preserved, and the unit is restarted only if a file changed.
# ==============================================================================
set -euo pipefail
umask 022
HERE0=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
# shellcheck source=install/linux/common.sh
. "$HERE0/common.sh"

usage() { sed -n '2,8p' "$0"; exit 2; }
PUBKEY='' FPR='' LISTEN='' ALLOW='' SENDER='' RELAY_ROOT='' SLOTS=4 UNINSTALL=0
while [ $# -gt 0 ]; do
  case $1 in
    --pubkey) PUBKEY=${2:?}; shift ;;
    --fingerprint) FPR=${2:?}; shift ;;
    --listen) LISTEN=${2:?}; shift ;;
    --allow-src) ALLOW=${2:?}; shift ;;
    --sender-user) SENDER=${2:?}; shift ;;
    --relay-root) RELAY_ROOT=${2:?}; shift ;;
    --slots) SLOTS=${2:?}; shift ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) usage ;;
    *) echo "FAIL: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

CHANGED=0 STARTED=0 ENABLED_OK=0 GATE_FAILED='' LOCK_REFUSED=0
on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "$UNINSTALL" -eq 0 ] && [ "$LOCK_REFUSED" -eq 0 ]; then
    echo >&2
    echo "FAIL: stopped (exit $rc)${GATE_FAILED:+ at gate $GATE_FAILED}." >&2
    if [ "$ENABLED_OK" -ne 1 ] && { [ "$STARTED" -eq 1 ] || systemctl is-active --quiet "$UNIT" 2>/dev/null; }; then
      echo "  stopping $UNIT (only this unit) so no unverified listener stays up" >&2
      systemctl stop "$UNIT" || true
    fi
    [ -n "$RUN_DIR" ] && echo "  evidence: $RUN_DIR" >&2
  fi
  exit "$rc"   # keep the script's own exit status, whatever the last test above returned
}
trap on_exit EXIT
trap 'echo "FAIL: command failed at line $LINENO: $BASH_COMMAND" >&2' ERR

if [ "$MOCK" != 1 ] && [ "$(id -u)" -ne 0 ]; then fail "run as root (sudo bash $0 ...)"; fi
for c in systemctl ss getent useradd usermod userdel ssh-keygen install stat cmp diff \
         journalctl systemd-analyze ip awk sed grep; do
  command -v "$c" >/dev/null || fail "required command missing: $c (no packages are installed by this script)"
done
[ -n "$FLOCK" ] && [ -x "$FLOCK" ] || fail "flock (util-linux) missing"
[ -x "$SSHD" ] || fail "$SSHD missing (openssh-server)"
take_lock

# ============================================================== UNINSTALL
if [ "$UNINSTALL" -eq 1 ]; then
  step "uninstall"
  if [ -e "$UNIT_FILE" ] && ! grep -qxF "$OURS_MARK" "$UNIT_FILE"; then
    fail "$UNIT_FILE exists but is not ours (no '$OURS_MARK' line); refusing to touch it"
  fi
  for d in "$ETC" "$LIB"; do
    if [ -d "$d" ] && [ ! -e "$d/$MANAGED" ]; then fail "$d exists but is not ours (no $MANAGED); refusing"; fi
  done
  if getent passwd "$U" >/dev/null && [ "$(getent passwd "$U" | cut -d: -f7)" != "$WRAP" ]; then
    # only the user this installer created has our wrapper as login shell
    fail "user $U exists but its shell is not $WRAP: not ours; refusing (nothing changed)"
  fi
  envval_u() { sed -n "s/^$1=//p" "$INSTALL_ENV" 2>/dev/null | head -n 1; }
  PORT=$(envval_u PORT)
  new_run_dir
  main_service_state > "$RUN_DIR/main-service.before"
  snapshot "$RUN_DIR/g1-before"
  if [ -e "$UNIT_FILE" ]; then
    systemctl disable --now "$UNIT" || true
    systemctl is-active --quiet "$UNIT" && fail "$UNIT still active after stop"
    rm -f "$UNIT_FILE"
    systemctl daemon-reload
    pass "unit stopped, disabled and removed"
  else
    info "no unit file: nothing to stop"
  fi
  # W6: remove the canary only if the recorded path is exactly
  # <recorded sender home>/.ackbird-boundary-canary, the home is absolute with
  # no ".." and no symlink anywhere on the way, and the canary is a regular
  # file (not a symlink). Otherwise leave it and say so.
  CANARY_U=$(envval_u CANARY)
  HOME_U=$(envval_u SENDER_HOME)
  canary_ok() {
    case $HOME_U in /*) ;; *) echo "recorded sender home is not absolute"; return 1 ;; esac
    case /$HOME_U/ in */../*|*/./*) echo "recorded sender home has . or .. components"; return 1 ;; esac
    [ "$CANARY_U" = "$HOME_U/.ackbird-boundary-canary" ] || { echo "canary path is not <sender home>/.ackbird-boundary-canary"; return 1; }
    [ -d "$HOME_U" ] || { echo "recorded sender home does not exist"; return 1; }
    [ "$(CDPATH='' cd -- "$HOME_U" && pwd -P)" = "$HOME_U" ] || { echo "a symlink is on the path to the sender home"; return 1; }
    [ ! -L "$CANARY_U" ] || { echo "the canary is a symlink"; return 1; }
    [ -f "$CANARY_U" ] || { echo "the canary is not a regular file"; return 1; }
    return 0
  }
  if [ -n "$CANARY_U$HOME_U" ]; then
    if why=$(canary_ok); then
      rm -f "$CANARY_U"; pass "canary $CANARY_U removed"
    elif [ -e "$CANARY_U" ] || [ -L "$CANARY_U" ]; then
      echo "WARN: canary step refused ($why): $CANARY_U left in place; remove it by hand if it is ours" >&2
    fi
  fi
  rm -rf "$ETC" "$LIB"
  if [ -d "$SRV" ]; then
    rmdir "$BIND" 2>/dev/null || true
    rmdir "$SRV" || fail "$SRV is not empty; investigate"
  fi
  if getent passwd "$U" >/dev/null; then userdel "$U"; pass "user $U removed"; fi
  getent passwd "$U" >/dev/null && fail "user $U still exists"
  snapshot "$RUN_DIR/g1-after"
  diff -ru "$RUN_DIR/g1-before" "$RUN_DIR/g1-after" > "$RUN_DIR/g1.diff" \
    || { cat "$RUN_DIR/g1.diff" >&2; fail "[G1] main sshd state changed during uninstall"; }
  main_service_state > "$RUN_DIR/main-service.after"
  cmp -s "$RUN_DIR/main-service.before" "$RUN_DIR/main-service.after" || fail "[G7] ssh.service changed during uninstall"
  pass "[G1] main sshd untouched"
  echo "RESULT uninstall: removed $UNIT, $ETC, $LIB, $SRV, user $U; main sshd untouched; evidence $RUN_DIR"
  exit 0
fi

# ============================================================== PREFLIGHT
step "0 preflight (read-only)"
for pair in "pubkey:$PUBKEY" "fingerprint:$FPR" "listen:$LISTEN" "allow-src:$ALLOW" \
            "sender-user:$SENDER" "relay-root:$RELAY_ROOT"; do
  [ -n "${pair#*:}" ] || { echo "FAIL: --${pair%%:*} is required" >&2; usage; }
done
[[ $SLOTS =~ ^[1-9][0-9]?$ ]] && [ "$SLOTS" -le 16 ] || fail "--slots must be 1..16"
case $LISTEN in
  \[*\]:*) ADDR=${LISTEN%]:*}; ADDR=${ADDR#[}; PORT=${LISTEN##*]:}; FAM=inet6 ;;
  *:*) ADDR=${LISTEN%:*}; PORT=${LISTEN##*:}; FAM=inet ;;
  *) fail "--listen must be <ipv4>:<port> or [<ipv6>]:<port>" ;;
esac
[[ $PORT =~ ^[0-9]{1,5}$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || fail "--listen port invalid: $PORT"
[ "$PORT" -ne 22 ] || fail "--listen port 22 belongs to the main sshd; pick another port"
[[ $ADDR =~ ^[0-9a-fA-F.:]+$ ]] || fail "--listen address must be numeric: $ADDR"
[[ $ALLOW =~ ^[0-9a-fA-F.:]+(/[0-9]{1,3})?$ ]] || fail "--allow-src must be an address or CIDR: $ALLOW"
[[ $FPR =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || fail "--fingerprint must look like SHA256:<43 base64 chars>"
case $RELAY_ROOT in /*) ;; *) fail "--relay-root must be absolute" ;; esac
[[ $RELAY_ROOT =~ ^[A-Za-z0-9._/-]+$ ]] || fail "--relay-root has characters the wrapper config refuses"

# the key: exactly one public key line, matching the fingerprint BEFORE anything is installed
[ -f "$PUBKEY" ] || fail "--pubkey $PUBKEY not found"
[ "$(grep -c . "$PUBKEY")" -eq 1 ] || fail "--pubkey must contain exactly one key line"
KEYLINE=$(grep . "$PUBKEY")
[[ $KEYLINE =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))\ [A-Za-z0-9+/=]+(\ .*)?$ ]] \
  || fail "--pubkey is not a single OpenSSH public key line (options are not allowed)"
cap ssh-keygen -lf "$PUBKEY"
GOT_FPR=$(awk '{print $2}' <<<"$OUT")
[ "$RC" -eq 0 ] && [ "$GOT_FPR" = "$FPR" ] || fail "fingerprint mismatch: $PUBKEY has '${GOT_FPR:-?}', expected '$FPR'. Nothing was changed."
pass "public key fingerprint $FPR verified"

SENDER_ENT=$(getent passwd "$SENDER") || fail "sender user $SENDER does not exist"
SENDER_HOME=$(cut -d: -f6 <<<"$SENDER_ENT")
[ -d "$RELAY_ROOT" ] || fail "--relay-root $RELAY_ROOT is not a directory (run install/sender.sh as $SENDER first)"
FSTYPE=$(st_fstype "$RELAY_ROOT")
case $FSTYPE in
  nfs*|cifs|smb*|fuse*|sshfs|9p|afs|ceph*|glusterfs|lustre)
    fail "$RELAY_ROOT is on $FSTYPE: the relay root must be on a LOCAL filesystem (emit relies on flock)" ;;
esac
pass "relay root $RELAY_ROOT on local filesystem ($FSTYPE); sender $SENDER home $SENDER_HOME"

SDV=$(systemctl --version | awk 'NR==1{print $2}')
[ "${SDV%%.*}" -ge 240 ] 2>/dev/null || fail "systemd $SDV < 240 (Type=exec, TemporaryFileSystem, ProtectHome=tmpfs need >= 240)"
if [ "$MOCK" != 1 ]; then
  [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || fail "cgroup v2 is required (IPAddressAllow/Deny)"
fi
IP_BIN=$(command -v ip); GREP_BIN=$(command -v grep)
ACTIVE_BEFORE=0; systemctl is-active --quiet "$UNIT" && ACTIVE_BEFORE=1
if [ "$ACTIVE_BEFORE" -eq 0 ] && [ -n "$(ss -Htln "sport = :$PORT")" ]; then fail "port $PORT is already in use"; fi
if [ -e "$UNIT_FILE" ] && ! grep -qxF "$OURS_MARK" "$UNIT_FILE"; then fail "$UNIT_FILE exists and is not ours; refusing"; fi
pass "systemd $SDV; port $PORT free or ours"

new_run_dir
snapshot "$RUN_DIR/g1-before"
main_service_state > "$RUN_DIR/main-service.before"
grep -q ":$PORT" "$RUN_DIR/g1-before/ssh.socket.listen" && fail "ssh.socket already lists :$PORT"
pass "G1 before-snapshot recorded"

# ============================================================== 1 user
step "1 dedicated user $U"
if getent passwd "$U" >/dev/null; then
  info "user $U exists: verifying only"
else
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell "$WRAP" "$U"
  CHANGED=1
fi
# N1: '*' (never `passwd -l`: a '!' hash blocks public-key logins under UsePAM no)
[ "$(getent shadow "$U" | cut -d: -f2)" = '*' ] || { usermod -p '*' "$U"; CHANGED=1; }
IFS=: read -r _ _ UID_R _ _ HOME_R SHELL_R < <(getent passwd "$U")
[ "$HOME_R" = /nonexistent ] || fail "$U home is $HOME_R, expected /nonexistent"
[ "$SHELL_R" = "$WRAP" ] || fail "$U shell is $SHELL_R, expected $WRAP"
[ "$UID_R" -lt 1000 ] || fail "$U uid $UID_R is not a system uid"
[ "$(id -nG "$U")" = "$U" ] || fail "$U is in extra groups: $(id -nG "$U")"
[ "$(getent shadow "$U" | cut -d: -f2)" = '*' ] || fail "$U shadow hash is not '*'"
pass "user $U uid=$UID_R home=/nonexistent shell=$WRAP shadow='*'"

# ============================================================== 2 files
step "2 root-owned program copies, wrapper, config, slots"
inst_dir 0755 "$LIB" "$LIB/ackbird" "$SLOTDIR" "$PRIVSEP" "$ETC" "$SRV" "$BIND"
for d in "$LIB" "$LIB/ackbird" "$SLOTDIR" "$PRIVSEP" "$ETC" "$SRV" "$BIND"; do check_meta "$d" 755; done
[ -z "$(ls -A "$PRIVSEP")" ] || fail "$PRIVSEP must be empty"
[ -z "$(ls -A "$BIND")" ] || fail "$BIND must be empty on the host (the bind exists only inside the unit)"
for d in "$ETC" "$LIB"; do [ -e "$d/$MANAGED" ] || { : > "$d/$MANAGED"; own_root "$d/$MANAGED"; }; done
for f in $PROGRAMS; do put_file "$REPO/lib/$f" "$LIB/$f" 644; done
sed "s|^CONF=.*|CONF=$WAIT_CONF|" "$REPO/bin/relay-wait-serve" > "$RUN_DIR/relay-wait-serve"
put_file "$RUN_DIR/relay-wait-serve" "$WRAP" 755
sh -n "$WRAP" || fail "wrapper syntax check failed"
printf 'ROOT=%s\nLIB=%s\nSLOTDIR=%s\nSLOTS=%s\nPYTHON=%s\nFLOCK=%s\n' \
  "$BIND" "$LIB" "$SLOTDIR" "$SLOTS" "$PYTHON" "$FLOCK" > "$RUN_DIR/ackbird-wait.conf"
put_file "$RUN_DIR/ackbird-wait.conf" "$WAIT_CONF" 644
: > "$RUN_DIR/empty"
for s in $(seq 1 "$SLOTS"); do
  [ -f "$SLOTDIR/$s" ] || { inst "$RUN_DIR/empty" "$SLOTDIR/$s" 644; CHANGED=1; }
  check_meta "$SLOTDIR/$s" 644
done
CANARY=$SENDER_HOME/.ackbird-boundary-canary
if [ ! -f "$CANARY" ]; then
  echo "ackbird boundary canary: the dedicated user must never be able to read this" > "$CANARY"
  [ "$MOCK" = 1 ] || chown "$SENDER" "$CANARY"
  chmod 0644 "$CANARY"
fi
printf 'LISTEN=%s\nADDR=%s\nPORT=%s\nALLOW=%s\nSENDER=%s\nSENDER_HOME=%s\nRELAY_ROOT=%s\nCANARY=%s\nSLOTS=%s\n' \
  "$LISTEN" "$ADDR" "$PORT" "$ALLOW" "$SENDER" "$SENDER_HOME" "$RELAY_ROOT" "$CANARY" "$SLOTS" > "$RUN_DIR/install.env"
put_file "$RUN_DIR/install.env" "$INSTALL_ENV" 644
pass "programs, wrapper, config ($SLOTS slots) installed; canary $CANARY"

# ============================================================== 3 host key
step "3 dedicated host key (generated once, never regenerated)"
if [ -f "$HOSTKEY" ]; then
  info "host key exists: NOT regenerating"
  [ -f "$HOSTKEY.pub" ] || fail "$HOSTKEY.pub missing: investigate (the coordinator may have pinned this key)"
else
  [ -e "$HOSTKEY.pub" ] && fail "$HOSTKEY.pub exists without its private key: investigate"
  ssh-keygen -q -t ed25519 -N '' -C "$HOSTKEY_COMMENT" -f "$HOSTKEY" </dev/null
  CHANGED=1
fi
own_root "$HOSTKEY" "$HOSTKEY.pub"; chmod 0600 "$HOSTKEY"; chmod 0644 "$HOSTKEY.pub"
check_meta "$HOSTKEY" 600; check_meta "$HOSTKEY.pub" 644
[ "$(ssh-keygen -y -f "$HOSTKEY" | awk '{print $1" "$2}')" = "$(awk '{print $1" "$2}' "$HOSTKEY.pub")" ] \
  || fail "private and public host key do not match"
HK_FP_LINE=$(ssh-keygen -lf "$HOSTKEY.pub")
HK_FP=$(awk '{print $2}' <<<"$HK_FP_LINE")
pass "host key $HK_FP_LINE"

# ============================================================== 4 authorized_keys
step "4 authorized_keys: exactly the given key"
printf 'restrict,from="%s",command="%s" %s\n' "$ALLOW" "$WRAP" "$KEYLINE" > "$RUN_DIR/authorized_keys"
put_file "$RUN_DIR/authorized_keys" "$AK" 644
[ "$(grep -c . "$AK")" -eq 1 ] || fail "$AK is not exactly one line"
[ "$(ssh-keygen -lf "$AK" | awk '{print $2}')" = "$FPR" ] || fail "$AK fingerprint is not $FPR"
pass "$AK: one key, $FPR"

# ============================================================== 5 sshd_config
step "5 dedicated sshd config $SSHD_CONF (outside /etc/ssh, no Include)"
cat > "$RUN_DIR/sshd_config" <<EOF
# ackbird wait boundary only. Separate file, separate unit; the main sshd never reads it.
ListenAddress $LISTEN
AddressFamily $FAM
HostKey $HOSTKEY
PidFile none

AllowUsers $U
AuthorizedKeysFile $AK
AuthorizedPrincipalsFile none
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
HostbasedAuthentication no
GSSAPIAuthentication no
PermitRootLogin no
PermitEmptyPasswords no
UsePAM no
StrictModes yes

ForceCommand $WRAP
DisableForwarding yes
AllowTcpForwarding no
AllowStreamLocalForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
GatewayPorts no
PermitListen none
PermitOpen none
PermitTTY no
PermitUserRC no
PermitUserEnvironment no
# no Subsystem (no sftp) and no AcceptEnv: nothing is accepted by default

LoginGraceTime 10
MaxAuthTries 2
MaxSessions 1
MaxStartups 8:50:16
PerSourceMaxStartups 4
ClientAliveInterval 15
ClientAliveCountMax 2
PrintMotd no
PrintLastLog no
Banner none
LogLevel VERBOSE
EOF
"$SSHD" -t -f "$RUN_DIR/sshd_config" || fail "sshd -t rejected the new config (not installed)"
put_file "$RUN_DIR/sshd_config" "$SSHD_CONF" 644
EFF=$("$SSHD" -T -f "$SSHD_CONF" -C "user=$U,host=x,addr=${ALLOW%/*}")
printf '%s\n' "$EFF" > "$RUN_DIR/sshd-T.txt"
for want in "forcecommand $WRAP" "disableforwarding yes" "permittty no" "allowusers $U" "usepam no" \
            "authenticationmethods publickey" "passwordauthentication no" "kbdinteractiveauthentication no" \
            "authorizedkeysfile $AK" "hostkey $HOSTKEY" "allowtcpforwarding no" "x11forwarding no" \
            "permituserenvironment no"; do
  grep -qixF -- "$want" <<<"$EFF" || fail "sshd -T effective value missing: '$want' (see $RUN_DIR/sshd-T.txt)"
done
grep -qi '^subsystem ' <<<"$EFF" && fail "sshd -T shows a Subsystem line: must be none"
grep -qi '^acceptenv ' <<<"$EFF" && fail "sshd -T shows AcceptEnv: must be none"
pass "sshd -T effective values as designed"

# ============================================================== 6 unit
step "6 systemd unit $UNIT_FILE"
WAIT_ADDR="i=0; until $IP_BIN -o addr show | $GREP_BIN -qF \" $ADDR/\"; do i=\$\$((i+1)); [ \$\$i -ge 60 ] && exit 1; sleep 2; done"
case $ADDR in 0.0.0.0|::) WAIT_LINE="" ;; *) WAIT_LINE="ExecStartPre=/bin/sh -c '$WAIT_ADDR'" ;; esac
cat > "$RUN_DIR/$UNIT" <<EOF
$OURS_MARK
# Do not edit by hand: install/linux/install-boundary.sh rewrites this file.
[Unit]
Description=OpenSSH for the ackbird wait boundary only (user $U, forced command relay-wait-serve)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=exec
# runtime dir prep on the host side ("+" = outside the sandbox). N2: "\$\$" is a literal "\$" for systemd.
ExecStartPre=+/bin/sh -c 'install -d -m 0755 $PRIVSEP && [ -z "\$\$(ls -A $PRIVSEP)" ]'
$WAIT_LINE
ExecStartPre=$SSHD -t -f $SSHD_CONF
ExecStart=$SSHD -D -e -f $SSHD_CONF
ExecReload=$SSHD -t -f $SSHD_CONF
ExecReload=/bin/kill -HUP \$MAINPID
TimeoutStartSec=150
Restart=on-failure
RestartSec=30
TasksMax=64

# --- namespace (inherited by session children) ---
ProtectHome=tmpfs
BindReadOnlyPaths=$RELAY_ROOT:$BIND
TemporaryFileSystem=/run:mode=0755
BindReadOnlyPaths=$PRIVSEP:/run/sshd
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
# --- network ---
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
IPAddressAllow=$ALLOW
IPAddressDeny=any

[Install]
WantedBy=multi-user.target
EOF
put_file "$RUN_DIR/$UNIT" "$UNIT_FILE" 644
systemctl daemon-reload

# ============================================================== 7 start + gates
step "7 start $UNIT, then gates G1-G7 (enable only after all pass)"
if [ "$ACTIVE_BEFORE" -eq 1 ] && [ "$CHANGED" -eq 1 ]; then
  info "unit running and files changed: restarting $UNIT (only this unit)"
  STARTED=1; systemctl restart "$UNIT" || true
elif [ "$ACTIVE_BEFORE" -eq 1 ]; then
  info "unit running, nothing changed: not restarting; re-checking"
else
  STARTED=1; systemctl start "$UNIT" || true
fi

snapshot "$RUN_DIR/g1-after"
if ! diff -ru "$RUN_DIR/g1-before" "$RUN_DIR/g1-after" > "$RUN_DIR/g1.diff"; then
  cat "$RUN_DIR/g1.diff" >&2
  gate_fail G1 "main sshd / ssh.socket / generator / port-22 listener state changed"
fi
gate_pass G1 "main sshd state identical before and after (see $RUN_DIR/g1-*)"
gate_g2
gate_g3
gate_g4
gate_g5
gate_g6
gate_g7

systemctl enable "$UNIT"
[ "$(systemctl is-enabled "$UNIT")" = enabled ] || fail "enable failed"
ENABLED_OK=1
pass "$UNIT enabled"

# ============================================================== RESULT
cat <<EOF

===== RESULT ackbird-boundary BEGIN (public data only) =====
unit: $UNIT $(systemctl show -p ActiveState,SubState,UnitFileState "$UNIT" | tr '\n' ' ')
FINGERPRINT: $HK_FP
host_key: $HK_FP_LINE
authorized_key: $FPR
listen: $LISTEN
allow_src: $ALLOW
relay_root: $RELAY_ROOT (read-only at $BIND inside the unit)
listener: $(tr -s ' ' <<<"$LISTENER")
EOF
for f in "$WRAP" "$LIB/ackbird/wait.py" "$LIB/ackbird/envelope.py" "$WAIT_CONF" "$SSHD_CONF" "$AK" "$UNIT_FILE"; do
  echo "sha256: $(sha "$f")  $f"
done
cat <<EOF
gates: ${GATES[*]}
evidence: $RUN_DIR
===== RESULT ackbird-boundary END =====

Next: give FINGERPRINT to the coordinator over an independent channel; it pins
it in the known_hosts file of the machine's ssh alias, then runs
  ackbird selftest --machine <label> --pin    and    ackbird selftest --machine <label>
Undo: sudo bash $0 --uninstall
EOF
