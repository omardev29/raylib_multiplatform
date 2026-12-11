#!/usr/bin/env bash
# windows-x64 built on Linux: MinGW-w64 makes the .exe (`rmp package
# windows`, the zip a developer makes here), and Wine starts it.
#
#   rmp ci windows mingw    in the build image (its MinGW-w64 and Wine): build
#                           and zip the .exe, read what it imports and what
#                           rmp.toml says out of it, and start it from another
#                           folder under Wine, on Xvfb and Mesa's llvmpipe
#
# GitLab's Windows job. What a release ships for windows-x64 is GitHub's:
# built on Windows with the compiler [windows] says (.github/workflows/
# _windows.yml), and held to its size line there; this .exe is MinGW's, so
# that line is not its. Wine is not Windows: this proves the code builds with
# a second toolchain and starts on the Win32 API Wine gives it.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci windows mingw"
  exit 2
}

mingw() {
  local name exe zip ci_dir dir out status=0 wine
  name=$(ci_project_name)
  exe="build/windows/$name.exe"
  zip="build/package/$name-windows-x64.zip"

  # The log is read for a dependency's warning that got through
  # (tools/build_noise.py), as every job that builds a target does.
  ci_stage "Build and zip (MinGW-w64)"
  mkdir -p "$CI_DIR"
  ./rmp package windows 2>&1 | tee "$CI_DIR/build-windows.log"
  python3 tools/build_noise.py check "$CI_DIR/build-windows.log"
  [ -s "$exe" ] || ci_fail "no $exe"
  [ -s "$zip" ] || ci_fail "no $zip"

  # What it asks Windows for: no MinGW runtime DLL a player's machine does
  # not have, and the icon.
  ci_stage "What the .exe imports"
  python3 tools/binary_check.py windows "$exe"

  ci_stage "The binary is what rmp.toml says"
  python3 tools/toml_check.py windows-x64 "$exe" "build/package/$name-windows-x64/$name.exe"

  ci_stage "Not its size budget"
  echo "windows-x64's line in tools/size_budget.txt is the .exe GitHub's Windows job builds"
  echo "with [windows] compiler; this one is MinGW's, and is not held to it."

  # Unzipped somewhere else and started from there, as a player would: a
  # resource read from the build tree instead of beside the .exe fails here.
  ci_stage "Start it under Wine (Xvfb, llvmpipe)"
  SRC_RMP=$PWD/src/rmp   # a game in plain C has none; asked before any cd
  wine=$(command -v wine64 || command -v wine || echo "")
  [ -n "$wine" ] || ci_fail "no wine64 or wine on PATH: the build image carries Wine"
  ci_dir=$(cd "$CI_DIR" && pwd)
  dir="$ci_dir/windows-boot"
  rm -rf "$dir"
  mkdir -p "$dir"
  unzip -q "$zip" -d "$dir"
  # Its C runtime writes text with CRLF: the markers are read without the CR.
  (
    cd "$dir" || exit 1
    WINEDEBUG=-all WINEPREFIX="${WINEPREFIX:-$ci_dir/wineprefix}" RAY_TEST_MAX_FRAMES=30 \
      timeout 300 xvfb-run -a "$wine" "./$name.exe" < /dev/null > "$ci_dir/windows-boot.raw" 2>&1
  ) || status=$?
  out="$ci_dir/windows-boot.txt"
  tr -d '\r' < "$ci_dir/windows-boot.raw" > "$out"
  grep -E "RAY_TEST|FATAL|WARNING" "$out" || echo "(no marker at all)"
  [ "$status" -eq 0 ] || { tail -40 "$out"; ci_fail "the .exe ended with status $status under Wine"; }
  ci_boot_check "$out"
  echo "PASS: windows-x64 (MinGW-w64) built, checked and started under Wine"
}

case "${1:-}" in
  mingw) shift; mingw "$@" ;;
  *) usage ;;
esac
