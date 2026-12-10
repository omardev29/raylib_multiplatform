#!/usr/bin/env bash
# Compress a binary with UPX, if [upx] in rmp.toml asked for
# this target. Called from the Package step of each CI job.
#
#   tools/upx_pack.sh <target> <path-to-binary>
#
# Doing nothing is the normal outcome and is not a failure: the default
# compresses the four Linux targets whose packed binary CI starts --
# linux-x64-glibc, linux-arm64-glibc, linux-x64-musl and linux-x64-glibc-drm --
# so every other job calls this and exits. linux-riscv64-glibc is packed only
# when a game names it: the .toml's [upx] says why.
#
# The binary given is the copy in package/, the one the archive is made from:
# build/release/<name> stays the file the linker wrote, which is what
# tools/size_check.py reads the unpacked size from.
#
# Measured on linux-x64-glibc at cf7b676: 1 234 656 -> 365 836 bytes, a 70 %
# cut, and the packed binary passes the same boot and render gate. What it
# costs is a few milliseconds of decompression at launch and, on Windows, the
# risk in the .toml's comment.
#
# UPX is downloaded at a pinned version with a checked sha256, the same way
# ninja, XcodeGen and butler are. Not apt: the version an image happens to carry
# is a version nobody chose.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

TARGET="${1:?usage: upx_pack.sh <target> <binary>}"
BINARY="${2:?usage: upx_pack.sh <target> <binary>}"

# A target [upx] enabled names that ships unpacked is a degradation, and it is
# written down as well as said: one line in build/warnings/upx-<target>.txt,
# which CI uploads with the trees' rmp-degraded.txt for the warnings zip
# (cmake/degraded.cmake says what goes there). A pack that works leaves none.
DEGRADED="build/warnings/upx-$TARGET.txt"
rm -f "$DEGRADED"
degraded() {
  mkdir -p build/warnings
  printf 'package: UPX: %s\n' "$1" > "$DEGRADED"
}

WANTED=$(python3 tools/configure.py --print-upx)
if ! printf '%s' "$WANTED" | grep -q "\"$TARGET\""; then
  echo "  upx: $TARGET is not in [upx] enabled — leaving the binary alone"
  exit 0
fi

[ -f "$BINARY" ] || { echo "FAIL: $BINARY does not exist"; exit 1; }

# UPX has a size ceiling and does not decline politely at it — it exits
# non-zero, which would fail the release of a game whose only crime is being
# big. [upx] max_size_mb sits below that ceiling on purpose, so a binary that
# grows past it is left uncompressed and SAID SO, and the release still ships.
#
# Skipping is the right outcome and not a failure. Compression is an
# optimisation; the binary is correct either way, and a game that will not
# release because it got too large to shrink is a worse trade than a game that
# downloads a few megabytes slower.
CAP=$(python3 tools/configure.py --print-upx-max-bytes)
SIZE=$(wc -c < "$BINARY")
if [ "$SIZE" -gt "$CAP" ]; then
  echo "  upx: $TARGET is $((SIZE / 1048576)) MB, over the $((CAP / 1048576)) MB"\
       "[upx] max_size_mb — leaving the binary alone"
  degraded "$TARGET ships unpacked: $((SIZE / 1048576)) MB is over [upx] max_size_mb ($((CAP / 1048576)) MB)."
  exit 0
fi

VERSION=$(awk '/^upx /{print $2}' thirdparty/FROZEN_VERSIONS.md)
[ -n "$VERSION" ] || { echo "FAIL: no upx pin in thirdparty/FROZEN_VERSIONS.md"; exit 1; }

case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  *) echo "  upx: no published build for $(uname -m) — leaving the binary alone"
     degraded "$TARGET ships unpacked: UPX publishes no build for $(uname -m), where it was packed."
     exit 0 ;;
esac
SHA=$(awk -v k="upx_sha256_${ARCH}" '$1==k{print $2}' thirdparty/FROZEN_VERSIONS.md)
[ -n "$SHA" ] || { echo "FAIL: no upx_sha256_${ARCH} in thirdparty/FROZEN_VERSIONS.md"; exit 1; }

# The image's copy first — see CLAUDE.md, a Linux job downloads nothing. The
# download below is what makes this work on a laptop. The version is read
# whole with sed: `head -1` closed the pipe early, upx died of SIGPIPE writing
# the rest, and under pipefail that read as "not the pinned upx" -- or, in the
# second read below, ended the job with status 141.
if command -v upx > /dev/null 2>&1 && upx --version 2>/dev/null | sed -n 1p | grep -q "$VERSION"; then
  UPX=$(command -v upx)
  echo "  using the upx already here: $UPX ($VERSION)"
fi

# Inside the image the download is not a fallback, it is a drift report: the
# image ships upx at the pin, and a Linux job downloads nothing. Silently
# fetching 2 MB off GitHub in the middle of a release leg is exactly the single
# point of failure the image was built to remove.
if [ -r /etc/rmp-image-build.json ] && [ -z "${UPX:-}" ]; then
  HAVE="no upx at all"
  if command -v upx > /dev/null 2>&1; then HAVE=$(upx --version 2>/dev/null | sed -n 1p); fi
  echo "FAIL: inside the build image, but its upx is not the pinned $VERSION."
  echo "       have: $HAVE"
  echo "       Bump the image, or the pin in thirdparty/FROZEN_VERSIONS.md."
  exit 1
fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
NAME="upx-${VERSION}-${ARCH}_linux"

# Outside the image, a UPX that cannot be had -- no network, no curl, the
# release gone from GitHub years from now, a file that is not the pinned one
# -- leaves the binary unpacked and SAYS SO, and the package is still made
# (Omar, 2026-12-08: degrade, never die, where the result is still correct).
# Packing is an optimisation: the unpacked binary is the same game, larger.
# A download that does not match the pinned sha256 is never run.
unpacked() {
  echo "  WARNING: upx: $1"
  echo "  WARNING: upx: $TARGET ships UNPACKED -- the same game, $(( $(wc -c < "$BINARY") / 1024 )) KB"\
       "instead of about a third of that. Install upx $VERSION, or take $TARGET out of"\
       "[upx] enabled to say so."
  degraded "$TARGET ships unpacked: $1. Install upx $VERSION, or take $TARGET out of [upx] enabled."
  exit 0
}
if [ -z "${UPX:-}" ]; then
  command -v curl > /dev/null 2>&1 || unpacked "no upx $VERSION here, and no curl to fetch it"
  curl -fsSL -o "$TMP/upx.tar.xz" \
    "https://github.com/upx/upx/releases/download/v${VERSION}/${NAME}.tar.xz" \
    || unpacked "no upx $VERSION here, and it could not be downloaded"
  GOT=$(sha256sum "$TMP/upx.tar.xz" 2>/dev/null | cut -d' ' -f1) || GOT=""
  [ "$GOT" = "$SHA" ] \
    || unpacked "the upx $VERSION downloaded is not the pinned one (sha256 ${GOT:-unreadable}, pinned $SHA); it was not used"
  tar -xJf "$TMP/upx.tar.xz" -C "$TMP" || unpacked "the upx $VERSION archive could not be unpacked"
  UPX="$TMP/$NAME/upx"
fi

BEFORE=$(wc -c < "$BINARY")
# --best --lzma is the slowest setting and the smallest result. This runs once
# per release, so the minute it costs is the cheapest minute in the pipeline.
"$UPX" --best --lzma -q "$BINARY" > /dev/null
AFTER=$(wc -c < "$BINARY")

# The check that makes this safe to leave on. A packed binary that does not
# start is worse than a big one, and UPX has been known to produce those on
# unusual toolchains — so it is verified here rather than by a player.
if ! "$UPX" -t "$BINARY" > /dev/null 2>&1; then
  echo "FAIL: upx cannot verify the packed binary"
  exit 1
fi

echo "  upx: $TARGET  ${BEFORE} -> ${AFTER} bytes  ($(( (BEFORE - AFTER) * 100 / BEFORE ))% smaller)"
