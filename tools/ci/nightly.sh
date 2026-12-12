#!/usr/bin/env bash
# The deep campaign's long runs, the framework's alone: what
# .github/workflows/deep.yml runs every night (fuzzing, random seeds) and
# every Sunday (mutation), and what `rmp ci deep` -- the short runs of every
# push -- cannot afford. In the build image, like the rest of the campaign:
#
#   rmp ci nightly plan                 what tonight runs: the mode (nightly
#                                       or weekly), the seconds a fuzz target
#                                       runs, the fuzz targets and the mutation
#                                       modules, as outputs. MODE, SECONDS_IN,
#                                       ONLY and SCHEDULE (the cron that
#                                       started the run) say what was asked.
#   rmp ci nightly fuzz TARGET SECONDS  libFuzzer on one target, at a random seed
#   rmp ci nightly properties SHARD SHARDS
#                                       RapidCheck at a random seed, on one
#                                       shard of the properties
#   rmp ci nightly hypothesis           Hypothesis at its nightly profile
#   rmp ci nightly mutation MODULE      Mull and mutmut on one module
#   rmp ci nightly valgrind             the unit tests and every example's
#                                       boot under valgrind's memcheck:
#                                       [dev] sanitize = ["valgrind"] for the
#                                       run, rmp.toml put back however it ends
#   rmp ci nightly tsan                 the unit tests and every example's
#                                       boot under ThreadSanitizer: [dev]
#                                       sanitize = ["thread", "undefined"] for
#                                       the run, under setarch -R
#   rmp ci nightly report [DIR]         one issue per signature found
#
# A run that finds something writes it down for the report
# (tools/finding.py record: build/findings/) and fails, saying so: what to
# keep of it is the workflow's.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

# The cron of the weekly run, as .github/workflows/deep.yml schedules it.
WEEKLY_CRON='30 4 * * 0'

usage() {
  echo "usage: rmp ci nightly plan | fuzz TARGET SECONDS | properties SHARD SHARDS | hypothesis | mutation MODULE | valgrind | tsan | report [DIR]"
  exit 2
}

seed() {
  od -An -N4 -tu4 /dev/urandom | tr -d ' '
}

plan() {
  ci_stage "What tonight runs"
  local mode=${MODE:-} seconds=${SECONDS_IN:-600} only=${ONLY:-} targets modules
  if [ "${SCHEDULE:-}" = "$WEEKLY_CRON" ]; then mode=weekly; fi
  mode=${mode:-nightly}
  case "$mode" in nightly | weekly) ;; *) ci_fail "mode '$mode': nightly or weekly" ;; esac
  case "$seconds" in '' | *[!0-9]*) ci_fail "seconds '$seconds': a whole number" ;; esac
  targets=$(bash tools/fuzz.sh targets)
  modules=$(bash tools/mutation.sh modules | cut -d' ' -f2)
  if [ -n "$only" ]; then
    targets=$(grep -x -- "$only" <<< "$targets" || true)
    modules=$(grep -x -- "$only" <<< "$modules" || true)
    [ -n "$targets$modules" ] || ci_fail "'$only' is no fuzz target and no mutation module"
  fi
  ci_output mode "$mode"
  ci_output seconds "$seconds"
  ci_output targets "$(json_list "$targets")"
  ci_output modules "$(json_list "$modules")"
}

# Words, one a line, as a JSON list: what a matrix reads.
json_list() {
  python3 -c 'import json, sys; print(json.dumps(sys.argv[1].split(), separators=(",", ":")))' "$1"
}

fuzz() {
  local target=${1:-} seconds=${2:-} status=0 crash
  if [ -z "$target" ] || [ -z "$seconds" ]; then usage; fi
  ci_stage "Build"
  python3 tools/configure.py > /dev/null
  RMP_REQUIRE_LIBFUZZER=1 bash tools/fuzz.sh build

  ci_stage "Fuzz"
  RMP_FUZZ_SEED=$(seed)
  export RMP_FUZZ_SEED
  echo "seed $RMP_FUZZ_SEED"
  mkdir -p build/fuzz
  bash tools/fuzz.sh run "$target" "$seconds" > build/fuzz/run.log 2>&1 || status=$?
  # libFuzzer's progress lines are most of the log, and say nothing.
  sed -E '/^#[0-9]+ +(NEW|REDUCE|pulse)/d' build/fuzz/run.log | tail -n 40

  # What it found that is new to the corpus, kept however the run ended.
  ci_stage "Merge what it found"
  if [ -d "build/fuzz/new/$target" ]; then bash tools/fuzz.sh merge "$target"; fi

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what it found"
    crash=$(ls "build/fuzz/crashes/$target" 2> /dev/null || true)
    crash=${crash%%$'\n'*}
    python3 tools/finding.py record fuzz "$target" build/fuzz/run.log \
      --repro "bash tools/fuzz.sh build && bash tools/fuzz.sh replay $target <the input from the run's fuzz-$target artifact: ${crash##*/}>"
    ci_fail "fuzz_$target found something (status $status): build/fuzz/run.log"
  fi
}

properties() {
  local shard=${1:-} shards=${2:-} total per first last rc_seed status=0 repro
  case "$shard$shards" in '' | *[!0-9]*) usage ;; esac
  ci_stage "Build the properties"
  python3 tools/configure.py > /dev/null
  RMP_REQUIRE_SANITIZERS=1 cmake --preset debug -DBUILD_TESTS=ON > /dev/null
  cmake --build --preset debug --target property_test

  ci_stage "RapidCheck, at a random seed"
  total=$(./build/debug/property_test --count \
    | sed -nE 's/.*passing the current filters: ([0-9]+).*/\1/p')
  case "$total" in '' | *[!0-9]* | 0) ci_fail "property_test --count said [$total]" ;; esac
  per=$(((total + shards - 1) / shards))
  first=$(((shard - 1) * per + 1))
  last=$((shard * per))
  rc_seed=$(seed)
  echo "shard $shard of $shards: test cases $first to $last of $total"
  echo "RC_PARAMS=\"seed=$rc_seed max_success=5000\" ./build/debug/property_test --first=$first --last=$last"
  mkdir -p build/findings
  RC_PARAMS="seed=$rc_seed max_success=5000" ./build/debug/property_test \
    --first="$first" --last="$last" > build/findings/rapidcheck.log 2>&1 || status=$?
  tail -n 60 build/findings/rapidcheck.log

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what RapidCheck found"
    repro=$(grep -o 'RC_PARAMS="reproduce=[^"]*"' build/findings/rapidcheck.log || true)
    repro=${repro%%$'\n'*}
    python3 tools/finding.py record property "rapidcheck-$shard" build/findings/rapidcheck.log \
      --repro "cmake --build --preset debug --target property_test && ${repro:-RC_PARAMS=<the seed above>} ./build/debug/property_test"
    ci_fail "a property failed (status $status): build/findings/rapidcheck.log"
  fi
}

hypothesis() {
  local status=0
  ci_stage "Hypothesis, at its nightly profile"
  python3 tools/configure.py > /dev/null
  mkdir -p build/findings
  RMP_REQUIRE_HYPOTHESIS=1 RMP_HYPOTHESIS_PROFILE=nightly \
    python3 -m unittest discover -s tests -p '*_property_test.py' -v \
    > build/findings/hypothesis.log 2>&1 || status=$?
  tail -n 60 build/findings/hypothesis.log

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what Hypothesis found"
    python3 tools/finding.py record hypothesis hypothesis build/findings/hypothesis.log \
      --repro "python3 -m unittest discover -s tests -p '*_property_test.py' -v, with the @reproduce_failure line the log prints"
    ci_fail "a property failed (status $status): build/findings/hypothesis.log"
  fi
}

mutation() {
  local module=${1:-} status=0
  [ -n "$module" ] || usage
  ci_stage "Mutate"
  python3 tools/configure.py > /dev/null
  mkdir -p build/mutation
  bash tools/mutation.sh run "$module" > build/mutation/run.log 2>&1 || status=$?
  tail -n 40 build/mutation/run.log

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what it found"
    python3 tools/finding.py record mutation "$module" build/mutation/run.log \
      --repro "bash tools/mutation.sh run $module"
    ci_fail "$module fell below its floor, or a mutant nobody listed survived (status $status): build/mutation/run.log"
  fi
}

# The framework's .toml lists address and undefined, and valgrind shares no
# process with ASan (both replace malloc): for this run alone it lists
# valgrind, and the file goes back however the run ends.
TOML_KEPT=build/ci/rmp.toml.kept

put_back_toml() {
  if [ -f "$TOML_KEPT" ]; then
    cp "$TOML_KEPT" rmp.toml
    rm -f "$TOML_KEPT"
  fi
}

# [dev] sanitize = $1 for the run, read back through configure.py, and the
# file put back however the run ends.
sanitize_for_the_run() {
  local wanted=$1
  mkdir -p build/ci build/findings
  cp rmp.toml "$TOML_KEPT"
  trap 'code=$?; put_back_toml; ci_finish "$code"' EXIT
  WANTED=$wanted python3 - <<'PY'
from pathlib import Path
import os
import re
p = Path("rmp.toml")
text, n = re.subn(r'(?m)^sanitize = \[[^\]]*\]', f'sanitize = {os.environ["WANTED"]}',
                  p.read_text(), count=1)
if n != 1:
    raise SystemExit("rmp.toml has no [dev] sanitize line to change")
p.write_text(text)
PY
  python3 tools/configure.py > /dev/null
  local said
  said=$(python3 tools/configure.py --print-sanitize | tr '\n' ' ')
  [ "$said" = "$(python3 -c 'import json, sys; print(" ".join(json.loads(sys.argv[1])) + " ")' "$wanted")" ] \
    || ci_fail "rmp.toml does not say sanitize = $wanted (configure.py read: $said)"
  export RMP_REQUIRE_SANITIZERS=1
}

valgrind_run() {
  local status=0
  command -v valgrind > /dev/null || ci_fail "no valgrind here: the build image carries it"
  sanitize_for_the_run '["valgrind"]'

  ci_stage "The unit tests under memcheck"
  xvfb-run -a ./rmp test unit > build/findings/valgrind.log 2>&1 || status=$?
  tail -n 40 build/findings/valgrind.log
  if [ "$status" -eq 0 ]; then
    ci_stage "Every example's boot under memcheck"
    bash tools/examples_build.sh boot >> build/findings/valgrind.log 2>&1 || status=$?
    tail -n 60 build/findings/valgrind.log
  fi

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what memcheck found"
    python3 tools/finding.py record valgrind memcheck build/findings/valgrind.log \
      --repro "set [dev] sanitize = [\"valgrind\"] in rmp.toml, then: ./rmp test unit; bash tools/examples_build.sh boot"
    ci_fail "memcheck found a leak or a bad read or write (status $status): build/findings/valgrind.log"
  fi
}

# ThreadSanitizer (Omar, 2026-12-12): the races between the game's thread and
# the audio thread miniaudio runs our callbacks on, every night. The image's
# clang 18 maps TSan's shadow where a kernel with more than 28 bits of mmap
# randomness -- GitHub's runners -- puts libraries, and dies with "unexpected
# memory mapping"; so the run is under setarch -R, ASLR off for it alone, and a
# container must let personality() through (deep.yml's job asks seccomp for
# it). A race in a system library TSan cannot see is suppressed by its name in
# cmake/tsan_suppressions.txt, with the run that showed it; never one of ours.
tsan_run() {
  local status=0 arch
  arch=$(uname -m)
  setarch "$arch" -R true 2> /dev/null \
    || ci_fail "setarch -R is refused here: a container needs --security-opt seccomp=unconfined to turn ASLR off, which ThreadSanitizer needs on this kernel"
  sanitize_for_the_run '["thread", "undefined"]'
  export TSAN_OPTIONS="second_deadlock_stack=1${TSAN_OPTIONS:+:$TSAN_OPTIONS}"

  ci_stage "The unit tests under ThreadSanitizer"
  setarch "$arch" -R xvfb-run -a ./rmp test unit > build/findings/tsan.log 2>&1 || status=$?
  tail -n 40 build/findings/tsan.log
  if [ "$status" -eq 0 ]; then
    ci_stage "Every example's boot under ThreadSanitizer"
    setarch "$arch" -R bash tools/examples_build.sh boot >> build/findings/tsan.log 2>&1 || status=$?
    tail -n 60 build/findings/tsan.log
  fi

  if [ "$status" -ne 0 ]; then
    ci_stage "Record what ThreadSanitizer found"
    python3 tools/finding.py record tsan thread build/findings/tsan.log \
      --repro "set [dev] sanitize = [\"thread\", \"undefined\"] in rmp.toml, then: setarch \$(uname -m) -R ./rmp test unit; setarch \$(uname -m) -R bash tools/examples_build.sh boot"
    ci_fail "ThreadSanitizer found a race (status $status): build/findings/tsan.log"
  fi
}

report() {
  local dir=${1:-build/findings}
  ci_stage "One issue per signature"
  mkdir -p "$dir"
  python3 tools/finding.py report "$dir"
}

case "${1:-}" in
  plan) plan ;;
  fuzz) shift; fuzz "$@" ;;
  properties) shift; properties "$@" ;;
  hypothesis) hypothesis ;;
  mutation) shift; mutation "$@" ;;
  valgrind) valgrind_run ;;
  tsan) tsan_run ;;
  report) shift; report "$@" ;;
  *) usage ;;
esac
