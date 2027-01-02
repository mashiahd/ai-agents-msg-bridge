#!/usr/bin/env bash
# Run the tests. One line when all is green, only the failures when not. Everything else is in logs/test.log
#   ./test.sh                     every test, in parallel. Skipped when nothing changed since the last green run
#   FORCE=1 ./test.sh             every test, also when nothing changed
#   ./test.sh tests/test_x.py     only these. Any pytest option works: -k word, --lf (what failed last time)
#   ./test.sh e2e                 in a real browser. Needs requirements-e2e.txt and Chrome. GitHub always runs them
set -uo pipefail
cd "$(dirname "$0")" || exit 1

[ -f .env ] || { echo "no .env — copy .env.example and fill it"; exit 1; }
set -a; . ./.env; set +a
export ENV=dev
mkdir -p logs
log=logs/test.log green=logs/test.green

fingerprint() { # of every file that is part of the code, and of what the tests depend on outside it
  { git ls-files -co --exclude-standard -z | sort -z | xargs -0 sha256sum 2>/dev/null
    sha256sum .env; .venv/bin/python --version; echo "${TEST_NGINX:-}"; } | sha256sum
}

now=""
if [ $# -eq 0 ] && [ -z "${CI:-}" ]; then
  now=$(fingerprint)
  if [ -z "${FORCE:-}" ] && [ "$(head -1 "$green" 2>/dev/null)" = "$now" ]; then
    echo "already green, nothing changed since: $(tail -1 "$green")"
    exit 0
  fi
fi

.venv/bin/ruff check --quiet --output-format concise . > "$log" 2>&1 || { head -20 "$log"; exit 1; }
.venv/bin/pytest -n auto --dist "$([[ "${1:-}" == e2e* ]] && echo loadfile || echo worksteal)" --show-capture=no -rfE "$@" > "$log" 2>&1
code=$?
summary=$(grep -E '(passed|failed|error|no tests ran).* in [0-9.]+s' "$log" | tail -1)
if [ $code -eq 0 ]; then
  echo "$summary"
  [ -z "${GITHUB_ACTIONS:-}" ] || echo "::notice title=test::$summary"
  [ -z "$now" ] || printf '%s\n%s\n' "$now" "$summary" > "$green"
  exit 0
fi
failed=$(grep -E '^(FAILED|ERROR) ' "$log" | cut -c1-300)
if [ -n "${GITHUB_ACTIONS:-}" ]; then # readable from outside without a login
  head -9 <<< "${failed:-$(tail -5 "$log")}" | sed 's/%/%25/g; s/^/::error title=test::/'
  cat "$log"
else
  grep -E '^E  ' "$log" | cut -c1-200 | awk '!seen[$0]++' | head -30
  head -20 <<< "${failed:-$(tail -25 "$log")}"
  echo "${summary:-the tests did not run} (details: $log)"
fi
exit $code
