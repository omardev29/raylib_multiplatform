#!/usr/bin/env bash
# CI's examples job, the framework's alone. examples/ is documentation with
# code in it, and documentation rots quietly. It already has, twice: the
# header unification removed the `inlining` macro and one example kept using
# it for weeks; and then this job ran `g++ -fsyntax-only` for months over six
# games of which four did not work -- a ball that never moved, a formation
# that never marched. A file that parses is not a game that plays. So every
# example is BUILT and BOOTED here, under raylib's software renderer, with the
# same boot and render gate the game passes, and a screenshot of each one is
# kept to be looked at (build/examples-check/screenshots/).
#
#   rmp ci examples    in the build image (tools/dev_shell.sh ./rmp ci examples)
#
# The e2e scripts are tools/ci/e2e.sh's, a job beside this one: the two halves
# of tools/examples_build.sh, which `rmp test examples` runs one after the
# other.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

# Every build in this job is a Debug build of the framework, instrumented by
# [dev] sanitize; one that could not be is a failure here, not a warning in a
# log.
export RMP_REQUIRE_SANITIZERS=1

STAGES=(
  "framework configure"
  "framework boot"
  "framework smoke"
)

# The examples include <rmp/app.h>, which pulls in the generated rmp/config.h.
examples_configure() {
  ci_stage "Generate configuration"
  python3 tools/configure.py
}

# Shape, build, boot, play: the script asserts the count of examples it found
# against the count it built and the count it ran, so a glob that stops
# matching cannot look like a folder where everything passes. Then the
# platformer played to the end by its bot, and rmp::input read both ways a
# game is written. `boot`: everything but the e2e scripts, which the e2e job
# builds and plays.
examples_boot() {
  ci_stage "Build, boot and play every example (software renderer)"
  bash tools/examples_build.sh boot
}

# The game on a real window system: GLFW over X11 on Xvfb, Mesa's llvmpipe for
# GL -- the libraries LeakSanitizer would report if they kept memory at exit,
# which is where a suppression in cmake/sanitizer_hooks.c would have to be
# proven. Every other boot in CI is raylib's software renderer, which links
# none of them.
examples_smoke() {
  ci_stage "Smoke on X11 and Mesa (xvfb)"
  xvfb-run -a ./rmp test smoke
}

ci_stages examples "$@"
