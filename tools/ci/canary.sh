#!/usr/bin/env bash
# The weekly canary's own jobs, the framework's alone: what
# .github/workflows/canary.yml asks before it builds everything against the
# versions the framework is NOT pinned to, and what it reports beside them.
# The builds are the same jobs ci.yml runs (tools/ci/linux.sh, windows_native.ps1,
# apple.sh, ...), handed the floating values; the newest toolchains are
# tools/ci/future.sh and future_windows.ps1.
#
#   rmp ci canary config     the outputs every other job reads: the project, its
#                            targets and families (FAMILIES narrows them), the
#                            BSD matrix, the build image at IMAGE_TAG, the pins
#                            the canary keeps, and what it floats (XCODE,
#                            MACOS_RUNNER, WINDOWS_RUNNER, MESA) for triage
#   rmp ci canary upstream   what is newer than the pins, on the run's summary:
#                            advice for a person, never a failure

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci canary config | upstream"
  exit 2
}

config() {
  local all families
  ci_stage "What the canary builds"
  ci_output project_name "$(ci_project_name)"
  ci_output targets "$(python3 tools/configure.py --print-targets)"
  all=$(python3 tools/configure.py --print-families)
  # Narrowed, for trying the canary without paying for the whole matrix (a
  # BSD hour). Empty is everything, which is what the cron does; a family
  # that is not enabled is left out rather than asked for.
  families=$(python3 - "$all" "${FAMILIES:-}" <<'PY'
import json, sys
have = json.loads(sys.argv[1])
want = {f.strip() for f in sys.argv[2].split(",") if f.strip()}
print(json.dumps(sorted(want & set(have)) if want else have, separators=(",", ":")))
PY
)
  ci_output families "$families"
  ci_output bsd_matrix "$(python3 tools/configure.py --print-matrix bsd)"
  ci_output build_image "ghcr.io/omardev29/rmp-image-build:${IMAGE_TAG:-latest}"
  # The pins the canary keeps pinned (Ninja and XcodeGen on the Mac), from the
  # frozen block verbatim.
  ci_outputs_of --print-pins

  # What was ASKED for, so triage can still show a delta when a job dies
  # before it reports what it resolved to -- a bad Xcode fails at "Select
  # Xcode", exactly where the delta is the whole answer.
  ci_stage "What it floats"
  ci_output floating "$(python3 - <<'PY'
import json, os
print(json.dumps({
    "xcode": os.environ.get("XCODE") or "latest",
    "macos_runner": os.environ.get("MACOS_RUNNER") or "macos-latest",
    "windows_runner": os.environ.get("WINDOWS_RUNNER") or "windows-latest",
    "mesa": os.environ.get("MESA") or "latest",
}, separators=(",", ":")))
PY
)"
}

upstream() {
  local report
  ci_stage "What is newer than our pins"
  report=$(python3 .github/scripts/upstream_report.py)
  printf '%s\n' "$report"
  # The log and the summary both: the summary alone leaves the log empty,
  # which is where a person looks when the summary does not render.
  ci_summary "$report"
}

case "${1:-}" in
  config) config ;;
  upstream) upstream ;;
  *) usage ;;
esac
