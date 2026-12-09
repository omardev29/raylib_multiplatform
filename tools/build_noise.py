#!/usr/bin/env python3
"""Compiler noise from dependencies: hidden at the link, refused in CI's logs.

    build_noise.py link SOURCE -- LINK COMMAND...   (CMake's linker launcher)
    build_noise.py check LOG [SOURCE]               (a build's log, in CI)

A warning about the framework's code or the game's is worth reading; one
about a vendored library or the toolchain's own headers is not ours to fix,
and it buried ours (Omar, 2026-12-08: dependencies' warnings are not shown
unless they are errors). What a library's own compile says is silenced where
it is compiled -- every target under thirdparty/ builds with -w (/w with
MSVC). What -w cannot reach is what is said at the LINK: GCC's link-time
optimisation re-optimises raylib's stb_image and warns about it there, 88
times on the Windows job, and zig builds its own libc++ the first time a C++
program links, with flags of its own, and warned thousands of times on the
Linux job. So CMake runs every link through `link` here: a link that fails
prints all it said; one that succeeds prints all but the warnings whose every
location is a dependency's, which go to rmp-hidden-warnings.log beside the
build instead -- nothing is lost, nothing is in the way.

`check` reads a build's log and fails on a dependency's warning that reached
it, so the next one is seen the day it appears rather than learnt to be
ignored. A warning is OURS when any line of it -- the warning, a note, an
"inlined from", an "In file included from", a template's instantiation --
points at a file of the source tree outside thirdparty/, or at the command
line (our flags). It is a DEPENDENCY's when every place it names is
thirdparty/ or outside the tree: the compiler's own headers, zig's libc++,
Visual Studio's STL. An error is never hidden.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

HIDDEN_LOG = "rmp-hidden-warnings.log"

# path:line[:col]: warning|error|note: -- GCC, Clang, zig. The path may hold
# spaces ("C:/Program Files/...") and a drive's colon.
GNU = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::\d+)?: (?P<kind>fatal error|error|warning|note)\b")
# path(line[,col]): warning C4244: -- MSVC and clang-cl.
MSVC = re.compile(r"^\s*(?P<path>.+?)\((?P<line>\d+)(?:,\d+)?\)\s*: (?P<kind>fatal error|error|warning|note)\b")
# What starts the context of a new diagnostic, with the place it names.
CONTEXT = re.compile(r"^(?:(?P<path>.+?): (?:In (?:member |static member )?function|In constructor|"
                     r"In destructor|In instantiation of|In lambda function|At global scope|"
                     r"At top level)\b|In file included from (?P<incl>.+?):\d+)")
# Places a diagnostic's continuation names: "from x.h:3,", "inlined from 'f' at x.c:9:2".
ALSO = re.compile(r"(?:^\s+from (?P<from>.+?):\d+[,:]?$|inlined from '.*?' at (?P<at>.+?):\d+:\d+)")


def location(line: str):
    """(path, kind) of a diagnostic's own line, or None."""
    for pattern in (GNU, MSVC):
        found = pattern.match(line)
        if found:
            return found.group("path").strip(), found.group("kind")
    return None


def places(line: str) -> list[str]:
    """Every file a line of a diagnostic names."""
    named = []
    where = location(line)
    if where:
        named.append(where[0])
    context = CONTEXT.match(line)
    if context:
        named.append(context.group("path") or context.group("incl"))
    for also in ALSO.finditer(line):
        named.append(also.group("from") or also.group("at"))
    return [n.strip() for n in named if n]


class Tree:
    """Which side of the line a path is on."""

    def __init__(self, source: Path, cwd: Path | None = None):
        self.cwd = cwd or Path.cwd()
        self.source = self.absolute(str(source))

    def absolute(self, path: str) -> str:
        """The path with / between its parts, absolute (a Windows one taken as
        it is, on any machine: CI's logs are read where they were written, and
        tests read a Windows log on Linux), lower case where Windows is."""
        path = path.replace("\\", "/")
        if not (path.startswith("/") or re.match(r"^[A-Za-z]:/", path)):
            path = str((self.cwd / path).resolve()).replace("\\", "/")
        return path.lower() if re.match(r"^[A-Za-z]:/", path) else path

    def ours(self, path: str) -> bool:
        if path in ("<command line>", "<built-in>", "<command-line>"):
            return True  # our flags
        given = self.absolute(path)
        if not given.startswith(self.source.rstrip("/") + "/"):
            return False  # the compiler's, the system's, zig's
        inside = given[len(self.source.rstrip("/")) + 1:]
        return not inside.startswith("thirdparty/")


# What goes on a diagnostic without naming a place of its own: its code and
# caret (indented), GCC's "In function 'f'," before an inlining note, MSVC's
# "with [ ... ]", clang's count at the end.
CONTINUES = re.compile(r"^(?:\s|In function '.*',$|\d+ warnings? (?:and \d+ errors? )?generated\.$)")


def groups(lines: list[str]) -> list[list[str]]:
    """The lines, one list per diagnostic with everything that belongs to it
    (its context before, its notes, snippets and inlining after); a line of no
    diagnostic -- a linker's own message, ninja's progress -- is a group of its
    own, so hiding a dependency's warning never hides it."""
    out, current, primary = [], [], False
    for line in lines:
        where = location(line)
        starts_context = CONTEXT.match(line) is not None
        is_primary = bool(where) and where[1] != "note"
        belongs = bool(where) or starts_context or CONTINUES.match(line) is not None
        if current and (not belongs or ((starts_context or is_primary) and primary)):
            out.append(current)
            current, primary = [], False
        if not belongs:
            out.append([line])
            continue
        current.append(line)
        primary = primary or is_primary
    if current:
        out.append(current)
    return out


def kind_of(group: list[str], tree: Tree) -> str:
    """"error", "ours", "dependency", or "other" (no diagnostic at all)."""
    kinds = {w[1] for w in (location(line) for line in group) if w}
    if kinds & {"error", "fatal error"}:
        return "error"
    # Notes with no warning of their own are still a warning's: GCC's LTO
    # runs its partitions side by side (-flto=auto), and what they print
    # reaches the log interleaved, a warning's last notes after another's.
    if not kinds & {"warning", "note"}:
        return "other"
    named = [p for line in group for p in places(line)]
    if any(tree.ours(p) for p in named):
        return "ours"
    return "dependency"


def link(source: Path, command: list[str]) -> int:
    if not command:
        print("build_noise.py link: no link command after --", file=sys.stderr)
        return 2
    try:
        got = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace")
    except OSError as e:
        print(f"build_noise.py: cannot run {command[0]}: {e}", file=sys.stderr)
        return 127
    said = got.stdout
    if got.returncode != 0:
        sys.stdout.write(said)
        return got.returncode
    tree = Tree(source)
    shown, hidden = [], []
    for group in groups(said.splitlines()):
        (hidden if kind_of(group, tree) == "dependency" else shown).extend(group)
    if shown:
        print("\n".join(shown))
    if hidden:
        with open(HIDDEN_LOG, "a", encoding="utf-8") as f:
            f.write(f"# {' '.join(command)[:300]}\n" + "\n".join(hidden) + "\n")
    return 0


def check(log: Path, source: Path) -> int:
    tree = Tree(source)
    text = log.read_text(encoding="utf-8", errors="replace")
    # GitHub's log puts a time at the start of each line; a tee'd log has none.
    lines = [re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", "", line) for line in text.splitlines()]
    found = [g for g in groups(lines) if kind_of(g, tree) == "dependency"]
    if not found:
        print(f"PASS: no dependency's warning in {log}")
        return 0
    print(f"FAIL: {len(found)} warning(s) of a dependency reached {log}; "
          "a vendored target builds with -w and a link goes through this script's "
          "`link` -- find which one did not:")
    for group in found[:10]:
        print("  " + "\n  ".join(group[:6]))
    return 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["link"] and len(argv) >= 3 and argv[2] == "--":
        return link(Path(argv[1]), argv[3:])
    if argv[:1] == ["check"] and len(argv) in (2, 3):
        source = Path(argv[2]) if len(argv) == 3 else Path(__file__).resolve().parent.parent
        return check(Path(argv[1]), source)
    print(__doc__.split("\n\n")[0], file=sys.stderr)
    print("usage: build_noise.py link SOURCE -- COMMAND... | check LOG [SOURCE]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
