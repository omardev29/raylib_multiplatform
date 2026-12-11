# shellcheck shell=bash
# What a CI job asks of the service it runs on, said once for each service:
# GitHub Actions, GitLab CI, and none -- a developer's machine, where
# `rmp ci <job>` runs the same job the same way.
#
# Sourced by every tools/ci/*.sh, after `set -euo pipefail`. It runs nothing
# on its own. bash 3.2, like everything under tools/ (macOS).
#
#   ci_stage NAME      the log's next part: a group on GitHub, a section on
#                      GitLab, a heading here. A failure names the part it was in.
#   ci_fail MESSAGE    "FAIL: MESSAGE", and the job ends with 1.
#   ci_warning T MSG   a warning a person sees on the run's page, not only in a log.
#   ci_summary LINE    a line of the run's summary: GitHub's step summary, and
#                      build/ci/summary.md everywhere (GitLab keeps it as an artifact).
#   ci_output K V      a value a later job reads: $GITHUB_OUTPUT, or the
#                      dotenv file GitLab reads (build/ci/outputs.env).
#   ci_outputs_of ARGS each key=value line of `configure.py ARGS`, an output.
#   ci_is_tag          true on a tag's run, on whichever service.
#   ci_boot_check OUT  the markers every boot of the game is held to.

CI_DIR=${RMP_CI_DIR:-build/ci}

ci_provider() {
  if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
    echo github
  elif [ "${GITLAB_CI:-}" = "true" ]; then
    echo gitlab
  else
    echo local
  fi
}

CI_STAGE=""
CI_SECTION=""

ci_stage_end() {
  if [ -z "$CI_STAGE" ]; then return 0; fi
  case "$(ci_provider)" in
    github) echo "::endgroup::" ;;
    gitlab) printf '\033[0Ksection_end:%s:%s\r\033[0K\n' "$(date +%s)" "$CI_SECTION" ;;
    *) ;;
  esac
}

ci_stage() {
  ci_stage_end
  CI_STAGE=$1
  case "$(ci_provider)" in
    github) echo "::group::$1" ;;
    gitlab)
      CI_SECTION=$(printf '%s' "$1" | tr -c 'A-Za-z0-9_' '_' | cut -c1-60)
      printf '\033[0Ksection_start:%s:%s[collapsed=true]\r\033[0K%s\n' \
        "$(date +%s)" "$CI_SECTION" "$1" ;;
    *) printf '\n=== %s\n' "$1" ;;
  esac
}

# A failure is said twice: where it happened, inside the stage's folded part
# of the log, and after it, outside, where a person opening a red job lands.
CI_FAILURE=""

ci_fail() {
  CI_FAILURE="$*"
  # In a $( ) its stdout is what the caller keeps, not what a person reads.
  if [ "${BASH_SUBSHELL:-0}" -gt 0 ]; then
    echo "FAIL: $*" >&2
  else
    echo "FAIL: $*"
  fi
  exit 1
}

ci_finish() {
  local code=$1
  if [ "$code" -eq 0 ]; then
    ci_stage_end
    return 0
  fi
  local where=${CI_STAGE:-the job}
  ci_stage_end
  local message=${CI_FAILURE:-a command failed with status $code}
  echo "FAIL in \"$where\": $message"
  case "$(ci_provider)" in
    github) echo "::error title=$where::$message" ;;
    *) ;;
  esac
  return 0
}

ci_trap() {
  trap 'ci_finish $?' EXIT
}

ci_summary() {
  mkdir -p "$CI_DIR"
  printf '%s\n' "$*" >> "$CI_DIR/summary.md"
  if [ "$(ci_provider)" = github ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    printf '%s\n' "$*" >> "$GITHUB_STEP_SUMMARY"
  fi
}

ci_warning() {
  local title=$1
  shift
  case "$(ci_provider)" in
    github) echo "::warning title=$title::$*" ;;
    *) echo "WARNING: $title: $*" ;;
  esac
  ci_summary "### $title"
  ci_summary "$*"
}

ci_output() {
  mkdir -p "$CI_DIR"
  printf '%s=%s\n' "$1" "$2" >> "$CI_DIR/outputs.env"
  if [ "$(ci_provider)" = github ] && [ -n "${GITHUB_OUTPUT:-}" ]; then
    printf '%s=%s\n' "$1" "$2" >> "$GITHUB_OUTPUT"
  fi
  echo "  $1=$2"
}

# Every line of a configure.py answer, as outputs: key=value, the value
# whatever follows the first "=".
ci_outputs_of() {
  local line
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    ci_output "${line%%=*}" "${line#*=}"
  done < <(python3 tools/configure.py "$@")
}

# Whether this run is a tag's: GitHub's ref type, GitLab's tag, or
# RMP_CI_REF_TYPE=tag where a person runs the job as a tag's run would.
ci_is_tag() {
  [ "${GITHUB_REF_TYPE:-}" = tag ] || [ -n "${CI_COMMIT_TAG:-}" ] \
    || [ "${RMP_CI_REF_TYPE:-}" = tag ]
}

# The game's own name, which names its binary: [project] name.
ci_project_name() {
  python3 tools/configure.py --print-name
}

# What every boot is held to, read off what the game printed: it opened its
# window and loaded every asset, drew a frame that was not blank (unless
# "no-render": a boot that only proves it starts), ran its frames to the end,
# and -- in a game on the framework, which has src/rmp/ -- reported no
# mistake of the game's (RMP_REPORT_ONCE), as `rmp test`'s smoke step
# requires. A game in plain C counts none. SRC_RMP is asked by the caller
# when it has changed folder.
ci_boot_check() {
  local out=$1 render=${2:-render}
  grep -q "RAY_TEST_BOOT_OK assets_failed=0 " "$out" \
    || ci_fail "it did not boot, or an asset failed to load (no RAY_TEST_BOOT_OK assets_failed=0)"
  if [ "$render" = render ]; then
    grep -q "RAY_TEST_RENDER_OK" "$out" || ci_fail "it drew nothing (no RAY_TEST_RENDER_OK: a blank frame?)"
  fi
  grep -q "RAY_TEST_DONE_FRAMES" "$out" || ci_fail "it died before the end (no RAY_TEST_DONE_FRAMES)"
  if [ -d "${SRC_RMP:-src/rmp}" ] && ! grep -q 'RAY_TEST_REPORTS=0$' "$out"; then
    grep -E 'WARNING|RAY_TEST_REPORTS' "$out" || true
    ci_fail "the framework reported a mistake in the game (the WARNING lines above), or printed no RAY_TEST_REPORTS line"
  fi
}
