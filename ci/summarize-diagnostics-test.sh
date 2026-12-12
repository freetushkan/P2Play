#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

cat > "$tmp/job.log" <<'LOG'
src/core/core.cpp:10:2: warning: owned warning [-Wall]
third_party/libtorrent/src/net.cpp:20:3: warning: vendored warning [-Wall]
third_party/libtorrent/include/libtorrent/alert_types.hpp:585:24: warning: padding size of 'libtorrent::tracker_warning_alert' with 7 bytes [-Wpadded]
warning: continuation text without a source location
  585 | warning: source-code excerpt, not a diagnostic
src/core/core.cpp:30:2: error: owned error [-Werror]
third_party/libtorrent/src/net.cpp:40:3: error: vendored error [-Werror]
clang++: error: libtorrent::mock compilation failure
i2p_error: this identifier is not an error
session error: this message is not a compiler error
LOG

GITHUB_STEP_SUMMARY="$tmp/summary.md" bash "$root/ci/summarize-diagnostics.sh" "summary test" "$tmp/job.log"
summary="$(cat "$tmp/summary.md")"
[[ "$(grep -c '<details>' "$tmp/summary.md")" -eq 4 ]]
[[ "$(grep -c '</details>' "$tmp/summary.md")" -eq 4 ]]
[[ "$summary" == *"General warnings — 1 occurrences"* ]]
[[ "$summary" == *"General errors — 2 occurrences"* ]]
[[ "$summary" == *"libtorrent warnings — 2 occurrences"* ]]
[[ "$summary" == *"libtorrent errors — 1 occurrences"* ]]
[[ "$summary" != *"continuation text"* ]]
[[ "$summary" != *"source-code excerpt"* ]]
[[ "$summary" != *"i2p_error"* ]]
[[ "$summary" != *"session error"* ]]

: > "$tmp/empty.log"
GITHUB_STEP_SUMMARY="$tmp/empty-summary.md" bash "$root/ci/summarize-diagnostics.sh" "empty test" "$tmp/empty.log"
empty_details="$(grep -c '<details>' "$tmp/empty-summary.md" || true)"
[[ "$empty_details" -eq 0 ]]

printf 'PASS diagnostics use path-based libtorrent grouping, omit continuation noise and hide empty groups\n'
