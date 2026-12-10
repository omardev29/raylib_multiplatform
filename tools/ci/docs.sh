#!/usr/bin/env bash
# CI's docs job, the framework's alone. The documentation lives in its own
# repository, omardev29/rmp-docs, and documents one commit of this one. Here
# it is checked against THIS commit: every page's gates, every name it links,
# every C and C++ block it shows compiled against these headers, every .toml
# block through this configure.py.
#
#   rmp ci docs    in the build image (tools/dev_shell.sh ./rmp ci docs)
#
# On a tag it is strict, and the release needs it: a version whose
# documentation lies is not released. Anywhere else it only warns -- an API
# change lands here first and the docs follow it -- and the job passes.
#
#   RMP_DOCS   a checkout of rmp-docs (GitHub's workflow makes one with
#              actions/checkout); without it, the public repository's main
#              is cloned into build/rmp-docs, once. Its main, never a pinned
#              commit: the docs are what a reader reads today.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
# shellcheck source=tools/ci/stages.sh
. tools/ci/stages.sh
ci_trap

DOCS_REPOSITORY=https://github.com/omardev29/rmp-docs.git

STAGES=(
  "framework configure"
  "framework clone"
  "framework check"
)

# The compile tier compiles with the flags the framework's build gives an
# example, read from the configure-only lint preset's database.
docs_configure() {
  ci_stage "Configure"
  python3 tools/configure.py
  cmake --preset lint > /dev/null
}

docs_clone() {
  ci_stage "rmp-docs"
  if [ -z "${RMP_DOCS:-}" ] && [ ! -d build/rmp-docs/.git ]; then
    rm -rf build/rmp-docs
    git clone --depth 1 "$DOCS_REPOSITORY" build/rmp-docs < /dev/null
  fi
  local docs=${RMP_DOCS:-build/rmp-docs}
  [ -f "$docs/tools/build.py" ] \
    || ci_fail "$docs is not a checkout of rmp-docs: it has no tools/build.py"
  echo "rmp-docs at $(git -C "$docs" log -1 --format='%h %s' 2> /dev/null || echo "a commit git will not name here")"
}

docs_check() {
  ci_stage "The docs, against this commit"
  local docs=${RMP_DOCS:-build/rmp-docs} status=0
  python3 "$docs/tools/build.py" check --framework "$PWD" --tier compile || status=$?
  if [ "$status" -eq 0 ]; then
    return 0
  fi
  if ci_is_tag; then
    ci_fail "rmp-docs does not pass against this tag, and a release needs it to: the lines above say which page and why"
  fi
  ci_warning docs "rmp-docs does not pass against this commit; a tag of it would not be released. The lines above say which page and why."
}

ci_stages docs "$@"
