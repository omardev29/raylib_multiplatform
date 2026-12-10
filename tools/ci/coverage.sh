#!/usr/bin/env bash
# CI's coverage job, the framework's alone: src/rmp's line coverage against
# tools/coverage_floor.txt, and the public functions no test calls against
# tools/untested_api.txt -- both only in the pinned image, where they were
# measured (tools/coverage_check.sh says the rest). A release waits for it.
#
#   rmp ci coverage    in the build image (tools/dev_shell.sh ./rmp ci coverage)
#
# What it leaves for the run's artifacts: build/coverage/ -- the annotated
# sources (html/index.html), the numbers, and this run's list of public
# functions no test calls -- and its summary on the run's page.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

STAGES=(
  "framework report"
  "framework floors"
)

# The report's every FAIL, on fixtures: below a floor, over it, a file
# missing, a marker without a reason or without its pair, a new uncalled
# function and a listed one that is called now. The image has clang and
# llvm-cxxfilt, so a test that needs them may not skip here.
coverage_report() {
  ci_stage "The coverage report fails what it is for"
  RMP_REQUIRE_CLANG=1 python3 -m unittest discover -s tests -p 'coverage_report_test.py' -v
}

# The summary goes to the run's page whether the floors held or not: a red
# run is the one whose numbers somebody reads.
coverage_floors() {
  ci_stage "Coverage of src/rmp, against its floors"
  local status=0
  bash tools/coverage_check.sh || status=$?
  if [ -f build/coverage/summary.md ]; then
    ci_summary "$(cat build/coverage/summary.md)"
  fi
  [ "$status" -eq 0 ] \
    || ci_fail "tools/coverage_check.sh failed with status $status: the lines above name the file or the function"
}

ci_stages coverage "$@"
