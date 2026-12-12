#!/usr/bin/env bash
# The future (Omar, 2026-12-08): the framework built with what the newest
# toolchains ship today, so that a compiler, a CMake or a Python about to
# break the build says so here, years before a player's machine does. The
# canary's `future` jobs; future_windows.ps1 is the Windows half.
#
#   bash tools/ci/future.sh setup DISTRO   the distribution's newest toolchain,
#                                          git and Python included: run with
#                                          bash before anything else, because
#                                          the container has neither yet
#   rmp ci future linux                    in that container, after setup
#   rmp ci future macos [brew]             the newest Xcode, CMake and Ninja,
#                                          and Homebrew's newest LLVM with brew
#   rmp ci future web                      the newest emsdk, CMake and Ninja
#   rmp ci future python VERSION           the Python suites on that CPython:
#                                          3.11 (rmp's floor) and every one
#                                          after it, `next` the newest uv has
#                                          (a pre-release when there is one),
#                                          in the pinned image, whose tools
#                                          the suites call
#
# TOML is the configuration of rmp.toml to build, as `section.key=value`
# words (.github/scripts/future_config.py sets them and reads them back): the
# compilers [dev] compiler offers, the linkers, tcc, both display protocols
# and Wayland alone, every [windows] and [web] backend -- the edges, where a
# new toolchain breaks first.
#
# These, and future_windows.ps1, are the only jobs that download at job time
# (CLAUDE.md): what they test is what the distributions and the toolchains
# publish this week. Nothing depends on them.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: bash tools/ci/future.sh setup DISTRO | rmp ci future linux | macos [brew] | web | python VERSION"
  exit 2
}

setup() {
  local distro=${1:-}
  ci_stage "The newest toolchain the distribution has"
  case "$distro" in
    fedora-*)
      dnf -y install gcc gcc-c++ clang lld llvm git python3 ninja-build \
        pkgconf-pkg-config libX11-devel libXrandr-devel libXinerama-devel \
        libXcursor-devel libXi-devel libXext-devel mesa-libGL-devel \
        wayland-devel libxkbcommon-devel ;;
    arch)
      pacman -Syu --noconfirm --needed base-devel clang lld llvm git python ninja \
        pkgconf libx11 libxrandr libxinerama libxcursor libxi libxext mesa \
        wayland libxkbcommon mold tcc ;;
    debian-*)
      apt-get update
      DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential clang lld llvm git ca-certificates python3 python3-venv \
        ninja-build pkg-config libx11-dev libxrandr-dev libxinerama-dev \
        libxcursor-dev libxi-dev libxext-dev libgl1-mesa-dev libwayland-dev \
        libxkbcommon-dev ;;
    *) ci_fail "no package list for '$distro': fedora-*, arch or debian-*" ;;
  esac
}

# The newest CMake (and Ninja, ASKED) there is, from PyPI, into a folder of
# its own, first on PATH for the rest of the job.
newest_cmake() {
  local venv=$1 ninja=${2:-}
  python3 -m venv "$venv"
  "$venv/bin/pip" install --quiet --disable-pip-version-check cmake ${ninja:+ninja}
  PATH="$venv/bin:$PATH"
  export PATH
}

# rmp.toml as TOML says, read back.
configuration() {
  local keys
  ci_stage "The configuration"
  read -r -a keys <<< "${TOML:-}"
  [ "${#keys[@]}" -gt 0 ] || ci_fail "TOML is empty: the job names the configuration it builds"
  python3 .github/scripts/future_config.py "${keys[@]}"
}

deprecations() {
  ci_stage "The tools, every deprecation an error"
  python3 -W error::DeprecationWarning tools/configure.py
  python3 -W error::DeprecationWarning tools/rmp.py help > /dev/null
}

# A game made by rmp new, built: what a person does on day one.
new_game() {
  local game=$1
  ci_stage "A game made by rmp new, built"
  rm -rf "$game"
  python3 tools/rmp.py new "$game"
  (cd "$game" && ./rmp build)
}

linux() {
  local name
  name=$(ci_project_name)
  # What the configuration asks for has to build: a protocol left out is a
  # failure here, not a warning.
  export RMP_REQUIRE_PROTOCOLS=1
  ci_stage "The newest CMake"
  newest_cmake "${RUNNER_TEMP:-/tmp}/newest-cmake"

  ci_stage "What it is"
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "$PRETTY_NAME"
  gcc --version | sed -n 1p
  clang --version | sed -n 1p
  cmake --version | sed -n 1p
  python3 --version

  configuration
  git config --global --add safe.directory "$PWD"
  deprecations

  ci_stage "Debug, with [dev] compiler, and the demo game's tests"
  python3 tools/configure.py
  cmake --preset debug -DRMP_SANITIZE=OFF -DBUILD_TESTS=ON
  cmake --build --preset debug --target "$name" game_test
  ./build/debug/game_test

  ci_stage "Release, with gcc"
  CC=gcc CXX=g++ python3 tools/rmp.py build release

  new_game /tmp/future_game
}

macos() {
  local llvm=${1:-} name newest
  name=$(ci_project_name)
  ci_stage "The newest Xcode, CMake and Ninja, and LLVM when asked"
  # For this job alone, as tools/ci/apple.sh chooses one: never the machine's.
  newest=$(printf '%s\n' /Applications/Xcode*.app | sort -V | tail -n 1)
  [ -d "$newest" ] || ci_fail "no Xcode in /Applications"
  DEVELOPER_DIR="$newest/Contents/Developer"
  export DEVELOPER_DIR
  xcodebuild -version
  brew update
  brew install cmake ninja || brew upgrade cmake ninja
  if [ "$llvm" = brew ]; then
    brew install llvm lld || brew upgrade llvm lld
    PATH="$(brew --prefix llvm)/bin:$(brew --prefix lld)/bin:$PATH"
    export PATH
  fi

  ci_stage "What it is"
  sw_vers
  clang --version | sed -n 1p
  cmake --version | sed -n 1p
  python3 --version

  configuration
  deprecations

  ci_stage "Debug, with [dev] compiler, and the demo game's tests"
  cmake --preset debug -DBUILD_TESTS=ON
  cmake --build --preset debug --target "$name" game_test
  ./build/debug/game_test

  ci_stage "Release"
  python3 tools/rmp.py build release

  new_game "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/future_game"
}

web() {
  local emsdk="${RUNNER_TEMP:-/tmp}/emsdk"
  ci_stage "The newest emsdk, CMake and Ninja"
  rm -rf "$emsdk"
  git clone --depth 1 https://github.com/emscripten-core/emsdk.git "$emsdk"
  "$emsdk/emsdk" install latest
  "$emsdk/emsdk" activate latest
  newest_cmake "${RUNNER_TEMP:-/tmp}/newest-cmake" ninja

  configuration

  ci_stage "The web build, every deprecation an error"
  # shellcheck disable=SC1091
  . "$emsdk/emsdk_env.sh"
  emcc --version | sed -n 1p
  python3 -W error::DeprecationWarning tools/configure.py
  python3 -W error::DeprecationWarning tools/rmp.py web
  ls -l build/web
}

# The stages of `rmp test` that are Python and nothing else, and the
# properties' Python half: what a Python other than the image's can be asked.
PYTHON_STAGES="config pointers gates text text-tool configure rmp api binaries size"

# The Python suites on another CPython (Omar, 2026-12-12): the image is
# Ubuntu 24.04's 3.12, `rmp` refuses anything before 3.11, and no other job ran
# a test on any Python but 3.12. uv fetches the CPython (python-build-standalone,
# the pre-releases included) and the newest PyYAML and Hypothesis, as every
# future job takes what is published this week; every DeprecationWarning is an
# error.
python_suites() {
  local want=${1:-} tools=build/ci/uv venv stage
  [ -n "$want" ] || ci_fail "which Python: 3.11, 3.13, ... or next"
  ci_stage "uv, and CPython $want"
  rm -rf "$tools"
  python3 -m pip install --quiet --disable-pip-version-check --target "$tools" uv
  local uv="$tools/bin/uv"
  if [ "$want" = next ]; then
    want=$("$uv" python list --all-versions --only-downloads \
             | awk '{print $1}' \
             | sed -nE 's/^cpython-(3\.[0-9]+\.[0-9]+[a-z0-9]*)-linux-[a-z0-9_]+-gnu$/\1/p' \
             | sed -n 1p)
    [ -n "$want" ] || ci_fail "uv lists no CPython to download"
    echo "  next  is CPython $want"
  fi
  "$uv" python install "$want"
  venv="build/ci/python-$want"
  rm -rf "$venv"
  "$uv" venv --quiet --python "$want" "$venv"
  "$uv" pip install --quiet --python "$venv/bin/python" pyyaml hypothesis
  "$venv/bin/python" --version
  "$venv/bin/python" -c 'import yaml, hypothesis; print("  with  PyYAML", yaml.__version__, "and Hypothesis", hypothesis.__version__)'

  # Every deprecation an error, as in every future job: one in PyYAML or
  # Hypothesis is news too, about the test tools the image will carry next.
  # With warnoptions set, unittest leaves the filter alone.
  export PYTHONWARNINGS=error::DeprecationWarning
  export RMP_REQUIRE_HYPOTHESIS=1
  for stage in $PYTHON_STAGES; do
    ci_stage "rmp test $stage, on CPython $want"
    "$venv/bin/python" tools/rmp.py test "$stage"
  done
  ci_stage "The campaign's gates and the Hypothesis properties, on CPython $want"
  "$venv/bin/python" -m unittest discover -s tests -p campaign_test.py
  "$venv/bin/python" -m unittest discover -s tests -p '*_property_test.py'
}

case "${1:-}" in
  setup) shift; setup "$@" ;;
  python) shift; python_suites "$@" ;;
  linux) linux ;;
  macos) shift; macos "$@" ;;
  web) web ;;
  *) usage ;;
esac
