#!/usr/bin/env bash
# Run pyright per member of the CI check matrix, the way CI does.
#
# There is no root pyright config, so a `pyright` run from the repo root falls
# back to its defaults (standard mode, reportMissingImports=error) and reports
# hundreds of false positives. Each member carries its own `[tool.pyright]`; it
# only binds when pyright runs from that member's directory. This script scopes
# the venv to each member (`uv sync --locked --package <name> <extras>`) then
# runs `uv run --no-sync pyright` from its directory — the exact per-member
# recipe the ci.yml `check` matrix uses.
#
# The members and their extras are read from the member table of
# .github/workflows/ci.yml (the `read -r -d '' TABLE` heredoc, its
# `dir|package|sync_extra` columns), the one list of the members CI type-checks.
#
# Members run independently (CI runs them as a fail-fast:false matrix), so this
# sweeps every member and reports all failures at the end rather than stopping
# on the first.
set -euo pipefail

cd "$(dirname "$0")/.."

# dir|package|sync_extra of each row of the ci.yml member table, whose columns are
# name|dir|package|import_path|sync_extra|...
MEMBERS=$(awk '
  /read -r -d .. TABLE <<.EOF./ { inside = 1; next }
  inside && /^[[:space:]]*EOF[[:space:]]*$/ { inside = 0; next }
  inside {
    sub(/^[[:space:]]+/, "")
    if ($0 == "") next
    split($0, column, "|")
    print column[2] "|" column[3] "|" column[5]
  }
' .github/workflows/ci.yml)
if [ -z "$MEMBERS" ]; then
  echo "no member table found in .github/workflows/ci.yml" >&2
  exit 1
fi

failed=()
while IFS='|' read -r dir package sync_extra; do
  [ -n "$dir" ] || continue
  echo "==> pyright $package ($dir)"
  # shellcheck disable=SC2086  # sync_extra is a deliberate multi-flag string.
  uv sync --locked --package "$package" $sync_extra
  if ( cd "$dir" && uv run --no-sync pyright ); then
    echo "    ok: $package"
  else
    echo "    FAIL: $package"
    failed+=("$package")
  fi
done <<<"$MEMBERS"

if [ ${#failed[@]} -gt 0 ]; then
  echo
  echo "pyright failed for ${#failed[@]} member(s): ${failed[*]}"
  exit 1
fi

echo
echo "pyright clean across all members"
