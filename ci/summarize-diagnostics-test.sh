#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/job.log" <<'LOG'
src/core/core.cpp:10:2: warning: owned warning [-Wall]
third_party/libtorrent/src/net.cpp:20:3: warning: vendored warning [-Wall]
src/core/core.cpp:30:2: error: owned error [-Werror]
third_party/libtorrent/src/net.cpp:40:3: error: vendored error [-Werror]
i2p_error: this identifier is not an error
session error: this message is not a compiler error
LOG
GITHUB_STEP_SUMMARY="$tmp/summary.md" bash "$root/ci/summarize-diagnostics.sh" "summary test" "$tmp/job.log"
summary="$(cat "$tmp/summary.md")"
[[ "$(grep -c '<details>' "$tmp/summary.md")" -eq 4 ]]
[[ "$summary" == *"Project / non-libtorrent warnings — 1 occurrences"* ]]
[[ "$summary" == *"Project / non-libtorrent errors — 1 occurrences"* ]]
[[ "$summary" == *"libtorrent warnings — 1 occurrences"* ]]
[[ "$summary" == *"libtorrent errors — 1 occurrences"* ]]
[[ "$summary" != *"i2p_error"* ]]
[[ "$summary" != *"session error"* ]]
printf 'PASS CI summary separates libtorrent diagnostics, folds every group and ignores identifier false positives\n'
