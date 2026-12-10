#!/bin/sh
# linux-x64-musl, started where it runs: INSIDE rmp-image-run-alpine (Alpine
# 3.20 by digest, Xvfb, Mesa's llvmpipe and the X libraries GLFW opens).
#
#     sh tools/ci/alpine.sh NAME HEADLESS ZIP [beside-device]
#
# NAME is the game's [project] name, HEADLESS the headless build the musl job
# made (build/memory/NAME), ZIP the archive it ships. GitLab runs this as the
# job's own script, in that image; GitHub's musl-x64-run, on a runner whose
# Node cannot start in a musl image, runs it in a container with `--init` and
# no network (`rmp ci linux run linux-x64-musl`). POSIX sh: the image has
# busybox and no bash.
#
# Two starts, each from / and not from the binary's folder -- a release finds
# the resources/ next to itself: the headless build, which renders the golden
# frame where there is one (the framework's); and the archive a player
# downloads, packed where [upx] packs it, on the image's X server.
#
# `beside-device` is a third start, alone: the archive again, in a container
# given /dev/null as /dev/input/event0 -- an input device GLFW cannot query,
# as every device is under QEMU's user mode. raylib took the error GLFW
# reports about it for its context failing (thirdparty/raylib/PATCHES.md,
# rcore_desktop_glfw.c); the start requires GLFW to have met the device, or
# it proves nothing about it.

set -eu
NAME=${1:?usage: alpine.sh NAME HEADLESS ZIP}
HEADLESS=${2:?usage: alpine.sh NAME HEADLESS ZIP}
ZIP=${3:?usage: alpine.sh NAME HEADLESS ZIP}
MODE=${4:-}
case "$MODE" in
  ''|beside-device) ;;
  *) echo "usage: alpine.sh NAME HEADLESS ZIP [beside-device]" >&2; exit 2 ;;
esac
cd "$(dirname "$0")/../.."
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

# The archive a player downloads, unzipped and started from /, on the image's
# X server; OUT is what it printed.
start_archive() {
  [ -f "$ZIP" ] || ci_fail "no $ZIP: the archive the musl job ships"
  SHIP=$(mktemp -d)
  SRC_RMP=$PWD/src/rmp   # asked again before this start's cd
  unzip -q "$ZIP" -d "$SHIP"
  [ -f "$SHIP/$NAME" ] || ci_fail "the archive has no $NAME"
  if grep -q -a 'UPX!' "$SHIP/$NAME"; then
    echo "  packed by UPX: $(wc -c < "$SHIP/$NAME") bytes"
  else
    echo "  not packed ([upx] leaves it alone): $(wc -c < "$SHIP/$NAME") bytes"
  fi
  if (cd / && RAY_TEST_MAX_FRAMES=10 timeout 240 \
        xvfb-run -a -s "-screen 0 1280x720x24" \
        timeout 180 "$SHIP/$NAME" > "$OUT" 2>&1 < /dev/null); then RC=0; else RC=$?; fi
  tail -20 "$OUT"
  [ "$RC" -ne 124 ] || ci_fail "it did not finish within 180 s"
  [ "$RC" -eq 0 ] || ci_fail "it exited with status $RC"
  ci_boot_check "$OUT"
}

if [ "$MODE" = beside-device ]; then
  ci_stage "And beside an input device it cannot query"
  [ -c /dev/input/event0 ] || ci_fail "no /dev/input/event0: the container was given no device"
  OUT=$(mktemp)
  start_archive
  grep -q "Failed to query input device" "$OUT" \
    || ci_fail "GLFW never met the device: this start proves nothing about it"
  echo "PASS: it starts beside an input device it cannot query"
  exit 0
fi

ci_stage "Run image manifest"
[ -f /etc/rmp-image-run-alpine.json ] \
  || ci_fail "not inside rmp-image-run-alpine: /etc/rmp-image-run-alpine.json is not here"
cat /etc/rmp-image-run-alpine.json

ci_stage "Boot and render the headless build on Alpine"
[ -f "$HEADLESS" ] || ci_fail "no $HEADLESS: the musl job's headless build"
BIN=$(mktemp -d)
cp "$HEADLESS" "$BIN/$NAME"
chmod +x "$BIN/$NAME"
cp -r resources "$BIN/resources"
OUT=$(mktemp)
SRC_RMP=$PWD/src/rmp   # a game in plain C has none; asked before the cd
if (cd / && RAY_TEST_MAX_FRAMES=10 "$BIN/$NAME" > "$OUT" 2>&1 < /dev/null); then RC=0; else RC=$?; fi
tail -20 "$OUT"
ci_boot_check "$OUT"
# And its exit status: a crash on the way out is one a player sees.
[ "$RC" -eq 0 ] || ci_fail "it exited with status $RC"
# The exact frame only where there is a golden one: the framework.
if [ -f tests/fixtures/render_hash.txt ]; then
  GOT=$(grep -o "hash=[0-9a-f]*" "$OUT" | head -1 | cut -d= -f2)
  WANT=$(cat tests/fixtures/render_hash.txt)
  echo "  software-render hash=$GOT want=$WANT"
  [ "$GOT" = "$WANT" ] || ci_fail "musl renders a different frame"
fi
echo "PASS: booted and rendered on Alpine"

ci_stage "The archive it ships starts on Alpine"
start_archive
echo "PASS: the archive's binary booted and rendered on Alpine"
