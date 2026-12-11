#!/usr/bin/env bash
# What a release attaches, made from what every job of the run uploaded.
#
#   rmp ci release assemble [IN]
#       IN: the folder the run's artifacts were downloaded into, each in a
#       folder named after itself (GitHub's download-artifact with no path),
#       the current one by default. Leaves build/ci/release/: every asset,
#       flat -- release assets have no folders --, the iOS xcframework zipped,
#       THIRD_PARTY_LICENSES.md, and SHA256SUMS of what is there.
#
# Where it goes is the service's: GitHub's release job hands build/ci/release/*
# to its release action; `rmp deploy --local` and `--ssh` make their own
# folder the same way on this machine.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci release assemble [IN]"
  exit 2
}

# ONE LINE PER TARGET, each a path under IN, and tests/configure_test.py
# derives what has to be here from configure.py's TARGETS: the list was
# hand-maintained, and two targets had been missing since the day they were
# added -- linux-x64-musl and linux-arm64-glibc-drm both built, passed their
# gates, uploaded an artifact, and were never attached, while SHA256SUMS
# listed them. A pattern that matches nothing is a target this run did not
# build, or android-release-aab when no upload key signed the bundle. What is
# NOT here: android-unsigned-aab, the throwaway-signed bundle, which must
# never become a release asset.
ASSETS=(
  "linux-x64-glibc-build/linux-x64-glibc-build.zip"
  "linux-arm64-glibc-build/linux-arm64-glibc-build.zip"
  "linux-riscv64-glibc-build/linux-riscv64-glibc-build.zip"
  "linux-x64-musl-build/linux-x64-musl-build.zip"
  "linux-x64-glibc-drm-build/linux-x64-glibc-drm-build.zip"
  "linux-arm64-glibc-drm-build/linux-arm64-glibc-drm-build.zip"
  "web-build/web-build.zip"
  "android-debug-apk/*.apk"
  "android-release-aab/*.aab"
  "windows-x64-build/windows-x64-build.zip"
  "windows-arm64-build/windows-arm64-build.zip"
  "macos-build/macos-build.zip"
  "bsd-*-build/*.zip"
  "ios-app-simulator/ios-app-simulator.zip"
)

assemble() {
  local in=${1:-.} out="$CI_DIR/release" pattern f found
  [ -d "$in" ] || ci_fail "no folder $in: the run's artifacts are downloaded into it"
  rm -rf "$out" "$CI_DIR/raylib.xcframework"
  mkdir -p "$out"

  ci_stage "The assets"
  for pattern in "${ASSETS[@]}"; do
    found=0
    # shellcheck disable=SC2086 # the pattern is a glob, expanded here
    for f in "$in"/$pattern; do
      [ -f "$f" ] || continue
      [ ! -e "$out/$(basename "$f")" ] || ci_fail "two assets are called $(basename "$f"): a release's are flat"
      cp "$f" "$out/"
      echo "  attach  $(basename "$f")"
      found=1
    done
    if [ "$found" -eq 0 ]; then
      echo "  absent  $pattern"
    fi
  done

  # The xcframework holds the same file names in every slice (Info.plist,
  # raylib.h, ...), so file by file the assets collide: one zip, with the
  # raylib.xcframework/ folder name Xcode expects.
  ci_stage "The iOS xcframework, zipped"
  if [ -d "$in/ios-raylib-xcframework" ]; then
    cp -r "$in/ios-raylib-xcframework" "$CI_DIR/raylib.xcframework"
    (cd "$CI_DIR" && zip -rq release/ios-raylib-xcframework.zip raylib.xcframework)
    echo "  attach  ios-raylib-xcframework.zip"
  else
    echo "  absent  ios-raylib-xcframework"
  fi
  cp THIRD_PARTY_LICENSES.md "$out/"

  # Lets anyone verify a download without trusting the transport: by
  # basename, as `sha256sum -c SHA256SUMS` reads it next to the downloads, and
  # of what is attached and nothing else -- a sum of a file the release does
  # not carry reads, to whoever checks, like a tampered download.
  ci_stage "SHA256SUMS"
  (
    cd "$out"
    find . -maxdepth 1 -type f \( -name '*.zip' -o -name '*.apk' -o -name '*.aab' \) \
      | sed 's|^\./||' | LC_ALL=C sort > ../release-files.txt
    : > SHA256SUMS
    while IFS= read -r f; do
      sha256sum "$f" >> SHA256SUMS
    done < ../release-files.txt
  )
  [ -s "$out/SHA256SUMS" ] || ci_fail "nothing to release: no asset was downloaded into $in"
  cat "$out/SHA256SUMS"
  echo "PASS: $(wc -l < "$out/SHA256SUMS" | tr -d ' ') asset(s) and their sums in $out"
}

case "${1:-}" in
  assemble) shift; assemble "$@" ;;
  *) usage ;;
esac
