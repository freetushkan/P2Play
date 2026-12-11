#!/usr/bin/env bash
set -euo pipefail
title="$1"
log_file="$2"
summary="$GITHUB_STEP_SUMMARY"
tmp="$(mktemp -d)"
matches="$tmp/matches"
scoped="$tmp/scoped"
unique_file="$tmp/unique"
trap 'rm -rf "$tmp"' EXIT

normalise() {
  sed -E -e 's/^[0-9]{4}-[0-9TZ:.-]+Z //' \
    -e 's#^.*/(third_party|src|compat|android|include|libcross2d|libsmb2)/#\1/#'
}

emit_group() {
  local label="$1" pattern="$2" scope="$3"
  : > "$matches"
  : > "$scoped"
  if [[ -f "$log_file" ]]; then
    { grep -E "$pattern" "$log_file" || true; } > "$matches"
    case "$scope" in
      libtorrent)
        { grep -E 'third_party/libtorrent(/|:|[[:space:]])|libtorrent::' "$matches" || true; } > "$scoped"
        ;;
      project)
        { grep -Ev 'third_party/libtorrent(/|:|[[:space:]])|libtorrent::' "$matches" || true; } > "$scoped"
        ;;
      all)
        cp "$matches" "$scoped"
        ;;
      *)
        printf 'Unknown diagnostics scope: %s\n' "$scope" >&2
        return 2
        ;;
    esac
  fi

  local total unique
  total="$(wc -l < "$scoped" | tr -d ' ')"
  normalise < "$scoped" | sort | uniq -c | sort -nr > "$unique_file"
  unique="$(wc -l < "$unique_file" | tr -d ' ')"

  printf '<details>\n<summary>%s — %s occurrences, %s unique</summary>\n\n' \
    "$label" "$total" "$unique" >> "$summary"
  if [[ "$unique" -gt 0 ]]; then
    sed 's/^/    /' "$unique_file" >> "$summary"
    printf '\n\n' >> "$summary"
  else
    printf '_None found._\n\n' >> "$summary"
  fi
  printf '</details>\n\n' >> "$summary"
}

warning_pattern='(^|[[:space:]])warning:|##[[]warning[]]|(^|[[:space:]])DeprecationWarning:|(^|[[:space:]])WARNING:|(^|[[:space:]])CMake (Deprecation )?Warning([[:space:]]|:)|Deprecated Gradle features were used'
error_pattern='(^|[[:space:]])[^[:space:]]+:[0-9]+(:[0-9]+)?: (fatal )?error:|^([0-9]{4}-[0-9TZ:.-]+Z )?(fatal )?error:|^([0-9]{4}-[0-9TZ:.-]+Z )?(ld[.]lld|ld|clang[^: ]*|cmake|ninja): (fatal )?error:|(^|[[:space:]])CMake Error([[:space:]]|:)|##[[]error[]]|FAILURE: Build failed|What went wrong:|(^|[[:space:]])FAILED([[:space:]]|$)|Traceback [(]most recent call last[)]|RuntimeError:|TimeoutError:|AssertionError:|subcommand failed|(^|[[:space:]])ERROR:'

{
  printf '### %s: build diagnostics\n\n' "$title"
  if [[ ! -f "$log_file" ]]; then
    printf '_No captured build log (%s)._ \n\n' "$log_file"
  else
    emit_group "Project / non-libtorrent warnings" "$warning_pattern" project
    emit_group "Project / non-libtorrent errors" "$error_pattern" project
    emit_group "libtorrent warnings" "$warning_pattern" libtorrent
    emit_group "libtorrent errors" "$error_pattern" libtorrent
  fi
} >> "$summary"
