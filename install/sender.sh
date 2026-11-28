#!/bin/sh
# install/sender.sh — set up ackbird for the user who runs agents (no root).
#
#   sh install/sender.sh [--machine <label>] [--relay-root <dir>] [--yes]
#                        [--prefix <dir>] [--bin-dir <dir>] [--no-skills] [--cli-only]
#
#   1. copies the CLI (bin/ackbird + lib/ackbird + both integrity collectors) to
#      <prefix> (default ~/.local/lib/ackbird) and links <bin-dir>/ackbird
#      (default ~/.local/bin/ackbird) to it;
#   2. creates the relay root (default ~/relay);
#   3. with --machine: places the boundary canary event that `ackbird
#      selftest` (N5) reads back, in relay 20990101-ackbird-canary-01;
#   4. installs the sender skills into ~/.claude/skills/ackbird-emit/ and
#      ~/.codex/skills/ackbird-emit/, ONLY where ~/.claude or ~/.codex already
#      exists, after showing what it will write (--yes skips the question; with
#      no terminal and no --yes the skills are skipped).
# --cli-only does step 1 only (e.g. on the coordinator).
#
# The relay root must be on a LOCAL filesystem: `ackbird emit` serialises with
# flock, which network and sync filesystems may silently not honour.
set -eu
umask 022
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
REPO=$(CDPATH='' cd -- "$HERE/.." && pwd -P)
PREFIX=$HOME/.local/lib/ackbird
BINDIR=$HOME/.local/bin
RELAY_ROOT=$HOME/relay
MACHINE=''
YES=0
SKILLS=1
CLI_ONLY=0
CANARY_RELAY=20990101-ackbird-canary-01

say() { printf '%s\n' "$*"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
while [ $# -gt 0 ]; do
  case $1 in
    --machine) MACHINE=${2:?}; shift ;;
    --relay-root) RELAY_ROOT=${2:?}; shift ;;
    --prefix) PREFIX=${2:?}; shift ;;
    --bin-dir) BINDIR=${2:?}; shift ;;
    --yes) YES=1 ;;
    --no-skills) SKILLS=0 ;;
    --cli-only) CLI_ONLY=1 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done
case $PREFIX in /*) ;; *) die "--prefix must be absolute" ;; esac
case $BINDIR in /*) ;; *) die "--bin-dir must be absolute" ;; esac
if [ -n "$MACHINE" ]; then
  printf '%s' "$MACHINE" | grep -Eq '^[a-z0-9-]+$' || die "--machine must match ^[a-z0-9-]+$"
fi

# ---- 1. CLI
say "== 1. CLI -> $PREFIX (link $BINDIR/ackbird)"
STAGE=$PREFIX.new.$$
rm -rf "$STAGE"
mkdir -p "$STAGE/bin" "$STAGE/lib" "$STAGE/install/linux" "$STAGE/install/macos"
cp "$REPO/bin/ackbird" "$STAGE/bin/ackbird"
chmod 755 "$STAGE/bin/ackbird"
(cd "$REPO/lib" && find ackbird -name __pycache__ -prune -o -type f -name '*.py' -print) | while IFS= read -r f; do
  mkdir -p "$STAGE/lib/$(dirname "$f")"
  cp "$REPO/lib/$f" "$STAGE/lib/$f"
done
# the read-only integrity collectors that `ackbird selftest --pin` and N12 pipe
# over the admin route; selftest_<platform>.py resolves them from this layout
cp "$REPO/install/linux/collect-integrity.sh" "$STAGE/install/linux/"
cp "$REPO/install/macos/collect-integrity.sh" "$STAGE/install/macos/"
chmod 755 "$STAGE/install/linux/collect-integrity.sh" "$STAGE/install/macos/collect-integrity.sh"
if [ -e "$PREFIX" ]; then
  [ -e "$PREFIX/bin/ackbird" ] || { rm -rf "$STAGE"; die "$PREFIX exists and is not an ackbird install; refusing"; }
  rm -rf "$PREFIX.old"
  mv "$PREFIX" "$PREFIX.old"
fi
mkdir -p "$(dirname "$PREFIX")"
mv "$STAGE" "$PREFIX"
rm -rf "$PREFIX.old"
mkdir -p "$BINDIR"
if [ -e "$BINDIR/ackbird" ] && [ ! -L "$BINDIR/ackbird" ]; then
  die "$BINDIR/ackbird exists and is not a symlink; refusing to replace it"
fi
ln -sf "$PREFIX/bin/ackbird" "$BINDIR/ackbird"
"$BINDIR/ackbird" --help >/dev/null || die "the installed ackbird does not run"
say "  installed; $BINDIR/ackbird -> $PREFIX/bin/ackbird"
case :$PATH: in *:"$BINDIR":*) ;; *) say "  note: $BINDIR is not on PATH" ;; esac
[ "$CLI_ONLY" -eq 1 ] && { say "done (--cli-only)"; exit 0; }

# ---- 2. relay root
say "== 2. relay root $RELAY_ROOT"
mkdir -p "$RELAY_ROOT"
say "  the relay root must be on a LOCAL filesystem (emit uses flock)"
if [ "$(uname -s)" = Linux ]; then
  FST=$(stat -f -c %T "$RELAY_ROOT")
  case $FST in
    nfs*|cifs|smb*|fuse*|sshfs|9p|afs|ceph*|glusterfs|lustre)
      die "$RELAY_ROOT is on $FST, a network/sync filesystem: choose a local directory (--relay-root)" ;;
  esac
  say "  filesystem: $FST (local)"
else
  say "  check by hand that $RELAY_ROOT is not on a network or cloud-sync folder"
fi

# ---- 3. canary
say "== 3. boundary canary"
if [ -n "$MACHINE" ]; then
  if ls "$RELAY_ROOT/$CANARY_RELAY/outbox/$CANARY_RELAY".*.json >/dev/null 2>&1; then
    say "  canary already present in $RELAY_ROOT/$CANARY_RELAY/outbox"
  else
    EID=$("$BINDIR/ackbird" emit --relay "$CANARY_RELAY" --run canary --agent ackbird --machine "$MACHINE" \
          --owner coordinator --kind completed --summary "ackbird boundary canary; ignore" --root "$RELAY_ROOT")
    say "  placed $EID (read back by ackbird selftest N5; never watched)"
  fi
else
  say "  skipped: pass --machine <label> to place the canary that the boundary self-test reads"
fi

# ---- 4. skills
say "== 4. sender skills"
PLAN=''
if [ "$SKILLS" -eq 1 ]; then
  for t in claude:claude-code codex:codex; do
    dir=$HOME/.${t%%:*}
    [ -d "$dir" ] && PLAN="$PLAN $dir/skills/ackbird-emit/SKILL.md=${t#*:}"
  done
fi
if [ -z "$PLAN" ]; then
  say "  nothing to do (no ~/.claude or ~/.codex, or --no-skills)"
else
  say "  will write:"
  for p in $PLAN; do say "    ${p%%=*}   (from skills/${p#*=}/SKILL.md)"; done
  GO=$YES
  if [ "$GO" -ne 1 ]; then
    if [ -t 0 ]; then
      printf '  write these files? [y/N] '
      read -r ans || ans=''
      case $ans in y|Y|yes) GO=1 ;; esac
    else
      say "  no terminal and no --yes: skills NOT installed"
    fi
  fi
  if [ "$GO" -eq 1 ]; then
    for p in $PLAN; do
      dest=${p%%=*}; src=$REPO/skills/${p#*=}/SKILL.md
      mkdir -p "$(dirname "$dest")"
      if [ -f "$dest" ] && cmp -s "$src" "$dest"; then say "  unchanged: $dest"
      else cp "$src" "$dest"; say "  written: $dest"; fi
    done
  fi
fi

say ""
say "Reminder: the machine label for this sender is ${MACHINE:-<not given>}. Agents pass it as"
say "--machine to ackbird emit, and the coordinator's config uses it as [machine.<label>]."
say "Next on Linux (as root): install/linux/install-boundary.sh --relay-root $RELAY_ROOT ..."
