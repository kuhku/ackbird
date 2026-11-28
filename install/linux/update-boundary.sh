#!/usr/bin/env bash
# update-boundary.sh — replace the boundary's root-owned program copies from a
# clone, hash-pinned by the caller, then rerun gates G2 G3 G5 G6.
#
#   sudo bash install/linux/update-boundary.sh --from <clone> \
#        --sha-wait <hex> --sha-envelope <hex> --sha-wrapper <hex>
#   sudo bash install/linux/update-boundary.sh --rollback
#
# The pins are the sha256 of the clone's lib/ackbird/wait.py,
# lib/ackbird/envelope.py and bin/relay-wait-serve, recorded after that
# clone's tests passed and carried to the operator over an independent
# channel. Each file is installed as .new, verified, the current copy is kept
# as .prev, then swapped with mv (running sessions keep the old file; no unit
# restart is needed). If a gate fails afterwards, every swapped file is rolled
# back to .prev automatically.
set -euo pipefail
umask 022
HERE0=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
# shellcheck source=install/linux/common.sh
. "$HERE0/common.sh"
trap 'echo "FAIL: command failed at line $LINENO: $BASH_COMMAND" >&2' ERR

FROM='' SHA_WAIT='' SHA_ENV='' SHA_WRAP='' ROLLBACK=0
while [ $# -gt 0 ]; do
  case $1 in
    --from) FROM=${2:?}; shift ;;
    --sha-wait) SHA_WAIT=${2:?}; shift ;;
    --sha-envelope) SHA_ENV=${2:?}; shift ;;
    --sha-wrapper) SHA_WRAP=${2:?}; shift ;;
    --rollback) ROLLBACK=1 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 2 ;;
    *) echo "FAIL: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$MOCK" != 1 ] && [ "$(id -u)" -ne 0 ]; then fail "run as root (sudo bash $0 ...)"; fi
[ -n "$FLOCK" ] && [ -x "$FLOCK" ] || fail "flock (util-linux) missing"
take_lock
if ! { [ -f "$UNIT_FILE" ] && grep -qxF "$OURS_MARK" "$UNIT_FILE"; }; then
  fail "no ackbird boundary installed here ($UNIT_FILE missing or not ours)"
fi
[ -f "$INSTALL_ENV" ] || fail "$INSTALL_ENV missing: re-run install-boundary.sh"
envval() { sed -n "s/^$1=//p" "$INSTALL_ENV" | head -n 1; }
PORT=$(envval PORT) ADDR=$(envval ADDR) CANARY=$(envval CANARY) SENDER_HOME=$(envval SENDER_HOME)
DESTS=("$LIB/ackbird/wait.py" "$LIB/ackbird/envelope.py" "$WRAP")
MODES=(644 644 755)

rerun_gates() {
  new_run_dir
  gate_g2
  gate_g3
  gate_g5
  gate_g6
}

if [ "$ROLLBACK" -eq 1 ]; then
  step "rollback to .prev"
  n=0
  for d in "${DESTS[@]}"; do
    if [ -f "$d.prev" ]; then mv -f "$d.prev" "$d"; n=$((n + 1)); info "restored $d"; fi
  done
  [ "$n" -gt 0 ] || fail "no .prev files: nothing to roll back"
  rerun_gates
  echo "RESULT rollback: $n file(s) restored; gates: ${GATES[*]}"
  exit 0
fi

[ -n "$FROM" ] && [ -n "$SHA_WAIT" ] && [ -n "$SHA_ENV" ] && [ -n "$SHA_WRAP" ] \
  || fail "usage: $0 --from <clone> --sha-wait <hex> --sha-envelope <hex> --sha-wrapper <hex>"
SRCS=("$FROM/lib/ackbird/wait.py" "$FROM/lib/ackbird/envelope.py" "$FROM/bin/relay-wait-serve")
PINS=("$SHA_WAIT" "$SHA_ENV" "$SHA_WRAP")
step "verify the clone against the pins (before touching anything)"
for i in 0 1 2; do
  [[ ${PINS[$i]} =~ ^[0-9a-f]{64}$ ]] || fail "pin ${PINS[$i]} is not a 64-hex sha256"
  [ -f "${SRCS[$i]}" ] || fail "${SRCS[$i]} missing"
  got=$(sha "${SRCS[$i]}")
  [ "$got" = "${PINS[$i]}" ] || fail "${SRCS[$i]} sha256 $got != pinned ${PINS[$i]}. Nothing was changed."
done
"$PYTHON" -I -c 'import ast, sys; [ast.parse(open(p, encoding="utf-8").read()) for p in sys.argv[1:]]' \
  "${SRCS[0]}" "${SRCS[1]}" || fail "a source does not parse as Python. Nothing was changed."
sh -n "${SRCS[2]}" || fail "the wrapper does not parse. Nothing was changed."
pass "clone matches all three pins"

step "install .new, keep .prev, swap"
SWAPPED=()
rollback_swapped() {
  local d
  for d in "${SWAPPED[@]}"; do [ -f "$d.prev" ] && mv -f "$d.prev" "$d" && echo "  rolled back $d" >&2; done
}
on_exit_update() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ ${#SWAPPED[@]} -gt 0 ]; then
    echo "FAIL: rolling back the swapped files" >&2
    rollback_swapped
  fi
  exit "$rc"
}
trap on_exit_update EXIT
for i in 0 1 2; do
  d=${DESTS[$i]} src=${SRCS[$i]}
  tmp=$(mktemp "$LIB/.update.XXXXXX")
  if [ "$i" -eq 2 ]; then sed "s|^CONF=.*|CONF=$WAIT_CONF|" "$src" > "$tmp"; else cat "$src" > "$tmp"; fi
  if [ -f "$d" ] && cmp -s "$tmp" "$d"; then rm -f "$tmp"; info "unchanged: $d"; continue; fi
  inst "$tmp" "$d.new" "${MODES[$i]}"; rm -f "$tmp"
  cp -p "$d" "$d.prev"
  mv -f "$d.new" "$d"
  check_meta "$d" "${MODES[$i]}"
  SWAPPED+=("$d")
  info "swapped: $d (previous kept as $d.prev)"
done
rerun_gates
trap - EXIT
cat <<EOF

===== RESULT ackbird-boundary-update BEGIN =====
swapped: $(if [ ${#SWAPPED[@]} -eq 0 ]; then echo none; else echo "${SWAPPED[*]}"; fi)
EOF
for d in "${DESTS[@]}"; do echo "sha256: $(sha "$d")  $d"; done
cat <<EOF
gates: ${GATES[*]}
evidence: $RUN_DIR
===== RESULT ackbird-boundary-update END =====
Re-pin on the coordinator: ackbird selftest --machine <label> --pin
EOF
