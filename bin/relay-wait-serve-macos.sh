#!/bin/sh
# relay-wait-serve (macOS): the forced command (authorized_keys command="...").
# Installed as <payload>/relay-wait-serve by install/macos/install-boundary.sh,
# which rewrites the five assignment lines below; as shipped they point
# nowhere, so an uninstalled copy fails closed. PY is the interpreter the
# installer resolved (xcrun -f python3, realpath), never the /usr/bin/python3
# xcrun shim, which would need libxcrun and the developer dir inside the sandbox.
#
# Ignores its arguments, the client's command (SSH_ORIGINAL_COMMAND) and the
# client's environment (sshd may pass LANG/LC_* via AcceptEnv): everything is
# replaced by `env -i` with three fixed values before Seatbelt starts. Only
# stdin (the wait request) reaches the wait program. Slots and exit codes
# (75 busy, 70 broken install) are handled by relay-wait-serve.py.
W=/nonexistent/ackbird-wait
H=/nonexistent
PY=/nonexistent/python3
SBX=/usr/bin/sandbox-exec
PROFILE=/nonexistent/ackbird-wait.sb
cd / || exit 70
[ -f "$W/relay-wait-serve.py" ] && [ -f "$PROFILE" ] || { echo "ackbird-wait: config unusable" >&2; exit 70; }
exec /usr/bin/env -i HOME="$H" PATH=/usr/bin:/bin LANG=C \
  "$SBX" -f "$PROFILE" "$PY" -I -S -B "$W/relay-wait-serve.py"
