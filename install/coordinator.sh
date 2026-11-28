#!/bin/sh
# install/coordinator.sh — prepare the coordinator side (no root).
#
#   sh install/coordinator.sh [--wake jsonl|exec|webhook|decision] [--wake-path <file>]
#        [--wake-command <cmd>] [--wake-url <https-url>] [--wake-secret-file <file>]
#        [--state-dir <dir>] [--config <file>] [--force]
#
# Creates the state dir (0700) and the config dir, writes a starter
# config.toml (the synthetic example from docs/config.md, with the chosen wake
# adapter and a commented machine block), checks that it parses, and prints
# the per-machine next steps. It never overwrites an existing config without
# --force, and never writes a secret (only the path to the secret file).
# To put the CLI on PATH here too: sh install/sender.sh --cli-only
set -eu
umask 077
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
REPO=$(CDPATH='' cd -- "$HERE/.." && pwd -P)
STATE=$HOME/.local/state/ackbird
CONFIG=$HOME/.config/ackbird/config.toml
WAKE=jsonl
WPATH='' WCMD='' WURL='' WSECRET=''
FORCE=0
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }
while [ $# -gt 0 ]; do
  case $1 in
    --wake) WAKE=${2:?}; shift ;;
    --wake-path) WPATH=${2:?}; shift ;;
    --wake-command) WCMD=${2:?}; shift ;;
    --wake-url) WURL=${2:?}; shift ;;
    --wake-secret-file) WSECRET=${2:?}; shift ;;
    --state-dir) STATE=${2:?}; shift ;;
    --config) CONFIG=${2:?}; shift ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done
quote() { # TOML basic string; refuse characters the config reader rejects
  case $1 in *\"*|*\\*) die "value must not contain quotes or backslashes: $1" ;; esac
  printf '"%s"' "$1"
}
case $WAKE in
  jsonl) [ -n "$WPATH" ] || WPATH=$STATE/wakes.jsonl
         WAKE_BLOCK="adapter = \"jsonl\"
path = $(quote "$WPATH")" ;;
  exec) [ -n "$WCMD" ] || die "--wake exec needs --wake-command"
        WAKE_BLOCK="adapter = \"exec\"
command = $(quote "$WCMD")" ;;
  webhook) [ -n "$WURL" ] && [ -n "$WSECRET" ] || die "--wake webhook needs --wake-url and --wake-secret-file"
           WAKE_BLOCK="adapter = \"webhook\"
url = $(quote "$WURL")
secret_file = $(quote "$WSECRET")" ;;
  decision) WAKE_BLOCK='adapter = "decision"' ;;
  *) die "--wake must be jsonl|exec|webhook|decision" ;;
esac

mkdir -p "$STATE"
chmod 700 "$STATE"
mkdir -p "$(dirname "$CONFIG")"
chmod 700 "$(dirname "$CONFIG")"
say "state dir: $STATE (0700)"
if [ -e "$CONFIG" ] && [ "$FORCE" -ne 1 ]; then
  say "config exists, left unchanged: $CONFIG (use --force to rewrite)"
else
  TMP=$CONFIG.new.$$
  cat > "$TMP" <<EOF
# ackbird coordinator config (docs/config.md). Starter written by install/coordinator.sh.
# Add one [machine.<label>] table per sender; every value below is a placeholder.
#
# [machine.sender-a]
# ssh_alias = "ackbird-sender-a"          # Host block in the ssh config below
# ssh_config = "~/.ssh/ackbird_config"    # strict options + dedicated known_hosts
# admin_alias = "sender-a-admin"          # your normal ssh route (selftest --pin / N12)
# boundary = "enforced"                   # or "none-TRIAL" (then ack_trial = true for live)
# platform = "linux"                     # or "macos"

[wake]
$WAKE_BLOCK
timeout_s = 10
EOF
  chmod 600 "$TMP"
  PY=${ACKBIRD_PYTHON:-python3}
  "$PY" -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from ackbird import config; config.load(sys.argv[2])' \
    "$REPO/lib" "$TMP" || { rm -f "$TMP"; die "the starter config does not parse (not written)"; }
  mv -f "$TMP" "$CONFIG"
  say "config written: $CONFIG (wake adapter: $WAKE)"
fi

cat <<EOF

Next, per sender machine <label> (a documented manual step for now):
  1. On the sender: sh install/sender.sh --machine <label>, then (Linux, as root)
     install/linux/install-boundary.sh ... ; it prints a FINGERPRINT.
     (macOS, as yourself: install/macos/install-boundary.sh ... ; its
     FINGERPRINT is the Mac's own sshd host key, as macOS has one sshd. In
     step 3 use your own user name and port 22, and set platform = "macos".)
  2. Here: create a dedicated key for that machine (ssh-keygen -t ed25519 -f
     ~/.ssh/id_ackbird_<label>) and give its .pub + fingerprint to step 1.
  3. Here: add a Host block for ackbird-<label> in ~/.ssh/ackbird_config with
     HostName, Port, User ackbird-wait, IdentityFile, IdentitiesOnly yes,
     BatchMode yes, StrictHostKeyChecking yes, a dedicated UserKnownHostsFile,
     GlobalKnownHostsFile /dev/null, ControlMaster no, ControlPath none,
     ForwardAgent no, ClearAllForwardings yes. Put the boundary's host key in
     that known_hosts file only after comparing it with the FINGERPRINT from
     step 1 over an independent channel. Never accept it on first connect.
  4. Here: add [machine.<label>] to $CONFIG (see the commented block).
  5. Here: ackbird selftest --machine <label> --pin --fingerprint <FINGERPRINT>
     then ackbird selftest --machine <label>   (must print result=intact).
     Schedule it daily as: ackbird selftest --machine <label> --raise-incident
     (a regression becomes a boundary-regression-<label> incident).
  6. Per relay: ackbird relay open <relay-id> --machine <label> --owner <owner> --run <run-id>:<agent>
     and run ackbird watch --once/--loop from your scheduler.
  7. Any time: ackbird doctor   (read-only check of this side).
EOF
