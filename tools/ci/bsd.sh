#!/usr/bin/env bash
# The FreeBSD, OpenBSD and NetBSD jobs, on the machine that starts their VM.
#
#   rmp ci bsd prepare OS ARCH                  before the VM: this machine can
#                                               hold it, and the configuration
#                                               the VM builds with is written
#   rmp ci bsd finish TARGET OS ARCH [NAME]     after it: the VM ran its script
#                                               to the end, and what it built is
#                                               packed, measured and read back
#
# What runs INSIDE the VM is tools/ci/bsd_vm.sh: POSIX sh, because none of the
# three images has bash or Python. OS is freebsd, openbsd or netbsd and ARCH is
# x86-64 or arm64, as cross-platform-actions names them; TARGET is the
# release's name for it (freebsd-x64, ...).

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

# THE VM, and the one place its size is said: the VM step of _bsd.yml reads it
# from `prepare`'s outputs. Two cores and 6 GiB build the three trees the VM
# builds (the release, the headless release and the sanitized debug).
VM_CPUS=2
VM_MEMORY_GIB=6
# What the machine needs beside the VM: QEMU's own threads and memory, the
# runner's agent, and the page cache rsync copies the workspace through. A
# machine with less than this does not fail the job when the VM fills it --
# the kernel's OOM killer takes QEMU or the runner's agent, and the job dies as
# "The runner has received a shutdown signal" or "lost communication with the
# server", saying nothing of why.
HOST_SPARE_CPUS=1
HOST_SPARE_MEMORY_GIB=2
# The VM's disk image, the packages it installs and the three build trees,
# which are copied back into the workspace after each step.
HOST_DISK_GIB=8

# Where the machine is read, and the stand-ins tests/ hand it (RMP_CI_*):
# its memory, its KVM device, and -- in prepare() -- its cores, its free space
# and its architecture.
MEMINFO=${RMP_CI_MEMINFO:-/proc/meminfo}
KVM=${RMP_CI_KVM:-/dev/kvm}

host_arch() {
  case "${RMP_CI_MACHINE:-$(uname -m)}" in
    x86_64|amd64) echo x86-64 ;;
    aarch64|arm64) echo arm64 ;;
    *) uname -m ;;
  esac
}

# Whole GiB, rounded down, from KiB: a machine is held to what it has.
gib() { echo $(($1 / 1048576)); }

prepare() {
  local os=${1:?usage: rmp ci bsd prepare OS ARCH} arch=${2:?usage: rmp ci bsd prepare OS ARCH}
  case "$os" in freebsd|openbsd|netbsd) ;; *) ci_fail "no BSD called '$os': freebsd, openbsd or netbsd" ;; esac
  case "$arch" in x86-64|arm64) ;; *) ci_fail "no VM architecture '$arch': x86-64 or arm64" ;; esac

  ci_stage "This machine can hold a $os $arch VM"
  local cpus mem_kib disk_kib host kvm need_cpus need_mem bad=""
  cpus=${RMP_CI_CPUS:-$(getconf _NPROCESSORS_ONLN)}
  mem_kib=$(awk '/^MemTotal:/ { print $2 }' "$MEMINFO")
  disk_kib=${RMP_CI_DISK_KIB:-$(df -Pk . | awk 'NR == 2 { print $4 }')}
  host=$(host_arch)
  need_cpus=$((VM_CPUS + HOST_SPARE_CPUS))
  need_mem=$((VM_MEMORY_GIB + HOST_SPARE_MEMORY_GIB))
  [ -n "$mem_kib" ] || ci_fail "could not read this machine's memory from $MEMINFO"
  [ -n "$disk_kib" ] || ci_fail "could not read the free space of $PWD"

  if [ -c "$KVM" ]; then kvm="yes"; else kvm="no"; fi
  printf '  the VM        %s cores, %s GiB of memory\n' "$VM_CPUS" "$VM_MEMORY_GIB"
  printf '  this machine  %s cores, %s GiB of memory, %s GiB free here, %s, %s: %s\n' \
    "$cpus" "$(gib "$mem_kib")" "$(gib "$disk_kib")" "$host" "$KVM" "$kvm"

  if [ "$cpus" -lt "$need_cpus" ]; then
    bad="$bad
  - $cpus cores, and the VM takes $VM_CPUS with $HOST_SPARE_CPUS more for QEMU and the runner: $need_cpus or more"
  fi
  if [ "$(gib "$mem_kib")" -lt "$need_mem" ]; then
    bad="$bad
  - $(gib "$mem_kib") GiB of memory, and the VM takes $VM_MEMORY_GIB with $HOST_SPARE_MEMORY_GIB more beside it: $need_mem GiB or more"
  fi
  if [ "$(gib "$disk_kib")" -lt "$HOST_DISK_GIB" ]; then
    bad="$bad
  - $(gib "$disk_kib") GiB free in $PWD, and the VM's disk and its three build trees need $HOST_DISK_GIB GiB"
  fi
  # A VM of this machine's own architecture runs at the processor's speed only
  # through KVM; without it QEMU translates every instruction, and a build of
  # minutes takes hours. A VM of the other architecture is translated whatever
  # this machine has, and the job's timeout is sized for that.
  if [ "$arch" = "$host" ] && [ "$kvm" = no ]; then
    bad="$bad
  - no $KVM: a VM of this machine's own architecture ($arch) runs at its speed only through KVM, and without it the build takes hours"
  fi
  if [ -n "$bad" ]; then
    echo "  This machine cannot hold the $os $arch VM:$bad"
    echo
    echo "  Started anyway, the VM would not fail the job: it would take the runner down"
    echo "  with it, or run for hours past the job's timeout. Run the BSD jobs on a runner"
    echo "  that is large enough -- GitHub's standard runners for a public repository are;"
    echo "  for a private one, a larger runner -- or leave them out of rmp.toml:"
    echo "  [targets] disabled = [\"bsd\"]."
    ci_summary "### $os $arch: this runner cannot hold the VM"
    ci_summary "$(printf '%s' "$bad" | sed 's/^  //')"
    ci_fail "this machine cannot hold the $os $arch VM (see above)"
  fi
  if [ "$arch" != "$host" ]; then
    echo "  ok    the $arch VM is translated by QEMU on this $host machine: slow, and the timeout allows for it"
  fi
  echo "  ok    this machine can hold the VM"
  ci_output vm_cpus "$VM_CPUS"
  ci_output vm_memory "${VM_MEMORY_GIB}G"

  # None of the three images ships Python, so CMake inside the VM cannot
  # generate this itself: it is written here, and cross-platform-actions
  # rsyncs the workspace in before each step, so what is written here is what
  # the VM builds with (the CMake hook degrades to "use what is generated").
  ci_stage "Generate the configuration the VM builds with"
  python3 tools/configure.py
}

finish() {
  local target=${1:?usage: rmp ci bsd finish TARGET OS ARCH [NAME]}
  local os=${2:?usage: rmp ci bsd finish TARGET OS ARCH [NAME]}
  local arch=${3:?usage: rmp ci bsd finish TARGET OS ARCH [NAME]}
  local name=${4:-$(ci_project_name)}
  local bin="build/release/$name"

  # The VM script has to have run all the way to its last line: OpenBSD's sh
  # has exited 0 on a syntax error, and a shell that stops early and exits 0
  # turns the job into a green that proves nothing. render_check.sh writes the
  # marker from inside itself, as the script's last act.
  ci_stage "The VM script reached its end"
  if [ ! -f build/memory/.rmp-render-complete ]; then
    echo "  the VM step reported success but did not reach its last line: something"
    echo "  stopped it early and the shell exited 0 anyway. Look at the end of the"
    echo "  VM step's output for where it stops."
    ci_fail "the VM script did not reach its end"
  fi
  echo "  ok    the VM script ran to completion"

  # `rmp` under OpenBSD's ksh, which is its /bin/sh too: the one shell family
  # no other job has (bsd_vm.sh ran it), read back here.
  if [ "$os" = openbsd ]; then
    ci_stage "rmp under ksh (OpenBSD)"
    [ -f build/ksh/help.txt ] || ci_fail "the ksh check in the VM left no output"
    echo "pythons in the VM: $(tr '\n' ' ' < build/ksh/pythons.txt)"
    cat build/ksh/help.txt
    grep -q '^usage: rmp' build/ksh/help.txt || ci_fail "ksh ./rmp help printed no usage"
    if grep -q '^exit ' build/ksh/help.txt; then ci_fail "ksh ./rmp help failed"; fi
    echo "  ok    rmp runs under OpenBSD's ksh"
  fi

  # The workspace comes back from the VM after each step, so build/ is here.
  ci_stage "Package $target"
  [ -f "$bin" ] || ci_fail "$bin did not come back from the VM"
  rm -rf package
  mkdir -p package/resources
  # LICENSES.txt: absent when [deploy] licenses = false, so not a hard cp.
  if [ -f cmake/generated/LICENSES.txt ]; then cp cmake/generated/LICENSES.txt package/; fi
  # resources.rres and nothing else, the same as every other archive -- or the
  # loose files, for a game in plain C. The pack is made in the VM, with a
  # packer built for it; if it is not here, the workspace did not come back,
  # and ship_resources.sh fails on that rather than ship another archive.
  sh tools/ship_resources.sh package
  # UPX packs the copy that ships, in package/, and leaves build/release/ the
  # binary the linker wrote, which the size budget reads. upx_pack.sh exits 0
  # where it does not apply -- not in [upx], no upx for this architecture, too
  # large -- and says "leaving the binary alone"; nothing hides its failures.
  cp "$bin" package/
  local ship="package/$name" before after upx_out
  before=$(wc -c < "$ship")
  upx_out=$(bash tools/upx_pack.sh "$target" "$ship")
  printf '%s\n' "$upx_out"
  after=$(wc -c < "$ship")
  if printf '%s' "$upx_out" | grep -q "leaving the binary alone"; then
    [ "$after" -eq "$before" ] || ci_fail "upx declined but the binary changed size ($before -> $after)"
    echo "  ok    upx did not apply to $target; the binary is untouched"
  else
    [ "$after" -lt "$before" ] \
      || ci_fail "upx ran on $target and the binary did not shrink ($before -> $after bytes): it packed the wrong file, or none"
    echo "  ok    upx packed the binary that goes in the zip ($before -> $after)"
  fi
  rm -f "bsd-$os-$arch-build.zip"
  (cd package && zip -qr "../bsd-$os-$arch-build.zip" .)
  echo "  packed bsd-$os-$arch-build.zip"

  # The binary as linked and the copy that ships, each held to its line in
  # tools/size_budget.txt (past 1.5% a warning, past 10% a failure).
  ci_stage "Within its size budget"
  python3 tools/size_check.py "$target" "$bin" "$ship"

  # What rmp.toml says, read back out of what ships: the backend, the title,
  # the modules left out and UPX.
  ci_stage "The binary is what rmp.toml says"
  python3 tools/toml_check.py "$target" "$bin" "$ship"
}

case "${1:-}" in
  prepare) shift; prepare "$@" ;;
  finish) shift; finish "$@" ;;
  *) echo "usage: rmp ci bsd prepare OS ARCH | finish TARGET OS ARCH [NAME]"; exit 2 ;;
esac
