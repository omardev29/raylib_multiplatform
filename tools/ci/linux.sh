#!/usr/bin/env bash
# The Linux targets: every one in the `linux` family of tools/configure.py's
# TARGETS. What CI's Linux jobs run, and what anybody runs the same way:
#
#   rmp ci linux release TARGET   in the build image: build TARGET's release,
#                                 read what it is off the binary, start it where
#                                 this machine can, pack the archive it ships
#                                 (<TARGET>-build.zip) and hold it to its size
#                                 budget and to rmp.toml
#   bash tools/ci/linux.sh board IMAGE
#                                 on a RISC-V board with Docker: `release
#                                 linux-riscv64-glibc` in the riscv64 image
#   rmp ci linux run TARGET       on a machine with Docker, outside the image:
#                                 start what TARGET's release job made where it
#                                 runs -- linux-x64-musl on Alpine, the DRM
#                                 build on a kernel display (vkms)
#
# A Linux job downloads nothing: `release` runs in the build image
# (tools/dev_shell.sh ./rmp ci linux release linux-x64-glibc, here), and `run`
# starts the images by the digests thirdparty/FROZEN_VERSIONS.md pins --
# BUILD_IMAGE and RUN_IMAGE when the workflow hands its own.
#
# linux-riscv64-glibc is built the way this machine allows: on a RISC-V
# machine natively, with its resource pack, and started there; anywhere else
# cross-compiled with the image's riscv64 toolchain and started under QEMU.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci linux release TARGET | run TARGET | board IMAGE"
  echo "       TARGET: linux-x64-glibc linux-arm64-glibc linux-riscv64-glibc"
  echo "               linux-x64-musl linux-x64-glibc-drm linux-arm64-glibc-drm"
  exit 2
}

# ---------------------------------------------------------------------------
# What each target is

# e_machine, at offset 0x12 of the ELF header, as od prints its two bytes.
machine_of() {
  case "$1" in
    linux-x64-*) echo 3e00 ;;
    linux-arm64-*) echo b700 ;;
    linux-riscv64-*) echo f300 ;;
  esac
}

host_arch() {
  case "${RMP_CI_MACHINE:-$(uname -m)}" in
    x86_64|amd64) echo x64 ;;
    aarch64|arm64) echo arm64 ;;
    riscv64) echo riscv64 ;;
    *) uname -m ;;
  esac
}

# Whether this machine runs TARGET's binaries itself: then the packer built
# with the game runs here too, and the archive ships its pack.
native() {
  case "$1" in
    linux-x64-musl) return 1 ;;   # zig links the packer for musl too
    linux-*-*) [ "$(echo "$1" | cut -d- -f2)" = "$(host_arch)" ] ;;
  esac
}

# ---------------------------------------------------------------------------
# release

# The image's manifest, first, so the log says which toolchain this was.
manifest() {
  for m in /etc/rmp-image-build.json /etc/rmp-image-build-riscv64.json; do
    if [ -f "$m" ]; then
      ci_stage "Build image manifest"
      cat "$m"
      return 0
    fi
  done
  echo "  (not in the build image: what CI ships is built in it -- tools/dev_shell.sh)"
}

build() {
  local target=$1
  case "$target" in
    linux-x64-glibc|linux-arm64-glibc)
      # [linux] glibc decides the compiler: empty, the release preset; set,
      # zig cc against that glibc, so the binary runs on distributions older
      # than this machine (tools/linux_build.sh).
      ci_stage "Configure + build (game + rres packer)"
      bash tools/linux_build.sh build/release ;;
    linux-x64-musl)
      # The shipping binary, and a headless one for the run job: the headless
      # build is what proves musl WORKS -- the desktop one needs a display, the
      # software renderer nothing at all.
      ci_stage "Build (musl)"
      RMP_LIBC=musl bash tools/linux_build.sh build/release
      RMP_LIBC=musl bash tools/linux_build.sh build/memory -DPLATFORM=Memory ;;
    linux-riscv64-glibc)
      if native "$target"; then
        # This IS a riscv64 machine (a RISE or Cloud-V board, in the riscv64
        # image): the cross build's configure minus the toolchain file.
        ci_stage "Build (on RISC-V)"
        cmake -B build/release -G Ninja -DCMAKE_BUILD_TYPE=Release -DPRODUCTION_BUILD=ON
      else
        # The image's riscv64 GNU toolchain and its riscv64 multiarch libraries.
        ci_stage "Configure + build (riscv64 toolchain)"
        cmake -B build/release -G Ninja -DCMAKE_BUILD_TYPE=Release -DPRODUCTION_BUILD=ON \
          -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain-riscv64-linux.cmake
      fi
      cmake --build build/release ;;
    linux-x64-glibc-drm|linux-arm64-glibc-drm)
      # The native compiler and not tools/linux_build.sh: zig cannot link
      # this one. libdrm, libgbm and libEGL come from the distribution, built
      # against ITS glibc, so an older stub set fails on the .so ("undefined
      # reference: __isoc23_strtol@GLIBC_2.38, referenced by libdrm.so").
      # libdrm, gbm, EGL and GLES are in the image.
      ci_stage "Configure + build (DRM/KMS)"
      cmake --preset release -DRMP_TARGET_DRM=ON
      cmake --build build/release ;;
    *) ci_fail "no Linux target called '$target'" ;;
  esac
}

# The floor is a claim about every machine that is NOT this one, so it is
# checked here rather than discovered by a player ("version GLIBC_2.39 not
# found"). riscv64 is held to its own floor, 2.38 (the .toml's [linux] glibc
# note says so; tools/glibc_check.sh), and DRM, which links the
# distribution's libdrm, can only report its own.
glibc_floor() {
  local target=$1 bin=$2
  case "$target" in
    linux-x64-glibc|linux-arm64-glibc)
      ci_stage "It runs on older distributions than this one"
      bash tools/glibc_check.sh "$bin" ;;
    linux-riscv64-glibc)
      ci_stage "The glibc it needs, against the floor the .toml gives it"
      bash tools/glibc_check.sh "$bin" 2.38 ;;
    *-drm)
      ci_stage "The floor this one actually has"
      bash tools/glibc_check.sh "$bin" report ;;
    linux-x64-musl) ;;
  esac
}

# The hardening CMakeLists.txt links a release with (RMP_RELEASE_PIE and the
# measured flags around it) read off the binary itself, before UPX packs it:
# RELRO, BIND_NOW, a stack that is not executable, and PIE where that option
# is on. A flag a toolchain ignores was never there. musl's release is also
# read for what it asks of the system: musl's loader and libc.so, nothing else.
hardened() {
  local target=$1 bin=$2 pie="" musl=""
  ci_stage "Linked hardened"
  local cache=build/release/CMakeCache.txt
  # A cache that is not there would read as "PIE off", and pass.
  grep -q '^RMP_RELEASE_PIE:BOOL=' "$cache" || ci_fail "$cache says nothing of RMP_RELEASE_PIE"
  if grep -q '^RMP_RELEASE_PIE:BOOL=ON' "$cache"; then pie=--pie; fi
  if [ "$target" = linux-x64-musl ]; then musl=--musl; fi
  python3 tools/binary_check.py elf ${pie:+"$pie"} ${musl:+"$musl"} "$bin"
}

# What the binary is, read off it: an executable ELF of TARGET's machine, and
# what only that target can get wrong.
what_it_is() {
  local target=$1 bin=$2 magic machine
  ci_stage "Test (static) -- $target is what got linked"
  [ -f "$bin" ] || ci_fail "$bin not found"
  [ -x "$bin" ] || ci_fail "$bin not executable"
  [ -s "$bin" ] || ci_fail "$bin empty"
  # Portable ELF checks with od (`file` is not in the image): the magic, and
  # e_machine at offset 0x12, little-endian.
  magic=$(od -An -tx1 -N4 "$bin" | tr -d ' \n')
  [ "$magic" = 7f454c46 ] || ci_fail "not an ELF (magic=$magic)"
  machine=$(od -An -tx1 -j18 -N2 "$bin" | tr -d ' \n')
  [ "$machine" = "$(machine_of "$target")" ] || ci_fail "not a $target binary (e_machine=$machine)"
  case "$target" in
    linux-x64-glibc)
      # A shipped binary must not carry DWARF: zig emitted debug info for its
      # own libc and compiler-rt, 3.7 MB of the 4.6, and nothing took it back
      # out. -Wl,-s in CMakeLists.txt does now; this notices if it ever stops,
      # on the one job that builds natively for its own architecture.
      if objdump -h "$bin" | grep -q '\.debug_'; then
        objdump -h "$bin" | grep '\.debug_'
        ci_fail "the release binary carries debug sections: is the -Wl,-s block still in CMakeLists.txt, and did check_linker_flag accept it?"
      fi ;;
    linux-x64-musl)
      # A musl binary asks for musl's libc.so and names no GLIBC_ symbol at all.
      if objdump -T "$bin" | grep -q "GLIBC_"; then
        objdump -p "$bin" | grep NEEDED
        ci_fail "this is linked against glibc, not musl"
      fi
      # What it asks the system for; a static one asks nothing.
      echo "  needs:"
      { objdump -p "$bin" | grep NEEDED || echo "(nothing: it is static)"; } | sed 's/^/    /' ;;
    *-drm)
      # The point of the job: without this the build could quietly fall back
      # to the desktop backend and pass while proving nothing.
      ldd "$bin" | grep -q libdrm || { ldd "$bin"; ci_fail "not linked against libdrm -- did PLATFORM=DRM take effect?"; }
      # And GLFW must be gone: on DRM there is no windowing system to talk to.
      if ldd "$bin" | grep -qE "libX11|libwayland"; then
        ldd "$bin"
        ci_fail "still linked against a windowing system"
      fi
      echo "  ok    linked against libdrm, and no X11 and no Wayland" ;;
  esac
  echo "PASS: static binary checks ($(wc -c < "$bin") bytes)"
}

# THE RELEASE, started from the repository root under Xvfb, where this
# machine runs it: it opens its window, loads every asset and draws a frame a
# blank one cannot pass (RAY_TEST_RENDER_OK). Explicit 24-bit screen: the
# read-back needs a real colour depth.
boot_here() {
  local bin=$1 out
  ci_stage "Test (runtime) -- boot headless, render frames, verify pixels"
  out=$(mktemp)
  RAY_TEST_MAX_FRAMES=30 xvfb-run -a -s "-screen 0 1280x720x24" \
    timeout 180 "./$bin" > "$out" 2>&1 < /dev/null \
    || { cat "$out"; ci_fail "the game exited non-zero"; }
  echo "--- captured output ---"
  cat "$out"
  ci_boot_check "$out"
  echo "PASS: runtime boot + render test"
}

# The archive: the binary, LICENSES.txt, and the resource pack -- or, where
# the packer was built for another machine and cannot run here, the loose
# files and a note that says why, so the difference is written down instead
# of found by comparing downloads. UPX packs the copy that ships, in package/,
# and leaves build/release/ the binary the linker wrote, which the size budget
# reads.
package() {
  local target=$1 name=$2
  ci_stage "Package"
  rm -rf package "$target-build.zip"
  mkdir -p package/resources
  # LICENSES.txt: absent when [deploy] licenses = false, so not a hard cp.
  if [ -f cmake/generated/LICENSES.txt ]; then cp cmake/generated/LICENSES.txt package/; fi
  cp "build/release/$name" package/
  bash tools/upx_pack.sh "$target" "package/$name"
  if native "$target"; then
    sh tools/ship_resources.sh package   # the pack; loose files for a plain C game
  else
    local why
    case "$target" in
      linux-x64-musl) why="musl-linked, and cannot run on the glibc image that builds it" ;;
      *) why="a $(echo "$target" | cut -d- -f2) binary, and cannot run on the $(host_arch) machine that builds it" ;;
    esac
    cp -r resources package/
    printf '%s\n' \
      "resources.rres was NOT built for this archive." \
      "$target is cross-compiled, so the rres packer comes out" \
      "$why. The loose" \
      "files next to this note are the same assets; the game reads them when" \
      "there is no pack. See tools/ci/linux.sh." \
      > package/resources/PACK_SKIPPED.txt
  fi
  (cd package && zip -qr "../$target-build.zip" .)
  echo "  packed $target-build.zip"
}

# THE ARCHIVE, unzipped, started from a folder with no resources/ in it -- the
# way a player starts it from a file manager or a shortcut. A release that
# read "./resources/" from the working directory passed every boot from the
# repository root and loaded nothing for a player. It is the binary that
# ships: packed, where [upx] packs it.
#
# riscv64 off a RISC-V machine is started under QEMU, in the image:
# qemu-riscv64-static runs it, everything it loads comes from the image's
# riscv64 multiarch packages (hence `-L /`), the X server is the image's own
# Xvfb (X is a socket), and the GL is riscv64 Mesa's llvmpipe inside the
# emulated process. 10 frames take about 5 s in a fresh container; the 120 s
# limit is more than twenty times that. It proves the code, the C library and
# the libraries it opens work on RISC-V, not a RISC-V machine's timing.
archive_from_anywhere() {
  local target=$1 name=$2 ship elsewhere out rc limit=180
  local run=()
  case "$target" in
    linux-x64-glibc|linux-arm64-glibc|linux-riscv64-glibc) ;;
    *) return 0 ;;   # musl and DRM are started by `rmp ci linux run`, where they run
  esac
  ci_stage "The archive starts from any folder"
  case "$target" in
    linux-riscv64-glibc)
      if native "$target"; then
        limit=300
        run=(env LIBGL_ALWAYS_SOFTWARE=1)
      else
        limit=120
        # The riscv64 sysroot is the image itself (tests/ hand another).
        local root=${RMP_CI_SYSROOT:-/}
        command -v qemu-riscv64-static > /dev/null || ci_fail "the image has no qemu-riscv64-static"
        command -v xvfb-run > /dev/null || ci_fail "the image has no xvfb-run"
        [ -e "${root%/}/lib/ld-linux-riscv64-lp64d.so.1" ] \
          || ci_fail "the image has no riscv64 loader, /lib/ld-linux-riscv64-lp64d.so.1"
        # GLFW opens most of these with dlopen and carries on without one -- a
        # missing libXrandr turns a feature off and says nothing -- so each is
        # asked for by name (Riscv64StartsUnderQemuTest holds the list to
        # GLFW's sources), with Mesa's GLX and rasteriser.
        local riscv=${root%/}/usr/lib/riscv64-linux-gnu lib
        for lib in libX11.so.6 libX11-xcb.so.1 libXcursor.so.1 libXext.so.6 libXi.so.6 \
                   libXinerama.so.1 libXrandr.so.2 libXrender.so.1 libXxf86vm.so.1 \
                   libGL.so.1 libGLX.so.0 libGLX_mesa.so.0 dri/swrast_dri.so; do
          [ -e "$riscv/$lib" ] || ci_fail "the image has no riscv64 $lib in $riscv"
        done
        run=(env LIBGL_ALWAYS_SOFTWARE=1 qemu-riscv64-static -L "$root")
      fi ;;
  esac
  ship=$(mktemp -d)
  elsewhere=$(mktemp -d)
  SRC_RMP=$PWD/src/rmp   # a game in plain C has none; asked before the cd
  unzip -q "$target-build.zip" -d "$ship"
  out="$elsewhere/out.txt"
  # Two limits: the game's own, and one past it on the X server around it,
  # which can hang before the game starts (xvfb-run waits for Xvfb's word).
  if (cd "$elsewhere" && RAY_TEST_MAX_FRAMES=10 timeout "$((limit + 60))" \
        xvfb-run -a -s "-screen 0 1280x720x24" \
        timeout "$limit" ${run[@]+"${run[@]}"} "$ship/$name" > "$out" 2>&1 < /dev/null); then
    rc=0
  else
    rc=$?
  fi
  tail -20 "$out"
  [ "$rc" -ne 124 ] || ci_fail "it did not finish within $limit s"
  [ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"
  ci_boot_check "$out"
  echo "PASS: the archive runs from any folder"
}

release() {
  local target=${1:-}
  [ -n "$target" ] || usage
  [ -n "$(machine_of "$target")" ] || ci_fail "no Linux target called '$target'"
  local name bin
  name=$(ci_project_name)
  bin=build/release/$name

  manifest
  # A cross build that ships because the native one did not (a RISC-V board
  # failed, timed out, or never came) says so where it is read: falling back
  # in silence would hide the day a board found a bug QEMU cannot.
  if [ "$target" = linux-riscv64-glibc ] && ! native "$target" \
     && [ -n "${RMP_RISCV64:-}" ] && [ "$RMP_RISCV64" != cross ]; then
    ci_warning "linux-riscv64-glibc fell back to the cross build" \
      "The native riscv64-native job on $RMP_RISCV64 did not ship its archive (it failed, was cancelled, or no board ran it), so the cross build under QEMU ships instead. Read the riscv64-native job's log: a failure in its build, size or boot steps is the code's, one before them is the board's."
  fi
  build "$target"
  glibc_floor "$target" "$bin"
  hardened "$target" "$bin"
  what_it_is "$target" "$bin"
  # The pack is made where its packer -- built with the game, for the target
  # -- runs: on a machine of the target's own architecture. Before the boot,
  # which reads it.
  if native "$target"; then
    ci_stage "Pack resources (AES rres)"
    cmake --build build/release --target pack_resources
  fi
  case "$target" in
    linux-x64-glibc|linux-arm64-glibc) boot_here "$bin" ;;
  esac
  package "$target" "$name"

  # The binary as linked and the copy that ships, each held to its line in
  # tools/size_budget.txt (past 1.5% a warning, past 10% a failure). The
  # measured line is printed either way.
  ci_stage "Within its size budget"
  python3 tools/size_check.py "$target" "$bin" "package/$name"

  # What rmp.toml says, read back out of what ships (tools/toml_check.py): the
  # backend, the display protocols, the title, the modules left out and UPX.
  ci_stage "The binary is what rmp.toml says"
  python3 tools/toml_check.py "$target" "$bin" "package/$name"

  archive_from_anywhere "$target" "$name"
}

# ---------------------------------------------------------------------------
# run

frozen() { awk -v k="$1" '$1 == k { print $2 }' thirdparty/FROZEN_VERSIONS.md; }

# The images `run` starts, by digest: what the workflow hands, or what
# FROZEN_VERSIONS.md pins (versions_check.sh holds the two to each other).
build_image() {
  echo "${BUILD_IMAGE:-ghcr.io/omardev29/rmp-image-build@$(frozen build_image_digest)}"
}
run_image() {
  echo "${RUN_IMAGE:-ghcr.io/omardev29/rmp-image-run-alpine@$(frozen run_alpine_digest)}"
}

# Where a run job finds what the release job made: build/ci/<target>/, which
# the workflow downloads the artifacts into. Here, after `release`, the zip is
# at the top and the headless musl build in build/memory/.
artifact() {
  local target=$1 file=$2
  for f in "build/ci/$target/$file" "$file"; do
    if [ -f "$f" ]; then echo "$f"; return 0; fi
  done
  ci_fail "no $file: run \`rmp ci linux release $target\` first, or download its artifact into build/ci/$target/"
}

# The archive as a player unzips it, in a folder of its own: the binary and
# resources/ next to it, mounted into a container as ONE read-only folder --
# docker cannot make a mountpoint inside a read-only mount, podman can, so a
# nested mount passes on a laptop and dies on the runner.
unpack() {
  local zip=$1 dir=$2 name=$3
  rm -rf "$dir"
  mkdir -p "$dir"
  unzip -q "$zip" -d "$dir"
  [ -f "$dir/$name" ] || ci_fail "the archive has no $name"
  if grep -q -a 'UPX!' "$dir/$name"; then
    echo "  packed by UPX: $(wc -c < "$dir/$name") bytes"
  else
    echo "  not packed ([upx] leaves it alone): $(wc -c < "$dir/$name") bytes"
  fi
}

# Every container a game starts in gets --init: a game as PID 1 ignores a
# SIGTERM it has no handler for, and xvfb-run as PID 1 hangs until the job's
# timeout (GameContainersHaveAnInitTest). And no network: nothing is fetched.
musl_run() {
  local name image out rc headless zip
  name=$(ci_project_name)
  image=$(run_image)
  # A digest of zeros stood here before the image was first published.
  case "${image##*@sha256:}" in
    *[!0]*) ;;
    *) ci_fail "RUN_IMAGE is the placeholder digest: publish rmp-image-run-alpine and pin its digest as run_alpine_digest in thirdparty/FROZEN_VERSIONS.md and in _linux.yml" ;;
  esac
  ci_stage "Run image manifest"
  docker pull -q "$image"
  docker run --rm --network none "$image" cat /etc/rmp-image-run-alpine.json

  # WHAT IT NEEDS, read out of the binary: the Alpine below carries X and Mesa
  # for the shipped binary, so booting there no longer says "it needs nothing
  # but musl". The headless build is static -- no interpreter, no DT_NEEDED.
  ci_stage "It needs nothing but musl"
  headless=$(artifact linux-x64-musl "build/memory/$name")
  python3 tools/binary_check.py elf --musl "$headless"

  # The headless build renders the golden frame on Alpine, started from / and
  # not from its folder: a release finds the resources/ next to itself.
  ci_stage "Boot and render the headless build on Alpine"
  rm -rf build/ci/musl-bin
  mkdir -p build/ci/musl-bin
  cp "$headless" build/ci/musl-bin/
  chmod +x "build/ci/musl-bin/$name"
  cp -r resources build/ci/musl-bin/resources
  out=$(mktemp)
  if docker run --rm --init --network none \
      -v "$PWD/build/ci/musl-bin:/app:ro" \
      -w / -e RAY_TEST_MAX_FRAMES=10 \
      "$image" \
      "/app/$name" > "$out" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
  tail -20 "$out"
  ci_boot_check "$out"
  # And its exit status: a crash on the way out is one a player sees.
  [ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"
  # The exact frame only where there is a golden one: the framework.
  if [ -f tests/fixtures/render_hash.txt ]; then
    local got want
    got=$(grep -o "hash=[0-9a-f]*" "$out" | head -1 | cut -d= -f2)
    want=$(cat tests/fixtures/render_hash.txt)
    echo "  software-render hash=$got want=$want"
    [ "$got" = "$want" ] || ci_fail "musl renders a different frame"
  fi
  echo "PASS: booted and rendered on Alpine"

  # THE ARCHIVE A PLAYER DOWNLOADS, on an Alpine desktop: a desktop program
  # needs what one has, an X server and Mesa, and the run image has them.
  # --init, or xvfb-run as PID 1 hangs until the job times out.
  ci_stage "The archive it ships starts on Alpine"
  zip=$(artifact linux-x64-musl linux-x64-musl-build.zip)
  unpack "$zip" build/ci/musl-ship "$name"
  if docker run --rm --init --network none \
      -v "$PWD/build/ci/musl-ship:/app:ro" \
      -w / -e RAY_TEST_MAX_FRAMES=10 \
      "$image" \
      timeout 180 xvfb-run -a -s "-screen 0 1280x720x24" \
      "/app/$name" > "$out" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
  tail -20 "$out"
  [ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"
  ci_boot_check "$out"
  echo "PASS: the archive's binary booted and rendered on Alpine"

  # Again, beside an input device GLFW cannot query: /dev/null as an evdev
  # node answers its ioctl with ENOTTY, as every device does under QEMU's user
  # mode. GLFW reports that as a platform error, and raylib read the error as
  # its context failing and stopped at "Failed to initialize graphics device"
  # (thirdparty/raylib/PATCHES.md, rcore_desktop_glfw.c).
  ci_stage "And beside an input device it cannot query"
  if docker run --rm --init --network none \
      -v "$PWD/build/ci/musl-ship:/app:ro" \
      -v /dev/null:/dev/input/event0:ro \
      -w / -e RAY_TEST_MAX_FRAMES=10 \
      "$image" \
      timeout 180 xvfb-run -a -s "-screen 0 1280x720x24" \
      "/app/$name" > "$out" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
  tail -20 "$out"
  grep -q "Failed to query input device" "$out" \
    || ci_fail "GLFW never met the device: this start proves nothing about it"
  [ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"
  ci_boot_check "$out"
  echo "PASS: it starts beside an input device it cannot query"
}

# DRM has no windowing system, so there is nothing for Xvfb to fake: the
# kernel gives a display. vkms is mainline Virtual Kernel Mode Setting -- a
# DRM device with a CRTC, an encoder and a connector and no hardware behind
# them -- and Mesa rasterises into it on the CPU. On the machine itself,
# because modprobe needs the host's kernel; the game then runs in the build
# image, handed the vkms card alone, so the libraries it meets are the ones
# it was linked against.
vkms() {
  ci_stage "A virtual display, from the kernel"
  echo "kernel: $(uname -r)"
  if ! modinfo vkms > /dev/null 2>&1; then
    # The runners' Azure kernel ships a trimmed module set without vkms; it
    # is in linux-modules-extra, a download -- the one a Linux job is allowed:
    # nothing is built from it, and the binary was built before this job.
    echo "vkms is not in the booted kernel; fetching the extra modules"
    sudo apt-get update -qq < /dev/null
    sudo apt-get install -y -qq "linux-modules-extra-$(uname -r)" < /dev/null \
      || ci_fail "no linux-modules-extra for $(uname -r) in the archive"
  fi
  modinfo vkms 2>&1 | head -3 || echo "  (this kernel has no vkms module)"
  sudo modprobe vkms || ci_fail "the runner kernel cannot load vkms"
  # The runner has a display of its own beside vkms, numbered before or after
  # it as the provider pleases (Hyper-V's was card1 on Azure; vkms is card1 on
  # AWS), and nothing sets a mode on vkms. tools/vkms_display.py finds vkms by
  # its device's name, gives it a mode through its framebuffer, reads back
  # that the connector is enabled, and names the card: the one every
  # container below gets, as /dev/dri/card0.
  # Written by root into the workspace, not /tmp: a file of this user's in a
  # sticky folder is one root may not open to write (fs.protected_regular).
  local found=build/ci/vkms.env
  mkdir -p build/ci
  rm -f "$found"
  sudo python3 tools/vkms_display.py --github-env "$found"
  VKMS_CARD=$(sed -n 's/^VKMS_CARD=//p' "$found" | tail -1)
  [ -n "$VKMS_CARD" ] || ci_fail "tools/vkms_display.py named no card"
  ls -la /dev/dri
}

drm_run() {
  local name image zip out rc nocard mode
  name=$(ci_project_name)
  image=$(build_image)
  zip=$(artifact linux-x64-glibc-drm linux-x64-glibc-drm-build.zip)
  vkms
  docker pull -q "$image"

  # THE BINARY THAT SHIPS, unzipped: packed by UPX where [upx] packs it, which
  # the default does. The log says which, so a stub that will not start is not
  # taken for a DRM failure.
  ci_stage "Boot and render through DRM/KMS"
  unpack "$zip" build/ci/drm-bin "$name"
  # What the container sees: vkms, as card0, and nothing else -- no render
  # node, the first thing to suspect when EGL says no.
  docker run --rm --device "$VKMS_CARD:/dev/dri/card0" --entrypoint ls "$image" -la /dev/dri || true
  out=$(mktemp)
  if docker run --rm --init --device "$VKMS_CARD:/dev/dri/card0" \
      -v "$PWD/build/ci/drm-bin:/app:ro" \
      -w / -e RAY_TEST_MAX_FRAMES=10 \
      -e LIBGL_ALWAYS_SOFTWARE=1 \
      -e EGL_LOG_LEVEL=debug \
      "$image" \
      "/app/$name" > "$out" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
  tail -30 "$out"
  ci_boot_check "$out"
  [ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"
  # And with no card to draw on, the same binary fails its boot, and its exit
  # status says so: 1, from end_stop() (src/rmp/app/app.cpp) -- not any
  # failure, since a crash on the way out is another bug. A game in plain C
  # ends where its own main() says.
  if [ -d src/rmp ]; then
    nocard=$(mktemp)
    if docker run --rm --init --network none \
        -v "$PWD/build/ci/drm-bin:/app:ro" -w / -e RAY_TEST_MAX_FRAMES=10 \
        "$image" \
        "/app/$name" > "$nocard" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
    tail -5 "$nocard"
    grep -q "RAY_TEST_BOOT_FAIL no window" "$nocard" || ci_fail "with no card, it did not say RAY_TEST_BOOT_FAIL"
    [ "$rc" -eq 1 ] || ci_fail "with no card, its boot failed and it exited with $rc, not 1"
  fi
  echo "PASS: booted and rendered through DRM/KMS"

  # rmp itself, the way somebody at a Linux console with no desktop runs it:
  # no DISPLAY, no WAYLAND_DISPLAY, XDG_SESSION_TYPE=tty -- what logind sets
  # for a text login -- and `./rmp run`, which has to decide DRM/KMS on its
  # own (no RMP_DRM: the detection is what is under test), configure and build
  # build/debug-drm, sanitized as [dev] sanitize says, ask /dev/dri and
  # /dev/input before it starts the game, and start it on the vkms card. As
  # the image's root, who has nobody behind it and needs no sudo for the card.
  # No /dev/input is handed in, so the run says the game reads only its
  # terminal's keys -- the proof it was started by `rmp run`.
  ci_stage "rmp run on a console -- chose DRM/KMS, built, booted"
  if docker run --rm --init --network none --device "$VKMS_CARD:/dev/dri/card0" \
      -v "$PWD:/work" -w /work \
      -e XDG_SESSION_TYPE=tty \
      -e RAY_TEST_MAX_FRAMES=10 \
      -e LIBGL_ALWAYS_SOFTWARE=1 \
      -e RMP_REQUIRE_SANITIZERS=1 \
      -e CMAKE_BUILD_PARALLEL_LEVEL=4 \
      "$image" \
      ./rmp run > "$out" 2>&1 < /dev/null; then rc=0; else rc=$?; fi
  tail -60 "$out"
  grep -qF "XDG_SESSION_TYPE=tty: building for DRM/KMS, in build/debug-drm" "$out" \
    || ci_fail "rmp did not decide DRM/KMS on a console"
  grep -qF "=== PLATFORM: DRM/KMS, no X11 and no Wayland ===" "$out" \
    || ci_fail "CMake did not configure PLATFORM=DRM"
  # Sanitized as the .toml asks: the framework's [dev] sanitize is ASan and
  # UBSan; a game's is [] unless it says otherwise, and
  # RMP_REQUIRE_SANITIZERS=1 has already refused a build that asked for one
  # and could not have it.
  mode=$(python3 tools/rmp.py --mode)
  if [ "$mode" = framework ]; then
    grep -qF "=== SANITIZERS: address, undefined ===" "$out" \
      || ci_fail "the framework's debug build was not sanitized"
  fi
  [ -x "build/debug-drm/$name" ] || ci_fail "no build/debug-drm/$name"
  [ ! -e build/debug ] || ci_fail "the desktop's build/debug was touched"
  grep -qx 'PLATFORM:STRING=DRM' build/debug-drm/CMakeCache.txt \
    || ci_fail "build/debug-drm's cache is not PLATFORM=DRM"
  local ldd_out
  ldd_out=$(docker run --rm --network none -v "$PWD:/work" -w /work --entrypoint ldd \
    "$image" "build/debug-drm/$name")
  printf '%s\n' "$ldd_out" | grep -q libdrm || { printf '%s\n' "$ldd_out"; ci_fail "not linked against libdrm"; }
  if printf '%s\n' "$ldd_out" | grep -qE "libX11|libwayland"; then
    printf '%s\n' "$ldd_out"
    ci_fail "a windowing system was linked"
  fi
  grep -qF "there is no /dev/input/event*: the game reads the keys" "$out" \
    || ci_fail "rmp run did not check /dev before it started the game"
  grep -qF "the first card raylib tries that it can open and that has a display" "$out" \
    || ci_fail "rmp run did not say which card raylib takes"
  ci_boot_check "$out"
  if grep -qE "ERROR: (Address|Leak)Sanitizer|runtime error:" "$out"; then
    ci_fail "a sanitizer reported the run above"
  fi
  [ "$rc" -eq 0 ] || ci_fail "rmp run exited with status $rc"
  echo "PASS: rmp chose DRM/KMS on a console, built build/debug-drm and booted it"
}

# linux-riscv64-glibc on a RISC-V board -- a RISE runner or a Cloud-V
# Pioneer, as [ci] riscv64 names it: the job runs on the board and enters the
# riscv64 build image, pinned by digest, for all of `release`, with no
# network. The board needs Docker and nothing else; one without it fails here
# and says so, and the cross build ships instead (the workflow's fallback).
board() {
  local image=${1:-}
  ci_stage "The machine, and the image"
  echo "[ci] riscv64 = \"${RMP_RISCV64:-}\""
  uname -a
  [ "${RMP_CI_MACHINE:-$(uname -m)}" = riscv64 ] || ci_fail "not a RISC-V runner: $(uname -m)"
  command -v docker > /dev/null \
    || ci_fail "this board has no Docker, and the job runs in the riscv64 build image"
  case "$image" in
    ghcr.io/omardev29/rmp-image-build-riscv64@sha256:*) ;;
    *) ci_fail "the riscv64 image is not pinned by digest: [$image]" ;;
  esac
  docker pull -q "$image"
  ci_stage_end
  CI_STAGE=""
  docker run --rm --init --network none -v "$PWD:/work" -w /work \
    -e CI -e GITHUB_ACTIONS -e GITLAB_CI -e RMP_RISCV64 \
    "$image" bash tools/ci/linux.sh release linux-riscv64-glibc < /dev/null
}

run() {
  case "${1:-}" in
    linux-x64-musl) musl_run ;;
    linux-x64-glibc-drm) drm_run ;;
    *) ci_fail "\`run\` starts linux-x64-musl (on Alpine) and linux-x64-glibc-drm (on vkms); every other Linux target is started by \`release\`" ;;
  esac
}

case "${1:-}" in
  release) shift; release "$@" ;;
  run) shift; run "$@" ;;
  board) shift; board "$@" ;;
  *) usage ;;
esac
