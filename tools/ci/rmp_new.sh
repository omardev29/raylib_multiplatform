#!/usr/bin/env bash
# CI's rmp_new job, the framework's alone: every game starts as `rmp new`, and
# what it copies is a list in tools/rmp.py. A file a game needs and the list
# leaves out is a game that does not build -- and the framework never notices,
# because the framework has the file. So a game is made from this commit,
# here, and has to pass what its own CI runs: actionlint, the workflows
# agreeing with each other, and its `rmp test` -- the configuration, a frame
# drawn in software, a boot.
#
#   rmp ci rmp_new    in the build image (tools/dev_shell.sh ./rmp ci rmp_new),
#                     from the framework's checkout, which `rmp new` copies
#
# The game is made in $GAME, which must not exist yet; without it, in a new
# folder under the system's temporary one. A game gets no copy of this script
# (FRAMEWORK_ONLY in tools/rmp.py): it has no `rmp new` to check.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

FRAMEWORK=$PWD
[ "$(python3 tools/rmp.py --mode)" = framework ] \
  || ci_fail "rmp ci rmp_new checks what the framework's rmp new makes; this is a game"
SCRATCH=$(mktemp -d)
GAME=${GAME:-$SCRATCH/ci_game}

# ---------------------------------------------------------------------------
ci_stage "rmp new"
./rmp new "$GAME"
cd "$GAME"
[ "$(python3 tools/rmp.py --mode)" = game ] || ci_fail "the game says it is the framework"
# The framework's own things stay behind. tests/rmp_test.py checks the whole
# tree; these are the ones that would change what the game's CI does.
for f in tests/configure_test.py examples CLAUDE.md .claude .clang-tidy \
         LICENSE tools/naming_check.sh .github/workflows/canary.yml \
         tests/deep.cmake tests/fuzz tests/property tests/mutation \
         thirdparty/rapidcheck .github/workflows/deep.yml tools/fuzz.sh \
         tools/mutation.sh tools/ci/rmp_new.sh; do
  if [ -e "$f" ]; then ci_fail "$f reached the game"; fi
done
case "$(git ls-files -s thirdparty/raylib-ios)" in
  "160000 "*) echo "  ok    raylib-iOS is a submodule, pinned" ;;
  *) ci_fail "thirdparty/raylib-ios is not a gitlink in the game" ;;
esac
case "$(git ls-files -s rmp)" in
  "100755 "*) echo "  ok    rmp is executable in the game's index" ;;
  *) ci_fail "rmp is not executable in the game's index" ;;
esac

# ---------------------------------------------------------------------------
ci_stage "The game's workflows lint clean"
actionlint -color
bash "$FRAMEWORK/tools/workflow_check.sh" "$GAME"
echo "PASS: the game's workflows"

# ---------------------------------------------------------------------------
ci_stage "rmp test, in the game"
./rmp test config
# The presets a game gets all configure in it -- `lint` asks for the tests and
# examples a game does not have, and stopped at "No SOURCES given to target"
# until the targets were guarded.
cmake --preset lint > /dev/null
# And none of the framework's deep tests: CMakeLists.txt includes
# tests/deep.cmake OPTIONAL, and a game has no such file. The list is read
# whole first, never piped: under pipefail, a `grep -q` that stops at the
# first match leaves ninja writing into a closed pipe, and once the list
# outgrows the pipe's 64 KB (the framework's is 63 KB) its 141 turns a match
# into "not there" -- and a ninja that failed would have read as "not there"
# too. `rmp: phony` is the proof the list is the game's build and not an
# empty one.
targets=$(ninja -C build/lint -t targets all)
case "$targets" in
  *"rmp: phony"*) ;;
  *) ci_fail "ninja listed no rmp target in build/lint: the check below would see nothing" ;;
esac
if grep -E '^(fuzz_|property_test|rapidcheck)' <<< "$targets" > /dev/null; then
  ci_fail "the game's build has the framework's deep test targets"
fi
# A game has no golden frame: the boot, the pixels and a clean exit.
OUT=$(./rmp test render 2>&1) || { printf '%s\n' "$OUT"; ci_fail "rmp test render, in the game"; }
printf '%s\n' "$OUT"
printf '%s\n' "$OUT" | grep -q "no golden hash" \
  || ci_fail "the game compared a golden frame it should not have"
xvfb-run -a -s "-screen 0 1280x720x24" ./rmp test smoke

# ---------------------------------------------------------------------------
# The game's own tests, both ways. The one rmp new writes builds with the
# game's src/ and passes -- under `rmp test unit` and under the stage of the
# game's own CI that runs it, the game's copy of tools/ci/lint.sh. With
# tests/game/ deleted both have nothing to run and say so, and the lint preset
# still configures.
ci_stage "The game's own tests, with tests/game/ and without"
RAN='^\[doctest\] test cases: *[1-9][0-9]* \| *[1-9][0-9]* passed \| *0 failed'
OUT=$(./rmp test unit 2>&1) || { printf '%s\n' "$OUT"; ci_fail "rmp test unit, in the game"; }
printf '%s\n' "$OUT" | grep -Eq "$RAN" || {
  printf '%s\n' "$OUT"; ci_fail "rmp test unit ran no test of the game"; }
OUT=$(bash tools/ci/lint.sh game_tests 2>&1) || {
  printf '%s\n' "$OUT"; ci_fail "the game's CI failed its own tests"; }
printf '%s\n' "$OUT" | grep -Eq "$RAN" || {
  printf '%s\n' "$OUT"; ci_fail "the game's CI ran no test of the game"; }
echo "  ok    tests/game/ runs, under rmp test unit and in the game's CI"
mv tests/game "$SCRATCH/ci_game_tests"
OUT=$(./rmp test unit 2>&1) || { printf '%s\n' "$OUT"; ci_fail "rmp test unit, with no tests/game/"; }
printf '%s\n' "$OUT" | grep -q 'skip  nothing matches tests/game/' || {
  printf '%s\n' "$OUT"; ci_fail "rmp test unit did not say there was nothing"; }
OUT=$(bash tools/ci/lint.sh game_tests 2>&1) || {
  printf '%s\n' "$OUT"; ci_fail "the game's CI failed with no tests/game/"; }
printf '%s\n' "$OUT" | grep -q 'skip  no tests/game' || {
  printf '%s\n' "$OUT"; ci_fail "the game's CI did not say there was nothing"; }
cmake --preset lint > /dev/null
mv "$SCRATCH/ci_game_tests" tests/game
echo "PASS: a game's tests run when it has them, and nothing asks when it has none"

# ---------------------------------------------------------------------------
# The way out of the framework, followed as documented: the recipe at the top
# of examples/plain_c/src/main.c, read out of that file and run in a copy of
# the game, then the game's own render check -- built, booted, its asset
# found, a frame drawn, a clean exit. The recipe once stopped CMake at "No
# SOURCES given to target: rmp", and nothing ran it.
ci_stage "A game in plain C, made the way examples/plain_c says"
EXAMPLE="$FRAMEWORK/examples/plain_c/src/main.c"
RECIPE=$(sed -n 's|^//     \(rm src/main\.cpp .*\)$|\1|p' "$EXAMPLE")
[ -n "$RECIPE" ] || ci_fail "no recipe at the top of $EXAMPLE"
cp -r "$GAME" "$SCRATCH/ci_game_c"
(
  cd "$SCRATCH/ci_game_c"
  echo "  $RECIPE"
  sh -c "$RECIPE"
  cp "$EXAMPLE" src/
  # The recipe takes tests/game/ with the scenes it tests.
  [ ! -e tests/game ] || ci_fail "the recipe left tests/game/ behind"
  OUT=$(./rmp test render 2>&1) || { printf '%s\n' "$OUT"; ci_fail "rmp test render, in plain C"; }
  printf '%s\n' "$OUT" | tail -5
  # And its release: the example's main() moves into the executable's folder
  # itself, and only when resources/ is there -- so it starts from another
  # folder and from the project folder alike.
  sh tools/shipped_check.sh Ninja "" "$(python3 tools/configure.py --print-name)"
)

# ---------------------------------------------------------------------------
# [ci] on_push writes the push and pull_request triggers of a game's ci.yml
# and the rules of its .gitlab-ci.yml, and nothing else in either. Turned off
# in the game made above: its configure.py rewrites both blocks (outside CI --
# inside, every run only compares), each file is the framework's outside the
# markers, the workflows still lint and --check passes. Then the red, on every
# commit: each of the framework's files put back under that .toml is refused,
# at the line of the .toml that says so.
ci_stage "[ci] on_push = false, in the game"
sed 's/^on_push = true$/on_push = false/' rmp.toml > rmp.toml.new
mv rmp.toml.new rmp.toml
grep -qx 'on_push = false' rmp.toml \
  || ci_fail "the game's .toml has no 'on_push = true' line to turn off"
env -u GITHUB_ACTIONS -u GITLAB_CI python3 tools/configure.py > /dev/null
CHANGED=$(git diff --name-only | tr '\n' ' ')
if [ "$CHANGED" != ".github/workflows/ci.yml .gitlab-ci.yml rmp.toml " ]; then
  ci_fail "on_push = false changed [$CHANGED], not the .toml, ci.yml and .gitlab-ci.yml alone"
fi
BLOCK='/# BEGIN generated by tools\/configure.py from \[ci\] on_push/,/# END generated from \[ci\] on_push/d'
for f in .github/workflows/ci.yml .gitlab-ci.yml; do
  if ! diff <(sed "$BLOCK" "$FRAMEWORK/$f") <(sed "$BLOCK" "$f"); then
    ci_fail "the game's $f differs from the framework's outside the generated block"
  fi
done
if grep -qE '^  pull_request:|^    branches:' .github/workflows/ci.yml; then
  ci_fail "on_push = false left a branch or pull_request trigger in ci.yml"
fi
if grep -qE 'merge_request_event|CI_COMMIT_BRANCH' .gitlab-ci.yml; then
  ci_fail "on_push = false left a branch or merge request rule in .gitlab-ci.yml"
fi
actionlint -color
bash "$FRAMEWORK/tools/workflow_check.sh" "$GAME"
python3 tools/configure.py --check
for f in .github/workflows/ci.yml .gitlab-ci.yml; do
  cp "$FRAMEWORK/$f" "$f"
  if OUT=$(python3 tools/configure.py --check 2>&1); then
    ci_fail "--check passed a $f whose triggers the .toml does not ask for"
  fi
  printf '%s\n' "$OUT" | grep -q 'rmp.toml:[0-9]*: on_push = false' || {
    printf '%s\n' "$OUT"; ci_fail "the refusal of $f does not point at [ci] on_push"; }
  echo "  ok    a $f the .toml does not ask for is refused at its line"
  # Written again from the .toml, so the next file is the only one wrong.
  env -u GITHUB_ACTIONS -u GITLAB_CI python3 tools/configure.py > /dev/null
done
git checkout -- rmp.toml .github/workflows/ci.yml .gitlab-ci.yml
echo "PASS: [ci] on_push writes the triggers, and nothing else"

ci_stage_end
echo "PASS: a game made from this commit passes its own CI (in $GAME)"
