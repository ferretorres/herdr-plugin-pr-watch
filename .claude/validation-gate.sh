#!/bin/sh
# Validation gate for gated-ship. The suite is one file of asserts, the same one CI runs: it runs on every
# Python here (the plugin supports 3.9 and later; /usr/bin/python3 is 3.9 on macOS). The repository has no
# ruff configuration and CI runs no linter, so the gate runs none either. --focus, --slice and --no-focus
# are accepted; the suite always runs whole. A failure shows the end of the test output above the verdict,
# which stays the last line.
cd "$(dirname "$0")/.." || { echo "GATE: FAIL (setup) — cannot cd to the repository"; exit 1; }
ran=0
for py in /usr/bin/python3 python3; do
  command -v "$py" >/dev/null 2>&1 || continue
  if ! out=$("$py" test_pr_watch.py 2>&1); then
    printf '%s\n' "$out" | tail -n 15
    echo "GATE: FAIL (pass_to_pass) — test_pr_watch.py failed on $("$py" -V 2>&1)"
    exit 1
  fi
  ran=$((ran + 1))
done
[ "$ran" -gt 0 ] || { echo "GATE: FAIL (setup) — no python3 found"; exit 1; }
echo "GATE: PASS"
