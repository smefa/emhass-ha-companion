#!/usr/bin/env bash
# Run the same checks as .github/workflows (Tests + Validate) locally.
# Usage: scripts/ci-local.sh [--skip-hassfest]
# Needs: a Python env with requirements-dev.txt, node, and docker (hassfest).
set -u
cd "$(dirname "$0")/.."

PY="${PYTHON:-python}"
[ -x .venv/bin/python ] && PY=.venv/bin/python
[ -x /home/t3/projects/emhass-companion/.venv/bin/python ] && [ ! -x .venv/bin/python ] && PY=/home/t3/projects/emhass-companion/.venv/bin/python

fail=0
run() {
  local name=$1
  shift
  echo "==> $name"
  if "$@"; then echo "    ok"; else echo "    FAILED: $name"; fail=1; fi
}

run "ruff check" "$PY" -m ruff check
run "ruff format" "$PY" -m ruff format --check
run "pytest" "$PY" -m pytest -q -p no:cacheprovider
run "issue-triage (node)" node --test .github/scripts/issue-triage.test.cjs

if [ "${1:-}" != "--skip-hassfest" ]; then
  if command -v docker >/dev/null 2>&1; then
    # Same image the home-assistant/actions/hassfest action uses.
    run "hassfest" docker run --rm -v "$PWD:/github/workspace" ghcr.io/home-assistant/hassfest:latest
  else
    echo "==> hassfest skipped (docker not found)"
  fi
fi
echo "HACS validation only runs on GitHub (hacs/action); not covered here."

[ "$fail" = 0 ] && echo "ALL OK" || echo "SOME CHECKS FAILED"
exit "$fail"
