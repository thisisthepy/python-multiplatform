#!/usr/bin/env bash
# Fails when the Gradle log of publishAllToCentralStaging shows a publication left out of the bundle
# (CENTRAL-SKIPPED, gradle/central-publishing.gradle.kts). A release must carry every coordinate the
# Gradle plugin points consumers at; the wasm runtime was once left out without failing (#377).
#   .github/scripts/release/check-central-skipped.sh <central-gradle.log>
# CENTRAL_ALLOW_SKIPPED=1 reports the list and passes, for a local bundle without the wasm build.
set -euo pipefail
log="${1:?usage: check-central-skipped.sh <central-gradle.log>}"
[[ -f "$log" ]] || { echo "error: no Gradle log at $log" >&2; exit 1; }
skipped="$(grep -h "CENTRAL-SKIPPED" "$log" || true)"
echo "== left out of the bundle (not built on this machine)"
if [[ -z "$skipped" ]]; then echo "(none)"; exit 0; fi
echo "$skipped"
if [[ "${CENTRAL_ALLOW_SKIPPED:-}" == "1" ]]; then
    echo "warning: CENTRAL_ALLOW_SKIPPED=1, the bundle is incomplete" >&2
    exit 0
fi
echo "error: the bundle leaves the publications above out; build them first (the wasm runtime: -PwasmPythonDir), or set CENTRAL_ALLOW_SKIPPED=1 for a local bundle" >&2
exit 1
