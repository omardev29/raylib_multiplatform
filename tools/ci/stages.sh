# shellcheck shell=bash
# A job built of stages: what tools/ci/lint.sh, tidy.sh, examples.sh, e2e.sh,
# coverage.sh, deep.sh and docs.sh share. Sourced after lib.sh, by bash
# scripts alone -- it reads an array, which POSIX sh has not (alpine.sh and
# bsd_vm.sh do not source it).
#
# The script defines STAGES, each entry "all NAME" or "framework NAME", and a
# function PREFIX_NAME for each, in that order; then
#
#   ci_stages PREFIX "$@"
#
# runs them all, or the ones named, in the order named. A `framework` stage is
# the framework's own -- the tests of tools a game does not have, the gates
# over code a game does not write -- and a game skips it, saying so: what the
# YAML used to say with `if: needs.config.outputs.framework == 'true'`, said
# once and read from tools/rmp.py --mode. tests/rmp_test.py reads the list and
# the functions (script_stages()) to hold rmp test's stages to the CI job that
# runs them.

CI_MODE=""

ci_scope_of() {
  local entry
  for entry in "${STAGES[@]}"; do
    if [ "${entry#* }" = "$1" ]; then
      echo "${entry%% *}"
      return 0
    fi
  done
  return 1
}

ci_stages() {
  local prefix=$1 entry name scope
  shift
  # The framework, or a game. Anything but those two words stops here: a
  # stage gated on a value nobody checked is a stage that quietly never runs.
  CI_MODE=$(python3 tools/rmp.py --mode)
  case "$CI_MODE" in
    framework|game) ;;
    *) ci_fail "tools/rmp.py --mode said '$CI_MODE', not framework or game" ;;
  esac
  if [ "$#" -eq 0 ]; then
    set --
    for entry in "${STAGES[@]}"; do
      set -- "$@" "${entry#* }"
    done
  fi
  # Every name first, so a mistyped one runs nothing.
  for name in "$@"; do
    ci_scope_of "$name" > /dev/null || {
      echo "usage: rmp ci $prefix [STAGE ...]" >&2
      echo "  no stage called '$name'. These exist:" >&2
      printf '    %s\n' "${STAGES[@]#* }" >&2
      exit 2
    }
  done
  for name in "$@"; do
    scope=$(ci_scope_of "$name")
    if [ "$scope" = framework ] && [ "$CI_MODE" != framework ]; then
      echo "  skip  $name: the framework's alone"
      continue
    fi
    "${prefix}_$name"
  done
  ci_stage_end
  echo "PASS: $prefix ($CI_MODE)"
}
