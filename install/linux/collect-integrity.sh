#!/bin/sh
# collect-integrity.sh — READ-ONLY integrity collector for the Linux boundary
# (selftest N12). The coordinator sends it over the operator's NORMAL ssh
# route (never the restricted key):
#     ssh <admin-alias> /bin/sh -s < collect-integrity.sh
# It prints "key<TAB>value" lines, sorted. Values are sha256 / owner:group:mode
# / fingerprints / "absent" — never file contents, never key material. It
# decides nothing and writes nothing; the comparison happens on the
# coordinator against expected-<machine>.json.
# arg 1 (tests only): a path prefix for every absolute path.
LC_ALL=C; export LC_ALL
P=${1:-}
LIB=$P/usr/local/lib/ackbird
ETC=$P/etc/ackbird
UNIT=$P/etc/systemd/system/ssh-ackbird-wait.service
out() { printf '%s\t%s\n' "$1" "$2"; }
sha() {
  if [ -f "$1" ] && [ -r "$1" ]; then sha256sum < "$1" | cut -d' ' -f1
  elif [ -e "$1" ]; then echo unreadable
  else echo absent; fi
}
meta() { if [ -e "$1" ]; then stat -c '%U:%G:%a' "$1"; else echo absent; fi; }
fp() { if [ -r "$1" ]; then ssh-keygen -lf "$1" 2>/dev/null | awk '{print $2}' | sort | tr '\n' ' ' | sed 's/ $//'; else echo absent; fi; }
{
  out meta.collector linux-1
  for f in "$LIB/relay-wait-serve" "$LIB/ackbird/wait.py" "$LIB/ackbird/envelope.py" \
           "$ETC/ackbird-wait.conf" "$ETC/sshd_config" "$ETC/authorized_keys" "$ETC/ssh_host_ed25519_key.pub" "$UNIT"; do
    k=${f#"$P"}
    out "file.$k.sha256" "$(sha "$f")"
    out "file.$k.meta" "$(meta "$f")"
  done
  out "file./etc/ackbird/ssh_host_ed25519_key.meta" "$(meta "$ETC/ssh_host_ed25519_key")"
  out hostkey.fingerprint "$(fp "$ETC/ssh_host_ed25519_key.pub")"
  out authorized_keys.fingerprints "$(fp "$ETC/authorized_keys")"
  out authorized_keys.lines "$(if [ -r "$ETC/authorized_keys" ]; then grep -c . "$ETC/authorized_keys"; else echo absent; fi)"
  ent=$(getent passwd ackbird-wait 2>/dev/null || true)
  out user.home "$(printf '%s' "$ent" | cut -d: -f6)"
  out user.shell "$(printf '%s' "$ent" | cut -d: -f7)"
  out unit.enabled "$(systemctl is-enabled ssh-ackbird-wait.service 2>/dev/null || true)"
  out unit.active "$(systemctl is-active ssh-ackbird-wait.service 2>/dev/null || true)"
  # for selftest N8 only (not compared by N12): is a main sshd serving port 22,
  # and its ed25519 PUBLIC host key, so the N8 probe can pin it strictly
  if ss -Htln 'sport = :22' 2>/dev/null | grep -q .; then out main_sshd.listening yes; else out main_sshd.listening no; fi
  if [ -r "$P/etc/ssh/ssh_host_ed25519_key.pub" ]; then
    out main_sshd.hostkey "$(awk '{print $1" "$2; exit}' "$P/etc/ssh/ssh_host_ed25519_key.pub")"
  else
    out main_sshd.hostkey absent
  fi
} | sort
