#!/usr/bin/env bash
# Fail if a line of our shell uses `A && B || C` as if it were if/then/else,
# or, under pipefail, pipes into a reader that stops early: `head`, or `grep`
# with -q, -m, -l or -L (and their long names).
#
# WHY THIS EXISTS. It is not if/then/else. When A succeeds and B FAILS, C runs
# too -- so the error branch fires on the success path and the exit status is
# C's. It reads like a conditional and behaves like a trap.
#
# CLAUDE.md said actionlint catches this. It does not: shellcheck's SC2015 only
# fires on a couple of degenerate shapes (a literal `true`/`false`, an obvious
# constant), and every occurrence this repository has actually shipped was of a
# shape SC2015 says nothing about. It was written once, fixed, and then written
# again in SEVEN more places two rounds later. That is the definition of a thing
# that needs a gate rather than a note.
#
# WHAT TO WRITE INSTEAD:
#
#   if A; then B; else C; fi          the conditional, spelled as one
#   A || { C; exit 1; }               the guard -- no `&&`, so it is not this
#   A; rc=$?                          when you want the status, keep the status
#
# THE SECOND PATTERN (Omar, 2026-12-10): under `set -o pipefail` a pipeline's
# status is the last command that failed in it, and a reader that stops early
# makes the writer fail. `grep -q` exits at its first match and `head -1` after
# its first line; the command still writing into the pipe dies of SIGPIPE, the
# pipeline returns 141, and the check reads as "no". Whether the writer had
# finished first is the scheduler's: examples_build.sh's e2e verdict failed
# ui/11_localization 3 runs of 5 on GitHub's runner and never here, with the
# mark in its log; it had bitten twice before (the e2e target lookup, fuzz.sh's
# known_target), each fixed one line at a time, and upx_pack.sh's `head -1`
# made a job exit 141. Instead:
#
#   grep -q X <<< "$out"              a variable: the shell writes it whole first
#   grep -q X <<< "$(cmd)"            a command: its output read whole first
#   cmd | sed -n '1,3p'               sed reads to the end, then prints
#   if [ -n "$(find ...)" ]           "is there any"
#
# A file is under pipefail when it sets it, when it is a bash library its
# callers source (`# shellcheck shell=bash` and no #!), and in a workflow's
# `run:` blocks -- GitHub's `shell: bash` is `bash -eo pipefail`.
#
# Strings and comments do not count: a rule that cannot be written down next to
# the code it forbids is a rule people delete. GitHub's own `${{ a && b || c }}`
# does not count either -- that is an expression in GitHub's language, where it
# really is a ternary, and it never reaches a shell.
#
# Usage: tools/shell_pattern_check.sh [file ...]
#
# With no arguments: tools/*.sh and tools/ci/*.sh, the `rmp` launcher, and the `run:` blocks of every
# workflow. With arguments, exactly those files -- which is how the test suite
# points it at a fixture and watches it go red.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" || exit 1

python3 - "$@" <<'PY'
import pathlib
import re
import sys

SELF = "tools/shell_pattern_check.sh"

# An explicit, reasoned escape hatch. Nothing in the tree uses it today; it
# exists so that the one legitimate case nobody has thought of yet does not
# arrive as a reason to delete the whole check.
ALLOW_MARKER = "shell-pattern-ok:"


def shell_code(line):
    """The part of the line a shell would treat as syntax.

    Comments, single- and double-quoted strings and GitHub `${{ }}` expressions
    are blanked out, because an `&&` inside any of them is text, not an
    operator. Written as a scanner rather than a regex because quoting nests:
    portable_check.sh's own advice string contains `&& pwd` inside double
    quotes on a line that really does end in `|| fails=...`, and any regex that
    flags that is a regex that gets switched off within a week.
    """
    line = re.sub(r"\$\{\{.*?\}\}", " ", line)
    out = []
    quote = None
    i = 0
    while i < len(line):
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = None
            out.append(" ")
        elif quote == '"':
            if c == "\\":
                out.append("  ")
                i += 2
                continue
            if c == '"':
                quote = None
            out.append(" ")
        elif c in "'\"":
            quote = c
            out.append(" ")
        elif c == "#" and (not out or out[-1].isspace()):
            break  # a comment runs to end of line
        else:
            out.append(c)
        i += 1
    return "".join(out)


def offending(line):
    code = shell_code(line)
    a = code.find("&&")
    if a < 0:
        return False
    return code.find("||", a + 2) >= 0


# The readers that stop before their input ends, and grep's options that make
# it one; a short option of grep that takes an argument ends the cluster.
EARLY_GREP_SHORT = set("qlLm")
GREP_TAKES_ARGUMENT = set("efABCdD")
EARLY_GREP_LONG = ("--quiet", "--silent", "--max-count", "--files-with-matches",
                   "--files-without-match")


def substitutions(line):
    """The text of every `$( )` in the line, double quotes or not: shell_code
    blanks a quoted string whole, and `"$(cmd | head -1)"` is a command in
    one. Parentheses are counted; a `$(` never closed runs to the end."""
    out = []
    start = line.find("$(")
    while start >= 0:
        depth, j = 1, start + 2
        while j < len(line) and depth:
            depth += {"(": 1, ")": -1}.get(line[j], 0)
            j += 1
        out.append(line[start + 2:j - 1 if depth == 0 else j])
        start = line.find("$(", start + 2)
    return out


def early_reader(line):
    """The reader that stops early a pipe in this line feeds -- `head`, `grep
    -q` -- or None, in the line's code and in every command substitution in
    it. Quotes and comments are blanked first (shell_code), so an argument in
    quotes is never read as a command."""
    for inner in substitutions(line):
        found = early_reader_in(shell_code(inner))
        if found:
            return found
    return early_reader_in(shell_code(line))


def early_reader_in(code):
    i = 0
    while i < len(code):
        if code[i] != "|":
            i += 1
            continue
        if code[i + 1:i + 2] == "|" or code[i - 1:i] == "|":
            i += 2 if code[i + 1:i + 2] == "|" else 1
            continue
        rest = code[i + 1:].lstrip("&")
        rest = re.split(r"[|;&)`]", rest, maxsplit=1)[0]
        words = rest.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]  # an assignment before the command
        i += 1
        if not words:
            continue
        name = words[0]
        if name == "head":
            return "head"
        if name not in ("grep", "egrep", "fgrep"):
            continue
        for word in words[1:]:
            if word == "--":
                break
            if word.startswith("--"):
                if word.split("=", 1)[0] in EARLY_GREP_LONG:
                    return f"grep {word.split('=', 1)[0]}"
                continue
            if word.startswith("-") and len(word) > 1:
                for ch in word[1:]:
                    if ch in EARLY_GREP_SHORT:
                        return f"grep -{ch}"
                    if ch in GREP_TAKES_ARGUMENT:
                        break
    return None


def under_pipefail(path, numbered):
    """Whether a pipeline's status in this file is its worst command's."""
    if path.suffix in (".yml", ".yaml"):
        return True
    first = numbered[0][1] if numbered else ""
    if first.startswith("# shellcheck shell=bash"):
        return True  # a library the scripts that set it source
    return any(re.search(r"\bset\b[^;|&]*\bpipefail\b", shell_code(text))
               for _, text in numbered)


def logical_lines(numbered):
    """A line whose code ends in a backslash goes on in the next one: to a shell
    `A && B \\` and `|| C` below it are one line, and the second half of the
    shape. Read line by line they were two clean ones, and the first draft of
    tools/coverage_check.sh passed this check with one: shellcheck saw it, and
    nothing runs shellcheck over tools/. Reported at the line it starts on."""
    out, start, parts = [], None, []
    for lineno, text in numbered:
        if start is None:
            start = lineno
        if shell_code(text).rstrip().endswith("\\"):
            parts.append(text.rstrip()[:-1])
            continue
        parts.append(text)
        out.append((start, " ".join(parts)))
        start, parts = None, []
    if parts:
        out.append((start, " ".join(parts)))
    return out


def run_block_lines(path):
    """(lineno, text) for every line inside a `run:` block of a workflow.

    A textual scan and not a YAML parse, deliberately: this has to work on a
    laptop without PyYAML, and it has to report the line number in the FILE,
    which a parsed scalar has already thrown away.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)-?\s*run:\s*(.*)$", lines[i])
        if not m:
            i += 1
            continue
        indent, rest = len(m.group(1)), m.group(2).strip()
        if rest and rest not in ("|", ">", "|-", ">-", "|+", ">+"):
            out.append((i + 1, rest))  # one-line form
            i += 1
            continue
        i += 1
        while i < len(lines):
            line = lines[i]
            if line.strip() and (len(line) - len(line.lstrip())) <= indent:
                break
            out.append((i + 1, line))
            i += 1
    return out


def default_sources():
    files = sorted(p for p in [*pathlib.Path("tools").glob("*.sh"),
                               *pathlib.Path("tools/ci").glob("*.sh")]
                   if p.as_posix() != SELF)
    files.append(pathlib.Path("rmp"))
    files.extend(sorted(pathlib.Path(".github/workflows").glob("*.yml")))
    return files


args = [pathlib.Path(a) for a in sys.argv[1:]]
sources = args or default_sources()

fails = 0
early = 0
scanned = 0
for path in sources:
    if not path.is_file():
        print(f"  FAIL  {path} does not exist")
        fails += 1
        continue
    if path.suffix in (".yml", ".yaml"):
        numbered = run_block_lines(path)
    else:
        numbered = list(enumerate(path.read_text(encoding="utf-8").splitlines(), 1))
    scanned += 1
    pipefail = under_pipefail(path, numbered)
    for lineno, text in logical_lines(numbered):
        if ALLOW_MARKER in text:
            continue
        if offending(text):
            print(f"  FAIL  {path}:{lineno}: `A && B || C` is not if/then/else")
            print(f"          {text.strip()}")
            fails += 1
        reader = early_reader(text) if pipefail else None
        if reader:
            print(f"  FAIL  {path}:{lineno}: a pipe into `{reader}` under pipefail: "
                  "the writer can die of SIGPIPE and the pipeline say 141")
            print(f"          {text.strip()}")
            early += 1

if fails or early:
    print()
    if fails:
        print(f"FAIL: {fails} line(s). When A succeeds and B fails, C runs as well, so")
        print("      the error branch fires on the success path. Write it as")
        print("        if A; then B; else C; fi      or      A || { C; exit 1; }")
    if early:
        print(f"FAIL: {early} line(s). Under pipefail a reader that stops early fails")
        print("      the command still writing to it, and the check says no when the")
        print("      answer was yes. Read it whole instead:")
        print('        grep -q X <<< "$out"    grep -q X <<< "$(cmd)"    cmd | sed -n \'1,3p\'')
    print(f"      If one is genuinely right, say so with a `# {ALLOW_MARKER} <why>` comment.")
    sys.exit(1)
print(f"  ok    no pipe into head or grep -q under pipefail in {scanned} file(s)")
print(f"  ok    no `A && B || C` in {scanned} file(s)")
PY
