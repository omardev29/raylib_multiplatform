#!/usr/bin/env bash
# The binary must not need a glibc newer than [linux] glibc says it may.
#
# WHY THIS IS A GATE AND NOT A NOTE. A Linux binary records, per imported
# symbol, the glibc version that symbol was introduced in. The loader on the
# target machine refuses to start anything asking for a version it does not
# have, and the message is `version GLIBC_2.38 not found`. Nothing about the
# build says this is coming: it compiles, it links, it runs on the machine that
# built it, and it fails on somebody else's.
#
# Building on ubuntu-24.04 means glibc 2.39, and 2.39 excludes Debian 12,
# Ubuntu 22.04, RHEL 8, and Steam's sniper runtime. That is most of Linux.
#
# What this project actually needs is much older -- every high symbol version in
# our binary is libm (powf, hypot, fmod) or the pthread/dl functions glibc 2.34
# folded into libc, not a single new API -- so the floor is a build setting, not
# a rewrite. See tools/linux_build.sh.
#
# WHAT IT GATES is linux-x64-glibc and linux-arm64-glibc, the two that
# tools/linux_build.sh builds with zig against the floor, and
# linux-riscv64-glibc against a floor of its own:
#
# linux-riscv64-glibc is cross-compiled with the image's riscv64 GNU toolchain
# against the distribution's riscv64 glibc -- Ubuntu 24.04's -- and not with
# zig, so [linux] glibc does not reach it. What it needs is 2.38, and its job
# passes that number in explicitly: the .toml's [linux] glibc note says it, and
# tests/configure_test.py holds the note and the job to the same number.
#
# DRM cannot be gated at all; it is reported, with `report`. Every other Linux binary we ship
# either dlopens its windowing system (GLFW resolves X11 at runtime, so nothing
# X11 is on the link line) or has none, which is what lets zig link it against
# an old glibc stub set. The DRM binary links libdrm, libgbm, libEGL and
# libGLESv2 DIRECTLY, and those come from the distribution -- they are built
# against ITS glibc. Point zig at glibc 2.28 and the link fails on the .so
# rather than on us:
#
#   ld.lld: error: undefined reference: __isoc23_strtol@GLIBC_2.38
#   >>> referenced by /usr/lib/libdrm.so
#
# So DRM is built with the native compiler and its floor is the build machine's.
# That is a real difference between the targets and it is reported rather than
# hidden: `report` prints the floor the binary actually has and exits 0, so the
# number is in the log of every run instead of being something you find out from
# a player. The audience makes it a fair trade -- a DRM binary goes on a console,
# a kiosk or a Pi, which is a machine somebody chose the OS for.
#
# Usage: tools/glibc_check.sh <binary> [max-version|report]
#        max-version defaults to [linux] glibc from the .toml.
#        `report` prints what the binary needs and never fails.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" || exit 1

BINARY="${1:?usage: glibc_check.sh <binary> [max-version]}"
WANT="${2:-}"
REPORT=0
FROM="the floor this target is held to is"
if [ "$WANT" = "report" ]; then REPORT=1; WANT=""; fi
if [ "$REPORT" -eq 0 ] && [ -z "$WANT" ]; then
  WANT=$(python3 tools/configure.py --print-glibc 2>/dev/null || true)
  FROM="[linux] glibc says"
fi

[ -f "$BINARY" ] || { echo "FAIL: $BINARY does not exist"; exit 1; }

if [ "$REPORT" -eq 0 ] && [ -z "$WANT" ]; then
  echo "  skip  [linux] glibc is empty — built against the host, nothing to check"
  exit 0
fi

# objdump over readelf: readelf's output for version requirements is laid out
# differently between binutils versions, and objdump -T is one line per symbol
# on every one of them. Inside the pinned build image -- where CI runs this --
# it is there, and its absence is a failure: a skip there would be a release
# job that read nothing and said ok.
if ! command -v objdump > /dev/null 2>&1; then
  if [ -f /etc/rmp-image-build.json ]; then
    echo "FAIL: objdump is not installed, inside the build image: this check reads"
    echo "      nothing without it. The image ships binutils."
    exit 1
  fi
  echo "  skip  objdump not installed"
  exit 0
fi

# What objdump says, and whether it could say it. A static program is "not a
# dynamic object" and needs nothing from glibc; anything else objdump cannot
# read -- a zip, a packed binary, a download cut short -- is no program this
# can judge, and saying "ok" of it was a gate that passed garbage. In English
# whatever the machine speaks: binutils translates that sentence, and on a
# Spanish desktop a static program was a FAIL.
if ! DUMP=$(LC_ALL=C objdump -T "$BINARY" 2>&1); then
  case "$DUMP" in
    *"not a dynamic object"*)
      echo "  ok    $BINARY is statically linked: it imports nothing from glibc"
      exit 0
      ;;
  esac
  if [ "$REPORT" -eq 1 ]; then
    echo "  info  objdump cannot read $BINARY as a program, so there is nothing to report"
    exit 0
  fi
  echo "  FAIL  objdump cannot read $BINARY as a program:"
  printf '%s\n' "$DUMP" | sed -n '1,3p' | sed 's/^/          /'
  exit 1
fi

VERSIONS=$(printf '%s\n' "$DUMP" | grep -oE "GLIBC_[0-9]+\.[0-9]+" | sort -uV || true)
if [ -z "$VERSIONS" ]; then
  echo "  ok    $BINARY imports no versioned glibc symbols at all"
  exit 0
fi

HIGHEST=$(printf '%s\n' "$VERSIONS" | tail -1 | sed 's/GLIBC_//')

if [ "$REPORT" -eq 1 ]; then
  echo "  info  this binary needs glibc $HIGHEST or newer"
  echo "        Not a gate: [linux] glibc does not reach this target, and its"
  echo "        floor is the build machine's. See the note at the top of"
  echo "        tools/glibc_check.sh for why (DRM)."
  exit 0
fi

# sort -V puts 2.9 before 2.10, which plain string or float comparison does not.
NEWER=$(printf '%s\n%s\n' "$WANT" "$HIGHEST" | sort -V | tail -1)
if [ "$NEWER" = "$WANT" ] || [ "$HIGHEST" = "$WANT" ]; then
  echo "  ok    needs glibc $HIGHEST, floor is $WANT"
  exit 0
fi

echo "  FAIL  $BINARY needs glibc $HIGHEST, and $FROM $WANT"
echo
echo "        The symbols asking for it:"
# Version-aware, not string-aware: "GLIBC_2.9" > "GLIBC_2.38" as strings, which
# would print the wrong list and look like a bug in the check rather than in the
# comparison. sort -V knows; awk does not.
# objdump prints the version in parentheses -- "(GLIBC_2.43) asinf" -- so the
# two fields to take are the last two, with the brackets stripped.
printf '%s\n' "$DUMP" | grep "(GLIBC_" \
  | awk '{ v = $(NF-1); gsub(/[()]/, "", v); print v, $NF }' | sort -u \
  | while read -r ver sym; do
      top=$(printf '%s\n%s\n' "$WANT" "${ver#GLIBC_}" | sort -V | tail -1)
      if [ "$top" != "$WANT" ]; then printf '          %-14s %s\n' "$ver" "$sym"; fi
    done | sort -uV | sed -n '1,20p'
echo
echo "        This binary will not start on anything older, with"
echo "        \"version GLIBC_$HIGHEST not found\" and nothing else."
if [ "$FROM" = "[linux] glibc says" ]; then
  echo "        Build it with tools/linux_build.sh, or lower the floor."
else
  echo "        The floor is the one the job passes in and the .toml's [linux]"
  echo "        glibc note names: raise both, or find what asks for more."
fi
exit 1
