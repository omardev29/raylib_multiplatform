#!/usr/bin/env bash
# CI's e2e job, the framework's alone: tests/e2e/, the examples PLAYED from a
# script, frame by frame, and every shot compared with its golden exactly --
# in the image the goldens were recorded in, where tools/examples_build.sh
# sets RMP_E2E_COMPARE=1. The second half of that script: it builds the e2e
# targets and plays them, as many at once as the machine has processors, the
# longest first; tools/ci/examples.sh builds and boots everything else, and
# plays none of them. For every shot that differed it leaves the expected
# picture, the actual one and the difference in build/examples-check/e2e/.
#
#   rmp ci e2e    in the build image (tools/dev_shell.sh ./rmp ci e2e)
#
# Its own job because it is the longest thing CI runs on a push: the
# platformer's script alone took 527 s of the examples job's 726 s step on the
# push of ed7e5fb, at -O0 under ASan, against a 600 s ceiling per script.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

# Debug builds of the framework, like the examples job's, instrumented by
# [dev] sanitize; one that could not be is a failure here.
export RMP_REQUIRE_SANITIZERS=1

STAGES=(
  "framework configure"
  "framework play"
)

e2e_configure() {
  ci_stage "Generate configuration"
  python3 tools/configure.py
}

# The script asserts as many scripts as e2e targets as runs, so a script that
# stopped being played cannot look like one that passed.
e2e_play() {
  ci_stage "Play every e2e script (software renderer)"
  bash tools/examples_build.sh e2e
}

ci_stages e2e "$@"
