#!/usr/bin/env python3
"""What every target's build gave up to get built, a .txt per target.

    python3 tools/build_warnings.py report IN OUT --targets '["linux-x64-glibc", ...]'

A build degrades with a warning, and never dies, where what it makes is still
the game (Omar, 2026-12-08): a toolchain with no link-time optimisation, a
hardening flag it refuses, a display protocol it cannot build, a UPX that
cannot be had. Each of those writes one line where it happens --
cmake/degraded.cmake's rmp_degraded() into the tree's rmp-degraded.txt,
tools/upx_pack.sh into build/warnings/upx-<target>.txt -- and every job that
builds a target uploads them as the artifact `warnings-<target>`.

The `warnings` job of ci.yml downloads those into IN, one folder per artifact,
and this writes OUT/<target>.txt for every target the run was asked to build
and every target that sent one: the lines, or a sentence that says there were
none, or that nothing came back. Then, on the run's page, an annotation per
target that degraded and a table, so a release that shipped without LTO or
unpacked is SEEN, not found in a log. It never fails the run: what degraded
was still built, and the build itself is where a degradation that must not
happen is refused (RMP_REQUIRE_PROTOCOLS, RMP_REQUIRE_SANITIZERS, UPX inside
the image). A compiler's warnings are not here: this is what the BUILD left out.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PREFIX = "warnings-"

# Targets whose build is not this repository's CMakeLists.txt: Gradle builds
# Android through raymob's CMake, and Xcode builds iOS from the generated
# project. Neither runs cmake/degraded.cmake, so neither can say it degraded.
NOT_RECORDED = {
    "android": "Android builds through Gradle and raymob's own CMakeLists.txt, which "
               "record no degradation.",
    "ios": "iOS builds through the generated Xcode project, which records no degradation.",
}

CLEAN = "No degradation: the build left out nothing it asks for."
MISSING = ("Nothing recorded: this run did not build this target, or its job stopped "
           "before it configured.")


def read_artifacts(folder: Path) -> dict[str, list[str]]:
    """{target: [line, ...]} from IN/warnings-<target>/**/*.txt. Lines are
    kept in the order the files give them, blank ones dropped, and a line seen
    twice (two trees of one job saying the same) is said once."""
    found: dict[str, list[str]] = {}
    if not folder.is_dir():
        return found
    for artifact in sorted(p for p in folder.iterdir() if p.is_dir()):
        if not artifact.name.startswith(PREFIX) or artifact.name == PREFIX:
            continue
        target = artifact.name[len(PREFIX):]
        lines = found.setdefault(target, [])
        for text in sorted(artifact.rglob("*.txt")):
            for line in text.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line and line not in lines:
                    lines.append(line)
    return found


def targets_of(text: str) -> list[str]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as e:
        raise SystemExit(f"build_warnings: --targets is not JSON ({e.msg}): {text!r}") from None
    if not isinstance(value, list) or not all(isinstance(t, str) and t for t in value):
        raise SystemExit(f"build_warnings: --targets must be a JSON array of target names: {text!r}")
    return value


def annotation(text: str) -> str:
    """GitHub's workflow commands end at a newline, and % : , are escaped."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def report(source: Path, out: Path, targets: list[str]) -> int:
    found = read_artifacts(source)
    every = list(dict.fromkeys([*targets, *sorted(found)]))
    out.mkdir(parents=True, exist_ok=True)
    rows, degraded = [], []
    for target in every:
        lines = found.get(target)
        if lines:
            body = "\n".join(lines)
            degraded.append(target)
            state = f"**{len(lines)} degraded**"
        elif target in NOT_RECORDED:
            body, state = NOT_RECORDED[target], "not recorded"
        elif target in found:
            body, state = CLEAN, "none"
        else:
            body, state = MISSING, "nothing came back"
        (out / f"{target}.txt").write_text(f"{target}\n\n{body}\n", encoding="utf-8")
        rows.append(f"| `{target}` | {state} |")
        for line in lines or ():
            print(f"::warning title={annotation(target)} degraded::{annotation(line)}")
    summary = ["## What the builds left out", ""]
    if degraded:
        summary += [f"{len(degraded)} of {len(every)} targets were built without something "
                    "they ask for. Each line is in the `warnings` artifact, "
                    "`<target>.txt`:", ""]
        for target in degraded:
            summary += [f"- `{target}`"] + [f"  - {line}" for line in found[target]]
        summary.append("")
    else:
        summary += ["Every target was built with everything it asks for.", ""]
    summary += ["| Target | Degradations |", "|---|---|", *rows, ""]
    text = "\n".join(summary)
    print(text)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    rep = sub.add_parser("report", help="write OUT/<target>.txt from the downloaded artifacts")
    rep.add_argument("source", type=Path, help="the folder the warnings-* artifacts are in")
    rep.add_argument("out", type=Path, help="the folder to write a .txt per target into")
    rep.add_argument("--targets", required=True,
                     help="JSON array of the targets this run was asked to build")
    args = parser.parse_args(argv)
    return report(args.source, args.out, targets_of(args.targets))


if __name__ == "__main__":
    sys.exit(main())
