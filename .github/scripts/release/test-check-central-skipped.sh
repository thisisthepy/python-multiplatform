#!/usr/bin/env bash
# Tests for check-central-skipped.sh: a release bundle must not leave a publication out silently.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
CHECK="$HERE/check-central-skipped.sh"
SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT
FAILS=0; PASSES=0
ok()   { PASSES=$((PASSES+1)); echo "ok   - $1"; }
fail() { FAILS=$((FAILS+1)); echo "FAIL - $1"; }

printf 'BUILD SUCCESSFUL\n' > "$SCRATCH/clean.log"
printf 'w: CENTRAL-SKIPPED org.thisisthepy:python-multiplatform-wasm-runtime: not built here: x.zip\n' > "$SCRATCH/skipped.log"

if bash "$CHECK" "$SCRATCH/clean.log" >/dev/null 2>&1; then ok "a log with nothing skipped passes"; else fail "a log with nothing skipped passes"; fi
if bash "$CHECK" "$SCRATCH/skipped.log" >/dev/null 2>&1; then fail "a skipped publication fails"; else ok "a skipped publication fails"; fi
out="$(bash "$CHECK" "$SCRATCH/skipped.log" 2>&1)"
case "$out" in *python-multiplatform-wasm-runtime*) ok "the failure names the coordinate" ;; *) fail "the failure names the coordinate" ;; esac
if CENTRAL_ALLOW_SKIPPED=1 bash "$CHECK" "$SCRATCH/skipped.log" >/dev/null 2>&1; then ok "CENTRAL_ALLOW_SKIPPED=1 lets a local run through"; else fail "CENTRAL_ALLOW_SKIPPED=1 lets a local run through"; fi
if bash "$CHECK" "$SCRATCH/missing.log" >/dev/null 2>&1; then fail "a missing log fails"; else ok "a missing log fails"; fi

echo "$PASSES passed, $FAILS failed"
(( FAILS == 0 ))
