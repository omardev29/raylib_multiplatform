#!/usr/bin/env bash
# The Android target: a debug APK, and the release AAB signed with the
# developer's upload key -- or, without one, with a throwaway key made for the
# run and named so that it can never pass for a publishable bundle.
#
#   rmp ci android build    in the build image (its Android SDK and NDK, and a
#                           Gradle home warmed for the wrapper): both builds,
#                           what they are checked, and the release `rmp
#                           package android` makes
#   rmp ci android gradle   `build`'s first question alone: does the image
#                           carry the Gradle the wrapper asks for? Its answer is
#                           the output `offline`: --offline, or nothing when
#                           [android] gradle_offline = false
#   rmp ci android guard    whatever `build` did: Gradle put back the sources
#                           it rewrote
#
# The AAB is built on EVERY run, not only when a signing key exists. It used
# to wait for one, which meant that here and in every fork the bundle was
# never built at all -- and it is the one artifact nobody can afford to build
# first on release day.
#
# The upload key, from the service's secrets, never from rmp.toml:
#   ANDROID_KEYSTORE_BASE64    base64 -w0 your-upload-keystore.jks
#   ANDROID_KEYSTORE_PASSWORD
#   ANDROID_KEY_ALIAS
#   ANDROID_KEY_PASSWORD
#   ANDROID_SIGNER_CN          (a variable, not a secret) your upload key's CN,
#                              which a release must be signed by
#
# What it leaves: the debug APK, and the AAB -- renamed *-NOT-FOR-PLAY.aab
# when the throwaway key signed it -- under raymob/app/build/outputs/, and
# the output `signing` (release or ci) that says which.

set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/ci/lib.sh
. tools/ci/lib.sh
ci_trap

usage() {
  echo "usage: rmp ci android build | gradle | guard"
  exit 2
}

BUNDLES=raymob/app/build/outputs/bundle/release

# --offline when the image's Gradle home has what the wrapper wants; nothing
# when [android] gradle_offline = false asks for the network.
gradle_offline() {
  local offline
  offline=$(sed -n 's/^gradle\.offline=//p' raymob/generated.properties)
  case "$offline" in
    true) ;;
    false)
      ci_warning "Gradle downloads" "[android] gradle_offline = false: Gradle downloads what the build image does not carry, so this job needs the network." >&2
      return 0 ;;
    *) ci_fail "raymob/generated.properties says gradle.offline=[$offline]; tools/configure.py writes true or false there" ;;
  esac
  # --offline does not reach the WRAPPER, which would still fetch its
  # distribution, so this asks first whether the one it wants is in the
  # image -- by the wrapper's own rule, read out of gradle-wrapper.jar: the
  # folder it names after a hash of distributionUrl, the .ok marker it leaves
  # after unpacking, and in it one Gradle with one launcher jar. Its status
  # is asked for by name: this runs inside $( ), where bash does not carry
  # `set -e`, and a refusal followed by the echo below would read as --offline.
  python3 - >&2 <<'PY' || return 1
import hashlib
import os
import re
import sys
import urllib.parse
from pathlib import Path

home = os.environ.get("GRADLE_USER_HOME", "")
if not home:
    sys.exit("FAIL: GRADLE_USER_HOME is not set, so this build image carries no warmed "
             "Gradle home. Build with one that does, or set [android] gradle_offline = false.")
props = {}
for line in Path("raymob/gradle/wrapper/gradle-wrapper.properties").read_text().splitlines():
    key, sep, value = line.partition("=")
    if sep and not line.lstrip().startswith("#"):
        props[key.strip()] = re.sub(r"\\(.)", r"\1", value.strip())
for key in ("distributionBase", "zipStoreBase"):
    if props.get(key) != "GRADLE_USER_HOME":
        sys.exit(f"FAIL: gradle-wrapper.properties has {key}={props.get(key)}; the "
                 "image's Gradle is under GRADLE_USER_HOME, so the wrapper would not look there.")
# Download.safeUri and PathAssembler, in gradle-wrapper.jar: the URL without
# its user info, its MD5 in base 36, under the zip's name.
url = urllib.parse.urlsplit(props["distributionUrl"])
safe = url._replace(netloc=url.netloc.rpartition("@")[2]).geturl()
number = int(hashlib.md5(safe.encode()).hexdigest(), 16)
digits = "0123456789abcdefghijklmnopqrstuvwxyz"
hashed = ""
while number:
    number, rest = divmod(number, 36)
    hashed = digits[rest] + hashed
zip_name = url.path.rpartition("/")[2]
folder = f"{zip_name.rpartition('.')[0]}/{hashed}"
dist = Path(home) / props["distributionPath"] / folder
marker = Path(home) / props["zipStorePath"] / folder / (zip_name + ".ok")
homes = sorted(p for p in dist.iterdir() if p.is_dir()) if dist.is_dir() else []
jars = [j for h in homes for j in (h / "lib").glob("gradle-launcher-*.jar")]
if not marker.is_file() or len(homes) != 1 or len(jars) != 1:
    sys.exit(f"FAIL: the image does not carry the Gradle the wrapper asks for, {safe}.\n"
             f"  The wrapper looks in {dist} and wants {marker.name} there, one "
             f"folder in it and one lib/gradle-launcher-*.jar in that; it found "
             f"{'the marker' if marker.is_file() else 'no marker'}, {len(homes)} "
             f"folder(s) and {len(jars)} launcher jar(s), so it would download.\n"
             "  Bump the build image to one warmed for this wrapper, or set "
             "[android] gradle_offline = false.")
print(f"ok    {safe}\n      is in the image, at {homes[0]}")
PY
  echo --offline
}

# The one .aab Gradle left: exactly one, or the checks below would read a
# stale one, or none.
the_bundle() {
  local found
  found=$(find "$BUNDLES" -name '*.aab' 2> /dev/null | sort)
  [ -n "$found" ] || ci_fail "Gradle left no .aab in $BUNDLES"
  [ "$(printf '%s\n' "$found" | wc -l | tr -d ' ')" = 1 ] \
    || ci_fail "more than one .aab in $BUNDLES: $found"
  printf '%s\n' "$found"
}

# Gradle and every library the app builds with come from the image's Gradle
# home, and Gradle runs --offline from it: a library the image lacks fails
# the build at once, by name.
OFFLINE=""
gradle() {
  ci_stage "Gradle, from the image"
  OFFLINE=$(gradle_offline)
  ci_output offline "$OFFLINE"
}

build() {
  local apk list mode bundle signer expect apksigner aab
  mkdir -p "$CI_DIR"   # jarsigner's and keytool's answers are read from files there
  ci_stage "Build image manifest"
  cat /etc/rmp-image-build.json 2> /dev/null || echo "(not in the build image: no /etc/rmp-image-build.json)"

  # rmp.toml becomes gradle.properties, the launcher icons and the CMake
  # config; Gradle never runs CMake's configure, so it is spelled out.
  # --require-icons: Android is the one platform whose icons need real
  # resampling (five densities, a circular variant and an adaptive
  # foreground), so a missing Pillow is a failure here, not a warning.
  ci_stage "Generate configuration"
  python3 tools/configure.py --require-icons

  # Gradle asking for an SDK platform the image does not carry would download
  # it at job time, and "nothing is downloaded" would quietly be false.
  ci_stage "Check pinned versions agree"
  bash tools/versions_check.sh

  gradle

  ci_stage "Build debug APK"
  chmod +x raymob/gradlew
  # shellcheck disable=SC2086 # empty, or the one word --offline
  (cd raymob && ./gradlew assembleDebug --no-daemon $OFFLINE < /dev/null)

  # The listing is read once and grepped from a variable: `unzip -l | grep -q`
  # under pipefail fails a good APK when grep stops reading first.
  ci_stage "The APK has a manifest and a native library"
  apk=$(find raymob/app/build/outputs/apk/debug -name '*.apk' | sort | sed -n 1p)
  [ -s "$apk" ] || ci_fail "no debug APK, or an empty one"
  echo "ok: $apk ($(wc -c < "$apk" | tr -d ' ') bytes)"
  list=$(unzip -l "$apk")
  grep -q "AndroidManifest.xml" <<< "$list" || ci_fail "$apk has no AndroidManifest.xml"
  grep -q "\.so" <<< "$list" || ci_fail "$apk has no native .so"
  echo "PASS: APK checks"

  ci_stage "Prepare signing key"
  rm -f raymob/release.keystore
  if [ -n "${ANDROID_KEYSTORE_BASE64:-}" ]; then
    printf '%s' "$ANDROID_KEYSTORE_BASE64" | base64 -d > raymob/release.keystore
    mode=release
    echo "Using the configured upload key."
  else
    # Throwaway key, made fresh every run and never reused. Its CN is
    # asserted below, which is what stops a CI-signed bundle passing itself
    # off as a real one.
    keytool -genkeypair \
      -keystore raymob/release.keystore -storetype PKCS12 \
      -alias ci-throwaway -keyalg RSA -keysize 2048 -validity 3650 \
      -storepass ci-throwaway -keypass ci-throwaway \
      -dname "CN=CI THROWAWAY NOT FOR PLAY, OU=CI, O=raylib-template, C=ZZ"
    mode=ci
    ci_warning "Throwaway signature" "No ANDROID_KEYSTORE_BASE64 secret; signing the AAB with a throwaway CI key. It is NOT publishable to Google Play."
  fi
  ci_output signing "$mode"
  # An absolute path: Gradle resolves a relative file() against raymob/app.
  export ANDROID_KEYSTORE_FILE="$PWD/raymob/release.keystore"
  export ANDROID_KEYSTORE_PASSWORD=${ANDROID_KEYSTORE_PASSWORD:-ci-throwaway}
  export ANDROID_KEY_ALIAS=${ANDROID_KEY_ALIAS:-ci-throwaway}
  export ANDROID_KEY_PASSWORD=${ANDROID_KEY_PASSWORD:-ci-throwaway}

  ci_stage "Build release AAB"
  rm -rf "$BUNDLES"
  # shellcheck disable=SC2086 # empty, or the one word --offline
  (cd raymob && ./gradlew bundleRelease --no-daemon $OFFLINE < /dev/null)
  bundle=$(the_bundle)

  # Every native library in the bundle, one per ABI, as a device of that ABI
  # installs it, each held to its android/<abi> line in tools/size_budget.txt.
  ci_stage "Within its size budget"
  python3 tools/size_check.py android "$bundle"

  # What rmp.toml says, read back out of the bundle's manifest as Gradle
  # wrote it: [android] application_id, min_sdk, gl_version, permissions and
  # features, and [window] orientation.
  ci_stage "The bundle is what rmp.toml says"
  python3 tools/toml_check.py android "$bundle"

  # Gradle never passed PRODUCTION_BUILD, so raymob's CMake took its debug
  # branch for the release too: every release was -O0 with _DEBUG. This
  # reads what the compiler was told, from AGP's compile database.
  ci_stage "The release was compiled as a release"
  python3 tools/android_release_check.py raymob/app/.cxx

  ci_stage "The AAB is well-formed and correctly signed"
  [ -s "$bundle" ] || ci_fail "$bundle is empty"
  echo "ok: $bundle ($(wc -c < "$bundle" | tr -d ' ') bytes)"
  grep -q "BundleConfig.pb" <<< "$(unzip -l "$bundle")" || ci_fail "$bundle has no BundleConfig.pb"
  # A signature block present is not a signature that verifies, or whose it
  # is: jarsigner checks the first, keytool names the second. Both are read
  # from files, never through a pipe: `keytool | grep -m1` under pipefail
  # once left the signer EMPTY, and an empty signer "was not the throwaway".
  jarsigner -verify -strict "$bundle" > "$CI_DIR/jarsigner.txt" 2>&1 \
    || echo "jarsigner: status $? (read below)"
  cat "$CI_DIR/jarsigner.txt"
  grep -q "jar verified" "$CI_DIR/jarsigner.txt" || ci_fail "the AAB's signature does not verify"
  keytool -printcert -jarfile "$bundle" > "$CI_DIR/cert.txt"
  signer=$(grep -m1 "Owner:" "$CI_DIR/cert.txt" || echo "")
  echo "signer: $signer"
  if [ -z "$signer" ]; then
    head -40 "$CI_DIR/cert.txt"
    ci_fail "keytool printed no Owner line, so there is nothing to check"
  fi
  case "$mode" in
    release)
      # A real key must not be the throwaway one: that would mean the secret
      # was empty and a CI signature shipped in silence.
      if grep -q "CI THROWAWAY" <<< "$signer"; then
        ci_fail "the upload key was given, and the bundle is signed with the throwaway CI key"
      fi
      # "jar verified" is a PREFIX of "jar verified, with signer errors". On
      # the throwaway key that is expected (it is self-signed); on an upload
      # key it means Play is going to refuse it anyway.
      if grep -q "with signer errors" "$CI_DIR/jarsigner.txt"; then
        grep -A5 "with signer errors" "$CI_DIR/jarsigner.txt"
        ci_fail "the upload key was given, and jarsigner reports signer errors"
      fi
      # The POSITIVE assertion: "not the throwaway" passes for every wrong key
      # in the world; this names the key that is supposed to be there.
      expect=${ANDROID_SIGNER_CN:-}
      if [ -n "$expect" ]; then
        grep -qF "CN=$expect" <<< "$signer" \
          || ci_fail "the bundle is signed by [$signer], and ANDROID_SIGNER_CN says CN=$expect"
        echo "PASS: AAB verified and signed with CN=$expect"
      else
        ci_warning "ANDROID_SIGNER_CN" "Set the variable ANDROID_SIGNER_CN to your upload key's CN. Without it this job can only check that the signer is not the throwaway key, which every wrong key also passes."
        echo "PASS: AAB verified and signed with a key that is not the CI throwaway"
      fi ;;
    *)
      grep -q "CI THROWAWAY" <<< "$signer" \
        || ci_fail "no upload key was given, and the signer is not the throwaway key"
      # "with signer errors" is EXPECTED here and is not checked: the
      # throwaway key is self-signed, so there is no chain to validate.
      echo "PASS: AAB verified (throwaway CI signature, not publishable)" ;;
  esac

  # What a developer types to make this release on their own machine: `rmp
  # package android`, with their upload key in the same four variables. It
  # runs Gradle again over the build above and must leave a signed .aab and
  # .apk in build/package/.
  ci_stage "rmp package android makes the signed release"
  ./rmp package android
  aab=$(find build/package -maxdepth 1 -name '*-android.aab' | sort | sed -n 1p)
  apk=$(find build/package -maxdepth 1 -name '*-android.apk' | sort | sed -n 1p)
  [ -s "$aab" ] || ci_fail "rmp package android left no build/package/*-android.aab"
  [ -s "$apk" ] || ci_fail "rmp package android left no build/package/*-android.apk"
  jarsigner -verify -strict "$aab" > "$CI_DIR/package-aab.txt" 2>&1 \
    || echo "jarsigner: status $? (read below)"
  grep -q "jar verified" "$CI_DIR/package-aab.txt" \
    || { cat "$CI_DIR/package-aab.txt"; ci_fail "$aab does not verify"; }
  apksigner=$(find "$ANDROID_HOME/build-tools" -name apksigner -type f | sort | tail -1)
  [ -n "$apksigner" ] || ci_fail "no apksigner under $ANDROID_HOME/build-tools"
  "$apksigner" verify --print-certs "$apk"
  echo "PASS: rmp package android: $aab and $apk, both signed"

  # Only a bundle the upload key signed keeps its name, and only that name is
  # attached to a release: a throwaway-signed bundle physically cannot be one.
  if [ "$mode" != release ]; then
    ci_stage "Name the CI-signed AAB"
    bundle=$(the_bundle)
    mv "$bundle" "${bundle%.aab}-NOT-FOR-PLAY.aab"
    ls -la "$BUNDLES"
  fi
}

# raymob's preBuild rewrites tracked sources in place (package renames in
# thirdparty/raymob/*.c and app/src/main/java/**) and only puts them back in
# gradle.buildFinished. A cancelled, timed-out or killed build leaves the
# working tree quietly changed, and the NEXT build "restores" the wrong thing.
guard() {
  local status=0
  ci_stage "Gradle restored the sources it rewrote"
  git diff --exit-code -- \
    thirdparty/raymob \
    raymob/app/src/main/java \
    raymob/app/proguard-rules.pro \
    || status=$?
  # 1 is a difference; anything else is git failing to look, which is not
  # a clean tree either, and not the same news.
  case "$status" in
    0) echo "PASS: working tree clean" ;;
    1) ci_fail "Gradle left the working tree modified (preBuild rewrite not restored)" ;;
    *) ci_fail "git could not compare the working tree (status $status, said above): is this a checkout git trusts?" ;;
  esac
}

case "${1:-}" in
  build) shift; build "$@" ;;
  gradle) shift; gradle "$@" ;;
  guard) shift; guard "$@" ;;
  *) usage ;;
esac
