#!/bin/sh
# What the FreeBSD, OpenBSD and NetBSD jobs run INSIDE their VM, and what
# anybody on one of those systems can run the same way:
#
#     sh tools/ci/bsd_vm.sh OS ARCH VERSION NAME
#
# OS is freebsd, openbsd or netbsd; ARCH x86-64 or arm64 (cross-platform-
# actions' names); VERSION the release, which NetBSD's package path needs;
# NAME the game's [project] name -- there is no Python in the VM to read it.
#
# POSIX sh and ASCII only: none of the images has bash, and the job's own
# step is one line that calls this (cross-platform-actions carries that line
# into the VM through its cpa.sh shell, which cut longer scripts off in
# silence, and mangled a non-ASCII byte). The job calls it with stdin from
# /dev/null: a game started in a script fed on stdin reads the rest of it.
#
# It installs what the build needs, builds the release, checks that it is an
# ELF, makes the resource pack with a packer built for this machine, starts
# the release laid out as the archive ships it (tools/shipped_check.sh), and
# renders a frame with raylib's software renderer (tools/render_check.sh),
# whose last act writes the marker `rmp ci bsd finish` looks for: anything
# that stops this early and exits 0 is caught there. On OpenBSD it then runs
# `rmp` under ksh, whose output finish reads too.

set -e
OS=${1:?usage: bsd_vm.sh OS ARCH VERSION NAME}
ARCH=${2:?usage: bsd_vm.sh OS ARCH VERSION NAME}
VERSION=${3:?usage: bsd_vm.sh OS ARCH VERSION NAME}
NAME=${4:?usage: bsd_vm.sh OS ARCH VERSION NAME}
cd "$(dirname "$0")/../.."
pwd

EXTRA_CMAKE=""
GENERATOR="Ninja"
case "$OS" in
  freebsd)
    sudo pkg install -y cmake ninja git pkgconf \
      libX11 libXrandr libXi libXcursor libXinerama libglvnd mesa-libs < /dev/null ;;
  openbsd)
    sudo pkg_add cmake ninja git pkgconf < /dev/null
    # CMake cannot find the archiver for OpenBSD's clang: CMAKE_AR and both
    # languages' pairs. The CXX pair since the framework is a static library
    # of LTO objects: the archive step asked for CMAKE_CXX_COMPILER_AR.
    EXTRA_CMAKE="-DCMAKE_AR=/usr/bin/ar -DCMAKE_RANLIB=/usr/bin/ranlib \
      -DCMAKE_C_COMPILER_AR=/usr/bin/ar -DCMAKE_C_COMPILER_RANLIB=/usr/bin/ranlib \
      -DCMAKE_CXX_COMPILER_AR=/usr/bin/ar -DCMAKE_CXX_COMPILER_RANLIB=/usr/bin/ranlib" ;;
  netbsd)
    # The base system has pkg_add and no pkgin: point it at pkgsrc's binary
    # packages for this release. They are built against a newer curl and
    # nghttp2 than the image has, and pkg_add will not upgrade in place, so
    # the old ones go first. pkgsrc's "ninja" is an IRC client, so the build
    # is GNU make's. pkgsrc names arm64 aarch64.
    case "$ARCH" in
      x86-64) PKG_ARCH="amd64" ;;
      arm64) PKG_ARCH="aarch64" ;;
      *) PKG_ARCH="$(uname -m)" ;;
    esac
    sudo /usr/sbin/pkg_delete curl nghttp2 < /dev/null 2>/dev/null || true
    sudo env PKG_PATH="https://cdn.NetBSD.org/pub/pkgsrc/packages/NetBSD/$PKG_ARCH/$VERSION/All/" \
      /usr/sbin/pkg_add cmake pkgconf gmake < /dev/null
    GENERATOR="Unix Makefiles"
    EXTRA_CMAKE="-DCMAKE_MAKE_PROGRAM=/usr/pkg/bin/gmake \
      -DCMAKE_AR=/usr/bin/ar -DCMAKE_RANLIB=/usr/bin/ranlib \
      -DCMAKE_C_COMPILER_AR=/usr/bin/ar -DCMAKE_C_COMPILER_RANLIB=/usr/bin/ranlib \
      -DCMAKE_CXX_COMPILER_AR=/usr/bin/ar -DCMAKE_CXX_COMPILER_RANLIB=/usr/bin/ranlib" ;;
  *)
    echo "FAIL: no BSD called '$OS': freebsd, openbsd or netbsd"
    exit 1 ;;
esac

rm -rf build

# shellcheck disable=SC2086  # EXTRA_CMAKE is a list of flags, split on purpose
cmake -B build/release -G "$GENERATOR" -DCMAKE_BUILD_TYPE=Release -DPRODUCTION_BUILD=ON $EXTRA_CMAKE
cmake --build build/release

# The binary exists, is executable and is an ELF (od: `file` is not always
# there on the BSDs).
BIN=build/release/$NAME
test -f "$BIN" || { echo "FAIL: $BIN not found"; exit 1; }
test -x "$BIN" || { echo "FAIL: $BIN not executable"; exit 1; }
test -s "$BIN" || { echo "FAIL: $BIN empty"; exit 1; }
MAGIC=$(od -An -tx1 -N4 "$BIN" | tr -d ' \n')
[ "$MAGIC" = "7f454c46" ] || { echo "FAIL: not an ELF (magic=$MAGIC)"; exit 1; }
echo "PASS: static binary checks ($(wc -c < "$BIN") bytes)"

# The pack is made HERE, with a packer built for this machine, and comes back
# to the runner with the workspace, so a BSD archive ships the one file every
# other archive ships.
cmake --build build/release --target pack_resources
sh tools/shipped_check.sh "$GENERATOR" "$EXTRA_CMAKE" "$NAME" < /dev/null
# The last build, and the one that writes the marker.
sh tools/render_check.sh "$GENERATOR" "$EXTRA_CMAKE" "$NAME" < /dev/null

# `rmp` under OpenBSD's ksh, which is its /bin/sh too: the one shell family no
# other job has. AFTER the builds, and that is not a choice: it installs
# Python, and with Python in the VM the CMake hook runs tools/configure.py
# there, which refuses the framework's [dev] sanitize on OpenBSD (its clang has
# no AddressSanitizer). render_check.sh's marker says the builds ran;
# `rmp ci bsd finish` reads this one's output, and fails when it is not
# there. OpenBSD installs Python by its versioned name -- python3.12, no
# python3 -- which is why the launcher asks for each version by name. The loop
# asks for the binary, not pkg_add's status: its first version stopped at
# "Can't find python%3.13" as if that were a success.
if [ "$OS" = openbsd ]; then
  for v in 3.14 3.13 3.12 3.11; do
    sudo pkg_add -I "python%$v" < /dev/null || true
    if command -v "python$v" > /dev/null; then break; fi
  done
  mkdir -p build/ksh
  for p in /usr/local/bin/python*; do
    if [ -e "$p" ]; then basename "$p"; fi
  done > build/ksh/pythons.txt
  ksh ./rmp help > build/ksh/help.txt 2>&1 < /dev/null || echo "exit $?" >> build/ksh/help.txt
fi
