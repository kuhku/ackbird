#!/bin/sh
# collect-integrity.sh (macOS) — READ-ONLY integrity collector for the Mac
# boundary (selftest S1 + N12, and --pin). The coordinator sends it over the
# operator's NORMAL ssh route (never the restricted key):
#     ssh <admin-alias> /bin/sh -s -- <profile-name> < collect-integrity.sh
# It prints "key<TAB>value" lines, sorted: sha256 / mode / fingerprints /
# "absent" — never file contents, never key material (authorized_keys lines
# are reduced to fingerprints). It decides nothing and writes nothing; the
# comparison happens on the coordinator against expected-<machine>.json.
# args: <profile-name> [home] [etc-ssh]   (the last two: tests only)
LC_ALL=C; export LC_ALL
NAME=${1:-ackbird-wait}
H=${2:-$HOME}
ETC_SSH=${3:-/etc/ssh}
W=$H/.local/libexec/ackbird-wait
AK=$H/.ssh/authorized_keys
out() { printf '%s\t%s\n' "$1" "$2"; }
if command -v shasum >/dev/null 2>&1; then shah() { shasum -a 256 | cut -d' ' -f1; }
else shah() { sha256sum | cut -d' ' -f1; }; fi
sha() { if [ -f "$1" ] && [ -r "$1" ]; then shah < "$1"; elif [ -e "$1" ]; then echo unreadable; else echo absent; fi; }
if stat -f %Lp / >/dev/null 2>&1; then mode() { if [ -e "$1" ]; then stat -f '%Lp' "$1"; else echo absent; fi; }
else mode() { if [ -e "$1" ]; then stat -c '%a' "$1"; else echo absent; fi; }; fi
fp_of() { # key material of one line (options allowed) -> fingerprint, or empty
  k=$(printf '%s\n' "$1" | grep -oE '(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+|sk-[a-z0-9@.-]+) [A-Za-z0-9+/=]+' | head -1) || true
  if [ -n "$k" ]; then
    t=$(mktemp) && printf '%s\n' "$k" > "$t" && ssh-keygen -lf "$t" 2>/dev/null | awk '{print $2}'
    rm -f "$t"
  fi
  return 0
}
conf() { sed -n "s/^$1=//p" "$W/serve.conf" 2>/dev/null | head -n 1; }
{
  out meta.collector macos-1
  # ---- payload (selftest S1)
  for f in relay-wait-serve relay-wait-serve.py serve.conf ackbird/wait.py ackbird/envelope.py "$NAME.sb"; do
    out "files.$f.sha" "$(sha "$W/$f")"
    out "files.$f.mode" "$(mode "$W/$f")"
  done
  out files.dir.mode "$(mode "$W")"
  n=1
  while [ -e "$W/slots/$n" ]; do out "files.slots.$n.mode" "$(mode "$W/slots/$n")"; n=$((n + 1)); done
  out files.slots.count "$((n - 1))"
  extra=''
  for f in "$W"/* "$W"/.[!.]*; do
    [ -e "$f" ] || continue
    case $(basename "$f") in relay-wait-serve|relay-wait-serve.py|serve.conf|ackbird|slots|*.sb|.ackbird-managed) ;;
      *) extra="$extra$(basename "$f")," ;; esac
  done
  out files.extra "$extra"
  # ---- runtime the profile depends on
  PY=$(conf PY); SBX=$(conf SBX)
  out runtime.python "$(sha "$PY")"
  out runtime.python.path "$PY"
  out runtime.python.provider "$(conf PYPROV)"
  out runtime.sandbox-exec "$(sha "$SBX")"
  out runtime.bsd.sb "$(sha /System/Library/Sandbox/Profiles/bsd.sb)"
  out runtime.system.sb "$(sha /System/Library/Sandbox/Profiles/system.sb)"
  # ---- shell startup files that run BEFORE the forced command (macOS has one sshd)
  for f in /etc/zshenv "$H/.zshenv" "$ETC_SSH/sshrc" "$H/.ssh/rc"; do out "startup.$f" "$(sha "$f")"; done
  # ---- sshd
  out sshd.config "$(sha "$ETC_SSH/sshd_config")"
  if [ -r "$ETC_SSH/ssh_host_ed25519_key.pub" ]; then
    out hostkey.fingerprint "$(ssh-keygen -lf "$ETC_SSH/ssh_host_ed25519_key.pub" 2>/dev/null | awk '{print $2}')"
  else
    out hostkey.fingerprint absent
  fi
  # ---- authorized_keys: fingerprints only, and our block
  out ak.mode "$(mode "$AK")"
  if [ -r "$AK" ]; then
    fps=''
    while IFS= read -r l || [ -n "$l" ]; do
      case $l in ''|'#'*) continue ;; esac
      fp=$(fp_of "$l"); fps="$fps${fp:-unparsed},"
    done < "$AK"
    out ak.fps "$(printf '%s' "$fps" | tr ',' '\n' | grep . | sort | tr '\n' ',')"
    out ak.block.sha "$(sed -n "/^# >>> ackbird-wait $NAME (/,/^# <<< ackbird-wait $NAME\$/p" "$AK" | shah)"
    out ak.block.count "$(grep -c "^# >>> ackbird-wait $NAME (" "$AK")"
  else
    out ak.fps unreadable
  fi
  # ---- canaries
  R=$(conf ROOT)
  out canary.02.outbox.link "$(readlink "$R/20990101-ackbird-canary-02/outbox" 2>/dev/null || echo not-a-link)"
  out canary.03.report "$(sha "$R/20990101-ackbird-canary-03/report.md")"
} | sort
