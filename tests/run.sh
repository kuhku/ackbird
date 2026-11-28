#!/bin/sh
# Run all ackbird test suites. Usage: tests/run.sh [python]
# The interpreter (default python3) is used for the tests and, via
# ACKBIRD_PYTHON, for every bin/ackbird call they make.
set -u
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P) || exit 2
py=${1:-python3}
ACKBIRD_PYTHON=$py
export ACKBIRD_PYTHON
cd "$here" || exit 2
"$py" -c 'import sys; print("python", sys.version.split()[0])'
exec "$py" -m unittest -v test_envelope test_wait test_state test_state_fixround \
  test_config test_manifest test_adapters test_watch test_watch_contract test_muse_adapter \
  test_mailclass test_reconcile test_reconcile_daily test_checks \
  test_fixes4 test_emit test_incident_skills \
  test_fixes5 test_linux_installer test_selftest_linux test_installers \
  test_macos_installer test_selftest_macos test_doctor_bench \
  test_docs test_leak_check
