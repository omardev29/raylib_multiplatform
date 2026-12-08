#!/usr/bin/env python3
"""Set keys of raylib_multiplatform.toml for one configuration of the canary's
future jobs.

    python3 .github/scripts/future_config.py [--toml FILE] section.key=VALUE ...

VALUE is TOML: a string in quotes, a list, true or false
(`dev.compiler="clang-cl"`, `linux.protocol=["x11","wayland"]`). Each key must
already be in its section: a configuration changes what the framework's own
.toml says, it does not invent an option. The file is read back with tomllib
and every key compared, so a configuration that did not take fails here --
before a build of the default passes for it.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class Refused(Exception):
    pass


def parse(assignment: str) -> tuple[str, str, str, object]:
    """(section, key, the TOML text, its value) of `section.key=VALUE`."""
    name, eq, text = assignment.partition("=")
    if not eq or "." not in name or not text.strip():
        raise Refused(f"{assignment!r} is not section.key=VALUE")
    section, _, key = name.strip().rpartition(".")
    try:
        value = tomllib.loads(f"v = {text.strip()}")["v"]
    except tomllib.TOMLDecodeError as e:
        raise Refused(f"{assignment!r}: the value is not TOML ({e})") from None
    return section, key, text.strip(), value


def apply(source: str, section: str, key: str, text: str) -> str:
    """The .toml with `key = text` in place of the key's line in [section]."""
    lines = source.splitlines(keepends=True)
    header = f"[{section}]"
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == header)
    except StopIteration:
        raise Refused(f"there is no {header} in the .toml") from None
    pattern = re.compile(rf"^{re.escape(key)}\s*=")
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            break
        if pattern.match(lines[i]):
            ending = "\r\n" if lines[i].endswith("\r\n") else "\n"
            lines[i] = f"{key} = {text}{ending}"
            return "".join(lines)
    raise Refused(f"{header} has no {key}: a configuration sets the options there are")


def configure(toml: Path, assignments: list[str]) -> None:
    # open(), not Path.read_text(newline=), which is Python 3.13's: the floor is 3.11.
    with open(toml, encoding="utf-8", newline="") as f:
        text = f.read()
    wanted = []
    for assignment in assignments:
        section, key, value_text, value = parse(assignment)
        text = apply(text, section, key, value_text)
        wanted.append((section, key, value))
    data = tomllib.loads(text)
    for section, key, value in wanted:
        table = data
        for part in section.split("."):
            table = table[part]
        if table.get(key) != value:
            raise Refused(f"[{section}] {key} reads back as {table.get(key)!r}, not {value!r}")
    with open(toml, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    for section, key, value in wanted:
        print(f"[{section}] {key} = {value!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--toml", type=Path, default=ROOT / "raylib_multiplatform.toml")
    parser.add_argument("assignments", nargs="*", metavar="section.key=VALUE")
    args = parser.parse_args(argv)
    try:
        configure(args.toml, args.assignments)
    except Refused as e:
        print(f"future_config: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
