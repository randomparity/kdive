#!/bin/sh
set -eu

for attempt in 1 2 3; do
  status=0
  diagnostics=$(go list -deps ./weed 2>&1 >/dev/null) || status=$?
  if [ -n "$diagnostics" ]; then
    printf '%s\n' "$diagnostics" >&2
  fi
  if [ "$status" -eq 0 ]; then
    exit 0
  fi

  # Go can report several failures in one pass. Retry only peer stream resets.
  if [ "$attempt" -eq 3 ] || ! printf '%s\n' "$diagnostics" | awk '
    /^go: downloading / { next }
    /: (Get|read) "https:\/\/[^"]+": stream error: stream ID [0-9]+;/ &&
    /; (INTERNAL_ERROR|REFUSED_STREAM|CANCEL); received from peer$/ {
      reset = 1
      next
    }
    { terminal = 1 }
    END { exit (!reset || terminal) }
  '; then
    exit "$status"
  fi

  printf 'Go module download interrupted (attempt %s/3). Retrying.\n' "$attempt" >&2
  sleep "$((attempt * 2))"
done
