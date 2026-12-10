#!/usr/bin/env bash
# Fail if a file under src/rmp/ or include/rmp/ reads the clock, the input
# devices, the screen or the global random state on its own.
#
# WHY THIS EXISTS. Every headless test in this repository is possible because
# the things that change between two runs — time, input, randomness — enter
# through a seam that a test can replace. A single new `GetFrameTime()` in the
# wrong file is enough to make a test flaky, and a flaky test teaches everyone
# to ignore the colour red. This is that rule, enforced.
#
# HOW IT IS ENFORCED. Not as "zero occurrences": a seam has to touch the real
# thing, and that is its job -- the clock in clock.cpp, the devices in
# input.cpp, the UI's own pointer, keys and typing in ui/context.cpp. So this
# is a RATCHET. The files below are the ones allowed, and the list may only
# get shorter. Any OTHER file that starts doing it fails the build. None of
# them is debt any more: the last one, the text field in ui/controls.cpp,
# reads what was typed through the UI's seam since phase 14.
#
# It also checks a SECOND rule, added after it cost a link error: inside rmp::,
# a raylib type whose name we have taken must be written with a leading `::`.
#
# Usage: tools/seam_check.sh          (from the repo root)

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" || exit 1

# The calls that make a run differ from the next one.
#
# It scans src/rmp AND include/rmp. It used to scan src/rmp only, and
# include/rmp/app.h carries the RMP_ENTRY_POINT / RMP_GAME macro bodies and the
# runner functions -- inline code that compiles into EVERY translation unit and
# was invisible to this.
#
# The list grew with it. GetScreenWidth/GetScreenHeight are here because the
# viewport is a thing a headless test has to be able to set; the gamepad, the
# character queue and the *Released half of the key and mouse API are here
# because they are the same seam as their *Down and *Pressed twins and were
# simply missed; IsWindowReady because "is there a window" is the question
# every headless path has to be able to answer without one.
PATTERN='GetFrameTime|GetTime\(\)|GetMousePosition|GetMouseWheelMove|GetTouch[A-Za-z]*|IsKeyDown|IsKeyPressed|IsKeyReleased|IsMouseButtonDown|IsMouseButtonPressed|IsMouseButtonReleased|GetRandomValue|SetRandomSeed|GetScreenWidth|GetScreenHeight|GetGamepad[A-Za-z]*|IsGamepadButton[A-Za-z]*|GetCharPressed|IsWindowReady'

# Comments and strings do not count. Naming a call in the note that explains
# why it is not used is not using it, and the alternative is that the
# explanation cannot be written next to the code it explains -- four public
# headers and random.cpp do exactly that, and before this they were hits.
# Every file is read once through tools/cpp_text.py, the scanner the other
# text gates share, into a mirror of the tree with its comments and literals
# turned into spaces; line numbers survive. It was sed's `//.*`, which took a
# URL in a string for a comment -- and the call after it on the same line with
# it: "https://x"; return GetTime(); passed.
BLANKED=$(mktemp -d)
trap 'rm -rf "$BLANKED"' EXIT
python3 - "$BLANKED" <<'PY' || { echo "  FAIL  tools/cpp_text.py could not read the sources"; exit 1; }
import pathlib
import sys

sys.path.insert(0, "tools")
from cpp_text import blank  # noqa: E402

out = pathlib.Path(sys.argv[1])
for root in ("src/rmp", "include/rmp"):
    for path in pathlib.Path(root).rglob("*"):
        if path.suffix in (".cpp", ".h") and path.is_file():
            mirror = out / path
            mirror.parent.mkdir(parents=True, exist_ok=True)
            mirror.write_text(blank(path.read_text(encoding="utf-8", errors="replace")),
                              encoding="utf-8")
PY
strip_comments() { cat -- "$BLANKED/$1"; }

# `grep -c` and not `grep -q`, and it is not a style choice: `grep -q` exits the
# moment it matches, sed on the other side of the pipe takes SIGPIPE, and with
# `set -o pipefail` the PIPELINE then reports 141 even though the match
# succeeded. Whether it happens depends on whether sed had finished writing --
# so the check passed on small files and failed on large ones, which is the
# worst kind of intermittent. -c reads all of its input.
count_hits() { strip_comments "$1" | grep -cE "$PATTERN"; }

# Files allowed to call them, and why. Each is THE SEAM ITSELF: the functions
# a test replaces, which have to touch the real thing -- that is their job.
# The note below the list says why the UI's reads stay in the UI and not in
# rmp::input.
ALLOWED=(
  "src/rmp/app/clock.cpp"         # THE seam for time: step_delta() is the one
                             # GetFrameTime() in the framework, and every runner
                             # in rmp/app.h goes through it so that [app]
                             # max_delta applies to all of them. Scenes, objects
                             # and behaviors are handed its delta, which is what
                             # makes their tests able to run a frame of exactly
                             # 1/30; the UI reads the same number back through
                             # frame_delta(), and a test can fix it
                             # (set_fixed_delta), which is what lets
                             # tests/e2e/ play a game twice and get the same
                             # pixels.
  "src/rmp/input/input.cpp"         # THE seam: sample_with_raylib() is the provider a
                             # test replaces, and the only place the devices are
                             # read at all. Everything else asks rmp::input.
  "src/rmp/ui/context.cpp"    # the seam: read_pointer() and read_nav() --
                             # the mouse, the keyboard and the gamepad the UI
                             # navigates itself with -- each sampled once at the
                             # frame boundary through a provider a test
                             # replaces; read_typed(), the characters and the
                             # Backspace a text field types, read by the field
                             # that is typing; and the viewport. Its clock,
                             # frame_time(), is the game's: clock.cpp, above.
  "src/rmp/scene/object.cpp"        # THE seam for the viewport: view_rect() falls back
                             # to the screen for an object with empty bounds, and
                             # GetScreenWidth()/GetScreenHeight() are what "the
                             # screen" means. It is two calls in one function and
                             # it returns 0 with no window, which the callers
                             # already handle -- see the note at the site.
  "src/rmp/scene/scene.cpp"         # THE seam for "is there a window": one
                             # IsWindowReady() guard so the scene stack can run
                             # its transitions headless. This is the call the
                             # RAY_TEST_BOOT_OK gate was missing, not one to
                             # route away.
  "src/rmp/app/app.cpp"           # the boot's verdict: after_ready() asks once,
                             # after SmokeTest_ReportBoot() has said it, whether
                             # InitWindow() opened anything, and end_stop() ends
                             # a run with no window -- a DRM game with no card --
                             # with status 1. The same question as scene.cpp's,
                             # for the exit status the boot steps read.
)

# src/rmp/random/random.cpp was on this list for naming GetRandomValue in a COMMENT.
# Comments are stripped now, so it stopped matching and the ratchet's other
# half asked for the entry back. That is the list working in both directions.

# The DEBT entries said "-> phase 5" until phase 5 arrived and did not take
# them. That was the honest outcome rather than a slip: rmp::input samples
# devices for the GAME, and the UI reading input for itself lives one layer
# below where actions live. Moving it to rmp::input would mean giving rmp::ui a
# dependency on it, which is the wrong direction — input asks the UI whether it
# wants the pointer, not the other way round.
#
# focus.cpp came off this list when the keyboard and the gamepad got the same
# treatment the mouse already had: one sampler in context.cpp, read once at the
# frame boundary, replaceable by a test. That is what let the layout test press
# Enter on a focused button without a window. controls.cpp came off it in phase
# 14: the text field's caret went to the game's clock (frame_time()) and what
# it types -- the character queue and Backspace -- to read_typed() in
# context.cpp, a provider the layout test types through. While it was DEBT the
# file was held to the two calls it owed (DEBT_CALLS), and its caret's
# GetTime() was red; off the list, any call of the PATTERN there is red.

# widgets.cpp was on this list until phase 4. Moving the scroll wheel and the
# frame time out of begin() and into the frame boundary took its last two
# direct reads with them, and the ratchet is what noticed — it failed the build
# asking for this entry to be deleted. That is the list working: it shrank.

fails=0
found_any=0
scanned=0

# A scan that found no FILES is not a clean tree, it is a broken scan -- and it
# prints the same "ok" as a clean tree. Renaming a directory was enough to do
# it: `find src/rmp` writes to stderr and carries on, and the loop below then
# runs zero times.
if [ "$(find src/rmp include/rmp \( -name '*.cpp' -o -name '*.h' \) 2>/dev/null | grep -c .)" -lt 10 ]; then
  echo "  FAIL  fewer than 10 sources found under src/rmp/ and include/rmp/."
  echo "        Something moved; this check was about to pass by scanning nothing."
  exit 1
fi

while IFS= read -r file; do
  scanned=$((scanned + 1))
  if [ "$(count_hits "$file")" -eq 0 ]; then continue; fi
  found_any=1
  allowed=0
  for ok in "${ALLOWED[@]}"; do
    if [ "$file" = "$ok" ]; then allowed=1; break; fi
  done
  if [ "$allowed" -eq 0 ]; then
    echo "  FAIL  $file reads time, input, randomness or the screen directly:"
    strip_comments "$file" | grep -nE "$PATTERN" | sed 's/^/          /'
    fails=$((fails + 1))
  fi
done < <(find src/rmp include/rmp \( -name '*.cpp' -o -name '*.h' \) | sort)

if [ "$found_any" -eq 0 ]; then
  echo "  ok    nothing under src/rmp/ or include/rmp/ reads time, input or randomness"
  exit 0
fi

# The ratchet's other half: an entry that no longer matches is an entry to
# delete, or the list stops meaning anything.
for ok in "${ALLOWED[@]}"; do
  if [ ! -f "$ok" ]; then
    echo "  FAIL  the allowlist names $ok, which does not exist. Remove the entry."
    fails=$((fails + 1))
  elif [ "$(count_hits "$ok")" -eq 0 ]; then
    echo "  FAIL  $ok is on the allowlist but no longer needs to be. Remove the entry —"
    echo "        the list may only get shorter."
    fails=$((fails + 1))
  fi
done

if [ "$fails" -ne 0 ]; then
  echo
  echo "FAIL: $fails file(s). Time, input and randomness enter through a seam so that"
  echo "      tests can replace them. Use the delta you were given, rmp::input, or"
  echo "      rmp::random — see next_architecture/12-testing.md."
  exit 1
fi
echo "  ok    the seam holds in $scanned file(s) (${#ALLOWED[@]} known exceptions, all still needed)"

# --- rule two: shadowed raylib types ---------------------------------------
#
# rmp::Image, rmp::Font, rmp::Sound, rmp::Music and rmp::Shader are counted
# handles that TAKE THE NAME of a raylib struct. Inside namespace rmp, the
# unqualified name therefore means ours — and which one a header means depends
# on whether that translation unit happened to include rmp/assets.h.
#
# That is not a style question. `Image pack_read_image(const char *)` in a
# shared internal header meant rmp::Image in one .cpp and ::Image in another:
# two different functions, one missing symbol, and it linked on sixteen of the
# seventeen targets. Windows ARM64 was the one that noticed.
#
# include/rmp/ is scanned as well as src/rmp/, for the same reason rule one is:
# a declaration in a public header is exactly where this bites, because the
# header is what the two .cpp files disagree about.
SHADOWED='Image|Font|Sound|Music|Shader'
shadow_fails=0
while IFS= read -r hit; do
  [ -z "$hit" ] && continue
  echo "  FAIL  a shadowed raylib type is written without ::"
  echo "          $hit"
  shadow_fails=$((shadow_fails + 1))
done < <(grep -rnE "(^|[^:_[:alnum:]])($SHADOWED) +\*?[a-zA-Z_][a-zA-Z_0-9]*" \
           src/rmp include/rmp --include='*.cpp' --include='*.h' \
         | grep -vE "::($SHADOWED)|rmp::|^[^:]*:[0-9]+: *(//|\*)" || true)

if [ "$shadow_fails" -ne 0 ]; then
  echo
  echo "FAIL: inside rmp::, write ::Image, ::Font, ::Sound, ::Music or ::Shader when you"
  echo "      mean raylib's. The unqualified name is ours, and which one a header means"
  echo "      depends on what the .cpp including it happened to include first."
  exit 1
fi
echo "  ok    no shadowed raylib type is written without ::"
