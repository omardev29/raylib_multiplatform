#!/usr/bin/env bash
# CI's tidy job, the framework's alone: clang-tidy over src/, tests/ and
# examples/ -- examples with their own .clang-tidy: the framework's names and
# every bug-finding check, without the modernize/readability ones -- held to
# tools/lint_debt.txt: a warning it does not owe fails, and so does a count
# that grew or one above what is left. The same script as `rmp lint`, with
# --experimental-custom-checks inside it. It needs a compile database, so the
# project is CONFIGURED (the `lint` preset, build/lint) but never built, and a
# file with no compile command fails rather than letting clang-tidy guess its
# flags.
#
#   rmp ci tidy    in the build image (tools/dev_shell.sh ./rmp ci tidy)
#
# Its own job, not a stage of lint: it was 6m57s of that job's 14m30s on the
# push of ed7e5fb, and nothing in it waits for anything else there. One
# clang-tidy per file, as many at once as the machine has processors, the
# costliest first, and one verdict over all of them: a header two files
# include is one warning, not two.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

STAGES=(
  "framework configure"
  "framework clang_tidy"
)

# The lint preset includes the generated rmp/config.h and cmake files.
tidy_configure() {
  ci_stage "Generate configuration"
  python3 tools/configure.py
  clang-tidy --version | sed -n '1,2p'
}

tidy_clang_tidy() {
  ci_stage "clang-tidy"
  bash tools/lint.sh
}

ci_stages tidy "$@"
