#!/usr/bin/env bash
# CI's deep job, the framework's alone: the deep test campaign's short runs,
# on every push -- what is deterministic: the same seed, the same examples,
# the same inputs on every run, so a red is the commit's and never the dice's.
#
#   rmp ci deep          in the build image (tools/dev_shell.sh ./rmp ci deep)
#   rmp ci deep fuzz     one stage of it
#
# The long runs -- fuzzing for minutes, random seeds, Mull and mutmut -- are
# .github/workflows/deep.yml's, at night and on Sundays, and what they find
# is an issue labelled nightly-finding. A game has none of these files.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

STAGES=(
  "framework configure"
  "framework campaign"
  "framework sanitize"
  "framework rapidcheck"
  "framework hypothesis"
  "framework fuzz"
)

deep_configure() {
  ci_stage "Generate configuration"
  python3 tools/configure.py
}

# The campaign's own gates (tests/campaign_test.py): every fuzz target has
# its inputs, every file of src/rmp a mutation floor, every public function a
# property or a waiver. The image has clang and hypothesis, so the resilience
# list reads the headers here and the profiles are checked: neither may skip.
deep_campaign() {
  ci_stage "The campaign's own gates"
  RMP_REQUIRE_CLANG=1 RMP_REQUIRE_HYPOTHESIS=1 \
    python3 -m unittest discover -s tests -p 'campaign_test.py' -v
}

# The same unit tests built with AddressSanitizer and UndefinedBehavior-
# Sanitizer, every report fatal. A test asserts what it can see, and UB is
# what it cannot: the LDtk reader reached its first review with a signed
# overflow, float casts past INT_MAX and a read off the end of a vector,
# every one under a passing test. The lint job's unit tests are that, with
# clang; this is the second compiler, gcc, which the script pins -- moved here
# from lint, where it was 70 s of a job near its timeout.
deep_sanitize() {
  ci_stage "Unit and layout tests under ASan and UBSan (gcc)"
  bash tools/test_locales.sh build/test-locales
  LOCPATH="$PWD/build/test-locales" RMP_REQUIRE_TEST_LOCALES=1 \
    bash tools/sanitize_check.sh
}

# A Debug build, so sanitized like every other; RMP_REQUIRE_SANITIZERS fails
# a configure that could not instrument it. The build's output is kept:
# ninja prints a compiler's error on stdout, and with it sent to /dev/null a
# property file that does not compile is a red stage that says nothing at
# all. RapidCheck at the fixed seed of tests/property/main.cpp.
deep_rapidcheck() {
  ci_stage "Properties (RapidCheck, at its fixed seed)"
  export RMP_REQUIRE_SANITIZERS=1
  cmake --preset debug -DBUILD_TESTS=ON -DRMP_WERROR=ON > /dev/null
  cmake --build --preset debug --target property_test
  ./build/debug/property_test
}

# The image has hypothesis, so a module that skips here is a failure.
deep_hypothesis() {
  ci_stage "Properties (Hypothesis, derandomized)"
  RMP_REQUIRE_HYPOTHESIS=1 python3 -m unittest discover -s tests -p '*_property_test.py' -v
}

# Every committed fuzz input, replayed under libFuzzer, ASan and UBSan.
# libFuzzer is required: the image's clang has compiler-rt, and a replay
# through replay_main.cpp here would be a smaller check passing for this one.
deep_fuzz() {
  ci_stage "Every committed fuzz input, replayed"
  export RMP_REQUIRE_LIBFUZZER=1
  bash tools/fuzz.sh build
  bash tools/fuzz.sh replay
}

ci_stages deep "$@"
