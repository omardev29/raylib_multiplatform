#!/usr/bin/env bash
# A channel of the game on itch.io, pushed with butler.
#
#   rmp ci itch check
#       Is this run to publish there? It needs ITCH_USER and ITCH_GAME ([deploy.itch]
#       user and game, or the service's variables of those names) and
#       BUTLER_API_KEY (a secret: https://itch.io/user/settings/api-keys).
#       With any missing it says so in a warning and the output ok=false: a
#       copy of the framework must not go red for a service nobody signed up to.
#   rmp ci itch push CHANNEL KIND DIST
#       Push what DIST holds -- the channel's artifact, downloaded -- as CHANNEL,
#       at VERSION (the tag). KIND says how it is laid out:
#         zip   a release archive, unpacked so butler stores files: differential
#               uploads, and a folder for the player rather than a zip in a zip
#         web   the web zip, unpacked, with index.html at its root: itch's HTML5
#               embed loads it from an uploaded folder, and a .zip pushed as it
#               is is a download nobody can play in the browser
#         raw   the files as they are (the APK)
#
# butler comes from the build image, pinned and sha256-checked when the image
# was built: it used to be downloaded in this job with no checksum, from a host
# that is not GitHub, in the step that publishes a release.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci itch check | push CHANNEL KIND DIST"
  exit 2
}

check() {
  local missing=""
  ci_stage "Is itch.io configured?"
  [ -n "${ITCH_USER:-}" ] || missing="$missing [deploy.itch] user"
  [ -n "${ITCH_GAME:-}" ] || missing="$missing [deploy.itch] game"
  [ -n "${BUTLER_API_KEY:-}" ] || missing="$missing secrets.BUTLER_API_KEY"
  if [ -n "$missing" ]; then
    ci_warning "itch.io" "itch.io not configured; missing:$missing -- skipping upload. See TECHNICAL.md."
    ci_output ok false
  else
    ci_output ok true
  fi
}

push() {
  local channel=${1:-} kind=${2:-} dist=${3:-} name payload
  if [ -z "$channel" ] || [ -z "$dist" ]; then usage; fi
  case "$kind" in zip | web | raw) ;; *) ci_fail "KIND is zip, web or raw, not [$kind]" ;; esac
  if [ -z "${ITCH_USER:-}" ] || [ -z "${ITCH_GAME:-}" ] || [ -z "${BUTLER_API_KEY:-}" ]; then
    ci_fail "ITCH_USER, ITCH_GAME and BUTLER_API_KEY are not all set: \`rmp ci itch check\` says which"
  fi
  [ -n "${VERSION:-}" ] || ci_fail "VERSION is not set: the version itch shows, the tag"
  name=$(ci_project_name)

  ci_stage "The butler the image carries"
  butler -V

  ci_stage "Prepare payload ($kind)"
  [ -n "$(ls -A "$dist" 2> /dev/null)" ] || ci_fail "the artifact came back empty: nothing in $dist"
  payload="$CI_DIR/itch-payload"
  rm -rf "$payload"
  mkdir -p "$payload"
  case "$kind" in
    web)
      unzip -q "$dist"/*.zip -d "$payload"
      if [ ! -f "$payload/index.html" ]; then
        [ -f "$payload/$name.html" ] || ci_fail "no $name.html in the web artifact"
        cp "$payload/$name.html" "$payload/index.html"
      fi ;;
    zip) unzip -q "$dist"/*.zip -d "$payload" ;;
    raw) cp -r "$dist"/. "$payload"/ ;;
  esac
  echo "--- payload ---"
  find "$payload" -maxdepth 2 | sed -n '1,20p'

  # --userversion puts the number on the itch page and makes the push
  # idempotent: the same tag again does not make a second build. The version
  # comes in through the environment, never written into a script: whoever
  # pushes the tag chooses that string.
  ci_stage "Push to itch.io"
  butler push "$payload" "$ITCH_USER/$ITCH_GAME:$channel" --userversion "$VERSION"
  echo "published $ITCH_USER/$ITCH_GAME:$channel @ $VERSION"
}

case "${1:-}" in
  check) shift; check "$@" ;;
  push) shift; push "$@" ;;
  *) usage ;;
esac
