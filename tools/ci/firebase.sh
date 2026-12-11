#!/usr/bin/env bash
# The Android build started on a device in Firebase Test Lab: GitHub's job
# alone (Omar, 2026-12-10), with gcloud as the runner has it.
#
#   rmp ci firebase check          whether this run can reach Test Lab: the
#                                  project (PROJECT) and the service account
#                                  (SA). Without them it says what is missing,
#                                  as a warning, and the output ok=false skips
#                                  the rest: a game nobody signed up to Test
#                                  Lab for is not red over it.
#   rmp ci firebase run APK_DIR    Robo on DEVICE, the debug APK in APK_DIR,
#                                  its results in RESULTS_DIR (and BUCKET when
#                                  there is one). SA_JSON is the service
#                                  account's JSON.
#   rmp ci firebase fetch BUCKET RESULTS_DIR
#                                  what Test Lab wrote there, into
#                                  testlab-results/

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci firebase check | run APK_DIR | fetch BUCKET RESULTS_DIR"
  exit 2
}

check() {
  local missing=""
  ci_stage "Check configuration"
  [ -n "${PROJECT:-}" ] || missing="$missing [deploy.firebase] project_id"
  [ -n "${SA:-}" ] || missing="$missing secrets.GCP_SA_KEY"
  if [ -n "$missing" ]; then
    ci_warning "Firebase Test Lab" "not configured; missing:$missing -- skipping. See TECHNICAL.md."
    ci_output ok false
  else
    ci_output ok true
  fi
}

run() {
  local dir=${1:-} app sa_file rc=0 bucket_arg=()
  [ -n "$dir" ] || usage
  [ -n "${PROJECT:-}" ] || ci_fail "PROJECT is not set: \`rmp ci firebase check\` says what is missing"
  [ -n "${SA_JSON:-}" ] || ci_fail "SA_JSON is not set: the service account's JSON"
  [ -n "${RESULTS_DIR:-}" ] || ci_fail "RESULTS_DIR is not set: where Test Lab writes this run's results"
  local device=${DEVICE:-model=MediumPhone.arm,version=33,locale=en,orientation=portrait}

  ci_stage "Robo test in Firebase Test Lab"
  # The DEBUG apk only. Robo crawls the UI and will happily tap an ad;
  # the debug build type in raymob/app/build.gradle shows Google's official
  # test ad units whatever ids the .toml carries, so those taps are harmless. A
  # release build here would generate invalid traffic against the game's real
  # ad units.
  app=$(find "$dir" -name '*.apk' | sed -n 1p)
  [ -n "$app" ] || ci_fail "no APK in $dir"
  case "$app" in
    *debug*) ;;
    *) ci_fail "refusing to run Test Lab on a non-debug APK ($app)" ;;
  esac
  echo "app: $app"

  # Through a file with a private umask, never an argument: arguments are in
  # the runner's process list.
  sa_file=$(umask 077 && mktemp)
  # shellcheck disable=SC2064  # the name is known now, and the trap must keep it
  trap "rm -f '$sa_file'; ci_finish \$?" EXIT
  (umask 077 && printf '%s' "$SA_JSON" > "$sa_file")
  gcloud auth activate-service-account --key-file="$sa_file"
  gcloud config set project "$PROJECT"

  # Results go to a known bucket and folder, to be pulled back as artifacts
  # instead of living only in a console nobody opens.
  ci_output results-dir "$RESULTS_DIR"
  if [ -n "${BUCKET:-}" ]; then bucket_arg=(--results-bucket="$BUCKET"); fi

  # --type robo explores the app with no test code. For a game it will not
  # discover much, but it establishes what matters here: that it starts on
  # the device without crashing.
  mkdir -p "$CI_DIR"
  gcloud firebase test android run \
    --type robo \
    --app "$app" \
    --device "$device" \
    --timeout 5m \
    --results-dir "$RESULTS_DIR" \
    ${bucket_arg[@]+"${bucket_arg[@]}"} \
    --format json > "$CI_DIR/testlab.json" || rc=$?

  echo "--- result ---"
  python3 -c "import json, sys; print(json.dumps(json.load(open(sys.argv[1])), indent=2)[:2000])" \
    "$CI_DIR/testlab.json" 2> /dev/null || cat "$CI_DIR/testlab.json"
  [ "$rc" -eq 0 ] || ci_fail "Test Lab says the app did not survive (gcloud exited $rc)"
}

fetch() {
  local bucket=${1:-} results=${2:-}
  if [ -z "$bucket" ] || [ -z "$results" ]; then usage; fi
  ci_stage "Fetch Test Lab results"
  mkdir -p testlab-results
  if ! gsutil -m cp -r "gs://$bucket/$results/*" testlab-results/; then
    ci_warning "Firebase Test Lab" "could not fetch the results from gs://$bucket/$results"
  fi
  find testlab-results -maxdepth 3 | sed -n '1,40p'
}

case "${1:-}" in
  check) check ;;
  run) shift; run "$@" ;;
  fetch) shift; fetch "$@" ;;
  *) usage ;;
esac
