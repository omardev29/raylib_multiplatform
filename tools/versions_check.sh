#!/usr/bin/env bash
# Fail if the pinned versions have drifted apart.
#
# The problem this solves: a project can be perfectly pinned and still be
# lying, because the pins live in five files that nobody updates together —
# the Dockerfile in another repo, gradle-wrapper.properties, build.gradle, the
# workflow's image digest, and the docs. The docs rot first and quietly become
# fiction.
#
# So the docs are the source of truth here, and they are executable. The
# ```versions block in thirdparty/FROZEN_VERSIONS.md is parsed, and every value
# is compared against the file that actually controls it. Inside a container
# job it is ALSO compared against /etc/rmp-image-build.json — the manifest
# baked into the running build image — which is the check that catches the
# nastiest class of bug: Gradle asking for an SDK the image does not have.
#
# Usage:  tools/versions_check.sh          (from the repo root)
# Exit:   0 = consistent, 1 = drift (with a diff of what disagrees)

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

FROZEN=thirdparty/FROZEN_VERSIONS.md
IMAGE_MANIFEST=/etc/rmp-image-build.json

fails=0
checks=0

# --- parse the ```versions block -------------------------------------------
# A `key value` list, looked up by want() below. Not an associative array:
# those are bash 4, macOS runs this under bash 3.2, and `declare -A` there is
# "invalid option" and an empty table -- every check a DRIFT.
# The carriage return goes first: a checkout on Windows has CRLF endings
# (.gitattributes: eol=native), and "```versions\r" is not "```versions".
VERSIONS=$(awk '{ sub(/\r$/, "") } /^```versions$/{f=1;next} /^```$/{f=0} f && $1 != "" && $1 !~ /^#/' "$FROZEN")

# The value for a key, or nothing. The last line for a key wins.
want() {
    printf '%s\n' "$VERSIONS" | awk -v k="$1" '
        $1 == k { v = $0; sub(/^[ \t]*[^ \t]+[ \t]+/, "", v); sub(/[ \t]+$/, "", v); found = 1 }
        END { if (found) print v }'
}

if [ -z "$VERSIONS" ]; then
    echo "FAIL: no \`\`\`versions block found in $FROZEN"
    exit 1
fi

# check <label> <expected-key> <actual-value>
check() {
    # Without the CR a Windows checkout leaves at the end of a `(.*)$` match.
    local label="$1" key="$2" actual="${3%$'\r'}"
    local want
    want=$(want "$key")
    [ -n "$want" ] || want="<missing from FROZEN_VERSIONS.md>"
    checks=$((checks + 1))
    if [ "$want" = "$actual" ]; then
        printf '  ok    %-26s %s\n' "$label" "$actual"
    else
        printf '  DRIFT %-26s declared=%s  actual=%s\n' "$label" "$want" "$actual"
        fails=$((fails + 1))
    fi
}

# Pull `key value` style settings out of a Gradle file, tolerating both
# `compileSdk 36` and `compileSdk = 36`, quoted or not.
gradle_val() {
    sed -nE "s/^[[:space:]]*$2[[:space:]]*=?[[:space:]]*'?\"?([^'\"[:space:]]+)'?\"?.*/\1/p" "$1" \
        | sed -n 1p
}

echo "== Android (raymob/) =="
APP=raymob/app/build.gradle
check "compileSdk"        android_compile_sdk  "$(gradle_val $APP compileSdk)"
check "targetSdk"         android_target_sdk   "$(gradle_val $APP targetSdk)"
# minSdk now comes from rmp.toml, so it is read from the
# generated properties rather than from build.gradle — where the line is now
# `Integer.parseInt(project.properties[...])` and the old regex would happily
# report the literal `project.properties[` as the version, forever.
GEN_PROPS=raymob/generated.properties
if [ -r "$GEN_PROPS" ]; then
    check "minSdk" android_min_sdk \
        "$(sed -nE 's/^app\.min_sdk=(.*)$/\1/p' "$GEN_PROPS" | sed -n 1p)"
else
    echo "  skip  minSdk                     $GEN_PROPS not generated yet (run tools/configure.py)"
fi
check "buildToolsVersion" android_build_tools  "$(gradle_val $APP buildToolsVersion)"
check "ndkVersion"        android_ndk          "$(gradle_val $APP ndkVersion)"
# The externalNativeBuild `version` line, not the CMakeLists path above it.
check "externalNativeBuild cmake" android_sdk_cmake \
    "$(awk '/externalNativeBuild/,/^    }/' $APP | sed -nE "s/^[[:space:]]*version[[:space:]]*'([^']+)'.*/\1/p" | sed -n 1p)"
check "AGP" agp \
    "$(sed -nE "s/.*com\.android\.application' version '([^']+)'.*/\1/p" raymob/build.gradle | sed -n 1p)"
check "play-services-ads" play_services_ads \
    "$(sed -nE "s/.*com\.google\.android\.gms:play-services-ads:([0-9.]+)'.*/\1/p" $APP | sed -n 1p)"

echo "== Gradle wrapper =="
WRAP=raymob/gradle/wrapper/gradle-wrapper.properties
check "gradle"        gradle        "$(sed -nE 's#.*/gradle-([0-9.]+)-bin\.zip.*#\1#p' $WRAP | sed -n 1p)"
check "gradle sha256" gradle_sha256 "$(sed -nE 's/^distributionSha256Sum=(.*)$/\1/p' $WRAP | sed -n 1p)"

# The formatter and the linter, checked against the binary that is actually on
# PATH rather than against another file. This is the one check here that
# compares a pin to reality, and it is the one that matters most day to day: a
# clang-format one minor version out reformats files that were already correct
# and every diff becomes noise. Skipped where the tools are not installed —
# most jobs have no reason to.
echo "== clang tooling (if installed) =="
# The framework's own pin: its lint job formats and its tidy job lints with
# exactly this version. A game made with `rmp new` formats with whatever clang-format its
# author has -- a Windows runner, or a laptop, ships another one -- so there
# the pin is not the game's to keep. tests/configure_test.py is how rmp tells
# the framework from a game, and this asks the same question.
if [ ! -f tests/configure_test.py ]; then
    printf '  skip  %-26s a game formats with the clang-format it has\n' "clang-format/clang-tidy"
else
    for tool in clang-format clang-tidy; do
        key="${tool//-/_}"
        if command -v "$tool" >/dev/null 2>&1; then
            check "$tool" "$key" \
                "$("$tool" --version | sed -nE 's/.*version ([0-9]+\.[0-9]+\.[0-9]+).*/\1/p' | sed -n 1p)"
        else
            printf '  skip  %-26s not installed here\n' "$tool"
        fi
    done
fi

echo "== Build image pin (workflows) =="
# canary.yml is excluded from both checks below, deliberately and by name. Its
# entire purpose is to run the pipeline against the FLOATING `:latest` image to
# find out what is about to break, so the two rules here — "exactly one digest"
# and "never :latest" — are exactly wrong for it. Without this exclusion the
# canary would fail the lint job on the day it was added.
# The development container runs the same image, so it is read with them.
# So does GitLab's pipeline, whose config job runs in it.
WORKFLOWS=$(find .github/workflows -name '*.yml' ! -name 'canary.yml'
            find .devcontainer -name 'devcontainer.json' 2>/dev/null || true
            find . -maxdepth 1 -name '.gitlab-ci.yml' 2>/dev/null || true)

# Every container job must pin the same digest, and it must be the declared one.
# A while-read loop and not mapfile: mapfile is bash 4, and macOS ships bash 3.2
# and always will — bash went GPLv3 and Apple stopped updating it. `rmp test`
# has to run on a Mac without anybody installing a newer shell first.
DIGESTS=()
# shellcheck disable=SC2086
while IFS= read -r _digest; do
    DIGESTS+=("$_digest")
done < <(grep -hoE 'rmp-image-build@sha256:[0-9a-f]{64}' $WORKFLOWS \
          | sed 's/.*@//' | sort -u)
if [ ${#DIGESTS[@]} -eq 0 ]; then
    echo "  DRIFT build image             no digest-pinned image found in .github/workflows/"
    fails=$((fails + 1)); checks=$((checks + 1))
elif [ ${#DIGESTS[@]} -gt 1 ]; then
    echo "  DRIFT build image             workflows disagree: ${DIGESTS[*]}"
    fails=$((fails + 1)); checks=$((checks + 1))
else
    check "build image digest" build_image_digest "${DIGESTS[0]}"
fi

# A `:latest` reference anywhere defeats the whole point — outside the canary.
# shellcheck disable=SC2086
if grep -qE 'rmp-image-build:latest' $WORKFLOWS; then
    echo "  DRIFT build image             a :latest reference is still present (use the digest)"
    fails=$((fails + 1)); checks=$((checks + 1))
fi

echo "== Alpine run image pin (musl-x64-run) =="
# The Alpine that musl-x64-run starts the musl binary on: rmp-image-run-alpine,
# built in the image repository from alpine/. The same two rules as the build
# image -- one digest across the workflows, the declared one, and never
# :latest -- over the same files, canary.yml excluded for the same reason.
RUN_DIGESTS=()
# shellcheck disable=SC2086
while IFS= read -r _digest; do
    RUN_DIGESTS+=("$_digest")
done < <(grep -hoE 'rmp-image-run-alpine@sha256:[0-9a-f]{64}' $WORKFLOWS \
          | sed 's/.*@//' | sort -u)
if [ ${#RUN_DIGESTS[@]} -eq 0 ]; then
    echo "  DRIFT run image               no digest-pinned rmp-image-run-alpine in .github/workflows/"
    fails=$((fails + 1)); checks=$((checks + 1))
elif [ ${#RUN_DIGESTS[@]} -gt 1 ]; then
    echo "  DRIFT run image               workflows disagree: ${RUN_DIGESTS[*]}"
    fails=$((fails + 1)); checks=$((checks + 1))
else
    check "run image digest" run_alpine_digest "${RUN_DIGESTS[0]}"
    # Agreeing is not the same as published: all zeros is the placeholder,
    # and musl-x64-run fails on it until the real digest is pinned.
    case "${RUN_DIGESTS[0]#sha256:}" in
        *[!0]*) ;;
        *) printf '  note  %-26s %s\n' "run image digest" \
               "the placeholder: musl-x64-run fails until rmp-image-run-alpine is published and pinned" ;;
    esac
fi

# shellcheck disable=SC2086
if grep -qE 'rmp-image-run-alpine:latest' $WORKFLOWS; then
    echo "  DRIFT run image               a :latest reference is present (use the digest)"
    fails=$((fails + 1)); checks=$((checks + 1))
fi

echo "== riscv64 build image pin (the RISE job) =="
# The image the linux-riscv64-glibc job builds in on a RISE RISC-V runner:
# rmp-image-build-riscv64, built ON RISE in the image repository from riscv64/.
# The same rules again: one digest across the workflows, the declared one, and
# never :latest.
RISCV_DIGESTS=()
# shellcheck disable=SC2086
while IFS= read -r _digest; do
    RISCV_DIGESTS+=("$_digest")
done < <(grep -hoE 'rmp-image-build-riscv64@sha256:[0-9a-f]{64}' $WORKFLOWS \
          | sed 's/.*@//' | sort -u)
if [ ${#RISCV_DIGESTS[@]} -eq 0 ]; then
    echo "  DRIFT riscv64 image           no digest-pinned rmp-image-build-riscv64 in .github/workflows/"
    fails=$((fails + 1)); checks=$((checks + 1))
elif [ ${#RISCV_DIGESTS[@]} -gt 1 ]; then
    echo "  DRIFT riscv64 image           workflows disagree: ${RISCV_DIGESTS[*]}"
    fails=$((fails + 1)); checks=$((checks + 1))
else
    check "riscv64 image digest" build_riscv64_digest "${RISCV_DIGESTS[0]}"
    case "${RISCV_DIGESTS[0]#sha256:}" in
        *[!0]*) ;;
        *) printf '  note  %-26s %s\n' "riscv64 image digest" \
               "not published yet: the RISE job fails, and the cross build ships, until it is pinned" ;;
    esac
fi

# shellcheck disable=SC2086
if grep -qE 'rmp-image-build-riscv64:latest' $WORKFLOWS; then
    echo "  DRIFT riscv64 image           a :latest reference is present (use the digest)"
    fails=$((fails + 1)); checks=$((checks + 1))
fi

# --- the check that actually matters, when we can make it ------------------
if [ -r "$IMAGE_MANIFEST" ]; then
    echo "== Running build image ($IMAGE_MANIFEST) =="
    m() { sed -nE "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"([^\"]*)\".*/\1/p" "$IMAGE_MANIFEST" | sed -n 1p; }

    # The host toolchain the Linux jobs compile with. Unchecked until now, and
    # the cost of that is specific: tools/linux_build.sh uses the image's zig
    # only `if [ "$(zig version)" = "$VERSION" ]` and otherwise curls 45 MB from
    # ziglang.org, and tools/upx_pack.sh does the same for upx. Both are the
    # laptop fallback and both were SILENT in CI, so an image that drifted off
    # the pin turned every Linux job into a download -- the one thing the image
    # exists to prevent.
    check "image apt snapshot"        apt_snapshot        "$(m apt_snapshot)"
    check "image ubuntu"              ubuntu              "$(m ubuntu)"
    check "image cmake"               cmake               "$(m cmake)"
    check "image ninja"               ninja_linux         "$(m ninja)"
    check "image zig"                 zig                 "$(m zig)"
    check "image upx"                 upx                 "$(m upx)"
    check "image emscripten"          emscripten          "$(m emscripten)"
    check "image actionlint"          actionlint          "$(m actionlint)"
    check "image butler"              butler              "$(m butler)"
    # One value, two names: the image calls the clang bundle clang_tools, the
    # frozen block names the two binaries the lint and tidy jobs actually run.
    check "image clang tooling"       clang_format        "$(m clang_tools)"

    # ZIG_WARM_GLIBC is not a pin of its own -- it is a COPY of [linux] glibc,
    # baked into the image so zig's libc++ cache is already warm for the glibc
    # this project targets. Warming for the wrong one buys nothing and nothing
    # says so: the build still works, it is just slower for a reason no log
    # mentions. This is the one comparison that catches it.
    checks=$((checks + 1))
    want_glibc=$(python3 tools/configure.py --print-glibc)
    if [ "$(m zig_warm_glibc)" = "$want_glibc" ]; then
        printf '  ok    %-26s %s\n' "image zig_warm_glibc" "$want_glibc"
    else
        printf '  DRIFT %-26s [linux] glibc=%s, image warmed %s\n' \
               "image zig_warm_glibc" "$want_glibc" "$(m zig_warm_glibc)"
        fails=$((fails + 1))
    fi

    # The test toolchain: LLVM (coverage, the sanitizer and libFuzzer
    # runtimes), cppcheck, valgrind, Mull, and the Python test tools. On both
    # architectures.
    check "image llvm"                llvm                "$(m llvm)"
    check "image cppcheck"            cppcheck            "$(m cppcheck)"
    check "image valgrind"            valgrind            "$(m valgrind)"
    check "image mull"                mull                "$(m mull)"
    check "image hypothesis"          hypothesis          "$(m hypothesis)"
    check "image mutmut"              mutmut              "$(m mutmut)"
    check "image pytest"              pytest              "$(m pytest)"

    # The toolchains of tcc's Debug C and of the Windows build made on Linux.
    check "image tcc commit"          tcc_commit          "$(m tcc_commit)"
    check "image tcc"                 tcc                 "$(m tcc)"
    check "image mingw gcc"           mingw_gcc           "$(m mingw_gcc)"
    check "image lld"                 lld                 "$(m lld)"
    check "image xwin"                xwin                "$(m xwin)"
    if [ "$(m arch)" = amd64 ]; then
        check "image wine"                wine                "$(m wine)"
    else
        printf '  skip  %-26s Wine is amd64-only; this image is %s\n' "image wine" "$(m arch)"
    fi

    # The Gradle home the Android job builds --offline from, warmed for this
    # wrapper, this AGP and this AdMob SDK -- amd64 only, where the Android
    # job runs. A pin bumped here and not in the image is a build that would
    # go to the network for it, and with --offline a build that fails.
    if [ "$(m arch)" = amd64 ]; then
        check "image gradle"              gradle              "$(m gradle)"
        check "image agp"                 agp                 "$(m agp)"
        check "image play_services_ads"   play_services_ads   "$(m play_services_ads)"
    else
        printf '  skip  %-26s the Gradle home is amd64-only; this image is %s\n' \
               "image gradle/agp/ads" "$(m arch)"
    fi

    check "image android_platform"    android_platform    "$(m android_platform)"
    check "image android_build_tools" android_build_tools "$(m android_build_tools)"
    check "image android_ndk"         android_ndk         "$(m android_ndk)"
    check "image android_sdk_cmake"   android_sdk_cmake   "$(m android_sdk_cmake)"
    # compileSdk N needs platforms;android-N present in the image, or AGP will
    # silently try to download it at job time and the "frozen" claim is void.
    want_plat="android-$(want android_compile_sdk)"
    checks=$((checks + 1))
    if [ "$(m android_platform)" = "$want_plat" ]; then
        printf '  ok    %-26s %s\n' "image serves compileSdk" "$want_plat"
    else
        printf '  DRIFT %-26s gradle wants %s, image has %s\n' \
               "image serves compileSdk" "$want_plat" "$(m android_platform)"
        fails=$((fails + 1))
    fi
else
    echo "== Running build image =="
    echo "  skip  $IMAGE_MANIFEST not present (not inside the build image)"
fi

echo
if [ "$fails" -eq 0 ]; then
    echo "PASS: $checks checks, everything agrees with $FROZEN"
    exit 0
fi
echo "FAIL: $fails of $checks checks drifted."
echo "Either fix the file that drifted, or update $FROZEN if the new value is intended."
exit 1
