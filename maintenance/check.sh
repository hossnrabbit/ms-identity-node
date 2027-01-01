#!/usr/bin/env bash
# Locked install plus every required scenario. tests.log and sample-results.txt go to RUNNER_TEMP.
set -euo pipefail
out="${RUNNER_TEMP:-/tmp}"
result="$out/sample-results.txt"
trap 'rc=$?; echo "exit=$rc" >> "$result"; exit "$rc"' EXIT
: > "$result"
cd App
npm ci --ignore-scripts --engine-strict --no-audit --no-fund
node --check < bin/www
echo "PASS locked install and entry point" >> "$result"
npm test 2>&1 | tee "$out/tests.log"
grep -Fx -e 'PASS sign-in redirect' -e 'PASS callback and authenticated session' \
    -e 'PASS interaction required redirects to sign-in' -e 'PASS delegated Graph profile (HTTP mock)' \
    -e 'PASS logout invalidates session' "$out/tests.log" >> "$result"
test "$(sort -u "$result" | wc -l)" -eq 6
