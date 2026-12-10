#!/usr/bin/env bash
# CI's lint job: every stage of `rmp test` that has no job of its own, the
# framework's gates, and what a game's CI checks of the game. In the build
# image -- tools/dev_shell.sh ./rmp ci lint, here -- which has every tool a
# stage asks for, and the X server the UI render test opens its window on.
#
#   rmp ci lint             every stage, in order
#   rmp ci lint STAGE ...   those stages alone, in the order given
#                           (rmp_new.sh runs game_tests in a game this way)
#
# A stage is a function lint_<name>, and STAGES says which run and where:
# `all` in the framework and in every game made from it, `framework` in the
# framework alone -- the tests of tools a game does not have, and the gates
# over code a game does not write. tests/rmp_test.py reads both, the list and
# each function, to hold every stage of `rmp test` to the step here that
# runs it (StagesAgreeWithLintTest).

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

STAGES=(
  "all manifest"
  "all actionlint"
  "framework workflows"
  "all configure"
  "framework clang_tooling"
  "all versions"
  "framework configure_tests"
  "all text_tables"
  "framework text_tool_tests"
  "framework ink_to_yarn_tests"
  "all yarn_scripts"
  "framework yarn_tool_tests"
  "framework rmp_tests"
  "framework api_change_tests"
  "framework binary_check_tests"
  "framework gates_red"
  "all size_budget"
  "framework size_check_tests"
  "framework seam"
  "framework headers"
  "framework header_cost"
  "framework ownership"
  "framework pointers"
  "framework portable"
  "framework shell_patterns"
  "framework naming"
  "framework style"
  "framework repo"
  "all licences"
  "framework unit_tests"
  "framework ui_layout"
  "framework ui_render"
  "all game_tests"
  "all render"
  "framework format"
  "framework cppcheck"
)

unit() {
  python3 -m unittest discover -s tests -p "$1" -v
}

lint_manifest() {
  # Which toolchain this was, first. Only in the image: everywhere else the
  # stages below say what they lack.
  if [ -f /etc/rmp-image-build.json ]; then
    ci_stage "Build image manifest"
    cat /etc/rmp-image-build.json
  fi
}

lint_actionlint() {
  ci_stage "actionlint, and shellcheck over the scripts the jobs run"
  # actionlint runs shellcheck over every `run:` block IF shellcheck is on
  # PATH, and SAYS NOTHING when it is not -- so the day the image loses it,
  # this keeps printing PASS having checked half of what it used to. That is
  # the RAY_TEST_BOOT_OK failure mode again: a gate that cannot fail. Assert
  # the dependency instead of hoping for it.
  command -v shellcheck > /dev/null || ci_fail "shellcheck is not on PATH, so actionlint would
       silently skip every shell check in every run: block. It ships in the
       build image; if this fired, the image drifted."
  shellcheck --version | sed -n '2p'
  # No file arguments: actionlint finds .github/workflows itself. An explicit
  # glob breaks the moment an extension stops being used -- `*.yaml` matched
  # nothing once build.yaml was split up, and the shell passed the literal
  # pattern straight through as a filename.
  actionlint -color
  echo "PASS: actionlint clean (with shellcheck)"
  # And the scripts the jobs run, which actionlint does not open.
  shellcheck -x tools/ci/*.sh
  echo "PASS: shellcheck clean over tools/ci/"
}

# What actionlint cannot see: it reads one file at a time, so a reusable
# workflow asking for a permission its caller does not grant sails past
# it — and GitHub answers that with a startup_failure, a run with zero
# jobs and no logs to read.
lint_workflows() {
  ci_stage "The workflows agree with each other"
  bash tools/workflow_check.sh
}

# No dependency step: the image has raylib's X11/GL/Wayland headers, ninja,
# and the pinned clang tooling. That step existed because this job used to
# run on a bare runner and `cmake --preset debug` died on GLFW's
# find_package(X11).
lint_configure() {
  ci_stage "Generate configuration"
  python3 tools/configure.py
}

# clang-format and clang-tidy come from the image, at the version
# FROZEN_VERSIONS.md declares — versions_check.sh below is what makes the
# two agree, and it fails if the image drifts from the pin. A different
# patch version of clang-format reformats files that were already correct,
# which would fail this job for a reason unrelated to the change.
lint_clang_tooling() {
  ci_stage "The clang tooling the image carries"
  clang-format --version
  clang-tidy --version | sed -n '1,2p'
}

lint_versions() {
  ci_stage "Pinned versions agree"
  bash tools/versions_check.sh
}

# configure.py decides what gets built at all, and its versionCode
# arithmetic has a consequence that cannot be taken back: Google Play
# refuses an upload whose code is not higher than the last one, forever.
# Everything else in tests/ checks the code that runs after this script.
lint_configure_tests() {
  ci_stage "tools/configure.py"
  local -x RMP_REQUIRE_CLANG_TIDY=1 RMP_REQUIRE_CPPCHECK=1
  unit 'configure_test.py'
}

# The game's translation tables against [lang] languages: a text a
# shipped language lacks, a lost placeholder, a plural with the wrong
# number of forms. Nothing to hold when the game has no tables.
lint_text_tables() {
  ci_stage "The translation tables"
  python3 tools/text_tool.py check
}

# rmp text's scanner and checker, each mistake planted and seen.
lint_text_tool_tests() {
  ci_stage "rmp text, scanner and checker"
  unit 'text_tool_test.py'
}

# tools/ink_to_yarn.py: an Ink story converted, and what is not, said.
lint_ink_to_yarn_tests() {
  ci_stage "Ink to Yarn"
  unit 'ink_to_yarn_test.py'
}

# Every .yarn of resources/ compiled by the framework's own compiler,
# against the types of the functions the C++ registers; a function a
# script calls that nothing registers fails it.
lint_yarn_scripts() {
  ci_stage "The Yarn scripts"
  cmake --preset debug > /dev/null
  cmake --build --preset debug --target rmp_yarnc
  python3 tools/yarn_tool.py check --yarnc build/debug/rmp_yarnc
}

# rmp yarn's checker and the .ysls.json it writes, each mistake planted.
lint_yarn_tool_tests() {
  ci_stage "rmp yarn, checker and editor file"
  unit 'yarn_tool_test.py'
}

# `rmp` itself: every command's page, the push and deploy refusals
# against a real git, the launchers under every shell the image has.
lint_rmp_tests() {
  ci_stage "rmp itself"
  unit 'rmp_test.py'
}

# tools/api_change.py, the `api` job's judge, against scratch
# repositories and a stand-in gh -- and that job's own step, played on
# a merge commit as GitHub checks a pull request out.
lint_api_change_tests() {
  ci_stage "The API-change gate"
  unit 'api_change_test.py'
}

# tools/binary_check.py judges what the Windows and macOS jobs ship, on
# runners where nothing else would notice a DLL the player lacks or a
# macOS the player does not have. Its readers are tested here against
# binaries built byte by byte, the shapes that were shipped broken among
# them, so the gate is seen red before it is trusted green.
lint_binary_check_tests() {
  ci_stage "The binary readers"
  unit 'binary_check_test.py'
}

# Every tools/*_check.sh seen red: each copied with what it reads into a
# scratch tree, a mistake of its kind planted there, and the check made
# to say FAIL and name it -- and green on the tree as it is.
# tests/gates_red_test.py lists every gate; a new one fails there until
# it is planted.
lint_gates_red() {
  ci_stage "Every gate seen red"
  unit 'gates_red_test.py'
}

# tools/size_budget.txt, on every push: well-formed, a line for every
# binary an enabled target ships, the packed column exactly where [upx]
# packs. Every release job holds its binary to its line; this notices a
# missing line before the full matrix does. A game has no budget until
# it commits one, and this says so instead of failing.
lint_size_budget() {
  ci_stage "Every shipped binary has a size budget"
  python3 tools/size_check.py --check-file
}

# The reader behind those steps, against files made here: a byte over
# the budget, a stale line, a missing one, a malformed one, a CI log.
lint_size_check_tests() {
  ci_stage "The size budget's reader"
  unit 'size_check_test.py'
}

# Time, input and randomness enter through a seam so that headless tests
# can replace them. One stray GetFrameTime() in the wrong file is enough
# to make a test flaky, and a flaky test teaches everyone to ignore red.
# Two grep rules over src/rmp/: nothing reads the clock, input or
# randomness on its own, and no shadowed raylib type is written without
# `::`. The second one exists because it cost a link error on exactly one
# of the seventeen targets.
lint_seam() {
  ci_stage "The seam holds"
  bash tools/seam_check.sh
}

# Two promises in one compile, per public header: it works when included
# ALONE, and it reaches the .toml values. The second is what lets the user
# never type #include <rmp/config.h> — and it is the kind of promise that
# breaks silently, because a new header that forgets it just hands
# somebody an undefined macro in a file that looks like every other file.
lint_headers() {
  ci_stage "Every public header stands alone"
  bash tools/header_check.sh
}

# What each public header costs to include, in preprocessed lines against
# the budget written inside this same image. <memory> was allowed into
# the headers on purpose and measured; a header that quietly starts
# pulling <functional> or <regex> into every game is what this catches.
lint_header_cost() {
  ci_stage "No public header grew past its budget"
  bash tools/header_cost_check.sh
}

# No owning raw pointer under include/rmp/ or src/rmp/: new, delete,
# malloc and free are allowed in exactly one file, src/rmp/assets/loader_hook.cpp,
# which speaks raylib's C loader contract. And no raylib Load*/Unload* outside the six
# files that own what it makes, in the framework and the examples: a
# LoadTexture goes inside the rmp::Texture that frees it. Both lists only
# shrink.
lint_ownership() {
  ci_stage "The framework owns nothing by hand"
  bash tools/ownership_check.sh
}

# No raw pointer and no C string in a declaration a game can name: clang
# reads every public header's AST, and a `T *` or a `const char *` in a
# public return, parameter, field or alias fails with its file and line.
# detail and private ones are listed in tools/pointer_ratchet.txt with
# their reasons, and that list only shrinks. The image has clang, so a
# skip here would be a green that read nothing: RMP_REQUIRE_CLANG.
lint_pointers() {
  ci_stage "The public API holds no raw pointer"
  local -x RMP_REQUIRE_CLANG=1
  python3 tools/pointer_check.py
  unit 'pointer_check_test.py'
}

# The Linux jobs have GNU everything, so they are exactly the wrong place
# to notice that a script only works with GNU everything. `mapfile` was in
# the tree and would have died on every Mac — bash 4 against macOS's 3.2 —
# and nothing here would have said so. The macOS job runs `rmp test
# config` under /bin/bash 3.2 now, but that stage reaches only the
# scripts it calls; this reads all of them.
lint_portable() {
  ci_stage "The scripts run off GNU too"
  bash tools/portable_check.sh
}

# `A && B || C` is not if/then/else: when A succeeds and B fails, C runs
# as well. shellcheck's SC2015 only sees a couple of degenerate shapes,
# and every occurrence this repository has shipped was of a shape it says
# nothing about -- it was written, fixed, and then written again in seven
# more places. actionlint above does not catch it; this does.
lint_shell_patterns() {
  ci_stage "No \`A && B || C\`"
  bash tools/shell_pattern_check.sh
}

# clang-tidy checks the names it parsed, and it parses one branch of
# every #if: web, iOS, Android and Windows code is invisible to it. It
# cannot see `foo_.x` (a use, not a declaration), nor a constant called
# PI, which is raylib's macro, nor `#if APP_X` after APP_X was renamed --
# not an error but 0. This reads every branch as text.
lint_naming() {
  ci_stage "Names follow the convention"
  bash tools/naming_check.sh
}

# The style guide's rules that clang-tidy cannot see, over every #if
# branch as text: no C cast (one sat in the Android branch of an example,
# where no Linux lint run reaches), no NULL, no TODO, nothing newer than
# NetBSD's GCC 10.5 in what a game compiles, no user-defined literal, and
# `++i` where the old value is not read.
lint_style() {
  ci_stage "Style holds where clang-tidy cannot see"
  bash tools/style_check.sh
}

# A `git add -A` once committed 78 files of a CMake build directory, and
# they went unnoticed for sessions because .gitignore listed `build/` and
# the directory was called `build-memory/`. Ignore rules do not apply to
# what git already tracks, so the index is what has to be checked.
lint_repo() {
  ci_stage "The repository tracks sources, not build output"
  bash tools/repo_check.sh
}

# Every vendored component, down to what raylib bundles, has a licence we
# can ship under, its notice is where THIRD_PARTY_LICENSES.md says it is,
# and every copy we altered is marked -- the zlib licence requires that
# and the README used to say the opposite. Copyleft and unknown fail.
lint_licences() {
  ci_stage "Every licence is known and every alteration marked"
  python3 tools/license_db.py --check
}

# doctest. No window, no GPU, milliseconds.
#
# Twice: once in declaration order, once shuffled with a fixed seed. A
# suite whose answer depends on the order it runs in is hiding state that
# leaks between cases, and this caught one -- a raycast that broke
# distance ties by object pointer, so the winner depended on where malloc
# had put things, which depended on what had run before it.
#
# Under ASan and UBSan, like every Debug build of the framework, and
# RMP_REQUIRE_SANITIZERS makes a configure that could not instrument it
# fail instead of warning: a gate that quietly stopped instrumenting is
# a gate that passes by not looking.
lint_unit_tests() {
  ci_stage "Unit tests"
  local -x RMP_REQUIRE_SANITIZERS=1
  # RMP_WERROR: a warning in the framework or its tests is an error here, as
  # it is in `rmp test unit`.
  cmake --preset debug -DBUILD_TESTS=ON -DRMP_WERROR=ON > /dev/null
  cmake --build --preset debug --target unit_test
  # The locale tests and the audio device tests skip where they cannot run --
  # on a laptop that is honest, here it would be a gate that passes by not
  # looking. Both are required in this job: the locales are built from
  # tests/fixtures/locale/, and the device is miniaudio's null backend, which
  # the image has.
  bash tools/test_locales.sh build/test-locales
  local -x LOCPATH="$PWD/build/test-locales"
  local -x RMP_REQUIRE_TEST_LOCALES=1
  local -x RMP_REQUIRE_AUDIO_DEVICE=1
  ./build/debug/unit_test
  ./build/debug/unit_test --order-by=rand --rand-seed=1337 --test-suite-exclude="audio: device"
}

# The gcc build of these tests under ASan and UBSan is the deep job's:
# it was 70 of this job's 636 seconds.
# The headless UI layout assertions: four resolutions, no window, no GPU,
# and the thing phases 1-4 of the UI architecture are gated on. It was
# only ever CONFIGURED in CI (clang-tidy's preset turns BUILD_UI_TESTS on
# so the file gets a real compile_commands.json entry) and never built or
# run -- so for four phases it ran on developer machines only.
# StagesAgreeWithLintTest in tests/rmp_test.py is what stops a stage of
# `rmp test` existing in one place and not the other.
lint_ui_layout() {
  ci_stage "UI layout tests (headless)"
  local -x RMP_REQUIRE_SANITIZERS=1
  cmake --preset debug -DBUILD_UI_TESTS=ON > /dev/null
  cmake --build --preset debug --target ui_layout_test
  ./build/debug/ui_layout_test
}

# The one UI test with a GPU: overlay()'s blur is a shader, which
# raylib's software renderer cannot run, so this opens a hidden window
# on Mesa's llvmpipe under xvfb-run and reads the pixels back -- the
# libraries LeakSanitizer reads at exit, as in the examples job's smoke.
lint_ui_render() {
  ci_stage "UI render tests (GL, xvfb)"
  local -x RMP_REQUIRE_SANITIZERS=1
  cmake --preset debug -DBUILD_UI_TESTS=ON > /dev/null
  cmake --build --preset debug --target ui_render_test
  xvfb-run -a ./build/debug/ui_render_test
}

# A game's own tests: tests/game/, built with its src/ into game_test and
# run with no window -- `rmp test unit` in a game. `rmp new` writes one,
# for the main menu; a game that deletes the folder has none, and this
# says so instead of failing. The framework always has it: it is the copy
# every game starts from, run here against the demo game in src/.
lint_game_tests() {
  ci_stage "The game's own tests (tests/game/)"
  if ! compgen -G 'tests/game/*.cpp' > /dev/null; then
    if [ "$(python3 tools/rmp.py --mode)" = framework ]; then
      ci_fail "tests/game/ has no test, and every game is made from it"
    fi
    echo "  skip  no tests/game/*.cpp: this game has no tests of its own"
    return 0
  fi
  cmake --preset debug -DBUILD_TESTS=ON > /dev/null
  cmake --build --preset debug --target game_test
  ./build/debug/game_test
}

# raylib's SOFTWARE renderer: no GPU, no window, no display server, and
# therefore the same pixels on every operating system — there is no
# driver in between to differ. That is what turns the frame hash from a
# note into an assertion: the other render gates only prove that
# SOMETHING was drawn, this one proves the same thing was drawn.
#
# It needs none of the X11 packages installed above, which is the point.
#
# WHY IT LIVES IN THE LINT JOB, which is a fair thing to ask: this job is
# in the FAST LANE, so the golden hash is checked on every push instead of
# only on the twenty-minute matrix. A pixel-identity gate that runs twice
# a week is not a gate. The oddity was that it was the ONLY place software
# rendering was used at all — the five BSDs and macOS now run it too, in
# their own jobs, which is where it earns the most: those targets used to
# prove only that they compile.
#
# Through tools/render_check.sh, which is the SAME script the five BSD
# jobs, the macOS job and `rmp test render` run. This step used to be a
# second copy of the assertion, and the copy was weaker: it checked
# RENDER_OK and the hash but not RAY_TEST_BOOT_OK and not
# RAY_TEST_DONE_FRAMES, so a process that died on its way out passed here
# and failed on FreeBSD. One assertion, one place.
#
# A Debug build, so the framework's is instrumented, and a LeakSanitizer
# report at exit fails it. In a game it is whatever [dev] sanitize says,
# [] unless the game asked: RMP_REQUIRE_SANITIZERS requires what the
# .toml lists, and nothing more.
lint_render() {
  ci_stage "Render (software, no GPU)"
  local -x RMP_REQUIRE_SANITIZERS=1
  sh tools/render_check.sh Ninja "" "$(python3 tools/configure.py --print-name)"
}

# Formatting first: it is instant, and an unformatted file makes every
# other diff in the pull request unreadable.
lint_format() {
  ci_stage "Everything we own is formatted"
  local failed=0 f
  while IFS= read -r f; do
    if ! clang-format "$f" | diff -q "$f" - > /dev/null; then
      echo "  unformatted  $f"
      failed=1
    fi
  done < <(find include src tests examples \( -name '*.h' -o -name '*.cpp' -o -name '*.c' \) \
             | grep -v generated | sort)
  [ "$failed" -eq 0 ] || ci_fail "run \`rmp fmt\` and commit the result."
  echo "PASS: clang-format clean"
}

# The second static analyser: cppcheck reads src/rmp with its own value
# flow, not clang's, and found what clang-tidy had let through -- a
# struct nothing used, an unsigned count tested for `<= 0`. Zero
# findings; what is not a bug is suppressed inline with its reason, and
# a suppression that matches nothing fails too. It ships in the image,
# so a missing cppcheck here is a failure, not a skip.
lint_cppcheck() {
  ci_stage "cppcheck"
  local -x RMP_REQUIRE_CPPCHECK=1
  bash tools/cppcheck_check.sh
}

# ---------------------------------------------------------------------------

# The framework, or a game. Anything but those two words stops here: a stage
# gated on a value nobody checked is a stage that quietly never runs.
MODE=$(python3 tools/rmp.py --mode)
case "$MODE" in
  framework|game) ;;
  *) ci_fail "tools/rmp.py --mode said '$MODE', not framework or game" ;;
esac

scope_of() {
  local entry
  for entry in "${STAGES[@]}"; do
    if [ "${entry#* }" = "$1" ]; then
      echo "${entry%% *}"
      return 0
    fi
  done
  return 1
}

run_stage() {
  local scope
  scope=$(scope_of "$1") || {
    echo "usage: rmp ci lint [STAGE ...]" >&2
    echo "  no stage called '$1'. These exist:" >&2
    printf '    %s\n' "${STAGES[@]#* }" >&2
    exit 2
  }
  if [ "$scope" = framework ] && [ "$MODE" != framework ]; then
    echo "  skip  $1: the framework's alone"
    return 0
  fi
  "lint_$1"
}

if [ "$#" -eq 0 ]; then
  for entry in "${STAGES[@]}"; do
    run_stage "${entry#* }"
  done
else
  for name in "$@"; do
    run_stage "$name"
  done
fi
ci_stage_end
echo "PASS: lint ($MODE)"
