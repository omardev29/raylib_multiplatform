#!/usr/bin/env bash
# CI's config job: what every other job of the run agrees on, read once from
# rmp.toml and thirdparty/FROZEN_VERSIONS.md, so that no workflow has to learn
# to parse TOML. Each value is an output (ci_output: GitHub's step output, and
# build/ci/outputs.env everywhere).
#
#   rmp ci config    anywhere with Python: nothing it runs builds
#
# What the run is comes from the service, through the environment, never
# interpolated into a script:
#   RMP_CI_REF_TYPE   "tag" on a tag's run (GitHub's github.ref_type)
#   RMP_CI_FULL       "true" when the full lane was asked for
#   RMP_CI_ONLY       the targets and groups a dispatch narrowed the run to: a
#                     free-text box on a web page, read as one argument
#   PINNED_IMAGE      the build image, by digest
#   RMP_CI_IMAGE      one a dispatch hands instead: the image repository's
#                     verify workflow, testing a new one
#   PINNED_RISCV64_IMAGE  the riscv64 build image, by digest

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

# Every line of a configure.py answer, as outputs: key=value, the value
# whatever follows the first "=".
outputs_of() {
  local line
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    ci_output "${line%%=*}" "${line#*=}"
  done < <(python3 tools/configure.py "$@")
}

ci_stage "The images"
[ -n "${PINNED_IMAGE:-}" ] || ci_fail "PINNED_IMAGE is not set: the workflow names the build image"
ci_output build_image "${RMP_CI_IMAGE:-$PINNED_IMAGE}"
ci_output riscv64_image "${PINNED_RISCV64_IMAGE:-}"

ci_stage "The lane"
# Asking for targets means you want those targets built, so it implies the
# full lane for them -- otherwise `-f targets=drm` would resolve to drm and
# then be filtered out again by every `inputs.full` gate. That is the debug
# lane too: a red fast lane re-checked with
# `-f targets=linux-x64-glibc,windows-x64,macos`.
if [ "${RMP_CI_REF_TYPE:-}" = "tag" ] || [ "${RMP_CI_FULL:-}" = "true" ] \
    || [ -n "${RMP_CI_ONLY:-}" ]; then
  ci_output full true
else
  ci_output full false
fi
ci_output version "${GITHUB_REF_NAME:-${CI_COMMIT_REF_NAME:-}}"

ci_stage "The framework, or a game"
# Anything but those two words stops the run here: a job gated on a value
# nobody checked is a job that quietly never runs.
MODE=$(python3 tools/rmp.py --mode)
case "$MODE" in
  framework) ci_output framework true ;;
  game) ci_output framework false ;;
  *) ci_fail "tools/rmp.py --mode said '$MODE', not framework or game" ;;
esac
echo "mode: $MODE"

# A game's tag is a release, and a release under a placeholder id is one
# nobody can take back: Google Play keeps an application id forever, and
# `rmp new` writes com.example.* ids. `rmp deploy` refuses them before it
# tags; this refuses a tag pushed by hand. The framework's own demo keeps
# com.example.raytest on purpose: no store ever gets it, and every game
# starts from it.
if [ "${RMP_CI_REF_TYPE:-}" = "tag" ] && [ "$MODE" = game ]; then
  python3 tools/configure.py --check --strict-release
fi

ci_stage "What this run builds"
# --only narrows; it can never add. It takes one name or several, separated
# by commas, and configure.py rejects a name that is not a target or a group,
# one given twice, an empty one, and one whose targets are all switched off
# in the .toml, so a workflow input cannot build something the project has
# turned off -- nor ask for a platform and quietly not build it.
# ${NARROW:+"$NARROW"} and not a bare $NARROW: the flag is either one argument
# or NO argument, and an unquoted empty variable is the only spelling of "no
# argument" a shell has -- which is also SC2086. The :+ form says the same
# thing without the warning: nothing at all when unset, exactly one quoted
# word when set.
NARROW=""
if [ -n "${RMP_CI_ONLY:-}" ]; then NARROW="--only=${RMP_CI_ONLY}"; fi
ci_output project_name "$(python3 tools/configure.py --print-name)"
ci_output targets "$(python3 tools/configure.py --print-targets ${NARROW:+"$NARROW"})"
ci_output families "$(python3 tools/configure.py --print-families ${NARROW:+"$NARROW"})"
ci_output bsd_matrix "$(python3 tools/configure.py --print-matrix bsd ${NARROW:+"$NARROW"})"
outputs_of --print-deploy
# on_push=... and riscv64=...; only the second is read downstream.
outputs_of --print-ci
# The pins the Apple and Windows jobs build with. They live in
# thirdparty/FROZEN_VERSIONS.md and are read ONCE, here, so that `_apple.yml`
# and `_windows.yml` carry no version of their own -- a default in a callee is
# a second source of truth that nothing compares against the first one.
outputs_of --print-pins
python3 tools/configure.py --print-targets ${NARROW:+"$NARROW"} | sed 's/^/targets: /'
