"""Tests for the `rmp` command: tools/rmp.py and its three launchers.

Run with:  python3 -m unittest discover -s tests -p rmp_test.py

Most of these run tools/rmp.py's own functions with the one door every command
goes through -- Ctx.run -- replaced by a recorder, so what a command WOULD run is
asserted without a compiler. `push` and `deploy` run against a real git, in a
temporary repository with a bare one as its origin, and a fake `gh` on PATH.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RMP_PY = REPO / "tools" / "rmp.py"

# As `tools.rmp`: the name mutmut gives the file (tools/mutation.sh).
spec = importlib.util.spec_from_file_location("tools.rmp", RMP_PY)
rmp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rmp)

IN_BUILD_IMAGE = Path("/etc/rmp-image-build.json").is_file()


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


def call(argv, cwd=REPO):
    """main(), with what it printed."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rmp.main(argv, cwd=Path(cwd))
    return code, out.getvalue(), err.getvalue()


class Recorder:
    """Stands in for Ctx.run: records the argv, answers with what it is told."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def __call__(self, ctx, argv, cwd=None, env=None, check=True, capture=False):
        argv = [str(a) for a in argv]
        self.calls.append((argv, env))
        for needle, answer in self.answers.items():
            if needle in " ".join(argv):
                # An answer is (status, output), or what gives one from the
                # environment the program was started with.
                code, out = answer(env or {}) if callable(answer) else answer
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


@contextlib.contextmanager
def recording(answers=None):
    rec = Recorder(answers)
    original = rmp.Ctx.run
    rmp.Ctx.run = lambda self, *a, **k: rec(self, *a, **k)
    try:
        yield rec
    finally:
        rmp.Ctx.run = original


@contextlib.contextmanager
def windows(yes=True):
    original = rmp.on_windows
    rmp.on_windows = lambda: yes
    try:
        yield
    finally:
        rmp.on_windows = original


def fake_project(root: Path, framework=False, name="demo"):
    root.mkdir(parents=True, exist_ok=True)
    (root / rmp.TOML).write_text(f'[project]\nname = "{name}"\n')
    (root / "tools").mkdir(exist_ok=True)
    if framework:
        (root / "tests").mkdir(exist_ok=True)
        (root / rmp.FRAMEWORK_MARKER).write_text("")
    return root


class HelpTest(unittest.TestCase):
    """Every command has a page, and every page is true."""

    def test_every_command_has_a_page_and_a_handler(self):
        for name, c in rmp.COMMANDS.items():
            with self.subTest(command=name):
                self.assertTrue(c.summary and c.sentence)
                self.assertTrue(2 <= len(c.examples) <= 4, c.examples)
                self.assertTrue(callable(c.handler))
                self.assertTrue(c.usage.split()[0] == name)

    def test_every_example_is_a_command_line_rmp_accepts(self):
        """A page that shows `rmp tset` would be a page that lies."""
        for name, c in rmp.COMMANDS.items():
            for cmdline, _ in c.examples:
                if not cmdline.startswith("rmp "):
                    continue
                words = cmdline.split()[1:]
                with self.subTest(example=cmdline):
                    self.assertIn(words[0], rmp.COMMANDS)
                    if words[0] == "test" and len(words) > 1:
                        self.assertIn(words[1], [s.name for s in rmp.STAGES])

    def test_help_is_ascii_and_fits_78_columns(self):
        for mode in ("framework", "game"):
            texts = [rmp.usage_text(mode)] + [rmp.page(n, mode) for n in rmp.COMMANDS]
            for text in texts:
                for line in text.splitlines():
                    with self.subTest(mode=mode, line=line):
                        self.assertTrue(line.isascii())
                        self.assertLessEqual(len(line), 78)

    def test_the_four_spellings_of_help_are_one(self):
        outs = {call(argv)[1] for argv in ([], ["-h"], ["--help"], ["help"])}
        self.assertEqual(len(outs), 1)
        self.assertTrue(next(iter(outs)).startswith("usage: rmp"))
        self.assertEqual(call(["-h"])[0], 0)

    def test_a_page_three_ways(self):
        pages = {call(argv)[1] for argv in (["help", "deploy"], ["deploy", "-h"],
                                            ["deploy", "--help"])}
        self.assertEqual(len(pages), 1)
        self.assertIn("rmp deploy 1.2.0", next(iter(pages)))

    def test_maintainer_commands_are_listed_in_the_framework_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            _, out, _ = call(["help"], cwd=game)
            self.assertNotIn("lint", out)
            self.assertNotIn("framework only", out)
        _, out, _ = call(["help"])
        self.assertIn("framework only:", out)
        self.assertIn("lint [fix]", out)

    def test_help_test_names_the_stages_of_the_project(self):
        _, out, _ = call(["help", "test"])
        for stage in rmp.stages_for("framework"):
            self.assertIn(stage.name, out)
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            _, out, _ = call(["help", "test"], cwd=game)
            self.assertIn("smoke", out)
            self.assertNotIn("naming", out)

    def test_help_for_nothing_is_a_usage_error(self):
        self.assertEqual(call(["help", "nosuch"])[0], 2)

    def test_every_word_a_command_accepts_is_in_its_usage(self):
        """`rmp test all`, `rmp build debug`, `rmp fmt write` and `rmp lint
        check` were accepted and listed nowhere -- and `rmp help --json` is
        what the docs site checks command lines against. They are refused now,
        one spelling per thing; and every word a handler's one_of() takes is
        in the usage line it is listed under."""
        tree = ast.parse(RMP_PY.read_text())
        handlers = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}
        checked = 0
        for name, command in rmp.COMMANDS.items():
            fn = handlers[command.handler.__name__]
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "one_of":
                    for word in ast.literal_eval(node.args[1]):
                        checked += 1
                        with self.subTest(command=name, word=word):
                            self.assertRegex(command.usage, rf"\b{re.escape(word)}\b")
        self.assertGreater(checked, 3)
        for argv in (["test", "all"], ["build", "debug"], ["fmt", "write"], ["lint", "check"]):
            with self.subTest(refused=" ".join(argv)):
                self.assertEqual(call(argv)[0], 2)

    def test_no_page_says_ci_runs_what_a_games_ci_does_not(self):
        """`rmp help fmt` called `rmp fmt check` "what CI runs"; a game's CI
        does not check formatting -- the fmt stage is the framework's."""
        stages = {s.name: s for s in rmp.STAGES}
        self.assertEqual(stages["fmt"].scope, "framework")
        self.assertNotIn("CI", rmp.page("fmt", "game"))


class DoctorTest(unittest.TestCase):
    """`rmp doctor`: what a build needs and what some commands need, each one
    asked of the tool itself, green when it is here and, when it is not, with
    what it is for and the command that gets it on this system -- the same
    names install.sh prints. It fails only when a build cannot run. Run here
    against stand-in tools on a PATH of their own."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.cwd = self.root / "nowhere"
        self.cwd.mkdir()
        env = {"PATH": str(self.bin), "DISPLAY": ":0", "NO_COLOR": "1"}
        for name in ("RMP_DRM", "EMSDK", "ANDROID_HOME", "ANDROID_SDK_ROOT", "JAVA_HOME",
                     "SUDO_USER", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "WAYLAND_DISPLAY"):
            os.environ.pop(name, None)
        patcher = unittest.mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, value in (("system_name", lambda: "Linux"), ("terminal_name", lambda: None)):
            p = unittest.mock.patch.object(rmp, target, value)
            p.start()
            self.addCleanup(p.stop)

    def tool(self, name: str, says: str = "", code: int = 0):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{says}'\nexit {code}\n")
        path.chmod(0o755)

    def a_machine_that_builds(self):
        self.tool("git", "git version 2.47.0")
        self.tool("cmake", "cmake version 3.31.2")
        self.tool("ninja", "1.12.1")
        self.tool("c++", "c++ (GCC) 14.2.0")
        self.tool("pkg-config")
        self.tool("apt-get")
        self.tool("sudo")

    def doctor(self, cwd=None):
        return call(["doctor"], cwd=cwd or self.cwd)

    def test_a_machine_with_what_a_build_needs_passes(self):
        self.a_machine_that_builds()
        code, out, _ = self.doctor()
        self.assertEqual(code, rmp.OK, out)
        for line in ("ok      git  (git version 2.47.0)", "ok      CMake 3.30+  (cmake version 3.31.2)",
                     "ok      X11 headers", "Everything a build needs is here."):
            self.assertIn(line, out)
        self.assertNotIn("MISSING", out)
        # What the optional half lacks says what it is for and how to get it.
        self.assertIn("--      ccache  -- rebuilds that compile only what changed", out)
        self.assertIn("get it: sudo apt install ccache", out)
        self.assertIn("get it: https://emscripten.org/", out)

    def test_valgrind_and_rr_are_offered_where_they_run(self):
        """valgrind, for [dev] sanitize = ["valgrind"], on Linux and FreeBSD;
        rr, to record a run and replay it, on Linux only, and never in the
        image (Omar, 2026-12-11). Each found is green with its version."""
        self.a_machine_that_builds()
        code, out, _ = self.doctor()
        self.assertEqual(code, rmp.OK, out)
        self.assertIn('--      valgrind  -- [dev] sanitize = ["valgrind"]', out)
        self.assertIn("get it: sudo apt install valgrind", out)
        self.assertIn("--      rr  -- record a run and replay it in gdb, backwards too", out)
        self.assertIn("get it: sudo apt install rr", out)
        self.tool("valgrind", "valgrind-3.22.0")
        self.tool("rr", "rr version 5.8.0")
        code, out, _ = self.doctor()
        self.assertIn("ok      valgrind  (valgrind-3.22.0", out)
        self.assertIn("ok      rr  (rr version 5.8.0", out)
        for system in ("Darwin", "Windows"):
            with self.subTest(system=system), \
                    unittest.mock.patch.object(rmp, "system_name", lambda s=system: s):
                code, out, _ = self.doctor()
                self.assertNotIn("valgrind", out)
                self.assertNotIn("  rr  ", out)
        with unittest.mock.patch.object(rmp, "system_name", lambda: "FreeBSD"):
            code, out, _ = self.doctor()
            self.assertIn("valgrind", out)
            self.assertNotIn("  rr  ", out)

    def test_an_old_cmake_is_missing_and_said_with_its_version(self):
        self.a_machine_that_builds()
        self.tool("cmake", "cmake version 3.28.3")
        code, out, _ = self.doctor()
        self.assertEqual(code, rmp.FAILED, out)
        self.assertIn("MISSING CMake 3.30+", out)
        self.assertIn("cmake version 3.28.3: older than 3.30", out)
        self.assertIn("get it: sudo apt install cmake", out)
        self.assertIn("A build here still needs: CMake 3.30+.", out)

    def test_each_missing_need_gets_this_systems_command(self):
        self.tool("pkg-config", code=1)
        self.tool("apt-get")
        code, out, _ = self.doctor()
        self.assertEqual(code, rmp.FAILED, out)
        for name, line in (("git", "apt install git"), ("Ninja", "apt install ninja-build"),
                           ("a C++ compiler", "apt install g++"),
                           ("X11 headers", "apt install libx11-dev libxrandr-dev")):
            with self.subTest(name=name):
                self.assertIn(f"MISSING {name}", out)
                self.assertIn(line, out)
        # No sudo and no doas here: the command is said without one.
        self.assertIn("get it: apt install git", out)

    def test_a_console_asks_for_drm_and_not_for_x11(self):
        self.a_machine_that_builds()
        os.environ["RMP_DRM"] = "1"
        os.environ.pop("DISPLAY")
        _, out, _ = self.doctor()
        self.assertIn("DRM/KMS headers", out)
        self.assertNotIn("X11 headers", out)

    def test_a_project_on_wayland_alone_asks_for_wayland_and_not_for_x11(self):
        self.a_machine_that_builds()
        game = fake_project(self.root / "game")
        (game / rmp.TOML).write_text('[project]\nname = "demo"\n[linux]\nprotocol = ["wayland"]\n')
        _, out, _ = self.doctor(cwd=game)
        self.assertIn("MISSING Wayland headers and wayland-scanner", out)
        self.assertNotIn("X11 headers", out)
        self.tool("wayland-scanner", "wayland-scanner 1.23.0")
        _, out, _ = self.doctor(cwd=game)
        self.assertIn("ok      Wayland headers and wayland-scanner", out)

    def test_emsdk_and_the_android_sdk_are_read_from_their_variables(self):
        self.a_machine_that_builds()
        self.tool("emcc", "emcc (Emscripten gcc/clang-like replacement) 4.0.9")
        sdk = self.root / "sdk"
        (sdk / "ndk" / "28.0.13004108").mkdir(parents=True)
        os.environ.update(EMSDK=str(self.root), ANDROID_HOME=str(sdk))
        _, out, _ = self.doctor()
        self.assertIn("ok      emsdk (Emscripten)", out)
        self.assertIn(f"ok      Android SDK and NDK  ({sdk}, NDK 28.0.13004108)", out)

    def test_a_jdk_older_than_17_is_not_enough(self):
        self.a_machine_that_builds()
        self.tool("java", 'openjdk version "11.0.24" 2024-07-16')
        _, out, _ = self.doctor()
        self.assertIn("--      JDK 17+", out)
        self.assertIn("older than 17", out)
        self.tool("java", 'openjdk version "17.0.13" 2024-10-15')
        _, out, _ = self.doctor()
        self.assertIn('ok      JDK 17+  (openjdk version "17.0.13" 2024-10-15', out)

    def test_windows_gets_winget_and_takes_cl(self):
        self.tool("git", "git version 2.47.0.windows.1")
        self.tool("cl", "Microsoft (R) C/C++ Optimizing Compiler Version 19.44.35207 for x64", code=2)
        with unittest.mock.patch.object(rmp, "system_name", lambda: "Windows"):
            code, out, _ = self.doctor()
        self.assertEqual(code, rmp.FAILED, out)
        self.assertIn("ok      a C++ compiler  (Microsoft (R) C/C++ Optimizing Compiler", out)
        self.assertIn("get it: winget install -e --id Kitware.CMake", out)
        self.assertIn("get it: winget install -e --id Ninja-build.Ninja", out)
        self.assertNotIn("X11", out)

    def test_colours_only_on_a_terminal_that_wants_them(self):
        self.a_machine_that_builds()
        _, out, _ = self.doctor()
        self.assertNotIn("\033[", out)
        os.environ.pop("NO_COLOR")
        with unittest.mock.patch.object(rmp, "colours_on", lambda stream: True):
            _, out, _ = self.doctor()
        self.assertIn("\033[32mok\033[0m", out)
        self.assertIn("\033[33m--\033[0m", out)
        tty = unittest.mock.Mock(isatty=lambda: True)
        os.environ["NO_COLOR"] = "1"
        self.assertFalse(rmp.colours_on(tty))
        os.environ.pop("NO_COLOR")
        self.assertFalse(rmp.colours_on(unittest.mock.Mock(isatty=lambda: False)))

    def test_cmakes_floor_is_cmakelists(self):
        floor = re.search(r"^cmake_minimum_required\(VERSION (\d+)\.(\d+)\)",
                          (REPO / "CMakeLists.txt").read_text(), re.M)
        self.assertEqual(tuple(int(n) for n in floor.groups()), rmp.CMAKE_FLOOR)

    def test_its_package_names_are_install_shs(self):
        """install.sh prints the same command before rmp exists; the two
        tables are one table written twice, and this reads both."""
        text = (REPO / "tools" / "install.sh").read_text().replace("\\\n", " ")
        rows = re.findall(r"^\s+([a-z_-]+:[a-z-]+(?: \| [a-z_-]+:[a-z-]+)*)\) say (.+?) ;;$",
                          text, re.M)
        compared = 0
        for label, names in rows:
            names = " ".join(names.split())
            for pair in label.split(" | "):
                manager, need = pair.split(":")
                if need.startswith("python"):
                    continue
                with self.subTest(manager=manager, need=need):
                    self.assertEqual(rmp.PACKAGES.get(need, {}).get(manager, need), names)
                    compared += 1
        for manager, command in re.findall(r"^\s+([a-z_-]+)\) say \"\$\{root\}(.+?)\" ;;$",
                                           text, re.M):
            with self.subTest(manager=manager):
                self.assertEqual(rmp.INSTALLERS[manager], command)
        brew = re.search(r'^\s+brew\) say "(.+?)" ;;$', text, re.M).group(1)
        self.assertEqual(rmp.INSTALLERS["brew"], brew)
        # Every pair install.sh names but its Python ones (14 today).
        self.assertGreaterEqual(compared, 14)

    def test_its_winget_ids_are_install_ps1s(self):
        text = (REPO / "tools" / "install.ps1").read_text()
        ids = set(re.findall(r"winget install --id ([\w.-]+) -e", text))
        for need in ("git", "cmake", "ninja", "cxx"):
            with self.subTest(need=need):
                self.assertIn(rmp.PACKAGES[need]["winget"], ids)


class WindowsFromLinuxTest(unittest.TestCase):
    """`rmp build windows [clang-cl]`, `rmp run windows`: the preset each
    toolchain builds with, Microsoft's files fetched only once their licence
    is accepted, and Wine asked for by name."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.game = fake_project(Path(self.tmp.name) / "g")
        self.name = rmp.Ctx(self.game).name()
        self.xwin = Path(self.tmp.name) / "xwin"
        env = unittest.mock.patch.dict(os.environ, {"XWIN_DIR": str(self.xwin)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RMP_ACCEPT_MICROSOFT_LICENSE", None)

    def tearDown(self):
        self.tmp.cleanup()

    def which(self, **found):
        return unittest.mock.patch.object(rmp.shutil, "which",
                                          side_effect=lambda name: found.get(name))

    def full_xwin(self):
        for rel in ("crt/include/yvals_core.h", "crt/lib/x86_64/libcmtd.lib",
                    "sdk/include/um/windows.h"):
            (self.xwin / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.xwin / rel).write_text("")

    def test_mingw_is_the_default_and_builds_the_game_with_its_preset(self):
        with recording() as rec:
            code, _, err = call(["build", "windows"], cwd=self.game)
        self.assertEqual(code, rmp.OK, err)
        builds = [a for a, _ in rec.calls if a[:2] == ["cmake", "--build"]]
        self.assertEqual(builds, [["cmake", "--build", "--preset", "windows", "--target", self.name]])

    def test_clang_cl_builds_with_its_own_preset_once_the_files_are_there(self):
        self.full_xwin()
        with recording() as rec:
            code, _, err = call(["build", "windows", "clang-cl"], cwd=self.game)
        self.assertEqual(code, rmp.OK, err)
        self.assertIn(["cmake", "--build", "--preset", "windows-clang-cl", "--target", self.name],
                      [a for a, _ in rec.calls])
        self.assertFalse(any("xwin" in a[0] for a, _ in rec.calls))  # nothing downloaded

    def test_a_toolchain_that_is_not_one_is_refused_by_name(self):
        for args in (["windows", "msvc"], ["windows", "clang-cl", "x"]):
            with self.subTest(args=args), recording() as rec:
                code, _, err = call(["build", *args], cwd=self.game)
                self.assertEqual(code, rmp.USAGE)
                self.assertIn("windows clang-cl", err)
                self.assertEqual(rec.calls, [])

    def test_on_windows_it_points_at_the_native_build(self):
        with windows(), recording() as rec:
            code, out, _ = call(["build", "windows"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("rmp build release", out)
        self.assertEqual(rec.calls, [])

    def test_without_xwin_it_says_where_to_get_it(self):
        with self.which(), recording() as rec:
            code, out, _ = call(["build", "windows", "clang-cl"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("xwin is not installed", out)
        self.assertEqual(rec.calls, [])

    def test_the_licence_is_never_accepted_in_silence(self):
        with self.which(xwin="/usr/bin/xwin"), recording() as rec, \
                unittest.mock.patch.object(rmp.sys.stdin, "isatty", return_value=False):
            code, out, _ = call(["build", "windows", "clang-cl"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("RMP_ACCEPT_MICROSOFT_LICENSE=1", out)
        self.assertIn("licence", out)
        self.assertEqual(rec.calls, [])

    def test_a_no_on_the_terminal_downloads_nothing(self):
        with self.which(xwin="/usr/bin/xwin"), recording() as rec, \
                unittest.mock.patch.object(rmp.sys.stdin, "isatty", return_value=True), \
                unittest.mock.patch("builtins.input", return_value="no"):
            code, out, _ = call(["build", "windows", "clang-cl"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("nothing was downloaded", out)
        self.assertEqual(rec.calls, [])

    def test_accepted_it_fetches_the_crt_this_clang_cl_can_compile(self):
        for major, crt in ((16, "14.39.17.9"), (17, "14.42.17.12"), (18, "14.43.17.13"),
                           (19, None)):
            with self.subTest(clang=major), self.which(xwin="/usr/bin/xwin"), \
                    recording() as rec, \
                    unittest.mock.patch.object(rmp, "clang_cl_major", return_value=major), \
                    unittest.mock.patch.dict(os.environ, {"RMP_ACCEPT_MICROSOFT_LICENSE": "1"}):
                call(["build", "windows", "clang-cl"], cwd=self.game)
                fetch = [a for a, _ in rec.calls if a[0] == "/usr/bin/xwin"]
                self.assertEqual(len(fetch), 1, rec.calls)
                self.assertIn("--accept-license", fetch[0])
                self.assertEqual(fetch[0][-2:], ["--output", str(self.xwin)])
                if crt:
                    self.assertEqual(fetch[0][fetch[0].index("--crt-version") + 1], crt)
                else:
                    self.assertNotIn("--crt-version", fetch[0])

    def test_run_windows_starts_the_exe_under_wine_or_says_it_cannot(self):
        with self.which(wine64="/usr/local/bin/wine64"), recording() as rec:
            code, _, err = call(["run", "windows"], cwd=self.game)
        self.assertEqual(code, rmp.OK, err)
        started = [(a, e) for a, e in rec.calls if a[0] == "/usr/local/bin/wine64"]
        self.assertEqual(len(started), 1)
        self.assertEqual(Path(started[0][0][1]), self.game / f"build/windows/{self.name}.exe")
        self.assertEqual(started[0][1], {"WINEDEBUG": "-all"})
        with self.which(), recording():
            code, out, _ = call(["run", "windows"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("Wine is not installed", out)


class PackageTest(unittest.TestCase):
    """`rmp package`: the archive a release ships, made here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.game = fake_project(Path(self.tmp.name) / "g")

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_target_that_is_not_one_is_refused(self):
        for args in (["nope"], ["web", "x"], ["desktop", "y"]):
            with self.subTest(args=args), recording() as rec:
                code, _, _ = call(["package", *args], cwd=self.game)
                self.assertEqual(code, rmp.USAGE)
                self.assertEqual(rec.calls, [])

    def test_android_names_every_signing_variable_it_lacks(self):
        clean = {k: v for k, v in os.environ.items() if k not in rmp.ANDROID_SIGNING}
        with unittest.mock.patch.dict(os.environ, clean, clear=True), recording() as rec:
            code, out, _ = call(["package", "android"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        for name in rmp.ANDROID_SIGNING:
            self.assertIn(name, out)
        self.assertEqual(rec.calls, [])
        partial = dict(clean, ANDROID_KEYSTORE_FILE="k.jks", ANDROID_KEY_ALIAS="a")
        with unittest.mock.patch.dict(os.environ, partial, clear=True), recording():
            code, out, _ = call(["package", "android"], cwd=self.game)
        self.assertIn("ANDROID_KEYSTORE_PASSWORD, ANDROID_KEY_PASSWORD are not set", out)

    def test_android_refuses_a_keystore_that_is_not_there(self):
        env = {name: "x" for name in rmp.ANDROID_SIGNING}
        env["ANDROID_KEYSTORE_FILE"] = str(Path(self.tmp.name) / "missing.jks")
        with unittest.mock.patch.dict(os.environ, env), recording() as rec:
            code, out, _ = call(["package", "android"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("no such file", out)
        self.assertEqual(rec.calls, [])

    def test_android_signs_both_and_copies_both(self):
        keystore = Path(self.tmp.name) / "upload.jks"
        keystore.write_text("")
        out_dir = self.game / "raymob/app/build/outputs"
        env = {name: "x" for name in rmp.ANDROID_SIGNING}
        env["ANDROID_KEYSTORE_FILE"] = str(keystore)
        for kind, ext in (("bundle", "aab"), ("apk", "apk")):
            (out_dir / kind / "release").mkdir(parents=True)
            (out_dir / kind / "release" / f"app-release.{ext}").write_text(ext)
        with unittest.mock.patch.dict(os.environ, env), recording() as rec:
            code, out, err = call(["package", "android"], cwd=self.game)
        self.assertEqual(code, rmp.OK, out + err)
        gradle = [(a, e) for a, e in rec.calls if "./gradlew" in a]
        self.assertEqual(len(gradle), 1)
        self.assertEqual(gradle[0][0][2:4], ["bundleRelease", "assembleRelease"])
        self.assertEqual(gradle[0][1], {"ANDROID_KEYSTORE_FILE": str(keystore.resolve())})
        for ext in ("aab", "apk"):
            self.assertEqual((self.game / f"build/package/{rmp.Ctx(self.game).name()}-android.{ext}").read_text(), ext)

    def test_android_without_both_files_is_a_failure(self):
        keystore = Path(self.tmp.name) / "upload.jks"
        keystore.write_text("")
        env = {name: "x" for name in rmp.ANDROID_SIGNING}
        env["ANDROID_KEYSTORE_FILE"] = str(keystore)
        with unittest.mock.patch.dict(os.environ, env), recording():
            code, out, _ = call(["package", "android"], cwd=self.game)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("without both", out)

    def desktop(self, system: str, machine: str, upx: str, bash=True):
        """`rmp package` on a machine of that kind, whose build "wrote" the
        game: the commands it ran, and what it said."""
        release = self.game / rmp.RELEASE_DIR
        release.mkdir(parents=True, exist_ok=True)
        (release / "demo").write_text("binary")
        real_which = shutil.which
        with recording({"--print-name": (0, "demo"), "--print-upx": (0, upx)}) as rec, \
                unittest.mock.patch.object(rmp, "system_name", return_value=system), \
                unittest.mock.patch.object(rmp.platform, "machine", return_value=machine), \
                unittest.mock.patch.object(
                    rmp.shutil, "which",
                    side_effect=lambda n: (real_which(n) or "/bin/bash" if bash else None)
                    if n == "bash" else real_which(n)), \
                unittest.mock.patch.dict(os.environ, {"RMP_DRM": "0"}):
            code, out, err = call(["package"], cwd=self.game)
        return rec, code, out + err

    def test_a_bsd_without_bash_packages_when_upx_is_not_asked_of_it(self):
        """FreeBSD, OpenBSD and NetBSD ship no bash, and [upx] enabled names
        none of them by default: tools/upx_pack.sh was started all the same,
        to say so, and `rmp package` died on "bash" not being there."""
        for system, machine, target in (("FreeBSD", "amd64", "freebsd-x64"),
                                        ("OpenBSD", "arm64", "openbsd-arm64"),
                                        ("NetBSD", "amd64", "netbsd-x64")):
            with self.subTest(system=system):
                rec, code, said = self.desktop(system, machine, '["linux-x64-glibc"]', bash=False)
                self.assertEqual(code, rmp.OK, said)
                self.assertFalse([a for a, _ in rec.calls if "tools/upx_pack.sh" in a])
                self.assertTrue((self.game / f"build/package/demo-{target}.zip").is_file())

    def test_upx_packs_the_copy_that_ships_where_it_is_asked(self):
        rec, code, said = self.desktop("Linux", "x86_64", '["linux-x64-glibc"]')
        self.assertEqual(code, rmp.OK, said)
        packed = [a for a, _ in rec.calls if "tools/upx_pack.sh" in a]
        self.assertEqual(len(packed), 1)
        self.assertEqual(packed[0][2:], ["linux-x64-glibc",
                                         str(self.game / "build/package/demo")])
        # ...and where it is asked with no bash to run it, that is what is said.
        rec, code, said = self.desktop("Linux", "x86_64", '["linux-x64-glibc"]', bash=False)
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("needs bash", said)
        self.assertIn("linux-x64-glibc", said)

    def test_an_archive_made_on_musl_says_musl(self):
        """Alpine's binary does not start on Debian, nor Debian's on Alpine:
        `rmp package` on Alpine called its archive linux-x64-glibc."""
        with unittest.mock.patch.object(rmp, "linux_libc", return_value="musl"):
            rec, code, said = self.desktop("Linux", "x86_64", "[]")
        self.assertEqual(code, rmp.OK, said)
        self.assertTrue((self.game / "build/package/demo-linux-x64-musl.zip").is_file())
        self.assertFalse((self.game / "build/package/demo-linux-x64-glibc.zip").exists())
        # ...and the name is a target of the framework's, the one [upx] knows.
        self.assertRegex((REPO / "tools" / "configure.py").read_text(),
                         r'(?m)^    "linux-x64-musl":')

    @unittest.skipUnless(sys.platform.startswith("linux"), "asks this Linux for its C library")
    def test_this_machines_c_library_is_the_one_python_was_built_against(self):
        import platform
        expected = "glibc" if platform.libc_ver()[0] == "glibc" else "musl"
        self.assertEqual(rmp.linux_libc(), expected)

    def test_a_list_that_cannot_be_read_is_not_taken_for_an_empty_one(self):
        rec, code, said = self.desktop("Linux", "x86_64", "not json")
        self.assertEqual(code, rmp.FAILED)
        self.assertIn("--print-upx", said)

    def test_a_mac_packages_one_binary_for_both_kinds_of_mac(self):
        """The macos job configures its release for arm64 and x86_64; `rmp
        package` on a Mac built for the one it ran on, under the same name."""
        rec, code, said = self.desktop("Darwin", "arm64", "[]")
        self.assertEqual(code, rmp.OK, said)
        configures = [a for a, _ in rec.calls if a[:2] == ["cmake", "--preset"]]
        self.assertEqual(configures, [["cmake", "--preset", "release", rmp.MACOS_UNIVERSAL]])
        self.assertTrue((self.game / "build/package/demo-macos.zip").is_file())
        # Nobody else is handed it.
        rec, _, _ = self.desktop("Linux", "x86_64", "[]")
        self.assertEqual([a for a, _ in rec.calls if a[:2] == ["cmake", "--preset"]],
                         [["cmake", "--preset", "release"]])

    def test_the_macos_job_is_handed_the_same_architectures(self):
        steps = load_workflow(self, "_apple.yml")["jobs"]["macos"]["steps"]
        self.assertIn("./rmp ci apple macos", [str(s.get("run", "")).strip() for s in steps])
        workflow = (REPO / "tools/ci/apple.sh").read_text()
        said = re.search(r'cmake --preset release (-DCMAKE_OSX_ARCHITECTURES="[^"]+")', workflow)
        self.assertIsNotNone(said, "the macos job no longer configures a universal release")
        self.assertEqual(said.group(1).replace('"', ""), rmp.MACOS_UNIVERSAL)

    def test_a_staged_archive_holds_the_files_and_the_licences(self):
        ctx = rmp.Ctx(self.game)
        exe = self.game / "demo.exe"
        exe.write_text("binary")
        licences = self.game / "LICENSES.txt"
        licences.write_text("credits")
        with recording():
            archive = rmp.stage_and_zip(ctx, "windows-x64", [exe], licences,
                                        ship_resources=False)
        self.assertEqual(archive, self.game / f"build/package/{ctx.name()}-windows-x64.zip")
        import zipfile
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(sorted(z.namelist()), ["LICENSES.txt", "demo.exe"])
            self.assertEqual(z.read("demo.exe"), b"binary")
        with self.assertRaises(rmp.Refused):
            rmp.stage_and_zip(ctx, "web", [self.game / "nothing.wasm"], licences,
                              ship_resources=False)


class GradleOfflineTest(unittest.TestCase):
    """Gradle runs --offline only inside the build image, whose Gradle home
    is warmed, and only when [android] gradle_offline says so."""

    def flags(self, home, props):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if props is not None:
                (root / "raymob").mkdir()
                (root / "raymob/generated.properties").write_text(props)
            env = {k: v for k, v in os.environ.items() if k != "GRADLE_USER_HOME"}
            if home:
                env["GRADLE_USER_HOME"] = home
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                return rmp.gradle_flags(rmp.Ctx(root))

    def test_each_case(self):
        self.assertEqual(self.flags("/opt/gradle-home", "gradle.offline=true\n"), ["--offline"])
        self.assertEqual(self.flags("/opt/gradle-home", "gradle.offline=false\n"), [])
        self.assertEqual(self.flags("/opt/gradle-home", "x=1\ngradle.offline=truest\n"), [])
        self.assertEqual(self.flags("/opt/gradle-home", None), [])
        self.assertEqual(self.flags("", "gradle.offline=true\n"), [])


class DispatchTest(unittest.TestCase):
    def test_an_unknown_command_suggests_the_near_one(self):
        code, _, err = call(["tset"])
        self.assertEqual(code, 2)
        self.assertIn("did you mean test", err)

    def test_a_framework_command_in_a_game_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            code, _, err = call(["lint"], cwd=game)
            self.assertEqual(code, 2)
            self.assertIn("lint is a framework command; this is a game", err)

    def test_bad_arguments_run_nothing(self):
        for argv in (["build", "debug2"], ["push", "now"], ["deploy"], ["test", "nosuch"],
                     ["clean", "everything"], ["fmt", "all"], ["test", "unit", "smoke"]):
            with self.subTest(argv=argv), recording() as rec:
                code, _, err = call(argv)
                self.assertEqual(code, 2, err)
                self.assertEqual(rec.calls, [])

    def test_outside_a_project_only_help_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(call(["help"], cwd=tmp)[0], 0)
            code, _, err = call(["build"], cwd=tmp)
            self.assertEqual(code, 2)
            self.assertIn("not inside a project", err)


class CiTest(unittest.TestCase):
    """`rmp ci JOB`: one of CI's jobs, run here by the script GitHub and GitLab
    call (tools/ci/JOB.sh), its arguments handed on and its status returned."""

    def project(self, tmp: str) -> Path:
        game = fake_project(Path(tmp) / "g")
        ci = game / "tools" / "ci"
        ci.mkdir(parents=True)
        (ci / "lib.sh").write_text("# shared\n")
        (ci / "lib.ps1").write_text("# shared, in PowerShell\n")
        (ci / "bsd_vm.sh").write_text("# runs in the VM\n")
        (ci / "windows_native.ps1").write_text("exit 4\n")
        (ci / "linux.sh").write_text('echo "linux $*"; exit 3\n')
        (ci / "bsd.sh").write_text('echo "bsd $*"\n')
        return game

    def test_the_jobs_are_the_scripts_but_what_they_share_and_the_vms(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = call(["ci"], cwd=self.project(tmp))
        self.assertEqual(code, 0)
        self.assertEqual(out.split(), ["bsd", "linux", "windows_native"])

    def test_the_frameworks_jobs(self):
        code, out, _ = call(["ci", "list"])
        self.assertEqual(code, 0)
        self.assertIn("bsd", out.split())
        self.assertNotIn("lib", out.split())

    def test_a_job_gets_its_arguments_and_gives_its_status(self):
        if sys.platform == "win32":
            self.skipTest("the stand-in jobs are sh")
        with tempfile.TemporaryDirectory() as tmp:
            game = self.project(tmp)
            got = subprocess.run([sys.executable, str(REPO / "tools" / "rmp.py"), "ci", "linux",
                                  "linux-x64-glibc", "two words"], cwd=game, capture_output=True,
                                 text=True)
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        self.assertIn("linux linux-x64-glibc two words", got.stdout)

    def test_a_powershell_job_runs_under_pwsh_with_its_arguments(self):
        with tempfile.TemporaryDirectory() as tmp, recording({"pwsh": (4, "")}) as rec, \
                unittest.mock.patch.object(rmp.shutil, "which",
                                           lambda name, *a, **k: f"/opt/{name}" if name == "pwsh"
                                           else None):
            code, _, _ = call(["ci", "windows_native", "x64", "two words"], cwd=self.project(tmp))
        self.assertEqual(code, 4)
        self.assertEqual([argv for argv, _ in rec.calls],
                         [["/opt/pwsh", "-NoProfile", "-NonInteractive", "-File",
                           "tools/ci/windows_native.ps1", "x64", "two words"]])

    def test_a_powershell_job_without_pwsh_says_where_to_get_it(self):
        """Windows PowerShell 5.1 is not a stand-in: under it a native
        command's stderr, piped, stops a script that stops on errors."""
        with tempfile.TemporaryDirectory() as tmp, recording() as rec, \
                unittest.mock.patch.object(rmp.shutil, "which", lambda *a, **k: None):
            code, out, err = call(["ci", "windows_native", "x64"], cwd=self.project(tmp))
        self.assertEqual(code, 1)
        self.assertIn("written for PowerShell 7, and pwsh is not on PATH", out + err)
        self.assertEqual(rec.calls, [])

    def test_an_unknown_job_is_refused_with_the_list(self):
        with tempfile.TemporaryDirectory() as tmp, recording() as rec:
            code, out, err = call(["ci", "lnux"], cwd=self.project(tmp))
        self.assertEqual(code, 1)
        self.assertIn("no CI job called 'lnux'", out + err)
        self.assertIn("  bsd\n  linux\n  windows_native", out + err)
        self.assertEqual(rec.calls, [])


class RootTest(unittest.TestCase):
    def test_found_from_a_folder_deep_inside(self):
        self.assertEqual(rmp.find_root(REPO / "examples" / "games"), REPO)

    def test_the_nearest_project_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            outer = fake_project(Path(tmp) / "outer")
            inner = fake_project(outer / "sub" / "inner")
            self.assertEqual(rmp.find_root(inner / "deeper" if (inner / "deeper").mkdir() is None
                                           else inner), inner.resolve())
            self.assertEqual(rmp.find_root(outer / "sub"), outer.resolve())

    def test_nothing_above_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(rmp.find_root(Path(tmp)))


class DelegationTest(unittest.TestCase):
    """Inside a game, a framework rmp on PATH runs the game's own copy."""

    def game_with_recording_rmp(self, tmp):
        game = fake_project(Path(tmp) / "g")
        (game / "tools" / "rmp.py").write_text(
            "import json, os, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], 'delegated': os.environ.get('RMP_DELEGATED')}))\n"
            "sys.exit(7)\n")
        return game

    def run_in(self, cwd, *argv, env=None):
        return subprocess.run([sys.executable, str(RMP_PY), *argv], cwd=cwd,
                              capture_output=True, text=True,
                              env=dict(os.environ, **(env or {})))

    def test_it_runs_the_projects_own_copy_with_every_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = self.game_with_recording_rmp(tmp)
            got = self.run_in(game, "build", "release", "a b", "*")
            self.assertEqual(got.returncode, 7)
            said = json.loads(got.stdout)
            self.assertEqual(said["argv"], ["build", "release", "a b", "*"])
            self.assertEqual(said["delegated"], "1")

    def test_new_is_never_delegated(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = self.game_with_recording_rmp(tmp)
            got = self.run_in(game, "new", "--help")
            self.assertNotIn('"argv"', got.stdout)

    def test_the_guard_and_the_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = self.game_with_recording_rmp(tmp)
            for env in ({"RMP_DELEGATED": "1"}, {"RMP_NO_DELEGATE": "1"}):
                with self.subTest(env=env):
                    got = self.run_in(game, "help", env=env)
                    self.assertTrue(got.stdout.startswith("usage: rmp"), got.stdout)

    def test_the_same_file_is_not_delegated_to(self):
        self.assertIsNone(rmp.delegate(REPO, ["help"]))


class CommandSequenceTest(unittest.TestCase):
    """What each command runs, exactly, on POSIX and on Windows."""

    NAME = {"tools/configure.py --print-name": (0, "demo\n")}

    def run_cmd(self, argv, win=False, answers=None, cwd=REPO):
        with windows(win), recording(dict(self.NAME, **(answers or {}))) as rec, quiet():
            code = rmp.main(argv, cwd=cwd)
        return code, [c for c, _ in rec.calls if "--print-name" not in " ".join(c)]

    def test_build_and_release_each_in_its_own_folder(self):
        """Seen red when both went to build/: the release configured over the
        debug tree and inherited its [dev] compiler."""
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with windows(False), recording(self.NAME) as rec, quiet() as out:
                code = rmp.main(["build"], cwd=game)
            self.assertEqual(code, 0)
            self.assertEqual([c for c, _ in rec.calls if "--print-name" not in " ".join(c)],
                             [["cmake", "--preset", "debug"],
                              ["cmake", "--build", "--preset", "debug", "--target", "demo"]])
            self.assertIn("built  build/debug/demo", out.getvalue())
            with windows(False), recording(self.NAME) as rec, quiet() as out:
                rmp.main(["build", "release"], cwd=game)
            self.assertEqual([c for c, _ in rec.calls if "--print-name" not in " ".join(c)],
                             [["cmake", "--preset", "release"],
                              ["cmake", "--build", "--preset", "release", "--target", "demo"]])
            self.assertIn("built  build/release/demo", out.getvalue())

    def test_run_builds_debug_and_runs_it_and_the_exe_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            _, calls = self.run_cmd(["run"], cwd=game)
            self.assertEqual(calls, [["cmake", "--preset", "debug"],
                                     ["cmake", "--build", "--preset", "debug", "--target", "demo"],
                                     [str(game.resolve() / "build" / "debug" / "demo")]])
            _, calls = self.run_cmd(["run"], win=True, cwd=game)
            self.assertEqual(calls[-1], [str(game.resolve() / "build" / "debug" / "demo.exe")])

    def test_pack_builds_the_packer_in_the_debug_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            _, calls = self.run_cmd(["pack"], cwd=game)
            self.assertEqual(calls, [["cmake", "--preset", "debug"],
                                     ["cmake", "--build", "--preset", "debug", "--target",
                                      "pack_resources"]])

    def test_web_configures_and_builds_its_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            saved = os.environ.get("EMSDK")
            os.environ["EMSDK"] = tmp
            try:
                with windows(False), recording(self.NAME) as rec, quiet() as out:
                    code = rmp.main(["web"], cwd=game)
            finally:
                if saved is None:
                    os.environ.pop("EMSDK", None)
                else:
                    os.environ["EMSDK"] = saved
            self.assertEqual(code, 0)
            self.assertEqual([c for c, _ in rec.calls if "--print-name" not in " ".join(c)],
                             [["cmake", "--preset", "web"], ["cmake", "--build", "--preset", "web"]])
            self.assertIn("build/web/demo.html", out.getvalue())

    def test_example_builds_in_its_own_folder(self):
        _, calls = self.run_cmd(["example", "games/01_pong"])
        self.assertEqual(calls[0][:5], ["cmake", "-S", ".", "-B", "build/examples"])
        self.assertEqual(calls[1], ["cmake", "--build", "build/examples", "--target",
                                    "example_games_01_pong"])
        self.assertEqual(calls[2], [str(REPO / "build" / "examples" / "example_games_01_pong")])

    def test_the_test_stages_build_and_run_in_the_debug_folder(self):
        debug = REPO / "build" / "debug"
        for stage, want in (
                ("unit", [["cmake", "--preset", "debug", "-DBUILD_TESTS=ON", "-DRMP_WERROR=ON"],
                          ["cmake", "--build", "--preset", "debug", "--target", "unit_test"],
                          ["bash", "tools/test_locales.sh", "build/test-locales"],
                          [str(debug / "unit_test")],
                          [str(debug / "unit_test"), "--order-by=rand", "--rand-seed=1337",
                           "--test-suite-exclude=audio: device"],
                          ["cmake", "--build", "--preset", "debug", "--target", "game_test"],
                          [str(debug / "game_test")]]),
                ("layout", [["cmake", "--preset", "debug", "-DBUILD_UI_TESTS=ON"],
                            ["cmake", "--build", "--preset", "debug", "--target",
                             "ui_layout_test"],
                            [str(debug / "ui_layout_test")]])):
            with self.subTest(stage=stage):
                with windows(False), recording(self.NAME) as rec, quiet(), \
                        unittest.mock.patch.object(rmp, "find_bash", lambda: "bash"):
                    self.assertEqual(rmp.main(["test", stage], cwd=REPO), 0)
                self.assertEqual([c for c, _ in rec.calls], want)
                envs = [e for c, e in rec.calls if c[0].endswith("unit_test")]
                for env in envs:
                    self.assertEqual(env, {"LOCPATH": "build/test-locales"})

    def test_web_refuses_without_the_emsdk_before_running_anything(self):
        env = dict(os.environ)
        env.pop("EMSDK", None)
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            saved = os.environ.pop("EMSDK", None)
            try:
                code, calls = self.run_cmd(["web"], cwd=game)
            finally:
                if saved is not None:
                    os.environ["EMSDK"] = saved
            self.assertEqual(code, 1)
            self.assertEqual(calls, [])

    def test_android_on_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            apk = game / "raymob" / "app" / "build" / "x.apk"
            apk.parent.mkdir(parents=True)
            apk.write_text("")
            _, calls = self.run_cmd(["android"], cwd=game)
            self.assertEqual(calls[-1], ["sh", "./gradlew", "assembleDebug"])

    def test_unpack_with_and_without_a_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            pack = game / "resources" / "resources.rres"
            pack.parent.mkdir()
            pack.write_text("x")
            self.assertEqual(self.run_cmd(["unpack"], cwd=game)[0], 0)
            self.assertFalse(pack.exists())
            self.assertEqual(self.run_cmd(["unpack"], cwd=game)[0], 0)



class SmokeStepTest(unittest.TestCase):
    """`rmp test smoke` boots the game and reads what it printed -- and, now,
    how it ended. The markers come out before the process ends, and a Debug
    build's LeakSanitizer reports at exit, after them, with a status the step
    used to ignore: a game that leaked passed."""

    BOOTED = ("INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=1\n"
              "INFO: RAY_TEST_RENDER_OK frame=5 hash=1\nINFO: RAY_TEST_DONE_FRAMES rendered=10\n"
              "INFO: RAY_TEST_REPORTS=0\n")
    # What src/rmp/app/app.cpp says when InitWindow() opened nothing.
    NO_SCREEN = ("WARNING: GLFW: Failed to initialize GLFW\n"
                 "WARNING: SYSTEM: Failed to initialize platform\n"
                 "ERROR: RAY_TEST_BOOT_FAIL no window: InitWindow() did not initialise the "
                 "platform.\n")

    def smoke(self, code, out, plain_c=False, no_screen=(1, NO_SCREEN), system="Linux"):
        """A game on the framework -- its sources in src/rmp/, as `rmp new`
        copies them -- or, with plain_c, one that followed examples/plain_c's
        recipe and has none. Started with an empty DISPLAY and WAYLAND_DISPLAY,
        it answers `no_screen`."""
        def game_run(env):
            return no_screen if env.get("DISPLAY") == "" else (code, out)

        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            if not plain_c:
                (game / "src" / "rmp").mkdir(parents=True)
            answers = {"tools/configure.py --print-name": (0, "demo\n"),
                       str(Path("build") / "debug" / "demo"): game_run}
            original = rmp.system_name
            rmp.system_name = lambda: system
            try:
                with windows(False), recording(answers) as rec, quiet() as printed:
                    code = rmp.main(["test", "smoke"], cwd=game)
            finally:
                rmp.system_name = original
            self.runs = [env for argv, env in rec.calls if argv[0].endswith("demo")]
            return code, printed.getvalue()

    def test_with_no_screen_the_game_says_so_and_ends_with_1(self):
        """raylib's CloseWindow() after a failed InitWindow() called OpenGL
        through pointers nobody loaded: SIGSEGV on the way out, or ASan's SEGV
        report in a Debug build (seen 2026-12-11 with a driver that refused).
        The smoke starts the game a second time with no screen, and holds it to
        the failure it should be: RAY_TEST_BOOT_FAIL and 1."""
        code, out = self.smoke(0, self.BOOTED)
        self.assertEqual(code, 0, out)
        self.assertIn("with no screen to open a window on, it said so and ended with 1", out)
        self.assertEqual(self.runs[1], {"RAY_TEST_MAX_FRAMES": "10", "DISPLAY": "",
                                        "WAYLAND_DISPLAY": ""})
        segv = ("==9==ERROR: AddressSanitizer: SEGV on unknown address 0xfffffffffffffff8\n"
                "    #0 0x5 in rlUnloadRenderBatch thirdparty/raylib/src/rlgl.h:2915:5\n")
        for answer, says in (((1, self.NO_SCREEN + segv), "a sanitizer reported the run above"),
                             ((-11, self.NO_SCREEN), "the game ended with -11"),
                             ((0, self.NO_SCREEN), "the game ended with 0"),
                             ((1, "WARNING: something else\n"), "it must say RAY_TEST_BOOT_FAIL"),
                             ((0, self.BOOTED), "the game ended with 0")):
            with self.subTest(answer=answer):
                code, out = self.smoke(0, self.BOOTED, no_screen=answer)
                self.assertEqual(code, 1, out)
                self.assertIn("with no screen to open a window on", out)
                self.assertIn(says, out)

    def test_only_linux_has_a_run_with_no_screen(self):
        for system in ("Darwin", "Windows", "FreeBSD"):
            with self.subTest(system=system):
                code, out = self.smoke(0, self.BOOTED, no_screen=(-11, ""), system=system)
                self.assertEqual(code, 0, out)
                self.assertNotIn("no screen", out)
                self.assertEqual(len(self.runs), 1)

    def test_a_mistake_the_framework_reported_fails_the_smoke(self):
        """RAY_TEST_REPORTS=<n> is how many of the game's mistakes the
        framework said once (RMP_REPORT_ONCE), printed after the last frame.
        In a game as in the framework, 0 or a failure (Omar, 2026-10-11) --
        and a run that printed no count proves nothing, so it fails too."""
        clean = self.BOOTED.replace("INFO: RAY_TEST_REPORTS=0\n", "")
        warning = 'WARNING: UI: rmp::ui::button("Pause") outside begin()/end()\n'
        for count in ("1", "10", "2 "):
            with self.subTest(count=count):
                code, out = self.smoke(0, clean + warning + f"INFO: RAY_TEST_REPORTS={count}\n")
                self.assertEqual(code, 1, out)
                self.assertIn("the framework reported a mistake in the game", out)
                self.assertIn(warning.strip(), out)
        code, out = self.smoke(0, clean)
        self.assertEqual(code, 1, out)
        self.assertIn("no RAY_TEST_REPORTS line", out)
        code, out = self.smoke(0, clean + "INFO: RAY_TEST_REPORTS=0\n")
        self.assertEqual(code, 0, out)
        self.assertIn("the framework reported no mistake in it", out)

    def test_a_game_in_plain_c_has_no_count_to_print(self):
        """examples/plain_c's recipe takes src/rmp/ away: no framework, so no
        report and no line saying how many -- and still booted and drawn."""
        clean = self.BOOTED.replace("INFO: RAY_TEST_REPORTS=0\n", "")
        code, out = self.smoke(0, clean, plain_c=True)
        self.assertEqual(code, 0, out)
        self.assertIn("plain C: no framework to report a mistake", out)
        code, out = self.smoke(0, clean.replace("RAY_TEST_RENDER_OK", "RAY_TEST_RENDER_FAIL"),
                               plain_c=True)
        self.assertEqual(code, 1, out)

    def test_a_clean_run_passes(self):
        code, out = self.smoke(0, self.BOOTED)
        self.assertEqual(code, 0, out)
        self.assertIn("booted and rendered", out)

    def test_an_exit_status_is_a_failure_even_after_every_marker(self):
        """Seen red with a game that exits 23 -- LeakSanitizer's own status."""
        code, out = self.smoke(23, self.BOOTED)
        self.assertEqual(code, 1, out)
        self.assertIn("the game exited with status 23", out)

    def test_a_sanitizer_report_is_a_failure_whatever_the_status(self):
        for report in ("==7==ERROR: LeakSanitizer: detected memory leaks\n",
                       "==7==ERROR: AddressSanitizer: heap-use-after-free on address\n",
                       "src/rmp/x.cpp:3:5: runtime error: signed integer overflow\n"):
            for status in (0, 1):
                with self.subTest(report=report, status=status):
                    code, out = self.smoke(status, self.BOOTED + report)
                    self.assertEqual(code, 1, out)
                    self.assertIn("a sanitizer reported the run above", out)
                    self.assertIn(report.strip(), out)

    def test_the_report_is_what_gets_printed(self):
        text = "a\nb\n==1==ERROR: AddressSanitizer: x\n" + "".join(f"#{i}\n" for i in range(60))
        report = rmp.sanitizer_report(text)
        self.assertTrue(report.startswith("==1==ERROR: AddressSanitizer: x"))
        self.assertEqual(len(report.splitlines()), 40)
        self.assertEqual(rmp.sanitizer_report(self.BOOTED), "")

class RunRrTest(unittest.TestCase):
    """`rmp run [rr] [release]` (Omar, 2026-12-12): debug by default, the
    release a player gets with `release`, and with `rr` the run recorded by
    rr into build/rr/ -- an optional tool of the developer's, never in the
    image or CI, so these stand in for it."""

    def run_it(self, args, which="/usr/bin/rr", system="Linux", sanitize=None,
               trace=True, code=0):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            if sanitize is not None:
                with open(game / rmp.TOML, "a") as f:
                    f.write(f"[dev]\nsanitize = {json.dumps(sanitize)}\n")

            def played(env):
                if trace and env.get("_RR_TRACE_DIR"):
                    folder = Path(env["_RR_TRACE_DIR"])
                    (folder / "demo-0").mkdir(parents=True)
                    (folder / "latest-trace").symlink_to("demo-0")
                return code, ""

            answers = {"tools/configure.py --print-name": (0, "demo\n"), "/demo": played}
            real_which = shutil.which
            with windows(False), console(drm="0"), recording(answers) as rec, \
                    quiet() as printed, contextlib.redirect_stderr(printed), \
                    unittest.mock.patch.object(rmp, "system_name", lambda: system), \
                    unittest.mock.patch.object(rmp.shutil, "which",
                                               lambda n, *a, **k: which if n == "rr"
                                               else real_which(n, *a, **k)):
                try:
                    status = rmp.main(args, cwd=game)
                except SystemExit as stop:
                    status = stop.code
            self.calls = rec.calls
            self.game = game
            return status, printed.getvalue()

    def started(self):
        return [(argv, env) for argv, env in self.calls if argv[-1].endswith("/demo")]

    def test_run_is_debug_and_release_is_the_release(self):
        status, out = self.run_it(["run"])
        self.assertEqual(status, 0, out)
        self.assertIn(["cmake", "--preset", "debug"], [argv for argv, _ in self.calls])
        self.assertTrue(self.started()[0][0][-1].endswith(str(Path("build/debug/demo"))))
        status, out = self.run_it(["run", "release"])
        self.assertEqual(status, 0, out)
        self.assertIn(["cmake", "--preset", "release"], [argv for argv, _ in self.calls])
        self.assertTrue(self.started()[0][0][-1].endswith(str(Path("build/release/demo"))))

    def test_rr_records_into_build_rr_and_says_how_to_replay(self):
        for args, preset in ((["run", "rr"], "debug"), (["run", "rr", "release"], "release"),
                             (["run", "release", "rr"], "release")):
            with self.subTest(args=args):
                status, out = self.run_it(args, code=3)
                self.assertEqual(status, 3, out)  # the game's own exit code
                argv, env = self.started()[0]
                self.assertEqual(argv[:2], ["rr", "record"])
                self.assertTrue(argv[-1].endswith(str(Path(f"build/{preset}/demo"))), argv)
                self.assertEqual(env["_RR_TRACE_DIR"], str(self.game / "build" / "rr"))
                self.assertIn("detect_leaks=0", env["ASAN_OPTIONS"])
                self.assertIn("replay    rr replay build/rr/latest-trace", out)

    def test_a_recording_rr_could_not_make_is_said(self):
        status, out = self.run_it(["run", "rr"], trace=False, code=1)
        self.assertEqual(status, 1, out)
        self.assertIn("nothing recorded: rr needs the processor's performance counters", out)

    def test_what_rr_cannot_do_is_refused_before_a_build(self):
        for args, kw, says in (
                (["run", "rr"], {"which": None}, "rr is not installed: `rmp doctor` says how"),
                (["run", "rr"], {"system": "Darwin"}, "rr records on Linux only, and this is Darwin"),
                (["run", "rr", "sudo"], {}, "sudo or rr, not both"),
                (["run", "rr", "rr"], {}, "each word once"),
                (["run", "fast"], {}, "rmp run takes rr, release, sudo or windows, not 'fast'"),
                (["run", "rr"], {"sanitize": ["valgrind"]}, "valgrind and rr cannot both run")):
            with self.subTest(args=args, kw=kw):
                status, out = self.run_it(args, **kw)
                self.assertNotEqual(status, 0, out)
                self.assertIn(says, out)
                self.assertEqual(self.started(), [])
                if "valgrind" not in says:
                    self.assertNotIn(["cmake", "--preset", "debug"],
                                     [argv for argv, _ in self.calls])


class ValgrindRunTest(unittest.TestCase):
    """[dev] sanitize = ["valgrind"] (Omar, 2026-12-11): every Debug program
    rmp starts -- the game, the smoke run, the unit tests -- goes under
    memcheck, and a leak or a bad read or write is its exit status, 99."""

    BOOTED = SmokeStepTest.BOOTED
    LEAK = ("==9== 448 bytes in 2 blocks are definitely lost in loss record 3 of 4\n"
            "==9==    at 0x4846828: malloc (vgpreload_memcheck-amd64-linux.so)\n"
            "==9==    by 0x10A: make_one (src/rmp/x.cpp:12)\n")

    def smoke(self, sanitize, which="/usr/bin/valgrind", system="Linux", env=None,
              out=None, code=0):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            (game / "src" / "rmp").mkdir(parents=True)
            with open(game / rmp.TOML, "a") as f:
                f.write(f"[dev]\nsanitize = {json.dumps(sanitize)}\n")
            answers = {"tools/configure.py --print-name": (0, "demo\n"),
                       str(Path("build") / "debug" / "demo"):
                           lambda e: SmokeStepTest.NO_SCREEN and (1, SmokeStepTest.NO_SCREEN)
                           if e.get("DISPLAY") == "" else (code, out or self.BOOTED)}
            real_which = shutil.which
            with windows(False), recording(answers) as rec, quiet() as printed, \
                    unittest.mock.patch.object(rmp, "system_name", lambda: system), \
                    unittest.mock.patch.object(rmp.shutil, "which",
                                               lambda n, *a, **k: which if n == "valgrind"
                                               else real_which(n, *a, **k)), \
                    unittest.mock.patch.dict(os.environ, env or {}):
                rmp.said_without_valgrind.clear()
                status = rmp.main(["test", "smoke"], cwd=game)
            self.games = [argv for argv, _ in rec.calls if argv[-1].endswith("demo")]
            return status, printed.getvalue()

    def test_the_game_starts_under_memcheck_when_the_toml_says_so(self):
        status, out = self.smoke(["valgrind"])
        self.assertEqual(status, rmp.OK, out)
        self.assertEqual(len(self.games), 2)  # the boot, and the boot with no screen
        for argv in self.games:
            self.assertEqual(argv[:len(rmp.VALGRIND)], list(rmp.VALGRIND))
            self.assertIn("--error-exitcode=99", argv)
            self.assertIn("--errors-for-leak-kinds=definite,indirect", argv)
        status, out = self.smoke(["address", "undefined"])
        self.assertEqual(status, rmp.OK, out)
        self.assertTrue(all(argv[0].endswith("demo") for argv in self.games), self.games)

    def test_a_leak_memcheck_reports_fails_the_smoke(self):
        status, out = self.smoke(["valgrind", "undefined"], out=self.BOOTED + self.LEAK, code=99)
        self.assertEqual(status, 1, out)
        self.assertIn("a sanitizer reported the run above (exit 99)", out)
        self.assertIn("are definitely lost in loss record 3 of 4", out)
        self.assertIn("make_one (src/rmp/x.cpp:12)", out)

    def test_without_valgrind_it_is_said_once_and_the_game_starts_as_it_is(self):
        status, out = self.smoke(["valgrind"], which=None)
        self.assertEqual(status, rmp.OK, out)
        self.assertEqual(out.count("[dev] sanitize lists valgrind, which is not installed"), 1)
        self.assertTrue(all(argv[0].endswith("demo") for argv in self.games), self.games)

    def test_without_valgrind_a_ci_run_is_refused(self):
        status, out = self.smoke(["valgrind"], which=None,
                                 env={"RMP_REQUIRE_SANITIZERS": "1"})
        self.assertEqual(status, 1, out)
        self.assertIn("RMP_REQUIRE_SANITIZERS=1 refuses a run without it", out)

    def test_not_where_valgrind_does_not_run(self):
        for system in ("Darwin", "Windows"):
            with self.subTest(system=system):
                status, out = self.smoke(["valgrind"], system=system)
                self.assertEqual(status, rmp.OK, out)
                self.assertTrue(all(argv[0].endswith("demo") for argv in self.games))

    def test_the_examples_boot_under_the_same_options(self):
        """tools/examples_build.sh says the options again, in bash: they are
        held to tools/rmp.py's, so an example and the game meet one memcheck."""
        text = (REPO / "tools" / "examples_build.sh").read_text()
        found = re.search(r"UNDER=\((valgrind[^)]*)\)", text)
        self.assertIsNotNone(found, "examples_build.sh no longer starts the examples under valgrind")
        self.assertEqual(tuple(shlex.split(found.group(1))), rmp.VALGRIND)
        self.assertIn('${UNDER[@]+"${UNDER[@]}"} "$exe"', text)
        self.assertIn("--print-sanitize", text)

    def test_the_unit_tests_run_under_it_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with open(game / rmp.TOML, "a") as f:
                f.write('[dev]\nsanitize = ["valgrind"]\n')
            ctx = rmp.Ctx(game)
            with windows(False), recording() as rec, quiet(), \
                    unittest.mock.patch.object(rmp, "system_name", lambda: "Linux"), \
                    unittest.mock.patch.object(rmp.shutil, "which",
                                               lambda n, *a, **k: "/usr/bin/" + n):
                rmp.run_step(ctx, ("run", [rmp.DEBUG_DIR + "/game_test", "-ts=x"]))
                rmp.run_step(ctx, ("run", ["{python}", "tools/x.py"]))
            built, script = rec.calls[0][0], rec.calls[1][0]
            self.assertEqual(built[:len(rmp.VALGRIND)], list(rmp.VALGRIND))
            self.assertTrue(built[len(rmp.VALGRIND)].endswith("game_test"))
            self.assertEqual(built[-1], "-ts=x")
            self.assertNotIn("valgrind", script)


class DoctorReportTest(unittest.TestCase):
    """`rmp doctor report` (Omar, 2026-12-11): one run of the game's debug
    build, written to one file with what explains how it went -- for a machine
    nobody here can reach, a classroom's WSL where the leaks and the flicker
    were seen together."""

    LOG = ("INFO: Platform backend: DESKTOP (GLFW)\n"
           "INFO: GL: Renderer: D3D12 (Intel(R) UHD Graphics)\n"
           "INFO: GL: Version: 4.6 (Core Profile) Mesa 25.2.8\n"
           "INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=1\n"
           "INFO: RAY_TEST_DONE_FRAMES rendered=600\n")
    LEAK = ("==1==ERROR: LeakSanitizer: detected memory leaks\n\n"
            "Direct leak of 448 byte(s) in 2 object(s) allocated from:\n"
            "    #0 0x5 in calloc\n    #1 0x7 (/lib/x86_64-linux-gnu/libGLX_mesa.so.0+0x4152e)\n"
            + "".join(f"    #{i} 0x9 in frame_{i}\n" for i in range(2, 60)))

    def report(self, code=0, out=LOG, project=True):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g") if project else Path(tmp)
            answers = {"tools/configure.py --print-name": (0, "demo\n"),
                       str(Path("build") / "debug" / "demo"): (code, out)}
            ticks = iter((100.0, 110.0))
            env = {"GALLIUM_DRIVER": "d3d12", "WSL_DISTRO_NAME": "Ubuntu",
                   "GH_TOKEN": "ghp_not_to_be_written", "DISPLAY": ":0"}
            with windows(False), recording(answers) as rec, quiet() as printed, \
                    unittest.mock.patch.dict(os.environ, env), \
                    unittest.mock.patch.object(rmp, "monotonic", lambda: next(ticks)):
                status = rmp.main(["doctor", "report"], cwd=game)
            written = game / "build" / "report" / "report.txt"
            text = written.read_text() if written.is_file() else ""
            self.calls = rec.calls
            return status, printed.getvalue(), text

    def test_one_run_written_with_what_explains_it(self):
        status, out, text = self.report()
        self.assertEqual(status, rmp.OK, out)
        self.assertIn("wrote", out)
        for section in ("== the machine ==", "== the environment ==", "== the GL stack ==",
                        "== the game ==", "== what a sanitizer said ==", "== the whole log =="):
            self.assertIn(section, text)
        self.assertIn("60.0 frames a second (600 in 10.00 s", text)
        self.assertIn("GALLIUM_DRIVER=d3d12", text)
        self.assertIn("WSL_DISTRO_NAME=Ubuntu", text)
        self.assertIn("vblank_mode (not set)", text)
        self.assertIn("GL: Renderer: D3D12", text)
        self.assertIn("nothing: no sanitizer reported this run", text)
        game_runs = [env for argv, env in self.calls if argv[0].endswith("demo")]
        self.assertEqual(len(game_runs), 1)
        self.assertEqual(game_runs[0]["RAY_TEST_MAX_FRAMES"], str(rmp.REPORT_FRAMES))
        self.assertIn("fast_unwind_on_malloc=0", game_runs[0]["ASAN_OPTIONS"])

    def test_nothing_outside_the_list_is_written(self):
        _, _, text = self.report()
        self.assertNotIn("GH_TOKEN", text)
        self.assertNotIn("ghp_not_to_be_written", text)

    def test_a_leak_is_written_whole_not_cut_to_forty_lines(self):
        status, out, text = self.report(code=1, out=self.LOG + self.LEAK)
        self.assertEqual(status, rmp.OK, out)
        self.assertIn("a sanitizer reported", out)
        self.assertIn("libGLX_mesa.so.0", text)
        self.assertIn("#59 0x9 in frame_59", text)
        self.assertIn("exit      1", text)

    def test_a_game_that_drew_nothing_says_so(self):
        _, _, text = self.report(code=1, out="WARNING: GLFW: Failed to initialize GLFW\n")
        self.assertIn("no frame was drawn", text)

    def test_outside_a_project_it_is_refused_and_other_words_are_not_known(self):
        status, out, _ = self.report(project=False)
        self.assertEqual(status, 1, out)
        self.assertIn("rmp doctor report runs this project's game", out)
        code, out, err = call(["doctor", "reprot"])
        self.assertNotEqual(code, rmp.OK, out)
        self.assertIn("unexpected: reprot", out + err)


class RetireOldBuildTest(unittest.TestCase):
    """build/ was the debug and the release build at once before each had a
    folder. What a checkout from then left at the top of build/ -- a
    CMakeCache.txt, the game, the test binaries -- is read by nothing now, and
    CMakeLists.txt refuses to configure there. The first rmp command that
    configures removes it, says so once, and keeps every folder that is a build
    of its own. It replaced reconfigure(), which deleted all of build/ whenever
    debug and release took turns in it."""

    OLD = ("CMakeCache.txt", "CMakeFiles/cmake.check_cache", "build.ninja", ".ninja_log",
           "demo", "unit_test", "compile_commands.json", "thirdparty/raylib/libraylib.a",
           "sanitize.build.log", "mystuff/notes.txt")
    KEPT = ("debug/CMakeCache.txt", "release/demo", "web/demo.html", "lint/CMakeCache.txt",
            "examples-check/screenshots/a.png", "test-locales/de_DE/LC_NUMERIC", "memory/demo")

    def old_tree(self, root):
        for rel in self.OLD + self.KEPT:
            path = root / "build" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        os.chmod(root / "build" / "unit_test", 0o400)

    def run_cmd(self, argv, cwd, answers=None):
        """What ran, and whether the old cache was still there when each
        command started -- so `removed before the first configure` is seen."""
        rec_answers = {"--print-name": (0, "demo\n"), **(answers or {})}
        seen = []
        with windows(False), recording(rec_answers) as rec, quiet() as out:
            original = rec.__call__

            def spy(ctx, argv, **kw):
                seen.append((ctx.root / "build" / "CMakeCache.txt").exists())
                return original(ctx, argv, **kw)
            rmp.Ctx.run = lambda self, *a, **k: spy(self, *a, **k)
            code = rmp.main(argv, cwd=cwd)
        return code, [c for c, _ in rec.calls], seen, out.getvalue()

    def test_the_old_tree_goes_once_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_project(Path(tmp) / "g")
            self.old_tree(root)
            code, calls, seen, out = self.run_cmd(["build"], root)
            self.assertEqual(code, 0)
            self.assertEqual(calls[0], ["cmake", "--preset", "debug"])
            self.assertEqual(set(seen), {False}, "a command ran with the old cache still there")
            self.assertIn("build/ is a build from before debug and release", out)
            for rel in self.OLD:
                self.assertFalse((root / "build" / rel).exists(), rel)
            for rel in self.KEPT:
                self.assertTrue((root / "build" / rel).exists(), rel)
            _, _, _, again = self.run_cmd(["build"], root)
            self.assertNotIn("build/ is a build from", again)

    def test_every_command_that_configures_retires_it_first(self):
        emsdk = os.environ.get("EMSDK")
        for argv, cwd_framework in ((["build"], False), (["build", "release"], False),
                                    (["run"], False), (["pack"], False),
                                    (["test", "unit"], False), (["test", "smoke"], False),
                                    (["web"], False), (["example", "games/01_pong"], True)):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as tmp:
                if cwd_framework:
                    # rmp example lists the framework's own examples: a copy of
                    # the tree is too much, so the old build is put in the
                    # checkout's build/ and the recorder runs nothing.
                    root = Path(tmp) / "fw"
                    shutil.copytree(REPO / "examples", root / "examples")
                    fake_project(root, framework=True)
                else:
                    root = fake_project(Path(tmp) / "g")
                    (root / "tests" / "game").mkdir(parents=True)
                    (root / "tests" / "game" / "a_test.cpp").write_text("")
                self.old_tree(root)
                os.environ["EMSDK"] = tmp
                try:
                    _, calls, seen, out = self.run_cmd(
                        argv, root, {str(Path("build") / "debug" / "demo"): (0, SmokeStepTest.BOOTED)})
                finally:
                    if emsdk is None:
                        os.environ.pop("EMSDK", None)
                    else:
                        os.environ["EMSDK"] = emsdk
                self.assertTrue(calls, "nothing ran")
                self.assertEqual(set(seen), {False})
                self.assertIn("build/ is a build from before debug and release", out)
                self.assertFalse((root / "build" / "CMakeCache.txt").exists())
                self.assertTrue((root / "build" / "debug" / "CMakeCache.txt").exists())

    def test_without_one_nothing_is_said_or_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_project(Path(tmp) / "g")
            _, _, _, out = self.run_cmd(["build"], root)
            self.assertNotIn("build/ is a build from", out)
            self.assertFalse((root / "build").exists())
            for rel in self.KEPT + ("stray.log",):
                (root / "build" / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / "build" / rel).write_text("x")
            _, _, _, out = self.run_cmd(["build", "release"], root)
            self.assertNotIn("build/ is a build from", out)
            for rel in self.KEPT + ("stray.log",):
                self.assertTrue((root / "build" / rel).exists(), rel)

    def test_a_cache_in_a_folder_of_its_own_is_not_the_old_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_project(Path(tmp) / "g")
            (root / "build" / "release").mkdir(parents=True)
            (root / "build" / "release" / "CMakeCache.txt").write_text("x")
            (root / "build" / "game_notes.txt").write_text("x")
            _, _, _, out = self.run_cmd(["run"], root)
            self.assertNotIn("build/ is a build from", out)
            self.assertTrue((root / "build" / "game_notes.txt").exists())

    def test_a_symlink_in_the_old_tree_is_removed_and_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_project(Path(tmp) / "g")
            self.old_tree(root)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("x")
            (root / "build" / "linked").symlink_to(outside, target_is_directory=True)
            self.run_cmd(["build"], root)
            self.assertFalse((root / "build" / "linked").exists())
            self.assertTrue((outside / "keep.txt").exists())


class PresetsTest(unittest.TestCase):
    """CMakePresets.json says where each build goes, and rmp runs what it
    built from the same folders. debug and release shared build/ until the
    release configure inherited the debug one's [dev] compiler."""

    def presets(self):
        return json.loads((REPO / "CMakePresets.json").read_text())

    def test_debug_and_release_are_rmps_folders(self):
        """Seen red with both at ${sourceDir}/build."""
        dirs = {p["name"]: p.get("binaryDir") for p in self.presets()["configurePresets"]}
        self.assertEqual(dirs["debug"], "${sourceDir}/" + rmp.DEBUG_DIR)
        self.assertEqual(dirs["release"], "${sourceDir}/" + rmp.RELEASE_DIR)
        self.assertEqual(rmp.DEBUG_DIR, f"{rmp.BUILD_ROOT}/debug")
        self.assertEqual(rmp.RELEASE_DIR, f"{rmp.BUILD_ROOT}/release")

    def test_every_preset_has_a_folder_of_its_own_inside_build(self):
        seen = {}
        for preset in self.presets()["configurePresets"]:
            if preset.get("hidden"):
                self.assertNotIn("binaryDir", preset, "a hidden preset hands its folder down")
                continue
            folder = preset.get("binaryDir", "")
            with self.subTest(preset=preset["name"]):
                self.assertRegex(folder, r"^\$\{sourceDir\}/build/[\w-]+$")
                self.assertIn(folder.rsplit("/", 1)[1], rmp.BUILD_DIRS)
                self.assertNotIn(folder, seen, f"{preset['name']} shares {folder} with "
                                 f"{seen.get(folder)}")
                seen[folder] = preset["name"]

    def test_the_drm_presets_are_debug_and_release_for_drm_in_folders_of_their_own(self):
        """A console and a desktop on one machine never share a cache: seen red
        with debug-drm's binaryDir left to the debug preset it inherits."""
        presets = {p["name"]: p for p in self.presets()["configurePresets"]}
        for name, base, folder in (("debug-drm", "debug", rmp.DEBUG_DRM_DIR),
                                   ("release-drm", "release", rmp.RELEASE_DRM_DIR)):
            with self.subTest(preset=name):
                preset = presets[name]
                self.assertEqual(preset["inherits"], base)
                self.assertEqual(preset["binaryDir"], "${sourceDir}/" + folder)
                self.assertEqual(preset["cacheVariables"], {"RMP_TARGET_DRM": "ON"})
                self.assertNotIn("RMP_TARGET_DRM", presets[base].get("cacheVariables", {}))
        self.assertEqual((rmp.DEBUG_DRM_DIR, rmp.RELEASE_DRM_DIR, rmp.EXAMPLES_DRM_DIR),
                         ("build/debug-drm", "build/release-drm", "build/examples-drm"))
        for folder in ("debug-drm", "release-drm", "examples-drm"):
            self.assertIn(folder, rmp.BUILD_DIRS)
        # Nothing else asks for DRM/KMS: the other presets are the desktop's.
        others = [n for n, p in presets.items()
                  if "RMP_TARGET_DRM" in p.get("cacheVariables", {}) and not n.endswith("-drm")]
        self.assertEqual(others, [])

    def test_the_build_presets_name_their_configure_preset(self):
        configure = {p["name"] for p in self.presets()["configurePresets"]}
        build = {p["name"]: p["configurePreset"] for p in self.presets()["buildPresets"]}
        for name in ("debug", "release", "debug-drm", "release-drm", "web"):
            self.assertEqual(build.get(name), name, "rmp builds with --build --preset " + name)
        self.assertLessEqual(set(build.values()), configure)

    def test_rmp_clean_removes_the_root_and_git_ignores_it(self):
        self.assertIn(rmp.BUILD_ROOT, rmp.CLEAN_PATHS)
        self.assertRegex((REPO / ".gitignore").read_text(), r"(?m)^/?build/$")


class BuildFoldersInCMakeTest(unittest.TestCase):
    """The layout, configured for real in a copy of the tree: build/ itself is
    refused before anything else runs, a CMakeCache.txt left at its top is
    never reused, and a release configured after a debug one gets the platform
    default compiler while the debug tree keeps [dev] compiler. Each half was
    seen red: build/ configured without a word before the guard, and the
    release preset configured over the debug cache when both were build/."""

    @classmethod
    def setUpClass(cls):
        cls.skip = None
        if shutil.which("cmake") is None or shutil.which("ninja") is None:
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has cmake and ninja; this cannot skip there")
            cls.skip = "cmake or ninja is not installed"
            return
        cls._tmp = tempfile.TemporaryDirectory()
        cls.src = Path(cls._tmp.name) / "src"
        # Not .claude/: on a laptop it holds the agents' worktrees, whole checkouts.
        shutil.copytree(REPO, cls.src, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", ".claude", "build", ".zig-*", "generated", "project.yml", "__pycache__"))
        # What a checkout from before the split leaves: a configured build/.
        # Made by configuring it while the guard is not there yet.
        lists = cls.src / "CMakeLists.txt"
        guarded = lists.read_text()
        top, end = guarded.find("file(REAL_PATH"), guarded.find("unset(_rmp_binary_dir)\n")
        unguarded = guarded[:top] + guarded[end + 23:] if 0 <= top < end else guarded
        lists.write_text(unguarded)
        cls.old = cls.cmake("-S", ".", "-B", "build", "-G", "Ninja")
        lists.write_text(guarded)
        cls.again = cls.cmake("-S", ".", "-B", "build")
        cls.fresh = cls.cmake("-S", ".", "-B", "fresh")  # control: not build/, configures
        # The refused configure writes the cache too; from here nothing may.
        cls.old_cache = (cls.src / "build" / "CMakeCache.txt").read_bytes()
        cls.debug = cls.cmake("--preset", "debug")
        cls.release = cls.cmake("--preset", "release")
        cls.debug_cache = cls.cache("debug")
        cls.release_cache = cls.cache("release")
        # And by hand: a release configured into the debug folder.
        cls.by_hand = cls.cmake("-S", ".", "-B", "build/debug", "-DCMAKE_BUILD_TYPE=Release",
                                "-DPRODUCTION_BUILD=ON")
        # A Linux console's two, with X11 made impossible to find: a configure
        # that asks for it fails. The desktop's debug build in a folder of its
        # own is the control -- it asks for X11, and must fail the same way.
        cls.drm_skip = None
        if platform_system() != "Linux":
            cls.drm_skip = "DRM/KMS is Linux's"
        elif subprocess.run(["pkg-config", "--exists", "libdrm", "gbm", "egl", "glesv2"],
                            capture_output=True).returncode != 0 if shutil.which("pkg-config") \
                else True:
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has libdrm, gbm, EGL and GLES")
            cls.drm_skip = "libdrm, gbm, EGL or GLES is not installed here"
        if cls.drm_skip is None:
            no_x11 = "-DCMAKE_DISABLE_FIND_PACKAGE_X11=ON"
            cls.debug_drm = cls.cmake("--preset", "debug-drm", no_x11)
            cls.release_drm = cls.cmake("--preset", "release-drm", no_x11)
            cls.x11_control = cls.cmake("-S", ".", "-B", "build/x11-control", "-G", "Ninja",
                                        "-DCMAKE_BUILD_TYPE=Debug", "-DPRODUCTION_BUILD=OFF",
                                        no_x11)

    @classmethod
    def cmake(cls, *argv):
        # Not the CI step's sanitizer requirement: this is about folders, and
        # the image's clang has no sanitizer runtime.
        env = {k: v for k, v in os.environ.items() if k != "RMP_REQUIRE_SANITIZERS"}
        got = subprocess.run(["cmake", *argv], cwd=cls.src, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, env=env)
        return got.returncode, got.stdout + got.stderr

    @classmethod
    def cache(cls, folder):
        path = cls.src / "build" / folder / "CMakeCache.txt"
        if not path.is_file():
            return {}
        out = {}
        for line in path.read_text().splitlines():
            m = re.match(r"^([\w-]+):[A-Z]+=(.*)$", line)
            if m:
                out[m.group(1)] = m.group(2)
        return out

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def setUp(self):
        if self.skip:
            self.skipTest(self.skip)

    def test_the_copy_was_a_build_before_the_guard(self):
        self.assertEqual(self.old[0], 0, self.old[1][-2000:])
        self.assertEqual(self.fresh[0], 0, self.fresh[1][-2000:])

    def test_build_itself_is_refused_before_anything_runs(self):
        code, out = self.again
        self.assertNotEqual(code, 0)
        self.assertIn("build/ holds one folder per build and is not a build itself", out)
        self.assertIn("cmake --preset release    ->  build/release", out)
        self.assertNotIn("-- configure:", out, "configure.py ran before the refusal")
        self.assertNotIn("compiler identification", out, "project() ran before the refusal")

    def test_the_old_cache_is_not_reused(self):
        self.assertEqual(self.debug[0], 0, self.debug[1][-2000:])
        self.assertEqual((self.src / "build" / "CMakeCache.txt").read_bytes(), self.old_cache)
        self.assertEqual(self.debug_cache.get("CMAKE_CACHEFILE_DIR"),
                         (self.src / "build" / "debug").as_posix())

    def test_release_after_debug_gets_the_platform_default(self):
        """The bug the split exists for: `rmp test`, then `rmp build release`."""
        self.assertEqual(self.release[0], 0, self.release[1][-2000:])
        self.assertEqual(self.release_cache.get("CMAKE_CACHEFILE_DIR"),
                         (self.src / "build" / "release").as_posix())
        self.assertEqual(self.release_cache.get("CMAKE_BUILD_TYPE"), "Release")
        self.assertEqual(self.release_cache.get("PRODUCTION_BUILD"), "ON")
        self.assertNotIn("RMP_DEV_COMPILER", self.release_cache)
        # The debug tree is whole, and still the debug tree.
        self.assertEqual(self.debug_cache.get("CMAKE_BUILD_TYPE"), "Debug")
        if "requested but not found" not in self.debug[1] and "RMP_DEV_COMPILER" in \
                self.debug_cache:
            dev = self.debug_cache["RMP_DEV_COMPILER"]
            self.assertEqual(self.debug_cache["CMAKE_C_COMPILER"], dev)
            self.assertNotEqual(self.release_cache.get("CMAKE_C_COMPILER"), dev,
                                "the release took the [dev] compiler")

    def test_a_console_build_never_asks_for_x11(self):
        """Stage G: on a console X11 is not asked for, by CMake either. Seen red
        with the desktop's configure, which needs it (the control below)."""
        if self.drm_skip:
            self.skipTest(self.drm_skip)
        code, out = self.x11_control
        self.assertNotEqual(code, 0, "the control configured without X11: the probe proves nothing")
        self.assertIn("X11", out)
        for name, (code, out), release in (("debug-drm", self.debug_drm, False),
                                           ("release-drm", self.release_drm, True)):
            with self.subTest(preset=name):
                self.assertEqual(code, 0, out[-3000:])
                self.assertIn("=== PLATFORM: DRM/KMS, no X11 and no Wayland ===", out)
                cache = self.cache(name)
                self.assertEqual(cache.get("CMAKE_CACHEFILE_DIR"),
                                 (self.src / "build" / name).as_posix())
                self.assertEqual(cache.get("PLATFORM"), "DRM")
                self.assertEqual(cache.get("RMP_TARGET_DRM"), "ON")
                self.assertEqual(cache.get("PRODUCTION_BUILD"), "ON" if release else "OFF")
                self.assertFalse([k for k in cache if k.startswith("X11_")], "X11 was looked for")
        # And the desktop's caches never learned of it.
        self.assertNotEqual(self.debug_cache.get("RMP_TARGET_DRM"), "ON")
        self.assertNotEqual(self.release_cache.get("RMP_TARGET_DRM"), "ON")

    def test_a_release_configured_by_hand_into_the_debug_folder_is_refused(self):
        if "RMP_DEV_COMPILER" not in self.debug_cache:
            self.skipTest("[dev] compiler was not found here, so nothing was pinned")
        code, out = self.by_hand
        self.assertNotEqual(code, 0)
        self.assertIn("was configured with [dev] compiler", out)
        self.assertIn("`cmake --preset release`", out)


class CleanTest(unittest.TestCase):
    def test_it_removes_exactly_what_is_generated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_project(Path(tmp) / "g")
            for rel in rmp.CLEAN_PATHS:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("x")
            (root / "src").mkdir()
            (root / "src" / "main.cpp").write_text("x")
            with quiet():
                self.assertEqual(rmp.main(["clean"], cwd=root), 0)
            for rel in rmp.CLEAN_PATHS:
                self.assertFalse((root / rel).exists(), rel)
            self.assertTrue((root / "src" / "main.cpp").exists())

    def test_it_is_the_generated_block_of_gitignore(self):
        text = (REPO / ".gitignore").read_text()
        for rel in rmp.CLEAN_PATHS:
            with self.subTest(path=rel):
                self.assertRegex(text, rf"(?m)^/?{re.escape(rel)}/?$")


# ---------------------------------------------------------------------------
# build/ holds one folder per build, and is never a build itself
# ---------------------------------------------------------------------------
#
# The debug and release presets shared build/, and both wrote the game, the
# tests and the cache straight into it: build/<name>, build/unit_test,
# build/CMakeCache.txt. Each has a folder of its own now, and a workflow, a
# tool or a page still naming the old spot runs a binary that is not there --
# or, worse, a stale one that is. The gate reads everything that runs a build
# or says how to.
#
# Why a grep cannot be fooled by a path assembled in pieces: a path is either
# spelled whole, build/<folder>, and then its first folder has to be one of
# rmp.BUILD_DIRS; or it is assembled from the root on its own -- `build`,
# `"build"`, `$ROOT/build`, a Python constant "build", `{}/build` from an
# f-string, `cmake --build build` -- and the root on its own is refused
# everywhere but the two places that act on it whole (ALLOWED_ROOTS). In
# tools/rmp.py the one constant that names it, BUILD_ROOT, may be read only
# where those two places say. What is left is spelling the word itself in
# pieces, "bu" + "ild", which is not a mistake anybody makes.

_ROOT_PREFIX = (r"(?:\.[/\\]|\$\w+[/\\]|\$\{[^{}\s]+\}[/\\]|\$\{\{[^}]*\}\}[/\\]"
                r"|\$\([^()]*\)[/\\]|\{\}[/\\])?")
# The root on its own, as a word in code: what follows must not continue the
# word or the path, and what precedes must not be a longer word or a path.
# Group 1 is a prefix (./, $ROOT/) and group 2 a trailing separator: with
# either it is a path wherever it stands; without both it is also a verb --
# `rmp build`, `gradle build` -- and is a path only when assigned or quoted.
BARE_ROOT = re.compile(r"(?<![\w./\\$}{-])(" + _ROOT_PREFIX + r")build([/\\]?)(?![\w./\\$<{*-])")
# The root handed to something that takes a build directory -- in a comment or
# a page as much as in code: a usage line in a comment is copied and run.
ROOT_AS_DIR = re.compile(r"(?:^|\s)(?:-B|--build|(?<!mkdir )-p|--test-dir|--directory|-C|cd"
                         r"|pushd|Set-Location|CompilationDatabase:)\s+[\"']?(" + _ROOT_PREFIX
                         + r")build[/\\]?[\"']?(?=$|[\s;)&|`])")
# build/<first folder>. After a word character or a dash it is another name
# (ninja-build/, linux-x64-glibc-build/); a backslash is a separator only
# before a name ("build\.ninja" is a regex).
IN_ROOT = re.compile(r"(?<![\w-])build(?:/|\\(?=[\w$<{]))")
SEGMENT = re.compile(r"[^\s/\\\"'`)\],;:|]*")

# The root on its own is allowed exactly this often, where it is acted on
# whole: rmp clean and the old tree's retirement read BUILD_ROOT, and
# CMakeLists.txt refuses to configure in it.
ALLOWED_ROOTS = {"tools/rmp.py": 1, "CMakeLists.txt": 1}
# Where tools/rmp.py may read BUILD_ROOT: the top-level statement each use is in.
BUILD_ROOT_READERS = {"CLEAN_PATHS", "retire_old_build"}


def _ours(text: str, at: int) -> bool:
    """Whether the build/ at `at` is this project's: at the start of a path,
    after ./, or after a variable. raymob/app/build/ is Gradle's and
    $ANDROID_NDK/build/ the NDK's."""
    before = text[:at]
    if not before or before[-1] not in "/\\":
        return True
    head = re.search(r"[^\s\"'`=(,\[]*$", before[:-1]).group(0)
    if "ndk" in head.lower():
        return False
    return head in ("", ".") or bool(
        re.fullmatch(r"\$\w+|\$\{[^{}]*\}|.*\}\}|\$\([^()]*\)|%\w+%|\{\}", head))


def _misplaced(text: str):
    """(offset, finding) for every build/<x> whose x is not a folder of
    rmp.BUILD_DIRS, and every root handed over as a build directory."""
    for m in IN_ROOT.finditer(text):
        if not _ours(text, m.start()):
            continue
        seg = SEGMENT.match(text, m.end()).group(0).rstrip(".")
        if seg and seg not in rmp.BUILD_DIRS:
            yield m.start(), f"build/{seg}: not a folder of rmp.BUILD_DIRS"
    for m in ROOT_AS_DIR.finditer(text):
        if "ndk" not in m.group(1).lower():
            yield m.start(), f"{m.group(0).strip()!r}: build/ itself as a build directory"


def _open_quote(line: str, at: int) -> str:
    quote, i = "", 0
    while i < at:
        c = line[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote and c == quote:
            quote = ""
        elif not quote and c in "\"'":
            quote = c
        i += 1
    return quote


def _bare_roots(line: str):
    """The root on its own in a line of code. Inside quotes only when it is
    all of the quoted string: "the build failed" is a sentence."""
    for m in BARE_ROOT.finditer(line):
        if "ndk" in m.group(1).lower():
            continue
        quote = _open_quote(line, m.start())
        whole = bool(quote) and line[m.start() - 1:m.start()] == quote == line[m.end():m.end() + 1]
        if quote and not whole:
            continue
        if not (m.group(1) or m.group(2) or whole or line[:m.start()].endswith("=")):
            continue
        yield m.start(), f"{m.group(0)!r}: the root on its own"


def _strip_comment(line: str) -> str:
    """A line without its # comment: sh, PowerShell, CMake, YAML and TOML."""
    if line.lstrip().startswith("#"):
        return ""
    for i, c in enumerate(line):
        if c == "#" and i and line[i - 1] in " \t" and not _open_quote(line, i):
            return line[:i]
    return line


def _yaml_code(text: str):
    """The lines of a workflow that are commands: run: blocks, and the values of
    path: and working-directory:. A step's name is prose."""
    block = None
    for n, line in enumerate(text.splitlines(), 1):
        indent = len(line) - len(line.lstrip())
        if block is not None:
            if not line.strip() or indent > block:
                yield n, _strip_comment(line)
                continue
            block = None
        m = re.match(r"^(\s*)(?:- )?(run|path|working-directory):\s*(.*)$", line)
        if m:
            if m.group(3).strip() in ("|", ">", "|-", ">-"):
                block = len(m.group(1))
            else:
                yield n, _strip_comment(m.group(3))


def _markdown_code(text: str):
    fenced = False
    for n, line in enumerate(text.splitlines(), 1):
        if re.fullmatch(r"\s*```[\w+-]*\s*", line):
            fenced = not fenced
        elif fenced:
            yield n, _strip_comment(line)
        else:
            # A span with a space in it is a command; `build/` alone is a name.
            for span in re.findall(r"`([^`]+)`", line):
                if re.search(r"\s", span.strip()):
                    yield n, span


# A Python string "build" is the root where it is used as a path: joined,
# added, passed, assigned, or handed to a flag that takes a directory. As a
# step's kind, a command's name or in a comparison it is the verb.
DIR_FLAGS = ("-B", "--build", "-p", "--test-dir", "--directory", "-C")


def _python_path_use(node, parent) -> bool:
    if isinstance(parent, (ast.BinOp, ast.Call, ast.Assign, ast.AnnAssign, ast.keyword)):
        return True
    if isinstance(parent, (ast.List, ast.Tuple)):
        at = next(i for i, e in enumerate(parent.elts) if e is node)
        before = parent.elts[at - 1] if at else None
        return isinstance(before, ast.Constant) and before.value in DIR_FLAGS
    return False


def _python(rel: str, text: str):
    tree = ast.parse(text)
    parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    parents = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            s = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and id(node) not in parts):
            s = node.value
        else:
            continue
        for off, what in _misplaced(s):
            yield node.lineno + s[:off].count("\n"), what
        if re.fullmatch(r"(?:\.?[/\\]|\{\}[/\\]|\$\w+[/\\]|\$\{[^{}]*\}[/\\])?build[/\\]?", s) and (
                s != "build" or _python_path_use(node, parents.get(id(node)))):
            yield node.lineno, f"{s!r}: the root on its own"
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            for _, what in _misplaced(tok.string):
                yield tok.start[0], what
    if rel == "tools/rmp.py":
        for stmt in tree.body:
            owner = getattr(stmt, "name", None) or next(
                (t.id for t in getattr(stmt, "targets", []) if isinstance(t, ast.Name)), None)
            for n in ast.walk(stmt):
                if (isinstance(n, ast.Name) and n.id == "BUILD_ROOT"
                        and isinstance(n.ctx, ast.Load) and owner not in BUILD_ROOT_READERS):
                    yield n.lineno, f"BUILD_ROOT read in {owner}, not in {sorted(BUILD_ROOT_READERS)}"


def layout_findings(rel: str, text: str) -> list[tuple[int, str]]:
    """Every (line, finding) of the layout gate in one file. `rel` decides how
    it is read: its suffix, or its name."""
    name = rel.rsplit("/", 1)[-1]
    suffix = name.rsplit(".", 1)[-1] if "." in name.lstrip(".") else ""
    if suffix == "py":
        return sorted(set(_python(rel, text)))
    found = set()
    for n, line in enumerate(text.splitlines(), 1):
        for _, what in _misplaced(line):
            found.add((n, what))
    if suffix in ("yml", "yaml"):
        code = _yaml_code(text)
    elif suffix == "md":
        code = _markdown_code(text)
    elif suffix == "cmd":
        code = ((n, "" if re.match(r"\s*(?i:rem\b|::)", line) else line)
                for n, line in enumerate(text.splitlines(), 1))
    elif suffix == "json":
        code = enumerate(text.splitlines(), 1)
    elif suffix in ("sh", "ps1", "cmake", "toml") or name in ("rmp", "CMakeLists.txt", ".clangd"):
        code = ((n, _strip_comment(line)) for n, line in enumerate(text.splitlines(), 1))
    else:
        code = ()
    for n, line in code:
        for _, what in _bare_roots(line):
            found.add((n, what))
    return sorted(found)


def layout_sources():
    """What the gate reads: everything that runs a build or says how to. In
    tests/ and examples/, the C and C++ sources, whose usage comments say how
    to run them -- tests/game/main_menu_test.cpp ships in every game and is
    on the docs' Testing page. Not tests/fixtures/, nor the tests' Python,
    whose fixtures name the old layout on purpose."""
    for top in ("tests", "examples"):
        for folder, dirs, files in os.walk(REPO / top):
            dirs[:] = sorted(d for d in dirs if d not in ("fixtures", "__pycache__"))
            for name in sorted(files):
                if name.endswith((".c", ".cpp", ".h", ".hpp")):
                    yield Path(folder) / name
    for top in (".github", "tools", "cmake", ".claude"):
        for folder, dirs, files in os.walk(REPO / top):
            # .claude/worktrees/ holds the agents' checkouts, not this one.
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and
                             not (Path(folder) == REPO / ".claude" and d == "worktrees"))
            for name in sorted(files):
                if not name.endswith((".png", ".pyc")):
                    yield Path(folder) / name
    for path in sorted(REPO.iterdir()):
        if path.is_file() and path.name not in ("LICENSE", "package-lock.json"):
            yield path


class BuildLayoutGateTest(unittest.TestCase):
    """No workflow, tool or page names a build where the old layout put it."""

    def found(self, rel, text):
        return [what for _, what in layout_findings(rel, text)]

    FOUND = [
        ("x.sh", "./build/unit_test"),
        ("x.sh", 'BIN="build/$NAME"'),
        ("x.sh", 'export LOCPATH="$PWD/build/test-locale"'),
        ("x.sh", "cmake --build build --target unit_test"),
        ("x.sh", 'cmake -S . -B "build" -G Ninja'),
        ("x.sh", "B=build"),
        ("x.sh", "cd build && ./game"),
        ("x.sh", 'rm -rf "${ROOT}/build"'),
        ("x.sh", "test -f build/CMakeCache.txt"),
        ("x.yml", "    steps:\n      - run: ./build/game_test\n"),
        ("x.yml", "      - run: |\n          cmake -B build -G Ninja\n"),
        ("x.yml", "        with:\n          path: build/${{ inputs.project_name }}\n"),
        ("x.yml", "      - run: ${{ github.workspace }}/build/game\n"),
        ("x.ps1", "Copy-Item mesa/x64/opengl32.dll build/"),
        ("x.ps1", '$exe = "build\\game.exe"'),
        ("x.ps1", "Join-Path $root 'build'"),
        ("x.py", 'exe = ctx.root / "build" / name\n'),
        ("x.py", 'exe = f"build/{name}"\n'),
        ("x.py", 'exe = os.path.join("build", "game")\n'),
        ("x.py", 'exe = str(root) + "/build"\n'),
        ("x.py", 'argv = "cmake --build build".split()\n'),
        ("x.py", 'def f():\n    """Run build/<name> from the project folder."""\n'),
        ("x.py", "x = 1  # then ./build/ray_test\n"),
        ("x.md", "Then `cmake --build build` builds it."),
        ("x.md", "```sh\n./build/ray_test\n```\n"),
        ("x.md", "run build/<name> from the project folder"),
        ("CMakePresets.json", '{"binaryDir": "${sourceDir}/build",\n'),
        ("x.cmake", "#   cmake --build build --target unit_test\n"),
        ("CMakeLists.txt", "#   ./build/unit_test -ts=random\n"),
        (".clangd", "CompileFlags:\n  CompilationDatabase: build\n"),
        ("x.cmd", 'set "EXE=build\\game.exe"\n'),
    ]

    NOT_FOUND = [
        ("x.yml", "          path: raymob/app/build/outputs/apk/debug/*.apk\n"),
        ("x.sh", '-D CMAKE_TOOLCHAIN_FILE="$ANDROID_NDK/build/cmake/android.toolchain.cmake"'),
        ("x.ps1", '-D CMAKE_TOOLCHAIN_FILE="$AndroidNdk\\build\\cmake\\android.toolchain.cmake"'),
        ("x.json", '"toolchainFile": "${env.ANDROID_NDK}/build/cmake/android.ninja.cmake"'),
        ("x.py", 'URL = "https://github.com/ninja-build/ninja/releases"\n'),
        ("x.yml", "            linux-x64-glibc-build/linux-x64-glibc-build.zip\n"),
        ("x.sh", "./build/debug/unit_test"),
        ("x.sh", 'cmake --build build/release --target pack_resources'),
        ("x.yml", "      - run: ./build/release/${{ inputs.project_name }}\n"),
        ("x.sh", "cmake --build --preset release"),
        ("x.sh", 'echo "FAIL: the build failed"'),
        ("x.yml", "      - name: Configure + build\n        run: cmake --preset release\n"),
        ("x.sh", "(^|/)build\\.ninja$"),
        ("x.sh", "# build-memory/ was an older name"),
        ("x.md", "Delete build/ and every file generated from the .toml."),
        ("x.md", "`rmp clean` deletes build/ and starts again"),
        ("x.sh", 'cmake --build "$BUILD" --target unit_test'),
        ("x.sh", "build_image: x"),
        ("x.sh", "export LOCPATH=\"$PWD/build/test-locales\""),
        ("CMakePresets.json", '{"binaryDir": "${sourceDir}/build/debug",\n'),
        ("x.py", 'DEBUG_DIR = "build/debug"\n'),
        ("x.py", 'page = f"build/web/{name}.html"\n'),
    ]

    def test_it_finds_every_spelling_of_the_old_layout(self):
        """Seen red, each of them, before the rules that find them existed."""
        for rel, text in self.FOUND:
            with self.subTest(rel=rel, text=text):
                self.assertTrue(self.found(rel, text), "the gate missed it")

    def test_it_leaves_other_peoples_build_folders_and_the_new_layout_alone(self):
        for rel, text in self.NOT_FOUND:
            with self.subTest(rel=rel, text=text):
                self.assertEqual(self.found(rel, text), [])

    def test_build_root_is_read_only_where_the_root_is_acted_on_whole(self):
        text = 'BUILD_ROOT = "build"\nCLEAN_PATHS = (BUILD_ROOT,)\n' \
               'def retire_old_build(ctx):\n    return ctx.root / BUILD_ROOT\n'
        self.assertEqual(self.found("tools/rmp.py", text), ["'build': the root on its own"])
        sneaky = text + 'def run(ctx):\n    return ctx.root / BUILD_ROOT / "game"\n'
        self.assertIn("BUILD_ROOT read in run, not in ['CLEAN_PATHS', 'retire_old_build']",
                      self.found("tools/rmp.py", sneaky))

    def test_no_workflow_tool_or_page_names_the_old_layout(self):
        files = refs = 0
        bad = []
        roots = {}
        for path in layout_sources():
            rel = path.relative_to(REPO).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            files += 1
            refs += len(IN_ROOT.findall(text))
            for line, what in layout_findings(rel, text):
                if what.endswith("the root on its own") and rel in ALLOWED_ROOTS:
                    roots.setdefault(rel, []).append(f"{rel}:{line}: {what}")
                else:
                    bad.append(f"{rel}:{line}: {what}")
        for rel, allowed in ALLOWED_ROOTS.items():
            got = roots.get(rel, [])
            if len(got) != allowed:
                bad += got or [f"{rel}: the root on its own {allowed} time(s), found none"]
        self.assertEqual(bad, [], "\n" + "\n".join(bad))
        # A scan that reads nothing passes everything.
        self.assertGreater(files, 60, "the layout gate read almost no files")
        self.assertGreater(refs, 60, "the layout gate saw almost no build/ paths")


class GitRepo:
    """A git repository in a temp folder, with a bare one as its origin.
    `pushed=False` is a game straight out of `rmp new` with `git remote add
    origin` run on it: a branch with no upstream, and an empty origin."""

    def __init__(self, tmp: Path, pushed: bool = True):
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=str(tmp / "gitconfig"),
                        GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                        GIT_ALLOW_PROTOCOL="file", RMP_NO_DELEGATE="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        (tmp / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n")
        self.origin = tmp / "origin.git"
        self.root = fake_project(tmp / "work", name="demo")
        self.git("init", "-q", "--bare", str(self.origin), cwd=tmp)
        self.git("init", "-q")
        self.git("remote", "add", "origin", str(self.origin))
        # A stand-in configure.py: records what deploy asked of it.
        (self.root / "tools" / "configure.py").write_text(
            "import os, sys, json\n"
            "log = os.path.join(os.path.dirname(__file__), 'calls.json')\n"
            "open(log, 'a').write(json.dumps({'argv': sys.argv[1:], "
            "'ref': os.environ.get('GITHUB_REF_NAME'), "
            "'type': os.environ.get('GITHUB_REF_TYPE')}) + '\\n')\n"
            "if '--print-name' in sys.argv: print('demo')\n"
            "if '--print-config' in sys.argv: print(json.dumps({'config': {'deploy': "
            "{'destinations': json.loads(os.environ.get('FAKE_DESTINATIONS', '[\"github\"]')), "
            "'local_targets': ['machine'], 'ssh': {'host': ''}}, 'linux': {}}, "
            "'targets': []}))\n"
            "if '--print-ci' in sys.argv: "
            "print('on_push=' + os.environ.get('FAKE_ON_PUSH', 'true'))\n"
            "if '--print-ci' in sys.argv and os.environ.get('FAKE_RISCV64'): "
            "print('riscv64=' + os.environ['FAKE_RISCV64'])\n"
            "sys.exit(int(os.environ.get('FAKE_CONFIGURE_EXIT', '0')))\n")
        (self.root / ".gitignore").write_text("tools/calls.json\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")
        if pushed:
            self.git("push", "-q", "-u", "origin", "main")

    def git(self, *argv, cwd=None):
        return subprocess.run(["git", *argv], cwd=cwd or self.root, env=self.env,
                              capture_output=True, text=True, check=True)

    def rmp(self, *argv, env=None):
        return subprocess.run([sys.executable, str(RMP_PY), *argv], cwd=self.root,
                              env=dict(self.env, **(env or {})), capture_output=True, text=True)


class DeployHereTest(unittest.TestCase):
    """`rmp deploy VERSION --local` and `--ssh` (Omar, 2026-12-08): every
    package this machine can make, a SHA256SUMS beside them, a reason for each
    one it cannot make, a tag here and nothing pushed -- and with --ssh, the
    folder copied to the game's own server first, with a key that is never
    printed and a host key that is never trusted on sight. Run in-process: Ctx.run
    is recorded, `rmp package` writes stand-in archives, and the SSH tools
    answer what each case needs. No server is involved; what reaches ssh, rsync
    and sftp is read off their command lines."""

    KEY = ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAAc2VjcmV0LWtleS1ieXRlcw==\n"
           "-----END OPENSSH PRIVATE KEY-----\n")
    PIN = "SHA256:" + "Q" * 43

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.game = fake_project(Path(self._tmp.name) / "game")
        self.targets = ["linux-x64-glibc", "windows-x64", "web", "android", "macos", "ios"]
        self.ssh = {"host": "", "user": "deploy", "port": 22, "path": "", "host_key": "",
                    "method": "rsync"}
        self.tag_exists = False
        self.destinations = ["github"]
        self.local_targets = ["machine", "windows", "web", "android"]
        self.remote_tag = False     # ls-remote finds the tag on origin
        self.fail_run = ""          # a substring of the argv that fails
        self.packaged = []
        self.failing_package = ""
        self.calls = []
        self.seen_files = {}        # path -> (mode, text) when a command ran
        self.tools = {"x86_64-w64-mingw32-g++", "ssh", "rsync", "sftp", "ssh-keyscan",
                      "ssh-keygen", "java"}
        self.keyscan = ""
        self.fingerprints = {}
        for name in ("RMP_DEPLOY_SSH_KEY", "RMP_DEPLOY_SSH_KEY_FILE", "RMP_DEPLOY_SIGNING_KEY",
                     "EMSDK", "ANDROID_HOME", "ANDROID_SDK_ROOT", *rmp.ANDROID_SIGNING):
            patcher = unittest.mock.patch.dict(os.environ, {name: ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    # --- stand-ins ---------------------------------------------------------
    def fake_run(self, ctx, argv, cwd=None, env=None, check=True, capture=False):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        for word in argv:
            for path in re.findall(r"(/\S*rmp-deploy-[^/\s']+/[^\s']+)", word):
                p = Path(path)
                if p.exists():
                    self.seen_files[path] = (p.stat().st_mode & 0o777, p.read_text())
        line = " ".join(argv)
        code, out = 0, ""
        if "rev-parse" in argv and "-q" in argv:
            code = 0 if self.tag_exists or "--verify" in argv and argv[-1].startswith("origin/") \
                else 1
        elif "ls-remote" in argv:
            code = 0 if self.remote_tag else 2
        elif argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            out = "main"
        elif argv[:2] == ["git", "rev-parse"]:
            out = "abc123"
        elif "--print-config" in argv:
            out = json.dumps({"config": {"deploy": {"ssh": self.ssh,
                                                    "destinations": self.destinations,
                                                    "local_targets": self.local_targets},
                                         "linux": {"glibc": "2.28"}},
                              "targets": self.targets})
        elif "--print-name" in argv:
            out = "demo"
        if self.fail_run and self.fail_run in line:
            code = 1
        if check and code != 0 and "rev-parse" not in argv:
            raise rmp.Refused(f"`{line}` failed (exit {code})")
        return subprocess.CompletedProcess(argv, code, out, "")

    def package(self, ctx, args):
        kind = args[0]
        self.packaged.append(kind)
        if kind == self.failing_package:
            raise rmp.Refused(f"the {kind} build broke")
        out = ctx.root / "build/package"
        out.mkdir(parents=True, exist_ok=True)
        names = {"android": ["demo-android.aab", "demo-android.apk"]}.get(
            kind, [f"demo-{ {'desktop': 'linux-x64-glibc', 'windows': 'windows-x64'}.get(kind, kind)}.zip"])
        for name in names:
            (out / name).write_bytes(f"{kind}:{name}".encode())

    def which(self, name, *a, **k):
        return f"/usr/bin/{name}" if name in self.tools else None

    def capture(self, argv, stdin=""):
        if argv[0] == "ssh-keyscan":
            return subprocess.CompletedProcess(argv, 0, self.keyscan, "")
        return subprocess.CompletedProcess(
            argv, 0, f"256 {self.fingerprints.get(stdin.strip(), 'SHA256:other')} h (ED25519)\n",
            "")

    def deploy(self, *argv):
        with unittest.mock.patch.object(rmp.Ctx, "run", lambda c, *a, **k: self.fake_run(c, *a, **k)), \
                unittest.mock.patch.object(rmp, "cmd_package", self.package), \
                unittest.mock.patch.object(rmp, "host_target", lambda ctx: "linux-x64-glibc"), \
                unittest.mock.patch.object(rmp, "on_windows", lambda: False), \
                unittest.mock.patch.object(rmp, "capture", self.capture), \
                unittest.mock.patch.object(rmp.shutil, "which", self.which):
            return call(["deploy", *argv], cwd=self.game)

    def release(self, tag="v1.0.0"):
        return self.game / "build/deploy" / tag

    def tagged(self):
        return [c for c in self.calls if c[:3] == ["git", "tag", "-a"]]

    def everything_said(self, code, out, err):
        return out + err + "\n".join(" ".join(c) for c in self.calls)

    # --- the command line ----------------------------------------------------
    def test_the_command_line(self):
        for argv, words in ((["1.0.0", "--local", "--ssh"], "not both"),
                            (["1.0.0", "--remote"], "not --remote"),
                            # The nightly search's `rmp deploy --`: an option, not a version.
                            (["--"], "rmp deploy knows --local and --ssh, not --"),
                            (["--local"], "rmp deploy VERSION [--local|--ssh]")):
            with self.subTest(argv=argv):
                code, out, err = self.deploy(*argv)
                self.assertEqual(code, 2, out + err)
                self.assertIn(words, out + err)
                self.assertEqual(self.packaged, [])

    def test_the_flag_goes_anywhere(self):
        code, out, err = self.deploy("--local", "1.0.0")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.tagged()), 1)

    # --- --local ---------------------------------------------------------------
    def test_local_makes_what_it_can_and_says_why_not_the_rest(self):
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.packaged, ["desktop", "windows"])
        self.assertRegex(out, r"made +linux-x64-glibc +demo-linux-x64-glibc\.zip")
        self.assertRegex(out, r"made +windows-x64 +demo-windows-x64\.zip")
        self.assertRegex(out, r"skipped web +no emsdk")
        self.assertRegex(out, r"skipped android +no Android SDK")
        self.assertIn("not here macos, ios", out)
        self.assertEqual(sorted(f.name for f in self.release().iterdir()),
                         ["SHA256SUMS", "demo-linux-x64-glibc.zip", "demo-windows-x64.zip"])
        self.assertIn("is not signed", out)
        # Tagged here, annotated, and nothing pushed.
        self.assertEqual(self.tagged(), [["git", "tag", "-a", "v1.0.0", "-m",
                                          "Release v1.0.0, made here by rmp deploy (local)"]])
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "push"]])
        # Checked the way CI checks a tag, strictly, as a game.
        self.assertTrue([c for c in self.calls if "--print-config" in c and "--strict-release" in c])

    def test_the_sums_are_what_sha256sum_reads(self):
        self.deploy("1.0.0", "--local")
        lines = (self.release() / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            digest, name = line.split("  ")
            self.assertEqual(digest, hashlib.sha256((self.release() / name).read_bytes()).hexdigest())

    def test_each_kind_says_what_it_lacks(self):
        self.tools.discard("x86_64-w64-mingw32-g++")
        sdk = Path(self._tmp.name) / "sdk"
        sdk.mkdir()
        with unittest.mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk),
                                                   "EMSDK": str(sdk)}):
            code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        self.assertRegex(out, r"skipped windows-x64 +no MinGW-w64 cross compiler")
        self.assertRegex(out, r"skipped android +the upload key is not set: ANDROID_KEYSTORE_FILE")
        self.assertRegex(out, r"made +web")

    def test_a_package_that_fails_tags_nothing(self):
        self.failing_package = "windows"
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 1, out + err)
        self.assertRegex(out, r"failed +windows-x64 +the windows build broke")
        self.assertIn("was not tagged", out + err)
        self.assertEqual(self.tagged(), [])
        self.assertFalse((self.release() / "SHA256SUMS").exists())

    def test_nothing_made_is_no_release(self):
        self.targets = ["ios", "macos"]
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 1, out + err)
        self.assertIn("nothing could be made here", out + err)
        self.assertEqual(self.tagged(), [])

    def test_a_tag_that_exists_stops_it_before_anything_is_built(self):
        self.tag_exists = True
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 1)
        self.assertIn("already exists here", out + err)
        self.assertEqual(self.packaged, [])

    def test_the_sums_are_signed_with_a_key_from_the_environment(self):
        with unittest.mock.patch.dict(os.environ, {"RMP_DEPLOY_SIGNING_KEY": self.KEY}):
            code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        sign = [c for c in self.calls if c[:4] == ["ssh-keygen", "-q", "-Y", "sign"]]
        self.assertEqual(len(sign), 1)
        self.assertEqual(sign[0][-3:], ["-n", "rmp-release", str(self.release() / "SHA256SUMS")])
        key = sign[0][sign[0].index("-f") + 1]
        self.assertEqual(self.seen_files[key], (0o600, self.KEY))
        self.assertFalse(Path(key).exists(), "the key outlived the run")
        self.assertNotIn("c2VjcmV0", self.everything_said(code, out, err))

    # --- [deploy] destinations and local_targets -----------------------------
    def pushed(self):
        return [c for c in self.calls if c[:2] == ["git", "push"]]

    def test_github_alone_makes_nothing_here_and_pushes(self):
        code, out, err = self.deploy("1.0.0")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.packaged, [])
        self.assertTrue([c for c in self.calls if "ls-remote" in c])
        self.assertEqual(self.pushed(), [["git", "push", "origin", "v1.0.0"]])
        self.assertEqual(self.tagged()[0][-1], "Release v1.0.0")

    def test_github_and_local_in_one_run(self):
        self.destinations = ["github", "local"]
        code, out, err = self.deploy("1.0.0")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.packaged, ["desktop", "windows"])
        self.assertEqual(self.tagged()[0][-1],
                         "Release v1.0.0, made here by rmp deploy (github, local)")
        self.assertGreater(self.calls.index(self.pushed()[0]), self.calls.index(self.tagged()[0]))
        self.assertIn("for github, local", out)
        self.assertIn("CI builds every target", out)

    def test_local_and_ssh_from_the_toml_with_no_ci(self):
        self.destinations = ["local", "ssh"]
        self.ssh.update({"host": "h.example", "path": "/srv/releases"})
        code, out, err = self.deploy("1.0.0")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len([c for c in self.calls if c[0] == "rsync"]), 2)
        self.assertFalse([c for c in self.calls if "ls-remote" in c])
        self.assertEqual(self.pushed(), [])
        self.assertIn("nothing was pushed", out)

    def test_a_flag_is_the_one_destination_of_this_run(self):
        self.destinations = ["github", "ssh"]
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.pushed(), [])
        self.assertFalse([c for c in self.calls if c[0] in ("rsync", "sftp", "ssh-keyscan")])
        self.assertIn("for local", out)

    def test_github_is_checked_before_anything_is_built(self):
        self.destinations = ["github", "local"]
        self.remote_tag = True
        code, out, err = self.deploy("1.0.0")
        self.assertEqual(code, 1)
        self.assertIn("already on the remote", out + err)
        self.assertEqual(self.packaged, [])
        self.assertEqual(self.tagged(), [])

    def test_local_targets_say_what_is_made_here(self):
        self.local_targets = ["machine"]
        sdk = Path(self._tmp.name) / "sdk"
        sdk.mkdir()
        with unittest.mock.patch.dict(os.environ, {"EMSDK": str(sdk)}):
            code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.packaged, ["desktop"])
        for target, kind in (("windows-x64", "windows"), ("web", "web"), ("android", "android")):
            with self.subTest(target=target):
                self.assertRegex(out, rf'skipped {target} +not asked: \[deploy\] local_targets '
                                      rf'has no "{kind}"')

    def test_without_machine_only_the_others_are_made(self):
        self.local_targets = ["windows"]
        code, out, err = self.deploy("1.0.0", "--local")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.packaged, ["windows"])
        self.assertRegex(out, r'skipped linux-x64-glibc +not asked')

    def test_on_windows_windows_is_the_machine(self):
        self.local_targets = ["windows"]
        with unittest.mock.patch.object(rmp, "on_windows", lambda: True), \
                unittest.mock.patch.object(rmp, "host_target", lambda ctx: "windows-x64"):
            items, _ = rmp.local_plan(rmp.Ctx(self.game), ["windows-x64"], ["windows"])
        self.assertEqual([(i.target, i.args) for i in items], [("windows-x64", ["desktop"])])

    # --- --ssh -----------------------------------------------------------------
    def setUp_ssh(self, **values):
        self.ssh.update({"host": "h.example", "path": "/srv/releases", **values})

    def test_ssh_needs_a_host_before_anything_is_built(self):
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 1)
        self.assertIn("[deploy.ssh] host, and it is empty", out + err)
        self.assertEqual(self.packaged, [])

    def test_ssh_needs_its_tools_before_anything_is_built(self):
        self.setUp_ssh()
        self.tools.discard("rsync")
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 1)
        self.assertIn("needs rsync", out + err)
        self.assertEqual(self.packaged, [])

    def test_rsync_copies_the_files_then_the_sums_then_tags(self):
        self.setUp_ssh(port=2222)
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 0, out + err)
        rsync = [i for i, c in enumerate(self.calls) if c[0] == "rsync"]
        self.assertEqual(len(rsync), 2)
        first, second = self.calls[rsync[0]], self.calls[rsync[1]]
        self.assertEqual(first[-2:], [f"{self.release()}/", "deploy@h.example:/srv/releases/v1.0.0/"])
        self.assertIn("--exclude=SHA256SUMS", first)
        self.assertEqual(second[-2:], [str(self.release() / "SHA256SUMS"),
                                       "deploy@h.example:/srv/releases/v1.0.0/"])
        shell = first[first.index("-e") + 1]
        for option in ("ssh -p 2222", "BatchMode=yes", "StrictHostKeyChecking=yes",
                       "PasswordAuthentication=no", "ForwardAgent=no"):
            self.assertIn(option, shell)
        self.assertNotIn("accept-new", shell)
        self.assertNotIn("StrictHostKeyChecking=no", shell)
        self.assertIn("host_key is empty", out)
        self.assertGreater(self.calls.index(self.tagged()[0]), rsync[1], "tagged before it arrived")

    def test_the_key_from_the_environment_is_private_used_alone_and_gone(self):
        self.setUp_ssh()
        for value in (self.KEY, base64.b64encode(self.KEY.encode()).decode()):
            with self.subTest(base64=value != self.KEY):
                self.calls, self.seen_files = [], {}
                with unittest.mock.patch.dict(os.environ, {"RMP_DEPLOY_SSH_KEY": value}):
                    code, out, err = self.deploy(f"1.0.{len(value)}", "--ssh")
                self.assertEqual(code, 0, out + err)
                shell = next(c for c in self.calls if c[0] == "rsync")
                shell = shell[shell.index("-e") + 1]
                key = re.search(r"-i (\S+)", shell).group(1)
                self.assertEqual(self.seen_files[key], (0o600, self.KEY))
                self.assertIn("IdentitiesOnly=yes", shell)
                self.assertIn("IdentityAgent=none", shell)
                self.assertFalse(Path(key).exists())
                self.assertNotIn("c2VjcmV0", self.everything_said(code, out, err))

    def test_a_key_that_is_not_one_is_refused_without_its_value(self):
        self.setUp_ssh()
        with unittest.mock.patch.dict(os.environ, {"RMP_DEPLOY_SSH_KEY": "hunter2-not-a-key"}):
            code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 1)
        self.assertIn("neither a private key nor base64 of one", out + err)
        self.assertNotIn("hunter2", self.everything_said(code, out, err))
        self.assertEqual(self.tagged(), [])
        self.assertFalse([c for c in self.calls if c[0] == "rsync"])

    def test_the_pinned_host_key_is_the_only_one_trusted(self):
        self.setUp_ssh(host_key=self.PIN)
        good, other = "h.example ssh-ed25519 AAAAgood", "h.example ssh-rsa AAAAother"
        self.keyscan = f"# h.example:22 SSH-2.0\n{other}\n{good}\n"
        self.fingerprints = {good: self.PIN}
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 0, out + err)
        shell = next(c for c in self.calls if c[0] == "rsync")
        shell = shell[shell.index("-e") + 1]
        known = re.search(r"UserKnownHostsFile=(\S+)", shell).group(1)
        self.assertEqual(self.seen_files[known][1], good + "\n")
        self.assertIn(f"GlobalKnownHostsFile={known}", shell)

    def test_a_server_with_another_key_gets_nothing(self):
        self.setUp_ssh(host_key=self.PIN)
        self.keyscan = "h.example ssh-ed25519 AAAAimpostor\n"
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 1)
        self.assertIn("did not answer with the key [deploy.ssh] host_key pins", out + err)
        self.assertFalse([c for c in self.calls if c[0] in ("rsync", "sftp")])
        self.assertEqual(self.tagged(), [])

    def test_an_upload_that_fails_tags_nothing_and_leaves_no_key(self):
        self.setUp_ssh()
        self.fail_run = "rsync"
        with unittest.mock.patch.dict(os.environ, {"RMP_DEPLOY_SSH_KEY": self.KEY}):
            code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 1)
        self.assertEqual(self.tagged(), [])
        for path in self.seen_files:
            self.assertFalse(Path(path).exists(), path)

    def test_sftp_puts_each_file_under_a_part_name_and_the_sums_last(self):
        self.setUp_ssh(method="sftp", path=".", port=2200)
        code, out, err = self.deploy("1.0.0", "--ssh")
        self.assertEqual(code, 0, out + err)
        sftp = next(c for c in self.calls if c[0] == "sftp")
        self.assertEqual(sftp[sftp.index("-P") + 1], "2200")
        self.assertEqual(sftp[-1], "deploy@h.example")
        batch = self.seen_files[sftp[sftp.index("-b") + 1]][1].splitlines()
        self.assertEqual(batch[1], "-mkdir v1.0.0")
        puts = [line for line in batch if line.startswith("put ")]
        self.assertEqual(puts[-1], "put SHA256SUMS v1.0.0/SHA256SUMS.part")
        self.assertIn("rename v1.0.0/demo-linux-x64-glibc.zip.part v1.0.0/demo-linux-x64-glibc.zip",
                      batch)


class RiseOnPrivateRepoTest(unittest.TestCase):
    """[ci] riscv64 = "rise" on a private repository is said at `rmp deploy`,
    never refused (Omar, 2026-11-15): RISE lends its boards to open source, and
    a private game's job may wait a day before the cross build ships."""

    def test_a_github_remote_is_read_in_every_spelling_git_takes(self):
        for url, want in (
            ("https://github.com/omar/game.git", ("omar", "game")),
            ("https://github.com/omar/game", ("omar", "game")),
            ("https://github.com/omar/game/", ("omar", "game")),
            ("http://github.com/omar/game.git", ("omar", "game")),
            ("https://token@github.com/omar/game.git", ("omar", "game")),
            ("git@github.com:omar/game.git", ("omar", "game")),
            ("ssh://git@github.com/omar/my.game.git", ("omar", "my.game")),
            ("  https://github.com/omar/game.git\n", ("omar", "game")),
        ):
            with self.subTest(url=url):
                self.assertEqual(rmp.github_repo_of(url), want)
        for url in ("", "/tmp/origin.git", "file:///tmp/o.git", "https://gitlab.com/omar/game",
                    "https://github.com/omar", "https://github.com.evil/omar/game",
                    "git@gitlab.com:omar/game.git", "https://github.com/omar/game/tree/main"):
            with self.subTest(url=url):
                self.assertIsNone(rmp.github_repo_of(url))

    def fake_gh(self, tmp: Path, out: str, code: int = 0) -> str:
        gh = tmp / "gh"
        gh.write_text(f"#!/bin/sh\nprintf '%s\\n' '{out}'\nexit {code}\n")
        gh.chmod(0o755)
        return str(gh)

    def test_gh_says_first_when_it_can(self):
        never = lambda url: self.fail("asked the network although gh answered")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(rmp.repo_visibility("o", "r", gh=self.fake_gh(Path(tmp), "true"),
                                                 fetch=never), "private")
            self.assertEqual(rmp.repo_visibility("o", "r", gh=self.fake_gh(Path(tmp), "false"),
                                                 fetch=never), "public")

    def test_a_gh_that_cannot_answer_falls_back_to_the_public_api(self):
        asked = []
        def fetch(url):
            asked.append(url)
            return 200, '{"private": false}'
        with tempfile.TemporaryDirectory() as tmp:
            for gh in (self.fake_gh(Path(tmp), "", 1), self.fake_gh(Path(tmp), "maybe"),
                       str(Path(tmp) / "no-such-gh"), ""):
                with self.subTest(gh=gh):
                    self.assertEqual(rmp.repo_visibility("o", "r", gh=gh, fetch=fetch), "public")
        self.assertEqual(asked[-1], "https://api.github.com/repos/o/r")

    def test_the_public_api_answers_or_nothing_is_said(self):
        for answer, want in (
            ((200, '{"private": false}'), "public"),
            ((200, '{"private": true}'), "private"),
            ((404, ""), "private"),
            ((403, ""), None),   # a rate limit says nothing about the repository
            ((500, ""), None),
            ((None, ""), None),  # no network
            ((200, "not json"), None),
            ((200, "[]"), None),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(rmp.repo_visibility("o", "r", gh="", fetch=lambda u: answer),
                                 want)

    def test_only_rise_is_said_and_only_when_it_may_wait(self):
        for riscv64 in ("cross", "cloud-v", ""):
            for visibility in ("private", "public", None):
                with self.subTest(riscv64=riscv64, visibility=visibility):
                    self.assertIsNone(rmp.rise_on_private_warning(riscv64, visibility))
        self.assertIsNone(rmp.rise_on_private_warning("rise", "public"))
        private = rmp.rise_on_private_warning("rise", "private")
        self.assertIn("this repository is private", private)
        self.assertIn('"cloud-v"', private)
        self.assertIn("up to a day", private)
        unknown = rmp.rise_on_private_warning("rise", None)
        self.assertIn("could not be", unknown)
        self.assertIn('"cloud-v"', unknown)

    def test_deploy_says_it_and_still_ships(self):
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitRepo(Path(tmp))
            # A local origin: not GitHub, so nothing can be told and it is said.
            got = repo.rmp("deploy", "1.0.0", env={"FAKE_RISCV64": "rise"})
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            self.assertIn('warning: [ci] riscv64 = "rise", and whether this repository is '
                          "public could not be", got.stdout)
            self.assertIn("v1.0.0", repo.git("tag").stdout)
            got = repo.rmp("deploy", "1.0.1", env={"FAKE_RISCV64": "cross"})
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            self.assertNotIn("riscv64", got.stdout)


class DeployTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = GitRepo(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def tags(self):
        return self.repo.git("tag").stdout.split()

    def test_the_happy_path_tags_pushes_and_asks_configure_first(self):
        got = self.repo.rmp("deploy", "1.2.0")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.tags(), ["v1.2.0"])
        self.assertEqual(self.repo.git("cat-file", "-t", "v1.2.0").stdout.strip(), "tag")
        self.assertIn("Release v1.2.0", self.repo.git("tag", "-n1").stdout)
        remote = subprocess.run(["git", "ls-remote", "--tags", str(self.repo.origin)],
                                capture_output=True, text=True).stdout
        self.assertIn("refs/tags/v1.2.0", remote)
        calls = [json.loads(l) for l in (self.repo.root / "tools" / "calls.json")
                 .read_text().splitlines()]
        gate = [c for c in calls if "--strict-release" in c["argv"]]
        self.assertEqual(len(gate), 1)
        self.assertEqual((gate[0]["type"], gate[0]["ref"]), ("tag", "v1.2.0"))

    def test_the_framework_tags_its_demo_without_the_placeholder_check(self):
        (self.repo.root / rmp.FRAMEWORK_MARKER).parent.mkdir(exist_ok=True)
        (self.repo.root / rmp.FRAMEWORK_MARKER).write_text("")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "the framework")
        self.repo.git("push", "-q")
        got = self.repo.rmp("deploy", "1.3.0")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        calls = [json.loads(l) for l in (self.repo.root / "tools" / "calls.json")
                 .read_text().splitlines()]
        gate = [c for c in calls if "--print-config" in c["argv"]]
        self.assertEqual(len(gate), 1)
        self.assertNotIn("--strict-release", gate[0]["argv"])
        self.assertEqual((gate[0]["type"], gate[0]["ref"]), ("tag", "v1.3.0"))

    def test_a_leading_v_is_the_same_version(self):
        self.assertEqual(self.repo.rmp("deploy", "v1.2.0").returncode, 0)
        self.assertEqual(self.tags(), ["v1.2.0"])

    def test_uncommitted_changes_are_refused(self):
        (self.repo.root / rmp.TOML).write_text("[project]\nname = \"changed\"\n")
        got = self.repo.rmp("deploy", "1.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("uncommitted", got.stdout)
        self.assertEqual(self.tags(), [])
        self.repo.git("add", "-A")
        got = self.repo.rmp("deploy", "1.0.0")   # staged counts too
        self.assertEqual(got.returncode, 1)
        self.assertEqual(self.tags(), [])

    def test_an_untracked_file_is_allowed(self):
        (self.repo.root / "notes.txt").write_text("x")
        self.assertEqual(self.repo.rmp("deploy", "1.0.0").returncode, 0)

    def test_a_version_typed_in_bytes_that_are_not_utf8_is_said_not_a_traceback(self):
        """Found by tests/rmp_property_test.py: Python reads a byte that is not
        UTF-8 in argv as a lone surrogate, and stdout on a UTF-8 terminal
        (en_US.UTF-8, es_ES.UTF-8: not C.UTF-8, where Python picks
        surrogateescape) is strict -- so the FAIL that named the tag raised
        UnicodeEncodeError instead. PYTHONIOENCODING makes that terminal here,
        on any machine. The byte is said back as an escape, and the exit is 1."""
        tag = b"v\xff1.0"
        subprocess.run(["git", "tag", tag], cwd=self.repo.root, env=self.repo.env, check=True)
        got = subprocess.run([sys.executable, str(RMP_PY), "deploy", b"\xff1.0"],
                             cwd=self.repo.root,
                             env=dict(self.repo.env, PYTHONIOENCODING="utf-8:strict"),
                             capture_output=True)
        self.assertNotIn(b"Traceback", got.stderr, got.stderr.decode(errors="replace"))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn(b"FAIL: the tag v\\udcff1.0 already exists here", got.stdout)

    def test_a_tag_that_exists_here_or_there_is_refused(self):
        self.repo.git("tag", "v2.0.0")
        got = self.repo.rmp("deploy", "2.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("already exists here", got.stdout)
        self.repo.git("push", "-q", "origin", "v2.0.0")
        self.repo.git("tag", "-d", "v2.0.0")
        got = self.repo.rmp("deploy", "2.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("already on the remote", got.stdout)

    def test_an_unreachable_origin_is_refused_not_ignored(self):
        self.repo.git("remote", "set-url", "origin", str(self.repo.root / "nowhere.git"))
        got = self.repo.rmp("deploy", "1.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("could not ask origin", got.stdout)
        self.assertEqual(self.tags(), [])

    def test_head_ahead_of_origin_is_refused(self):
        (self.repo.root / "x.txt").write_text("x")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "local only")
        got = self.repo.rmp("deploy", "1.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("HEAD is not what origin/main points at", got.stdout)

    def test_a_branch_never_pushed_is_refused(self):
        self.repo.git("checkout", "-q", "-b", "feature")
        got = self.repo.rmp("deploy", "1.0.0")
        self.assertEqual(got.returncode, 1)
        self.assertIn("origin/feature does not exist", got.stdout)

    def test_a_failing_gate_makes_no_tag(self):
        got = self.repo.rmp("deploy", "1.0.0", env={"FAKE_CONFIGURE_EXIT": "1"})
        self.assertEqual(got.returncode, 1)
        self.assertEqual(self.tags(), [])


class PushTest(unittest.TestCase):
    """Refused while any CI run is live, because pushing cancels it."""

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.repo = GitRepo(tmp)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.repo.root / "x.txt").write_text("x")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "second")

    def tearDown(self):
        self._tmp.cleanup()

    def fake_gh(self, runs=None, exit_code=0):
        log = self.bin / "gh.log"
        script = self.bin / "gh"
        script.write_text("#!/bin/sh\n"
                          f"echo \"$@\" >> '{log}'\n"
                          f"cat <<'JSON'\n{json.dumps(runs or [])}\nJSON\n"
                          f"exit {exit_code}\n")
        script.chmod(0o755)
        return log

    def push(self, *args, gh=True):
        if gh:
            # The fake first, so it shadows a real gh.
            path = str(self.bin) + os.pathsep + os.environ["PATH"]
        else:
            # Only git, so there is no gh to find at all.
            only_git = self.bin.parent / "only_git"
            only_git.mkdir(exist_ok=True)
            if not (only_git / "git").exists():
                (only_git / "git").symlink_to(shutil.which("git"))
            path = str(only_git)
        return self.repo.rmp("push", *args, env={"PATH": path})

    def pushed(self):
        local = self.repo.git("rev-parse", "HEAD").stdout.strip()
        remote = subprocess.run(["git", "--git-dir", str(self.repo.origin), "rev-parse", "main"],
                                capture_output=True, text=True).stdout.strip()
        return local == remote

    def test_every_live_status_refuses(self):
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            with self.subTest(status=status):
                self.fake_gh([{"databaseId": 42, "status": status, "event": "push"}])
                got = self.push()
                self.assertEqual(got.returncode, 1)
                self.assertIn("42", got.stdout)
                self.assertIn("rmp push force", got.stdout)
                self.assertFalse(self.pushed())

    def test_completed_runs_push(self):
        log = self.fake_gh([{"databaseId": 1, "status": "completed", "event": "push"}])
        got = self.push()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(self.pushed())
        self.assertIn("--workflow ci.yml", log.read_text())

    def test_force_never_asks(self):
        log = self.fake_gh([{"databaseId": 1, "status": "in_progress", "event": "push"}])
        self.assertEqual(self.push("force").returncode, 0)
        self.assertTrue(self.pushed())
        self.assertFalse(log.exists())

    def test_without_gh_it_pushes_and_says_so(self):
        got = self.push(gh=False)
        self.assertEqual(got.returncode, 0)
        self.assertIn("gh is not installed", got.stdout)
        self.assertTrue(self.pushed())

    def test_gh_answering_json_that_is_no_list_of_runs_pushes_with_a_warning(self):
        """Found by tests/rmp_property_test.py: an answer that IS JSON but not
        a list of runs -- a number in it, an object -- was an AttributeError
        out of `r.get`. It is the same case as an answer that is not JSON:
        nothing could be checked, and that is said."""
        for answer in ([1], {"runs": []}, ["in_progress"]):
            with self.subTest(answer=answer):
                self.fake_gh(answer)
                got = self.push()
                self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
                self.assertIn("warning: gh answered something that is not a list of runs",
                              got.stdout)
                self.assertNotIn("Traceback", got.stderr)

    def test_a_failing_gh_pushes_with_a_warning(self):
        self.fake_gh(exit_code=1)
        got = self.push()
        self.assertEqual(got.returncode, 0)
        self.assertIn("warning", got.stdout)

    def test_on_push_false_starts_no_run_so_it_asks_no_one(self):
        """[ci] on_push = false: a push starts no run, and a run is only ever
        cancelled by another one starting -- a run in flight is no reason to
        refuse, and is not even looked for."""
        log = self.fake_gh([{"databaseId": 42, "status": "in_progress", "event": "push"}])
        got = self.repo.rmp("push", env={"PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                                         "FAKE_ON_PUSH": "false"})
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(self.pushed())
        self.assertFalse(log.exists(), "gh was asked about runs a push cannot cancel")
        self.assertIn("gh workflow run ci.yml", got.stdout)
        self.assertIn("on_push = false", got.stdout)

    def test_a_ci_yml_not_committed_yet_is_checked_anyway(self):
        """The run follows the ci.yml that is committed: one rewritten for
        on_push = false and not committed still runs on this push."""
        ci = self.repo.root / ".github" / "workflows" / "ci.yml"
        ci.parent.mkdir(parents=True)
        ci.write_text("on: push\n")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "ci")
        ci.write_text("on: workflow_dispatch\n")
        log = self.fake_gh([{"databaseId": 42, "status": "in_progress", "event": "push"}])
        got = self.repo.rmp("push", env={"PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                                         "FAKE_ON_PUSH": "false"})
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("not committed", got.stdout)
        self.assertIn("--workflow ci.yml", log.read_text())
        self.assertFalse(self.pushed())

    def test_a_project_configure_refuses_is_not_pushed(self):
        """CI's first step would stop the run: an invalid .toml, or a ci.yml
        whose triggers are not the ones [ci] on_push writes."""
        log = self.fake_gh([])
        got = self.repo.rmp("push", env={"PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                                         "FAKE_CONFIGURE_EXIT": "1"})
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("configure.py refused", got.stdout)
        self.assertFalse(self.pushed())
        self.assertFalse(log.exists())


class FirstPushTest(unittest.TestCase):
    """The first push of a branch sets its upstream. A game made with `rmp
    new` has `main` and, after `git remote add origin URL`, a remote -- and a
    bare `git push` there fails with "has no upstream branch"."""

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.repo = GitRepo(tmp, pushed=False)
        self.bin = tmp / "bin"
        self.bin.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def push(self, *args, runs=()):
        script = self.bin / "gh"
        script.write_text(f"#!/bin/sh\ncat <<'JSON'\n{json.dumps(list(runs))}\nJSON\n")
        script.chmod(0o755)
        return self.repo.rmp("push", *args,
                             env={"PATH": str(self.bin) + os.pathsep + os.environ["PATH"]})

    def upstream(self, branch):
        got = subprocess.run(["git", "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"],
                             cwd=self.repo.root, env=self.repo.env, capture_output=True,
                             text=True)
        return got.stdout.strip() if got.returncode == 0 else None

    def on_origin(self, branch):
        return subprocess.run(["git", "--git-dir", str(self.repo.origin), "rev-parse", "-q",
                               "--verify", f"refs/heads/{branch}"],
                              capture_output=True, text=True).stdout.strip()

    def head(self):
        return self.repo.git("rev-parse", "HEAD").stdout.strip()

    def test_a_game_from_rmp_new_pushes_the_first_time(self):
        self.assertIsNone(self.upstream("main"))
        got = self.push()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.on_origin("main"), self.head())
        self.assertEqual(self.upstream("main"), "origin/main")
        # And from then on it is a plain push to that upstream.
        (self.repo.root / "x.txt").write_text("x")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "second")
        got = self.push()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.on_origin("main"), self.head())

    def test_a_new_branch_is_pushed_under_its_own_name(self):
        self.repo.git("checkout", "-q", "-b", "feature")
        self.assertEqual(self.push().returncode, 0)
        self.assertEqual(self.on_origin("feature"), self.head())
        self.assertEqual(self.upstream("feature"), "origin/feature")
        self.assertEqual(self.on_origin("main"), "")

    def test_force_sets_the_upstream_too(self):
        got = self.push("force", runs=[{"databaseId": 7, "status": "queued", "event": "push"}])
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.upstream("main"), "origin/main")

    def test_a_live_run_still_refuses_the_first_push(self):
        got = self.push(runs=[{"databaseId": 7, "status": "queued", "event": "push"}])
        self.assertEqual(got.returncode, 1)
        self.assertIn("rmp push force", got.stdout)
        self.assertEqual(self.on_origin("main"), "")
        self.assertIsNone(self.upstream("main"))

    def test_without_a_remote_it_says_how_to_add_one(self):
        self.repo.git("remote", "remove", "origin")
        got = self.push()
        self.assertEqual(got.returncode, 1)
        self.assertIn("git remote add origin", got.stdout + got.stderr)


WORKFLOWS = REPO / ".github" / "workflows"


def require_yaml(case):
    """PyYAML: a skip on a laptop, a failure inside the build image -- where
    the lint job runs this file, and a skip would read as a pass."""
    try:
        import yaml
    except ImportError:
        if IN_BUILD_IMAGE:
            case.fail("PyYAML is missing inside the build image")
        case.skipTest("PyYAML not installed (it ships in the build image)")
    return yaml


def load_workflow(case, name: str) -> dict:
    return require_yaml(case).safe_load((WORKFLOWS / name).read_text())


def load_script(path: Path):
    """A script that is not a package's module, loaded as one."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cfg_module():
    """tools/configure.py, for the sets of values it accepts."""
    return load_script(REPO / "tools" / "configure.py")


class FrameworkNameAgreesTest(unittest.TestCase):
    """The framework's repository is named in a few places that must agree --
    FRAMEWORK_URL, the installers' clone URL, the README's badge and every
    workflow guard that keeps a job to this repository. When the repository
    was renamed from raylib_multiplatform to rmp (Omar, 2026-12-08), a guard
    left on the old name would have made the canary and the nightly campaign
    skip, every week, in silence."""

    def setUp(self):
        found = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)", rmp.FRAMEWORK_URL)
        self.assertIsNotNone(found, rmp.FRAMEWORK_URL)
        self.repository = found.group(1)

    def test_every_guard_names_this_repository(self):
        guards = 0
        for workflow in sorted(WORKFLOWS.glob("*.yml")):
            for named in re.findall(r"github\.repository == '([^']+)'", workflow.read_text()):
                guards += 1
                with self.subTest(workflow=workflow.name):
                    self.assertEqual(named, self.repository)
        # canary.yml twice and deep.yml once: a scan that finds none passes nothing.
        self.assertGreaterEqual(guards, 3)

    def test_the_installers_clone_this_repository(self):
        for path in ("tools/install.sh", "tools/install.ps1"):
            text = (REPO / path).read_text(encoding="utf-8")
            named = set(re.findall(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?=[/'\")\s]|$)", text))
            with self.subTest(path=path):
                self.assertEqual(named, {self.repository})

    def test_the_readmes_badge_is_this_repositorys_ci(self):
        text = (REPO / "README.md").read_text(encoding="utf-8")
        badges = re.findall(r"github\.com/([\w.-]+/[\w.-]+)/actions/workflows/ci\.yml", text)
        self.assertTrue(badges)
        self.assertEqual(set(badges), {self.repository})

    def test_the_old_name_is_said_only_as_what_was_renamed(self):
        listed = subprocess.run(["git", "grep", "-n", "-i", "raylib.multiplatform"],
                                cwd=REPO, capture_output=True, text=True)
        if listed.returncode == 128:
            self.skipTest("not a git checkout")
        named = [line for line in listed.stdout.splitlines()
                 if not line.startswith("tests/rmp_test.py:") and "renamed from" not in line]
        self.assertEqual(named, [])


class CanaryTriageTest(unittest.TestCase):
    """.github/scripts/canary_triage.py names where a red job stopped: with
    every job one step, `rmp ci <job>`, the step says nothing, and the key
    that dedupes a breakage across weeks would name the job instead of the
    stage -- "apple/xcode-99.9/rmp-ci-apple-ios" for a missing Xcode."""

    LOG = ("##[group]Run ./rmp ci apple ios\n./rmp ci apple ios\n##[endgroup]\n"
           "##[group]Select Xcode\nAvailable:\n  /Applications/Xcode_26.6.app\n"
           "FAIL: Xcode 99.9 is not installed on this machine.\n##[endgroup]\n"
           'FAIL in "Select Xcode": Xcode 99.9 is not installed on this machine.\n'
           "##[error]Xcode 99.9 is not installed on this machine.\n"
           "##[error]Process completed with exit code 1.\n")

    def setUp(self):
        self.tool = load_script(REPO / ".github" / "scripts" / "canary_triage.py")

    def test_the_stage_the_script_names_is_where_it_failed(self):
        step = {"name": "rmp ci apple ios", "conclusion": "failure"}
        self.assertEqual(self.tool.failing_stage(self.LOG, step), "Select Xcode")
        self.assertEqual(self.tool.slug(self.tool.failing_stage(self.LOG, step)), "select-xcode")
        # A step that is not one of ours: the step, as before.
        self.assertEqual(self.tool.failing_stage("##[error]boom\n", step), "rmp ci apple ios")
        self.assertIsNone(self.tool.failing_stage("##[error]boom\n", None))

    def test_the_lines_start_at_the_failing_stage(self):
        lines = self.tool.error_slice(self.LOG)
        self.assertEqual(lines[0], "##[group]Select Xcode")
        self.assertIn("FAIL: Xcode 99.9 is not installed on this machine.", lines)


class FutureCanaryTest(unittest.TestCase):
    """canary.yml's future jobs (Omar, 2026-12-08): the framework built each
    week with the newest toolchains -- the newest distributions' compilers,
    the newest Windows and macOS runners with Visual Studio, LLVM, MSYS2 and
    Xcode, the newest emsdk, the newest CMake, the newest Python with every
    deprecation an error -- in the configurations a developer may write, the
    edges included, behind the canary's own guard, so they never run in a
    game's repository."""

    JOBS = ("future", "future-windows", "future-macos", "future-web")

    def setUp(self):
        self.canary = load_workflow(self, "canary.yml")
        self.job = self.canary["jobs"]["future"]
        self.script = self.code("future")

    def code(self, job: str) -> str:
        """A job's steps and the tools/ci/ scripts they run."""
        runs = "\n".join(str(s.get("run", "")) for s in self.canary["jobs"][job]["steps"])
        return runs + "\n" + ci_scripts_code(runs)

    @staticmethod
    def function(name: str) -> str:
        """A function of tools/ci/future.sh."""
        code = (REPO / "tools" / "ci" / "future.sh").read_text()
        found = re.search(rf"(?ms)^{name}\(\) \{{\n(.*?)^\}}$", code)
        assert found, f"tools/ci/future.sh has no {name}()"
        return found.group(1)

    def entries(self, job: str) -> list[dict]:
        return self.canary["jobs"][job]["strategy"]["matrix"]["include"]

    def settings(self, job: str) -> list[dict[str, str]]:
        """Each entry's configuration, {"section.key": "VALUE"}."""
        return [dict(item.split("=", 1) for item in str(e["toml"]).split())
                for e in self.entries(job)]

    def test_they_run_behind_the_guard(self):
        self.assertEqual(self.canary["jobs"]["config"]["if"],
                         "github.repository == 'omardev29/rmp'")
        for job in self.JOBS:
            with self.subTest(job=job):
                self.assertEqual(self.canary["jobs"][job]["needs"], "config")

    def test_every_distribution_has_its_packages_and_both_protocols(self):
        # Before the second checkout: the first one is the tarball, and the
        # container has no git until the setup gives it one.
        steps = [str(s.get("uses", "")) or str(s.get("run", "")) for s in self.job["steps"]]
        self.assertTrue(steps[0].startswith("actions/checkout@"), steps)
        self.assertEqual(steps[1], 'bash tools/ci/future.sh setup "$DISTRO"')
        self.assertTrue(steps[2].startswith("actions/checkout@"), steps)
        install = self.function("setup")
        for entry in self.entries("future"):
            with self.subTest(distro=entry["distro"]):
                pattern = entry["distro"].split("-")[0] + ("-*)" if "-" in entry["distro"] else ")")
                self.assertIn(pattern, install)
        for package in ("wayland", "xkbcommon", "libx", "clang"):
            self.assertGreaterEqual(install.lower().count(package), 3, package)
        self.assertIn("export RMP_REQUIRE_PROTOCOLS=1", self.function("linux"))
        for entry in self.entries("future"):
            if entry["name"] == entry["distro"]:
                with self.subTest(distro=entry["distro"]):
                    self.assertEqual(entry["toml"], 'linux.protocol=["x11","wayland"]')

    def test_the_linux_edges(self):
        seen: dict[str, set[str]] = {}
        for settings in self.settings("future"):
            for key, value in settings.items():
                seen.setdefault(key, set()).add(json.loads(value) if not value.startswith("[")
                                                else value)
        self.assertIn('["wayland"]', seen["linux.protocol"])
        self.assertEqual(seen["linux.backend"] | {"glfw"}, cfg_module().LINUX_BACKENDS)
        self.assertEqual(seen["dev.linker"], {"mold", "lld"})
        self.assertEqual(seen["dev.compiler"], {"gcc", "clang"})
        self.assertIn("tcc", seen["dev.c_compiler"])
        install = self.function("setup")
        self.assertIn("mold tcc", install)

    def test_windows_has_every_compiler_and_every_backend(self):
        job = self.canary["jobs"]["future-windows"]
        self.assertEqual(job["runs-on"], "windows-latest")
        settings = self.settings("future-windows")
        compilers = {json.loads(s["dev.compiler"]) for s in settings}
        self.assertEqual(compilers, {"msvc", "clang-cl", "clang", "mingw"})
        self.assertEqual({json.loads(s["windows.backend"]) for s in settings},
                         cfg_module().WINDOWS_BACKENDS)
        for entry, s in zip(self.entries("future-windows"), settings):
            self.assertEqual(entry["compiler"], json.loads(s["dev.compiler"]))
        # msvc has no UBSan, and configure.py refuses it: the entry asks for ASan.
        msvc = next(s for s in settings if s["dev.compiler"] == '"msvc"')
        self.assertEqual(msvc["dev.sanitize"], '["address"]')
        script = self.code("future-windows")
        for words in ("pip install --quiet --disable-pip-version-check --upgrade cmake ninja",
                      "choco upgrade llvm",
                      "vcvarsall.bat", "pacman -Syuu", "mingw-w64-ucrt-x86_64-gcc",
                      "-W error::DeprecationWarning tools/configure.py",
                      "python tools/rmp.py build", "python tools/rmp.py build release",
                      "./rmp.ps1 new"):
            with self.subTest(words=words):
                self.assertIn(words, script)

    def test_macos_has_the_newest_xcode_and_two_clangs(self):
        job = self.canary["jobs"]["future-macos"]
        self.assertEqual(job["runs-on"], "macos-latest")
        script = self.code("future-macos")
        self.assertIn("sort -V | tail -n 1", script)
        # The newest Xcode for this job alone, as tools/ci/apple.sh chooses one.
        self.assertIn('DEVELOPER_DIR="$newest/Contents/Developer"', script)
        self.assertNotIn("xcode-select -s", script)
        self.assertEqual({e["llvm"] for e in self.entries("future-macos")}, {"", "brew"})
        self.assertIn("./build/debug/game_test", script)

    def test_the_web_has_the_newest_emsdk_and_every_backend(self):
        script = self.code("future-web")
        self.assertIn("emsdk\" install latest", script)
        self.assertIn("tools/rmp.py web", script)
        self.assertEqual({json.loads(s["web.backend"]) for s in self.settings("future-web")},
                         cfg_module().WEB_BACKENDS)

    def test_what_it_holds_the_framework_to(self):
        for words in ("install --quiet --disable-pip-version-check cmake",
                      "python3 -W error::DeprecationWarning "
                      "tools/configure.py", "python3 -W error::DeprecationWarning tools/rmp.py",
                      "cmake --preset debug", "./build/debug/game_test",
                      "tools/rmp.py build release", "tools/rmp.py new",
                      ".github/scripts/future_config.py"):
            with self.subTest(words=words):
                self.assertIn(words, self.script)
        self.assertEqual(self.job["container"]["options"], "--init")

    def test_every_configuration_is_one_the_toml_takes(self):
        """Applied to a copy of the framework's .toml, each entry reads back and
        passes configure.py: a configuration it refuses would test nothing."""
        tool = load_script(REPO / ".github" / "scripts" / "future_config.py")
        for job in self.JOBS:
            for entry in self.entries(job):
                with self.subTest(job=job, entry=entry["name"]), \
                        tempfile.TemporaryDirectory() as tmp:
                    toml = Path(tmp) / "rmp.toml"
                    shutil.copy(REPO / "rmp.toml", toml)
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(tool.main(["--toml", str(toml),
                                                    *str(entry["toml"]).split()]), 0)
                    # Read as the runner the job runs on reads it: [dev] compiler
                    # = "msvc" is refused anywhere but Windows, and rightly.
                    system = {"future-windows": "Windows", "future-macos": "Darwin"}.get(
                        job, "Linux")
                    got = subprocess.run(
                        [sys.executable, "-c",
                         "import platform, runpy, sys\n"
                         f"platform.system = lambda: {system!r}\n"
                         "sys.argv = ['configure.py', '--config', sys.argv[1], '--print-config']\n"
                         "runpy.run_path('tools/configure.py', run_name='__main__')\n", str(toml)],
                        capture_output=True, text=True, cwd=REPO)
                    self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_triage_does_not_wait_for_them(self):
        """Advisory: a distribution's bad week must not hold the canary's
        triage of the pinned jobs."""
        for job in (*self.JOBS, "future-python"):
            self.assertNotIn(job, self.canary["jobs"]["triage"]["needs"])

    def test_python_from_rmps_floor_to_the_next_one(self):
        """future-python (Omar, 2026-12-12): the Python suites on every CPython
        from the one `rmp` refuses below to the next one in pre-release, in the
        pinned image -- and every stage of `rmp test` that is Python through
        and through, so a new one is not left on 3.12 alone."""
        job = self.canary["jobs"]["future-python"]
        self.assertEqual(job["needs"], "config")
        versions = [str(v) for v in job["strategy"]["matrix"]["python"]]
        floor = re.search(r"^if sys\.version_info < \((\d+), (\d+)\):$",
                          (REPO / "tools" / "rmp.py").read_text(), re.M)
        self.assertIsNotNone(floor)
        self.assertIn(f"{floor.group(1)}.{floor.group(2)}", versions)
        self.assertEqual(versions[-1], "next")
        image = str(job["container"]["image"])
        self.assertTrue(image.startswith("ghcr.io/omardev29/rmp-image-build@sha256:"), image)
        script = (REPO / "tools" / "ci" / "future.sh").read_text()
        listed = re.search(r'^PYTHON_STAGES="([^"]+)"$', script, re.M)
        self.assertIsNotNone(listed)
        pythonic = {s.name for s in rmp.STAGES
                    if s.steps and all(step[0] == "run" and step[1][0] == "{python}"
                                       for step in s.steps)}
        self.assertEqual(set(listed.group(1).split()), pythonic | {"config"})
        for words in ('"$venv/bin/python" tools/rmp.py test "$stage"',
                      "-p campaign_test.py", "-p '*_property_test.py'",
                      "export RMP_REQUIRE_HYPOTHESIS=1", "error::DeprecationWarning"):
            with self.subTest(words=words):
                self.assertIn(words, self.function("python_suites"))


class FutureConfigTest(unittest.TestCase):
    """.github/scripts/future_config.py: a key of the .toml set to a TOML
    value, read back, or refused with the reason -- never a build of the
    default passing for a configuration that did not take."""

    TOML = ("[dev]\r\ncompiler = \"clang\"  # a comment\r\nlinker = \"auto\"\r\n\r\n"
            "[linux]\r\nbackend = \"glfw\"\r\nprotocol = [\"x11\"]\r\n\r\n"
            "[deploy.ssh]\r\nhost = \"\"\r\n")

    def setUp(self):
        self.tool = load_script(REPO / ".github" / "scripts" / "future_config.py")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.toml = Path(self._tmp.name) / "x.toml"
        self.toml.write_bytes(self.TOML.encode())

    def run_tool(self, *assignments):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = self.tool.main(["--toml", str(self.toml), *assignments])
        return code, err.getvalue()

    def test_it_sets_and_keeps_the_rest(self):
        code, err = self.run_tool('dev.compiler="gcc"', 'linux.protocol=["x11","wayland"]',
                                  'deploy.ssh.host="example.org"')
        self.assertEqual(code, 0, err)
        data = self.toml.read_bytes().decode()
        self.assertIn('compiler = "gcc"\r\n', data)
        self.assertIn('protocol = ["x11","wayland"]\r\n', data)
        self.assertIn('host = "example.org"\r\n', data)
        self.assertIn('linker = "auto"\r\n', data)
        self.assertNotIn("\n\n\n", data.replace("\r", ""))

    def test_what_it_refuses(self):
        before = self.toml.read_bytes()
        for args, said in ((['dev.nope="x"'], "[dev] has no nope"),
                           (['nowhere.key="x"'], "there is no [nowhere]"),
                           (["dev.compiler=gcc"], "the value is not TOML"),
                           (["compiler=\"gcc\""], "is not section.key=VALUE"),
                           (["dev.compiler="], "is not section.key=VALUE"),
                           (['dev.compiler="gcc"', "dev.linker=["], "the value is not TOML")):
            with self.subTest(args=args):
                code, err = self.run_tool(*args)
                self.assertEqual(code, 1)
                self.assertIn(said, err)
                self.assertEqual(self.toml.read_bytes(), before, "a refusal wrote the file")


# The two spellings of "only in the framework's own repository". Exact, so
# that a condition which merely mentions the mode is not taken for the gate.
FRAMEWORK_GATES = ("needs.config.outputs.framework == 'true'", "inputs.framework")


def gated(condition) -> bool:
    return " ".join(str(condition or "").split()) in FRAMEWORK_GATES


def code_lines(script: str) -> str:
    """A run: block without its comment lines (sh and pwsh both use #)."""
    return "\n".join(line for line in script.splitlines()
                     if not line.lstrip().startswith("#"))


STAGES_LIST = re.compile(r"(?ms)^STAGES=\(\n(.*?)^\)$")


def script_stages(text: str) -> list[tuple[str, str, str]] | None:
    """(scope, name, body) for each stage of a script built like
    tools/ci/lint.sh -- a STAGES list of "all NAME" and "framework NAME", each
    run by a function <prefix>_NAME -- in the list's order; None for a script
    of another shape. A stage the list names and no function runs is a
    mistake of the script's, and so is a function no stage names."""
    listed = STAGES_LIST.search(text)
    if listed is None:
        return None
    entries = re.findall(r'^\s*"(all|framework) (\w+)"\s*$', listed.group(1), re.M)
    if len(entries) != len([l for l in listed.group(1).splitlines() if l.strip()]):
        raise AssertionError("a STAGES entry that is not \"all NAME\" or \"framework NAME\"")
    out = []
    for scope, name in entries:
        found = re.findall(rf"(?ms)^[a-z0-9]+_{name}\(\) \{{\n(.*?)^\}}$", text)
        if len(found) != 1:
            raise AssertionError(f"STAGES names {name}, and {len(found)} functions run it")
        out.append((scope, name, found[0]))
    defined = set(re.findall(r"(?m)^([a-z0-9]+)_(\w+)\(\) \{$", text))
    prefixes = {p for p, n in defined if n in {name for _, name in entries}}
    stray = sorted(n for p, n in defined if p in prefixes and n not in {e[1] for e in entries})
    if stray:
        raise AssertionError(f"functions no stage of STAGES runs: {stray}")
    return out


# A job's function that is the framework's from some point on says so there,
# in PowerShell or in bash, and the rest of the function is what a game skips.
PS1_FRAMEWORK_ONLY = re.compile(
    r"(?ms)^(\s*(?:if \(-not \(is_framework\)\) \{[^\n}]*\breturn \}"
    r"|is_framework \|\| return 0)\n).*?(?=^\})")


def game_view(text: str) -> str:
    """What a game's CI runs of a script: all of it, but the functions of the
    stages STAGES gives the framework alone -- and what follows `if (-not
    (is_framework)) { ... return }` (PowerShell) or `is_framework || return 0`
    (bash) to its function's end."""
    for scope, name, body in script_stages(text) or []:
        if scope == "framework":
            text = re.sub(rf"(?ms)^[a-z0-9]+_{name}\(\) \{{\n.*?^\}}$\n?", "", text, count=1)
    return PS1_FRAMEWORK_ONLY.sub(r"\1", text)


def ps1_job_body(job: str) -> str:
    """The function of tools/ci/windows_native.ps1 that `rmp ci
    windows_native JOB` runs: its last switch names one for each job."""
    code = (REPO / "tools" / "ci" / "windows_native.ps1").read_text()
    runs = re.search(rf'^\s*"{re.escape(job)}" \{{ ([a-z0-9_]+) \}}', code, re.M)
    if not runs:
        raise AssertionError(f"windows_native.ps1 takes no job {job!r}")
    found = re.search(rf"(?ms)^function {runs.group(1)} \{{\n(.*?)^\}}", code)
    if not found:
        raise AssertionError(f"windows_native.ps1 has no function {runs.group(1)!r}")
    return found.group(1)


def ci_script_rel(name: str) -> str | None:
    """tools/ci/<name>.sh or .ps1, whichever is there -- what `rmp ci` runs."""
    for suffix in (".sh", ".ps1"):
        rel = f"tools/ci/{name}{suffix}"
        if (REPO / rel).is_file():
            return rel
    return None


def ci_scripts_code(code: str, replaced: dict | None = None, game: bool = False) -> str:
    """The code of every tools/ci/ script `code` runs -- as `rmp ci <job>` or
    by its path -- and of the ones they run, each once: a step's logic that
    moved out of the workflow is still the step's. `replaced` stands a text in
    for a script, by its path. `game`: only what a game's CI reaches of each
    (game_view)."""
    seen, out, todo = set(), [], [code]
    while todo:
        text = code_lines(todo.pop())
        for name in re.findall(r"\brmp(?:\.ps1|\.cmd)? ci ([a-z0-9_]+)", text) + \
                re.findall(r"tools/ci/([a-z0-9_]+)\.(?:sh|ps1)", text):
            rel = ci_script_rel(name)
            if rel is None or rel in seen:
                continue
            seen.add(rel)
            body = (replaced or {}).get(rel) or (REPO / rel).read_text()
            if game:
                body = game_view(body)
            out.append(code_lines(body))
            todo.append(body)
    return "\n".join(out)


def job_steps(jobs: dict, name: str, scripts: dict | None = None):
    """(gated, code) for each step of one job of ci.yml. A job gated on the
    framework gates every step in it. A step that runs a script built of
    stages (script_stages: tools/ci/lint.sh) is each of its stages too, gated
    where the step is or where STAGES gives the stage to the framework alone;
    a script of another shape (tools/ci/nightly.sh) is one more code, whole.
    `scripts` stands a text in for a script, by its path."""
    job = jobs[name]
    whole = gated(job.get("if"))
    out = []
    for step in job["steps"]:
        is_gated = whole or gated(step.get("if"))
        code = code_lines(str(step.get("run", "")) + " " + str(step.get("uses", "")))
        out.append((is_gated, code))
        called = re.findall(r"\brmp(?:\.ps1|\.cmd)? ci ([a-z0-9_]+)", code) + \
            re.findall(r"tools/ci/([a-z0-9_]+)\.(?:sh|ps1)", code)
        for script in dict.fromkeys(called):
            rel = ci_script_rel(script)
            if rel is None:
                continue
            text = (scripts or {}).get(rel) or (REPO / rel).read_text()
            stages = script_stages(text)
            if stages is None:
                # A script of another shape is the step's code, all of it.
                out.append((is_gated, code_lines(text)))
            for scope, _name, body in stages or []:
                out.append((is_gated or scope == "framework", code_lines(body)))
    return out


def lint_steps(case):
    """(gated, code) for each step of ci.yml's lint job, and each stage of
    the script it runs."""
    jobs = load_workflow(case, "ci.yml")["jobs"]
    case.assertFalse(gated(jobs["lint"].get("if")), "the lint job itself is framework-only")
    return job_steps(jobs, "lint")


class StagesAgreeWithLintTest(unittest.TestCase):
    """Every stage of `rmp test` runs in CI too: a stage that exists in one
    place and not the other is how the UI layout test ran on laptops only, for
    four phases. In the lint job, unless JOBS names the job of its own that
    runs it -- and then in THAT job, not merely somewhere in ci.yml. And a
    stage a game runs has to run in a game's CI: its step may not be gated to
    the framework."""

    COVERED_BY = {"fmt-check": "clang-format", "smoke": "render_check.sh"}

    # The stages a job of their own runs, each with why it is not the lint job.
    # "<workflow>/<job>" is a job of another workflow than ci.yml.
    JOBS = {
        "examples": "examples",  # every example built and booted: its own runner
        "coverage": "coverage",  # a second build of every test, instrumented
        # The deep test campaign's short runs: a second instrumented tree
        # (build/fuzz), RapidCheck, Hypothesis, and the gcc build that was 70 s
        # of the lint job.
        "sanitize": "deep",
        "property": "deep",
        "fuzz": "deep",
        # Hours of Mull and mutmut: every Sunday, one job a module.
        "mutation": "deep.yml/mutation",
    }
    # The steps of a stage that run in a job other than the stage's own, each
    # with why. A step is named by its token: the script and the words after it.
    STEP_JOBS = {
        # the examples played from tests/e2e/, beside the examples job: the
        # platformer's script alone was most of that job's fourteen minutes
        "tools/examples_build.sh e2e": "e2e",
    }
    # A step CI runs in shards: once for everything here, once a shard there.
    # `mutation.sh all` is every module `mutation.sh run` takes, one job each
    # (deep.yml lists them with `mutation.sh modules`).
    SHARDED = {"tools/mutation.sh all": "tools/mutation.sh run"}
    # The stages no CI job runs, each with why.
    NOT_A_CHECK = {"render-update": "a recording of the golden hash, not a check",
                   "e2e-update": "a recording of the e2e goldens, not a check"}

    def tokens(self, stage):
        out = []
        for step in stage.steps:
            if step[0] == "run":
                argv = step[1]
                for i, a in enumerate(argv):
                    if a.startswith(("tools/", "build/")) or a.endswith("_test.py"):
                        # Whole: the lint job has to run build/debug/unit_test from
                        # that folder, not merely build a target of that name --
                        # which is all a bare `unit_test` asked of it. And a
                        # script with the words that say what part of it runs:
                        # `examples_build.sh boot` is not `examples_build.sh e2e`.
                        words = []
                        for w in argv[i + 1:]:
                            if w.startswith("-"):
                                break
                            words.append(w)
                        out.append(" ".join([a, *words]) if a.startswith("tools/") else a)
            elif step[0] == "build" and step[1]:
                out.append(step[1])
            elif step[0] in self.COVERED_BY:
                out.append(self.COVERED_BY[step[0]])
            elif step[0] == "render":
                out.append("render_check.sh")
        return out

    def gaps(self, jobs: dict, stages, others: dict | None = None,
             scripts: dict | None = None) -> list[str]:
        """What a stage runs and its job does not, one sentence each. `jobs`
        is ci.yml's; `others` the jobs of each other workflow JOBS names,
        read from disk when not given; `scripts` a text for a script the jobs
        run, by its path."""
        out = []
        for stage in stages:
            if stage.name in self.NOT_A_CHECK:
                continue
            for token in self.tokens(stage):
                name = self.STEP_JOBS.get(token, self.JOBS.get(stage.name, "lint"))
                workflow, here = "ci.yml", jobs
                if "/" in name:
                    workflow, name = name.split("/")
                    here = (others or {}).get(workflow)
                    if here is None:
                        here = load_workflow(self, workflow)["jobs"]
                if name not in here:
                    gap = (f"`rmp test {stage.name}` belongs to the CI job `{name}`, "
                           f"and {workflow} has none")
                    if gap not in out:
                        out.append(gap)
                    continue
                # A stage the game runs too needs a step the game's CI runs.
                usable = [code for is_gated, code in job_steps(here, name, scripts)
                          if not is_gated or stage.scope == "framework"]
                if not any(self.SHARDED.get(token, token) in code for code in usable):
                    out.append(f"`rmp test {stage.name}` runs {token} and the CI job "
                               f"`{name}` does not" +
                               ("" if stage.scope == "framework" else " in a game"))
        return out

    def test_every_stage_has_its_step_in_its_job(self):
        jobs = load_workflow(self, "ci.yml")["jobs"]
        self.assertTrue(any("actionlint" in code for _, code in lint_steps(self)),
                        "the lint job did not parse")
        self.assertFalse(gated(jobs["lint"].get("if")), "the lint job itself is framework-only")
        self.assertEqual(self.gaps(jobs, rmp.STAGES), [])

    def test_the_map_names_stages_that_exist(self):
        names = {s.name for s in rmp.STAGES}
        self.assertEqual(set(self.JOBS) - names, set())
        self.assertEqual(set(self.NOT_A_CHECK) - names, set())
        steps = {token for s in rmp.STAGES if s.name not in self.NOT_A_CHECK
                 for token in self.tokens(s)}
        self.assertEqual(set(self.STEP_JOBS) - steps, set(),
                         "STEP_JOBS names a step no stage of `rmp test` runs")
        self.assertEqual(set(self.SHARDED) - steps, set(),
                         "SHARDED names a step no stage of `rmp test` runs")

    def test_the_examples_stage_is_its_two_halves_in_their_two_jobs(self):
        """`rmp test examples` plays everything; CI splits it over two jobs, and
        neither may do the other's half too -- the boot run does not play the
        scripts, and the e2e job does not boot the examples a second time."""
        jobs = load_workflow(self, "ci.yml")["jobs"]
        stage = next(s for s in rmp.STAGES if s.name == "examples")
        self.assertEqual([t for t in self.tokens(stage) if "examples_build" in t],
                         ["tools/examples_build.sh boot", "tools/examples_build.sh e2e"])
        def runs(job):
            return [code for _, code in job_steps(jobs, job) if "examples_build.sh" in code]
        self.assertEqual(len(runs("examples")), 1)
        self.assertEqual(len(runs("e2e")), 1)
        self.assertRegex(runs("examples")[0], r"tools/examples_build\.sh boot\s*$")
        self.assertRegex(runs("e2e")[0], r"tools/examples_build\.sh e2e\s*$")

    def test_a_stage_whose_step_left_its_job_is_a_gap(self):
        """Seen red, each way it can go wrong: the coverage step taken out of
        the coverage job, the report's tests moved to the lint job (somewhere
        in ci.yml, and not in the job the map says), the job deleted, and the
        same for a stage of the lint job."""
        # A job's steps are its script's now (tools/ci/<job>.sh): a step
        # taken out is a line taken out there.
        def without(job, *needles):
            rel = f"tools/ci/{job}.sh"
            text = (REPO / rel).read_text()
            kept = [line for line in text.splitlines(keepends=True)
                    if not any(n in line for n in needles)]
            self.assertLess(len(kept), len(text.splitlines()), f"{rel} has no {needles}")
            return {rel: "".join(kept)}

        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        self.assertEqual(self.gaps(jobs, rmp.STAGES,
                                   scripts=without("coverage", "tools/coverage_check.sh")),
                         ["`rmp test coverage` runs tools/coverage_check.sh and the CI job "
                          "`coverage` does not"])

        jobs["lint"]["steps"].append({"run": "python3 -m unittest discover -s tests -p "
                                             "'coverage_report_test.py'"})
        self.assertEqual(self.gaps(jobs, rmp.STAGES,
                                   scripts=without("coverage", "coverage_report_test.py")),
                         ["`rmp test coverage` runs coverage_report_test.py and the CI job "
                          "`coverage` does not"])

        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        del jobs["coverage"]
        self.assertEqual(self.gaps(jobs, rmp.STAGES),
                         ["`rmp test coverage` belongs to the CI job `coverage`, and ci.yml "
                          "has none"])

        # A stage of the lint job is a stage of tools/ci/lint.sh: its line
        # taken out there, and its function left with nothing to run.
        lint_sh = (REPO / "tools/ci/lint.sh").read_text()
        self.assertEqual(lint_sh.count("  bash tools/seam_check.sh\n"), 1)
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        self.assertEqual(self.gaps(jobs, rmp.STAGES, scripts={
            "tools/ci/lint.sh": lint_sh.replace("  bash tools/seam_check.sh\n", "")}),
                         ["`rmp test seam` runs tools/seam_check.sh and the CI job `lint` "
                          "does not"])
        # And the job that no longer runs the script at all.
        jobs["lint"]["steps"] = [st for st in jobs["lint"]["steps"]
                                 if "rmp ci lint" not in str(st.get("run", ""))]
        self.assertIn("`rmp test seam` runs tools/seam_check.sh and the CI job `lint` "
                      "does not", self.gaps(jobs, rmp.STAGES))

        # A step the map sends to a job of its own: the e2e half, gone from
        # its job, moved into the examples job's, and its job deleted.
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        no_e2e = without("e2e", "tools/examples_build.sh e2e")
        self.assertEqual(self.gaps(jobs, rmp.STAGES, scripts=no_e2e),
                         ["`rmp test examples` runs tools/examples_build.sh e2e and the CI "
                          "job `e2e` does not"])
        jobs["examples"]["steps"].append({"run": "bash tools/examples_build.sh e2e"})
        self.assertEqual(self.gaps(jobs, rmp.STAGES, scripts=no_e2e),
                         ["`rmp test examples` runs tools/examples_build.sh e2e and the CI "
                          "job `e2e` does not"])
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        del jobs["e2e"]
        self.assertEqual(self.gaps(jobs, rmp.STAGES),
                         ["`rmp test examples` belongs to the CI job `e2e`, and ci.yml has "
                          "none"])

        # The examples job back to the whole script: it would play the scripts
        # as well, and it no longer runs the half the map gives it.
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        examples_sh = (REPO / "tools/ci/examples.sh").read_text()
        self.assertEqual(examples_sh.count("bash tools/examples_build.sh boot\n"), 1)
        self.assertEqual(self.gaps(jobs, rmp.STAGES, scripts={
            "tools/ci/examples.sh": examples_sh.replace("bash tools/examples_build.sh boot\n",
                                                        "bash tools/examples_build.sh\n")}),
                         ["`rmp test examples` runs tools/examples_build.sh boot and the CI "
                          "job `examples` does not"])

        # The deep job's: the gcc build of the unit tests, back in lint and not
        # in deep, is a gap of the deep job's -- and a job of another workflow.
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        jobs["lint"]["steps"].append({"run": "bash tools/test_locales.sh build/test-locales\n"
                                             "bash tools/sanitize_check.sh"})
        self.assertEqual(self.gaps(jobs, rmp.STAGES, scripts=without(
            "deep", "tools/sanitize_check.sh", "build/test-locales")),
                         [f"`rmp test sanitize` runs {token} and the CI job `deep` does not"
                          for token in ("tools/test_locales.sh build/test-locales",
                                        "build/test-locales", "tools/sanitize_check.sh")])
        deep = copy.deepcopy(load_workflow(self, "deep.yml")["jobs"])
        deep["mutation"]["steps"] = [st for st in deep["mutation"]["steps"]
                                     if "rmp ci nightly mutation" not in str(st.get("run", ""))]
        self.assertEqual(self.gaps(load_workflow(self, "ci.yml")["jobs"], rmp.STAGES,
                                   {"deep.yml": deep}),
                         ["`rmp test mutation` runs tools/mutation.sh all and the CI job "
                          "`mutation` does not"])
        del deep["mutation"]
        self.assertEqual(self.gaps(load_workflow(self, "ci.yml")["jobs"], rmp.STAGES,
                                   {"deep.yml": deep}),
                         ["`rmp test mutation` belongs to the CI job `mutation`, and deep.yml "
                          "has none"])

        # A stage a game runs, whose step only the framework runs: in the
        # script's STAGES, and the step that runs the script gated in YAML.
        self.assertEqual(lint_sh.count('"all licences"'), 1)
        self.assertEqual(self.gaps(load_workflow(self, "ci.yml")["jobs"], rmp.STAGES, scripts={
            "tools/ci/lint.sh": lint_sh.replace('"all licences"', '"framework licences"')}),
                         ["`rmp test config` runs tools/license_db.py and the CI job `lint` "
                          "does not in a game"])
        jobs = copy.deepcopy(load_workflow(self, "ci.yml")["jobs"])
        for step in jobs["lint"]["steps"]:
            if "rmp ci lint" in str(step.get("run", "")):
                step["if"] = "needs.config.outputs.framework == 'true'"
        self.assertIn("`rmp test config` runs tools/license_db.py and the CI job `lint` "
                      "does not in a game", self.gaps(jobs, rmp.STAGES))


class EveryTestModuleRunsTest(unittest.TestCase):
    """A file of tests that no stage runs is tests that never run: it passes
    in silence, everywhere, for good -- the 105-test suite that quietly ran
    72, one file at a time. Every tests/*_test.py is found by the discover
    pattern of a stage of `rmp test`, and StagesAgreeWithLintTest holds that
    stage to its CI job. Seen red on tests/gates_red_test.py, which had no
    stage the day it was written."""

    @staticmethod
    def patterns() -> list[str]:
        out = []
        for stage in rmp.STAGES:
            for step in stage.steps:
                argv = step[1] if step[0] == "run" else []
                if "discover" in argv and "-p" in argv:
                    out.append(argv[argv.index("-p") + 1])
        return out

    def test_every_test_module_is_some_stages(self):
        import fnmatch
        patterns = self.patterns()
        self.assertIn("rmp_test.py", patterns, "the scan found no stage's pattern")
        modules = sorted(p.name for p in (REPO / "tests").glob("*_test.py"))
        self.assertEqual([m for m in modules
                          if not any(fnmatch.fnmatch(m, p) for p in patterns)], [])


class PropertyStageTest(unittest.TestCase):
    """`rmp test property` reads the public headers with clang -- the
    resilience list of tests/campaign_test.py -- and they include
    rmp/generated/config.h, which only a configure writes. Run alone on a
    fresh checkout, the stage failed on its first step until the configure
    came first."""

    def test_the_configure_comes_before_the_campaign_gates(self):
        steps = next(s for s in rmp.STAGES if s.name == "property").steps
        configure = [i for i, step in enumerate(steps) if step[0] == "configure"]
        campaign = [i for i, step in enumerate(steps)
                    if step[0] == "run" and "campaign_test.py" in step[1]]
        self.assertTrue(configure and campaign, steps)
        self.assertLess(configure[0], campaign[0], steps)


class CiModeTest(unittest.TestCase):
    """One ci.yml for the framework and for every game: what a game does not
    have is skipped by the mode, and nothing a game's CI runs is missing from
    the game."""

    # Named by an ungated step and absent from a game, on purpose: each is
    # only ever probed for, and the reason says what happens without it.
    OPTIONAL = {
        "tests/fixtures/render_hash.txt":
            "the framework's golden frame: compared only where it exists",
    }

    PATH_RE = re.compile(r"(?<![\w.$/-])((?:tools|tests|cmake|examples|\.github/scripts)"
                         r"[/\\][\w./\\-]*\w)")

    CONFIG_SH = REPO / "tools" / "ci" / "config.sh"

    def config_step(self):
        """The config job's step: tools/ci/config.sh, handed the run's facts
        through its environment -- each named here, or the script would read
        an empty one and quietly take the branch for "not asked"."""
        config = load_workflow(self, "ci.yml")["jobs"]["config"]
        step = next(s for s in config["steps"] if s.get("id") == "o")
        self.assertEqual(step["run"].strip(), "./rmp ci config")
        self.assertEqual(step["env"]["RMP_CI_REF_TYPE"], "${{ github.ref_type }}")
        self.assertEqual(step["env"]["RMP_CI_FULL"], "${{ inputs.full }}")
        self.assertEqual(step["env"]["RMP_CI_ONLY"], "${{ inputs.targets }}")
        self.assertEqual(step["env"]["RMP_CI_IMAGE"], "${{ inputs.image_digest }}")
        self.assertEqual(config["outputs"]["framework"], "${{ steps.o.outputs.framework }}")
        return step

    def mode_block(self):
        self.config_step()
        script = self.CONFIG_SH.read_text()
        self.assertIn("set -euo pipefail", script)
        m = re.search(r"(?ms)^MODE=\$\(python3 tools/rmp\.py --mode\)\n.*?^esac\n", script)
        self.assertIsNotNone(m, "tools/ci/config.sh does not read tools/rmp.py --mode")
        return m.group(0)

    def run_mode(self, said: str, code: int = 0):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python3"
            stub.write_text(f"#!/bin/sh\nprintf '%s\\n' '{said}'\nexit {code}\n")
            stub.chmod(0o755)
            out = Path(tmp) / "out"
            out.write_text("")
            lib = REPO / "tools" / "ci" / "lib.sh"
            got = subprocess.run(["bash", "-c", f"set -euo pipefail\n. '{lib}'\n" +
                                  self.mode_block()],
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}",
                                          GITHUB_ACTIONS="true", GITHUB_OUTPUT=str(out),
                                          RMP_CI_DIR=str(Path(tmp) / "ci")))
            return got.returncode, out.read_text()

    def test_the_mode_is_one_of_two_words_or_the_run_stops(self):
        self.assertEqual(self.run_mode("framework"), (0, "framework=true\n"))
        self.assertEqual(self.run_mode("game"), (0, "framework=false\n"))
        for said, code in (("", 0), ("Framework", 0), ("game framework", 0),
                           ("framework", 1), ("game", 2)):
            with self.subTest(said=said, code=code):
                status, out = self.run_mode(said, code)
                self.assertNotEqual(status, 0)
                self.assertEqual(out, "")

    def run_tag_gate(self, ref_type, mode):
        """The config job's tag check, run with a python3 that refuses
        --strict-release the way configure.py does on a placeholder id."""
        self.config_step()
        lines = self.CONFIG_SH.read_text().splitlines()
        at = [i for i, line in enumerate(lines) if "--strict-release" in line]
        self.assertEqual(len(at), 1, "tools/ci/config.sh does not check a tag's ids")
        self.assertEqual(lines[at[0]].strip(), "python3 tools/configure.py --check --strict-release")
        start = max(i for i in range(at[0]) if lines[i].lstrip().startswith("if "))
        end = next(i for i in range(at[0], len(lines)) if lines[i].strip() == "fi")
        block = "\n".join(lines[start:end + 1])
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python3"
            stub.write_text('#!/bin/sh\necho "$*" >> "$(dirname "$0")/calls"\n'
                            'case "$*" in *--strict-release*) exit 1 ;; esac\n')
            stub.chmod(0o755)
            got = subprocess.run(["bash", "-c", "set -euo pipefail\n" + block],
                                 env=dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}",
                                          MODE=mode, RMP_CI_REF_TYPE=ref_type),
                                 capture_output=True, text=True)
            calls = (Path(tmp) / "calls").read_text() if (Path(tmp) / "calls").exists() else ""
        return got.returncode, calls

    def test_a_games_tag_refuses_placeholder_ids(self):
        """The README says a tag build refuses com.example.* ids. Only
        `rmp deploy` did; a tag pushed by hand went through."""
        self.assertEqual(self.run_tag_gate("tag", "game"),
                         (1, "tools/configure.py --check --strict-release\n"))
        self.assertEqual(self.run_tag_gate("tag", "framework"), (0, ""))
        self.assertEqual(self.run_tag_gate("branch", "game"), (0, ""))
        readme = " ".join((REPO / "README.md").read_text().split())
        self.assertIn("the build is refused while your application id is still `com.example.*`",
                      readme)

    def test_the_framework_jobs_are_gated_and_release_tells_skipped_apart(self):
        jobs = load_workflow(self, "ci.yml")["jobs"]
        release = " ".join(jobs["release"]["if"].split())
        # Every job of the framework's own, read off the file: a new one that
        # the release does not wait for is a check a tag can skip.
        own = sorted(name for name, job in jobs.items() if gated(job.get("if")))
        self.assertEqual(own, ["coverage", "deep", "docs", "e2e", "examples", "rmp_new",
                               "tidy"])
        for name in own:
            with self.subTest(job=name):
                self.assertTrue(gated(jobs[name].get("if")))
                self.assertIn(name, jobs["release"]["needs"])
                self.assertIn(f"(needs.{name}.result == 'success' || "
                              f"(needs.config.outputs.framework == 'false' && "
                              f"needs.{name}.result == 'skipped'))", release)
        self.assertIn("needs.lint.result == 'success'", release)

    def test_windows_is_told_which_it_is(self):
        windows = load_workflow(self, "_windows.yml")
        on = windows.get("on", windows.get(True))   # YAML 1.1 reads `on` as True
        spec = on["workflow_call"]["inputs"]["framework"]
        self.assertEqual((spec["type"], spec["required"], "default" in spec),
                         ("boolean", True, False))
        ci = load_workflow(self, "ci.yml")["jobs"]["windows"]["with"]["framework"]
        self.assertEqual(ci, "${{ needs.config.outputs.framework == 'true' }}")
        canary = load_workflow(self, "canary.yml")["jobs"]["windows"]["with"]["framework"]
        self.assertIs(canary, True)

    def offences(self, tracked, replaced=None):
        """What a game's CI would reach for and not find. `replaced` stands a
        text in for a workflow file, for the test that sees this go red."""
        yaml = require_yaml(self)
        found = []
        for wf in sorted(WORKFLOWS.glob("*.yml")):
            rel = wf.relative_to(REPO).as_posix()
            if rmp.classify(rel)[0] != "include":
                continue
            data = yaml.safe_load((replaced or {}).get(wf.name) or wf.read_text())
            for job_name, job in (data.get("jobs") or {}).items():
                if gated(job.get("if")):
                    continue
                uses = str(job.get("uses", ""))
                if uses.startswith("./") and rmp.classify(uses[2:])[0] != "include":
                    found.append(f"{rel}: job {job_name} calls {uses}")
                for step in job.get("steps") or []:
                    if gated(step.get("if")):
                        continue
                    code = code_lines(str(step.get("run", "")))
                    code += " " + " ".join(str(v) for v in (step.get("with") or {}).values())
                    code += "\n" + ci_scripts_code(code, replaced, game=True)
                    where = f"{rel}: {job_name} / {step.get('name', step.get('uses'))}"
                    # `rmp ci JOB` is tools/ci/JOB.sh, and a game without it
                    # is told there is no such job.
                    for job in dict.fromkeys(re.findall(r"\brmp(?:\.ps1|\.cmd)? ci ([a-z0-9_]+)",
                                                        code)):
                        script = ci_script_rel(job) or f"tools/ci/{job}.sh"
                        if rmp.classify(script) and rmp.classify(script)[0] != "include":
                            found.append(f"{where} runs {script}, which a game does not get")
                    if re.search(r"(?<![\w/.-])examples(?![\w/-])", code):
                        found.append(f"{where} uses examples/")
                    for path in self.PATH_RE.findall(code):
                        path = path.replace("\\", "/").rstrip("/")
                        if path in self.OPTIONAL:
                            if f"-f {path}" not in code:
                                found.append(f"{where} reads {path} without asking if it is there")
                            continue
                        under = [t for t in tracked if t == path or t.startswith(path + "/")]
                        if not under:
                            continue    # generated, or build output
                        if not any(rmp.classify(t)[0] in ("include", "rename") for t in under):
                            found.append(f"{where} uses {path}, which a game does not get")
        return found

    def test_a_game_gets_every_file_its_ci_uses(self):
        tracked = [p for _, _, p in rmp.tracked(REPO)]
        self.assertEqual(self.offences(tracked), [])

    def test_the_check_sees_each_kind_of_mistake(self):
        """Seen red: the same check with one gate or guard taken away."""
        tracked = [p for _, _, p in rmp.tracked(REPO)]
        # (file, before, after, what is said, how many jobs say it: a
        # script's mistake is in every job that runs it).
        cases = [
            ("tools/ci/lint.sh", '"framework seam"', '"all seam"',
             "ci.yml: lint / rmp ci lint uses tools/seam_check.sh, "
             "which a game does not get", 1),
            ("ci.yml", "  rmp_new:\n    needs: config\n"
                       "    if: needs.config.outputs.framework == 'true'\n",
             "  rmp_new:\n    needs: config\n",
             "ci.yml: rmp_new / rmp ci rmp_new runs tools/ci/rmp_new.sh, "
             "which a game does not get", 1),
            ("tools/ci/windows_native.ps1",
             '    if (-not (is_framework)) { Write-Host "  skip: a game has no examples/"; return }\n',
             "",
             "_windows.yml: x64 / rmp ci windows_native x64 uses examples/", 1),
            ("tools/ci/apple.sh", "  is_framework || return 0\n", "",
             "_apple.yml: macos / rmp ci apple macos uses tools/install.sh, "
             "which a game does not get", 1),
            ("tools/ci/alpine.sh", "if [ -f tests/fixtures/render_hash.txt ]; then",
             "if true; then",
             "reads tests/fixtures/render_hash.txt without asking if it is there", 9),
        ]
        for name, before, after, says, jobs in cases:
            with self.subTest(file=name, says=says):
                path = (REPO / name) if "/" in name else (WORKFLOWS / name)
                original = path.read_text()
                self.assertEqual(original.count(before), 1)
                found = self.offences(tracked, {name: original.replace(before, after)})
                self.assertEqual(len([f for f in found if says in f]), jobs, found)


class MachineReadableTest(unittest.TestCase):
    """What the docs site reads from rmp: every command and stage as JSON, and
    the list of what a new game gets."""

    def test_help_json_is_every_command_and_stage(self):
        code, out, _ = call(["help", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual([c["name"] for c in data["commands"]], list(rmp.COMMANDS))
        self.assertEqual([s["name"] for s in data["stages"]], [s.name for s in rmp.STAGES])
        for c in data["commands"]:
            with self.subTest(command=c["name"]):
                self.assertTrue(c["examples"])
                self.assertEqual(c["framework_only"], rmp.COMMANDS[c["name"]].framework_only)

    def test_new_list_is_the_manifest(self):
        code, out, _ = call(["new", "--list"])
        self.assertEqual(code, 0)
        listed = out.split()
        self.assertEqual(listed, rmp.new_game_paths(rmp.tracked(REPO)))
        self.assertIn("README.md", listed)
        self.assertIn("thirdparty/rmp/LICENSE", listed)
        self.assertNotIn("LICENSE", listed)
        self.assertNotIn("tests/configure_test.py", listed)

    def test_new_list_refuses_a_file_nobody_classified(self):
        """Found by tests/rmp_property_test.py: `rmp new --list` with a tracked
        file the manifest does not classify -- the moment a framework
        developer adds one, and asks what a game would get -- was a TypeError.
        It refuses as `rmp new` does, naming the file."""
        listed = [("100644", "0" * 40, "CMakeLists.txt"), ("100644", "0" * 40, "notes.txt")]
        with unittest.mock.patch.object(rmp, "tracked", lambda framework: listed):
            code, out, err = call(["new", "--list"])
        self.assertEqual(code, rmp.FAILED, out + err)
        self.assertIn("notes.txt is not in rmp new's manifest. This is a bug in the framework.",
                      out)
        self.assertNotIn("CMakeLists.txt\n", out)

    def test_a_closed_pipe_is_not_a_traceback(self):
        got = subprocess.run(f"{sys.executable} {RMP_PY} new --list | head -1", shell=True,
                             cwd=REPO, capture_output=True, text=True)
        self.assertEqual(got.stderr, "")
        self.assertEqual(len(got.stdout.splitlines()), 1)


class DocsTest(unittest.TestCase):
    """What the files say about the command is true. `just` is gone, and
    every `rmp ...` a document, a comment or a workflow shows is a command
    that exists, with an argument it takes: a stage for `rmp test`, an example
    for `rmp example`. A help page that names a command it does not have is
    the kind of lie nobody finds until they type it."""

    # The two words that may still be written down: this file names them to
    # forbid them.
    JUST = re.compile(r"\bjust (run|test|dev|rel|fmt|lint|example|push|deploy|clean|pack|"
                      r"unpack|web|android)\b|\bJustfile\b")

    def texts(self):
        for path in rmp_tracked_files():
            # thirdparty/ is other people's text -- except the notes there that
            # are ours: FROZEN_VERSIONS.md and the PATCHES.md files. Skipping
            # the whole folder is how `just fmt check` survived in one of them.
            ours = path == "thirdparty/FROZEN_VERSIONS.md" or path.endswith("/PATCHES.md")
            if (path.startswith("thirdparty/") and not ours) or path == "tests/rmp_test.py":
                continue
            try:
                yield path, (REPO / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
                continue

    def test_no_just_is_left(self):
        found = [f"{path}:{text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}"
                 for path, text in self.texts() for m in self.JUST.finditer(text)]
        self.assertEqual(found, [])

    def shown(self, path, text):
        """(line, words) for every rmp command line the text shows."""
        out = []
        lines = text.splitlines()
        fenced = False
        for n, line in enumerate(lines, 1):
            if line.lstrip().startswith("```"):
                fenced = not fenced
                continue
            for m in re.finditer(r"`\.?/?rmp ([^`]+)`", line):
                out.append((n, m.group(1).split()))
            if path.endswith(".md") and fenced:
                m = re.match(r"\s*\.?/?rmp ((?:[^\s#]+ ?)+)", line)
                if m:
                    out.append((n, m.group(1).split()))
            # A command listing in a comment: `#   rmp fmt check    what CI runs`.
            m = re.match(r"\s*(?:#|//)\s+rmp ([a-z-]+(?: [^\s]+)?)\s{2,}\S", line)
            if m:
                out.append((n, m.group(1).split()))
            # And in a workflow's run: block, a line that runs it.
            m = re.match(r"\s*\.?/?rmp ([a-z-]+(?: [^\s;|&>]+)*)", line)
            if m and path.startswith(".github/workflows/"):
                out.append((n, m.group(1).split()))
        return out

    def problem(self, words, examples):
        # A bare `rmp deploy` in prose names the command; only what is given
        # to it can be wrong.
        words = [w.rstrip("\\") for w in words]
        command, rest = words[0], words[1:]
        if command not in rmp.COMMANDS:
            return f"there is no `rmp {command}`"
        usage = rmp.COMMANDS[command].usage.split()[1:]
        if not rest:
            return None
        arg = rest[0]
        if arg.startswith(("<", "[")) or arg.isupper() or not usage:
            return None if usage else f"`rmp {command}` takes no argument"
        slot = usage[0].strip("[]")
        if slot == "stage":
            ok = arg in {s.name for s in rmp.STAGES}
        elif slot == "name":
            ok = arg in examples or arg.removeprefix("examples/") in examples \
                or any(e.endswith("/" + arg) for e in examples)
        elif slot == "command":
            ok = arg in rmp.COMMANDS
        elif slot.isupper():
            ok = True
        else:
            ok = arg in slot.split("|")  # [release|windows]: either word
        return None if ok else f"`rmp {command}` does not take {arg!r}"

    def test_every_command_shown_exists(self):
        examples = set(rmp.examples(rmp.Ctx(REPO)))
        self.assertIn("games/01_pong", examples)
        checked, wrong = 0, []
        for path, text in self.texts():
            for n, words in self.shown(path, text):
                checked += 1
                why = self.problem(words, examples)
                if why:
                    wrong.append(f"{path}:{n}: rmp {' '.join(words)} -- {why}")
        self.assertEqual(wrong, [])
        self.assertGreater(checked, 60, "the scan found almost nothing; did it stop matching?")

    def test_the_check_sees_a_wrong_command(self):
        examples = {"games/01_pong"}
        for words in (["tset"], ["test", "unit-tests"], ["build", "relase"],
                      ["example", "02_pong"], ["help", "nope"], ["clean", "all"]):
            with self.subTest(words=words):
                self.assertIsNotNone(self.problem(words, examples))
        for words in (["test"], ["test", "smoke"], ["build", "release"], ["example", "01_pong"],
                      ["deploy", "1.2.0"], ["new", "my_game"], ["help", "deploy"]):
            with self.subTest(words=words):
                self.assertIsNone(self.problem(words, examples))
        text = "Run it: `rmp exampel 01_pong`.\n```bash\nrmp tset\n```\n#   rmp fmt chek    x\n"
        self.assertEqual([w for _, w in self.shown("x.md", text)],
                         [["exampel", "01_pong"], ["tset"], ["fmt", "chek"]])


def rmp_tracked_files():
    got = subprocess.run(["git", "-c", "safe.directory=*", "ls-files", "-z"], cwd=REPO,
                         capture_output=True, text=True, check=True)
    return [p for p in got.stdout.split("\0") if p]


class ClangdConfigTest(unittest.TestCase):
    """.clangd keeps clangd quiet in the framework's code and nowhere else: a
    game's own files are diagnosed, include/rmp/, src/rmp/ and what is
    vendored are not (Omar, 2026-11-21)."""

    TEXT = (REPO / ".clangd").read_text(encoding="utf-8")

    def quiet_patterns(self):
        """The PathMatch regexes of the fragment that suppresses everything."""
        for fragment in self.TEXT.split("\n---\n"):
            if re.search(r'^\s+Suppress:\s*"\*"', fragment, re.M):
                block = re.search(r"PathMatch:\n((?:\s+- .+\n)+)", fragment)
                self.assertIsNotNone(block, "the quiet fragment names no PathMatch")
                return [re.compile(line.strip()[2:]) for line in block.group(1).splitlines()]
        self.fail(".clangd has no fragment that suppresses every diagnostic")

    def quiet(self, path):
        return any(p.fullmatch(path) for p in self.quiet_patterns())

    def test_every_quiet_pattern_names_a_tracked_file(self):
        files = rmp_tracked_files()
        for pattern in self.quiet_patterns():
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(any(pattern.fullmatch(f) for f in files),
                                f"{pattern.pattern} matches nothing the repository tracks")

    def test_the_framework_is_quiet(self):
        for path in ("include/rmp/ui.h", "src/rmp/scene/collision.cpp", "src/rmp/internal.h",
                     "thirdparty/raylib/src/rcore.c", "raymob/app/src/main/cpp/main.c",
                     "tests/smoke_test.h"):
            with self.subTest(path=path):
                self.assertTrue(self.quiet(path))

    def test_the_games_code_is_diagnosed(self):
        # What `rmp new` gives a game to write in, and the framework's own
        # examples and tests, which nobody vendors.
        for path in ("src/main.cpp", "src/scenes/main_menu.cpp", "src/scenes/main_menu.h",
                     "src/objects/player.cpp", "include/player.h", "tests/game/game_test.cpp",
                     "examples/games/01_pong/src/main.cpp", "tests/collision_test.cpp",
                     "src/rmpx/x.cpp", "my_include/rmp/x.h"):
            with self.subTest(path=path):
                self.assertFalse(self.quiet(path))

    def test_the_quiet_fragment_indexes_nothing_and_tidies_nothing(self):
        fragment = next(f for f in self.TEXT.split("\n---\n") if "PathMatch" in f)
        for line in ('ClangTidy:\n    Remove: "*"', "Background: Skip",
                     "UnusedIncludes: None", "MissingIncludes: None"):
            with self.subTest(line=line):
                self.assertIn(line, fragment)

    def test_the_editor_tolerates_what_the_compiler_does_not_decide(self):
        # A Visual Studio STL newer than clangd, and -Werror: neither is an
        # error in the editor.
        self.assertIn("-D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH", self.TEXT)
        self.assertRegex(self.TEXT, r'Remove:\n(?:\s+(?:#.*|- .+)\n)*\s+- "-Werror"\n')

    def ignored_headers(self):
        """IgnoreHeader's regexes, as clangd uses them: a match at the end of
        the header's path, its slashes forward."""
        block = re.search(r"IgnoreHeader:\n((?:\s+- .+\n)+)", self.TEXT)
        self.assertIsNotNone(block, ".clangd tells the include cleaner to ignore no header")
        return [re.compile("(" + line.strip()[2:] + ")$") for line in block.group(1).splitlines()]

    def ignored(self, path):
        return any(p.search(path) for p in self.ignored_headers())

    def test_the_include_cleaner_is_quiet_about_the_framework(self):
        # Seen with clangd 18 and 22 on a game made by `rmp new`: a file that
        # includes rmp/object.h for DrawCircleV() alone was told "Included
        # header object.h is not used directly", and with MissingIncludes on,
        # "No header providing Vector2 is directly included" on every raylib
        # call -- and raylib.h is a header a game never includes.
        fragment = self.TEXT.split("\n---\n")[0]
        self.assertIn("IgnoreHeader:", fragment, "the game's files are the first fragment's")
        for path in ("/home/me/game/include/rmp/object.h", "C:/game/include/rmp/ui.h",
                     "/g/include/rmp/generated/config.h", "/g/thirdparty/raylib/src/raylib.h",
                     "/g/thirdparty/raylib/src/raymath.h", "/g/thirdparty/raylib-cpp/Vector2.hpp"):
            with self.subTest(path=path):
                self.assertTrue(self.ignored(path))

    def test_the_include_cleaner_still_reads_the_games_headers(self):
        for path in ("/home/me/game/include/player.h", "/g/src/scenes/main_menu.h",
                     "/g/src/objects/rmp/x.h", "/g/include/rmpx/x.h", "/usr/include/c++/13/vector",
                     "/g/tests/game/helpers.h", "/g/my_thirdparty/x.h"):
            with self.subTest(path=path):
                self.assertFalse(self.ignored(path))

    def test_every_ignored_header_pattern_names_a_tracked_header(self):
        headers = ["/x/" + f for f in rmp_tracked_files()
                   if f.endswith((".h", ".hpp")) and not f.startswith("tests/")]
        for pattern in self.ignored_headers():
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(any(pattern.search(h) for h in headers),
                                f"{pattern.pattern} matches no header the repository tracks")

    def test_the_games_tests_are_in_the_database_without_build_tests(self):
        """cmake/game_tests.cmake defines game_test in a tree configured
        without BUILD_TESTS, out of `all`: tests/game/*.cpp are in
        compile_commands.json from the first `rmp build`, so clangd reads them
        with doctest's include path ("'doctest.h' file not found" until the
        first `rmp test`, seen with clangd 18 and 22), and nothing builds them
        unless asked. Seen red with the target under `if(BUILD_TESTS ...)`."""
        if shutil.which("cmake") is None or shutil.which("ninja") is None:
            if IN_BUILD_IMAGE:
                self.fail("the build image has cmake and ninja; this cannot skip there")
            self.skipTest("cmake or ninja is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            for name, text in (("tests/game/menu_test.cpp", "int menu_test;\n"),
                               ("src/main.cpp", "int main() { return 0; }\n"),
                               ("src/scenes/menu.cpp", "int menu;\n"),
                               ("src/rmp/app/app.cpp", "int app;\n"),
                               ("thirdparty/doctest/doctest.h", "\n")):
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_text(text)
            shutil.copy(REPO / "cmake" / "game_tests.cmake", src / "game_tests.cmake")
            (src / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(probe CXX)\n"
                "option(BUILD_TESTS \"\" OFF)\nadd_library(rmp INTERFACE)\n"
                "function(rmp_apply_compile_flags t)\nendfunction()\n"
                "function(rmp_apply_warnings t)\nendfunction()\n"
                "include(game_tests.cmake)\n")
            for tests, in_all in (("OFF", False), ("ON", True)):
                with self.subTest(BUILD_TESTS=tests):
                    build = Path(tmp) / f"build-{tests}"
                    got = subprocess.run(["cmake", "-S", str(src), "-B", str(build), "-G", "Ninja",
                                          f"-DBUILD_TESTS={tests}",
                                          "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"],
                                         capture_output=True, text=True)
                    self.assertEqual(got.returncode, 0, got.stderr)
                    # No target at all, and CMake writes no database.
                    db = build / "compile_commands.json"
                    files = {Path(e["file"]).as_posix()
                             for e in (json.loads(db.read_text()) if db.is_file() else [])}
                    self.assertTrue(any(f.endswith("tests/game/menu_test.cpp") for f in files),
                                    sorted(files))
                    self.assertFalse(any(f.endswith("src/main.cpp") for f in files),
                                     "game_test compiled the game's main()")
                    # What building `all` runs, without running it (`-n` stops
                    # at the re-check of CONFIGURE_DEPENDS's globs).
                    plan = subprocess.run(["ninja", "-C", str(build), "-t", "commands", "all"],
                                          capture_output=True, text=True)
                    self.assertEqual(plan.returncode, 0, plan.stderr)
                    self.assertEqual("menu_test.cpp" in plan.stdout, in_all, plan.stdout)

    def test_no_script_rewrites_it(self):
        # The Android database and the scripts that pointed clangd at it are
        # gone: one .clangd, the desktop build's.
        for name in ("generate_android_commands.sh", "generate_android_commands.ps1",
                     "update_clangd.sh", "update_clangd.ps1"):
            with self.subTest(name=name):
                self.assertFalse((REPO / name).exists())


class LauncherTest(unittest.TestCase):
    """The three launchers find a Python 3.11+ and hand it every argument."""

    SH = REPO / "rmp"

    def test_they_are_ascii_and_the_sh_one_is_lf_and_executable(self):
        for name in ("rmp", "rmp.ps1", "rmp.cmd"):
            data = (REPO / name).read_bytes()
            with self.subTest(launcher=name):
                self.assertTrue(data.isascii())
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(self.SH.read_text().startswith("#!/bin/sh\n"))
        self.assertNotIn(b"\r", self.SH.read_bytes())
        # safe.directory: in a CI container the checkout belongs to another
        # user, and git then answers nothing at all -- which read as a launcher
        # with no eol rule.
        git = ["git", "-c", "safe.directory=*"]
        mode = subprocess.run([*git, "ls-files", "-s", "rmp"], cwd=REPO,
                              capture_output=True, text=True).stdout.split()[:1]
        if mode:   # tracked
            self.assertEqual(mode[0], "100755")
        eol = subprocess.run([*git, "check-attr", "eol", "--", "rmp"], cwd=REPO,
                             capture_output=True, text=True)
        self.assertEqual(eol.returncode, 0, eol.stderr)
        self.assertIn("eol: lf", eol.stdout)

    def shells(self):
        found = [s for s in ("sh", "bash", "dash", "zsh", "ksh", "mksh") if shutil.which(s)]
        if IN_BUILD_IMAGE:
            self.assertIn("dash", found, "the build image has no dash")
        return found

    def test_every_shell_parses_it(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                got = subprocess.run([shell, "-n", str(self.SH)], capture_output=True, text=True)
                self.assertEqual(got.returncode, 0, got.stderr)

    def test_shellcheck_reads_it_as_posix_sh(self):
        if shutil.which("shellcheck") is None:
            if IN_BUILD_IMAGE:
                self.fail("shellcheck is missing inside the build image")
            self.skipTest("shellcheck not installed")
        got = subprocess.run(["shellcheck", "-s", "sh", str(self.SH)], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout)

    def test_every_shell_runs_help_from_anywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            want = subprocess.run([sys.executable, str(RMP_PY), "help"], cwd=tmp,
                                  capture_output=True, text=True).stdout
            self.assertTrue(want.startswith("usage: rmp"))
            for shell in self.shells():
                with self.subTest(shell=shell):
                    got = subprocess.run([shell, str(self.SH), "help"], cwd=tmp,
                                         capture_output=True, text=True)
                    self.assertEqual(got.stdout, want, got.stderr)

    def test_through_a_symlink_and_a_symlink_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "rmp"
            link.symlink_to(self.SH)
            got = subprocess.run([str(link), "--mode"], cwd=REPO, capture_output=True, text=True)
            self.assertEqual(got.stdout, "framework\n")
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            a.symlink_to(b)
            b.symlink_to(a)
            got = subprocess.run(["sh", str(a), "help"], cwd=tmp, capture_output=True,
                                 text=True, timeout=20)
            self.assertNotEqual(got.returncode, 0)

    def fake_bin(self, tmp, python3_works):
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "python3"
        if python3_works:
            stub.symlink_to(sys.executable)
        else:
            stub.write_text("#!/bin/sh\necho WRONG\nexit 1\n")
            stub.chmod(0o755)
        return bin_dir

    def test_a_python3_that_is_too_old_is_passed_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = self.fake_bin(tmp, python3_works=False)
            (bin_dir / "python3.12").symlink_to(sys.executable)
            got = subprocess.run(["/bin/sh", str(self.SH), "--mode"], cwd=REPO,
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PATH=str(bin_dir)))
            self.assertEqual(got.stdout, "framework\n", got.stderr)

    def test_no_python_is_127_and_one_clear_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = self.fake_bin(tmp, python3_works=False)
            got = subprocess.run(["/bin/sh", str(self.SH), "help"], cwd=REPO,
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PATH=str(bin_dir)))
            self.assertEqual(got.returncode, 127)
            self.assertEqual(got.stdout, "")
            self.assertIn("needs Python 3.11 or newer", got.stderr)

    def test_arguments_arrive_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = fake_project(Path(tmp) / "p")
            shutil.copy(self.SH, proj / "rmp")
            (proj / "tools" / "rmp.py").write_text(
                "import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
            got = subprocess.run(["sh", str(proj / "rmp"), "a b", "", "*", "$HOME"],
                                 cwd=tmp, capture_output=True, text=True)
            self.assertEqual(json.loads(got.stdout), ["a b", "", "*", "$HOME"])

    def test_the_names_agree_with_cmake(self):
        sh_names = re.search(r"for py in ([^;]+);", self.SH.read_text()).group(1).split()
        cmake = (REPO / "cmake" / "find_python.cmake").read_text()
        cmake_names = re.search(r"foreach\(_tpl_name ([^)]+)\)", cmake).group(1).split()
        self.assertEqual(sh_names, [n for n in cmake_names if n != "py"])
        ps1 = re.findall(r"'([^']+)'", re.search(r"foreach \(\$candidate in ([^)]+)\)",
                                                   (REPO / "rmp.ps1").read_text()).group(1))
        cmd = re.findall(r'"([^"]+)"', re.search(r"for %%P in \(([^)]+)\)",
                                                   (REPO / "rmp.cmd").read_text()).group(1))
        self.assertEqual(ps1, cmd)

    def test_pwsh_parses_and_runs_it_when_there(self):
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("pwsh not installed; the Windows job runs it for real")
        got = subprocess.run([pwsh, "-NoProfile", "-File", str(REPO / "rmp.ps1"), "help"],
                             cwd=REPO, capture_output=True, text=True)
        self.assertTrue(got.stdout.startswith("usage: rmp"), got.stderr)


class WindowsCheckoutTest(unittest.TestCase):
    """On Windows a checkout has CRLF endings -- .gitattributes says
    `eol=native` for everything but the shell scripts -- and `rmp test config`
    has to say there what it says here. versions_check.sh read a CRLF
    FROZEN_VERSIONS.md as having no versions block at all."""

    # What versions_check.sh reads. Running the LF copy must print what the
    # real tree prints, which is what says this list is complete.
    READS = ("thirdparty/FROZEN_VERSIONS.md", "raymob/app/build.gradle",
             "raymob/build.gradle", "raymob/gradle/wrapper/gradle-wrapper.properties",
             "raymob/generated.properties", rmp.TOML, "tools/configure.py",
             "tools/license_db.py", rmp.FRAMEWORK_MARKER)

    def copy(self, root: Path, crlf: bool) -> Path:
        script = root / "tools" / "versions_check.sh"
        script.parent.mkdir(parents=True)
        shutil.copy(REPO / "tools" / "versions_check.sh", script)   # *.sh stays LF
        files = [Path(p) for p in self.READS if (REPO / p).is_file()]
        files += [p.relative_to(REPO) for p in (REPO / ".github" / "workflows").glob("*.yml")]
        for rel in files:
            data = (REPO / rel).read_bytes()
            if crlf:
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)
        return script

    def run_check(self, script: Path):
        got = subprocess.run([rmp.find_bash(), str(script)], capture_output=True, text=True)
        return got.returncode, got.stdout

    def test_a_crlf_checkout_says_what_an_lf_one_says(self):
        real = self.run_check(REPO / "tools" / "versions_check.sh")
        with tempfile.TemporaryDirectory() as lf, tempfile.TemporaryDirectory() as crlf:
            self.assertEqual(self.run_check(self.copy(Path(lf), crlf=False)), real,
                             "the LF copy is missing a file versions_check.sh reads")
            self.assertEqual(self.run_check(self.copy(Path(crlf), crlf=True)), real)


class ManifestTest(unittest.TestCase):
    """Every file the framework tracks is in rmp new's manifest, one way or
    the other -- so a new file forces the question of whether games get it --
    and no pattern in it is dead."""

    def entries(self):
        return rmp.tracked(REPO)

    def test_every_tracked_path_is_classified(self):
        unclassified = [p for _, _, p in self.entries() if rmp.classify(p) is None]
        self.assertEqual(unclassified, [])

    def test_every_test_target_a_game_lacks_is_guarded(self):
        """CMakePresets.json goes into every game, and its `lint` preset turns
        on BUILD_TESTS, BUILD_UI_TESTS and RMP_BUILD_EXAMPLES. In a game made
        with rmp new -- tests/ holds smoke_test.h and nothing else -- that
        configure stopped at "No SOURCES given to target" for unit_test,
        ui_layout_test and input_play. Every executable built from a file a
        game does not get is defined only when that file is there."""
        lines = (REPO / "CMakeLists.txt").read_text().splitlines()
        stack = []
        found = 0
        for line in lines:
            code = line.split("#", 1)[0].strip()
            if re.match(r"if\s*\(", code):
                stack.append(code)
            elif re.match(r"endif\s*\(", code) and stack:
                stack.pop()
            match = re.match(r"add_executable\((\w+)", code)
            if not match:
                continue
            target = match.group(1)
            if target not in ("unit_test", "ui_layout_test", "input_play", "platformer_play"):
                continue
            found += 1
            with self.subTest(target=target):
                self.assertTrue(any("EXISTS" in cond or "UNIT_TEST_SOURCES" in cond
                                    for cond in stack),
                                f"{target} is not guarded by the file it is built from")
        self.assertEqual(found, 4)

    def test_every_tool_and_workflow_speaks_english(self):
        """Talk to Omar in Spanish; code, comments and messages are English --
        and a game's author reads these. `rmp`, render_check.sh and the
        workflows a game runs printed the Spanish for "FAIL:", and once those
        spoke English the framework's own gates and workflows still did:
        header_check.sh, lint.sh, examples_build.sh, web-backends.yml and nine
        more. Every tool and workflow is read, a game's and the framework's
        alike, and the tests that run them -- a test expecting the old word
        keeps it alive. The word is spelt in two halves here, so that this
        test is not the one place left that says it."""
        old = "FAL" + "LA"
        scanned = game = 0
        for _, _, path in self.entries():
            if not path.startswith(("tools/", ".github/", "tests/")) and \
                    path not in ("rmp", "rmp.ps1", "rmp.cmd"):
                continue
            if path.startswith("tests/fixtures/"):
                continue
            scanned += 1
            if rmp.classify(path)[0] in ("include", "rename"):
                game += 1
            text = (REPO / path).read_text(errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if re.search(rf"\b{old}\b", line):
                    with self.subTest(at=f"{path}:{lineno}"):
                        self.fail(f"{path}:{lineno} says {old}: {line.strip()}")
        self.assertGreater(game, 15)
        self.assertGreater(scanned, game + 40)

    def test_every_pattern_matches_something(self):
        used = {rmp.classify(p)[1] for _, _, p in self.entries()}
        every = set(rmp.INCLUDE) | set(rmp.RENAME) | set(rmp.GITLINKS) | set(rmp.FRAMEWORK_ONLY)
        self.assertEqual(sorted(every - used), [])

    def test_every_gitlink_is_listed(self):
        links = [p for m, _, p in self.entries() if m == "160000"]
        self.assertEqual(sorted(links), sorted(rmp.GITLINKS))

    def test_the_framework_marker_never_reaches_a_game(self):
        self.assertEqual(rmp.classify(rmp.FRAMEWORK_MARKER)[0], "framework")

    def test_every_framework_only_entry_says_why(self):
        for pattern, reason in rmp.FRAMEWORK_ONLY.items():
            with self.subTest(pattern=pattern):
                self.assertGreater(len(reason), 10)

    def test_no_symlink_is_copied(self):
        for mode, _, path in self.entries():
            if rmp.classify(path)[0] in ("include", "rename"):
                with self.subTest(path=path):
                    self.assertNotEqual(mode, "120000")


class NewTest(unittest.TestCase):
    """rmp new, end to end: the tree it writes, and the game's own checks."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("git not installed")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.parent = Path(cls._tmp.name)
        cls.got = subprocess.run([sys.executable, str(RMP_PY), "new", "space-rocks"],
                                 cwd=cls.parent, capture_output=True, text=True)
        cls.game = cls.parent / "space-rocks"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def git(self, *argv):
        return subprocess.run(["git", "-c", "safe.directory=*", *argv], cwd=self.game,
                              capture_output=True, text=True).stdout

    def test_it_succeeds_and_says_what_next(self):
        self.assertEqual(self.got.returncode, 0, self.got.stdout + self.got.stderr)
        for line in ("created space-rocks/", "com.example.space_rocks", "com.example.space-rocks",
                     "rmp run", "git submodule update --init", "a Google Play id is"):
            self.assertIn(line, self.got.stdout)

    def test_the_tree_is_the_manifest_and_nothing_else(self):
        entries = rmp.tracked(REPO)
        want = {rmp.RENAME.get(p, p) for _, _, p in entries
                if rmp.classify(p)[0] in ("include", "rename")}
        want |= {"README.md", "thirdparty/raylib-ios"}
        have = set(self.git("ls-files").split())
        self.assertEqual(have, want)

    def test_a_game_does_not_keep_the_frameworks_clang_pin(self):
        """A Windows runner ships clang-format 20, and the game's rmp test
        config failed on it. The pin is the framework's; in a game it is a skip,
        and in the framework it is still a DRIFT -- both seen here."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            for tool in ("clang-format", "clang-tidy"):
                stub = bin_dir / tool
                stub.write_text("#!/bin/sh\necho 'Ubuntu clang-format version 20.1.8'\n")
                stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
            game = subprocess.run(["bash", "tools/versions_check.sh"], cwd=self.game,
                                  capture_output=True, text=True, env=env)
            self.assertIn("a game formats with the clang-format it has", game.stdout)
            self.assertNotIn("DRIFT clang", game.stdout)
            framework = subprocess.run(["bash", "tools/versions_check.sh"], cwd=REPO,
                                       capture_output=True, text=True, env=env)
            self.assertIn("DRIFT clang-format", framework.stdout)
            self.assertNotEqual(framework.returncode, 0)

    def test_new_list_said_so_beforehand(self):
        listed = subprocess.run([sys.executable, str(RMP_PY), "new", "--list"], cwd=REPO,
                                capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(listed), sorted(self.git("ls-files").split()))

    def test_none_of_the_framework_comes_along(self):
        have = self.git("ls-files")
        for forbidden in ("CLAUDE.md", ".claude/", "examples/", "TECHNICAL.md", ".clang-tidy",
                          "tests/configure_test.py", "tests/rmp_test.py", "tests/unit_test.cpp",
                          "tests/fixtures", "canary.yml",
                          "tools/naming_check.sh",
                          # The deep test campaign is the framework's alone.
                          "tests/deep.cmake", "tests/fuzz/", "tests/property/",
                          "tests/mutation/", "tests/campaign_test.py",
                          "tests/hypothesis_profiles.py", "_property_test.py",
                          "thirdparty/rapidcheck", "deep.yml", "tools/fuzz.sh",
                          "tools/mutation.sh", "tools/mutation_report.py",
                          "tools/finding.py"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, have)
        self.assertFalse((self.game / "LICENSE").exists(), "a root LICENSE makes GitHub call it MIT")
        self.assertTrue((self.game / "tests" / "smoke_test.h").is_file())
        # Of tests/, the CI hook and the game's own tests, and nothing else.
        self.assertEqual(sorted(p for p in have.split() if p.startswith("tests/")),
                         ["tests/game/main_menu_test.cpp", "tests/smoke_test.h"])

    def test_it_brings_its_own_tests_and_what_builds_them(self):
        """tests/game/ is the game's: doctest comes with it, and the CMake
        that builds it into game_test."""
        have = self.git("ls-files").split()
        for needed in ("tests/game/main_menu_test.cpp", "thirdparty/doctest/doctest.h",
                       "thirdparty/doctest/LICENSE", "cmake/game_tests.cmake"):
            with self.subTest(needed=needed):
                self.assertIn(needed, have)
        self.assertIn('include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/game_tests.cmake")',
                      (self.game / "CMakeLists.txt").read_text())
        got = subprocess.run([sys.executable, "tools/rmp.py", "help", "test"], cwd=self.game,
                             capture_output=True, text=True,
                             env=dict(os.environ, RMP_NO_DELEGATE="1"))
        self.assertRegex(got.stdout, r"(?m)^  unit +your tests in tests/game/")

    def test_untransformed_files_are_byte_for_byte_the_frameworks(self):
        # The .toml and the two licence records: rmp new writes them, the
        # records without the FRAMEWORK_ONLY components (StripComponentsTest).
        changed = {rmp.TOML, "THIRD_PARTY_LICENSES.md", "thirdparty/FROZEN_VERSIONS.md"}
        for _, _, path in rmp.tracked(REPO):
            kind = rmp.classify(path)[0]
            if kind not in ("include", "rename") or path in changed:
                continue
            dest = self.game / rmp.RENAME.get(path, path)
            with self.subTest(path=path):
                self.assertEqual(dest.read_bytes(), (REPO / path).read_bytes())

    def test_the_toml_is_this_game_and_otherwise_the_frameworks(self):
        import tomllib
        mine = tomllib.loads((self.game / rmp.TOML).read_text())
        base = tomllib.loads((REPO / rmp.TOML).read_text())
        self.assertEqual(mine["project"]["name"], "space-rocks")
        self.assertEqual(mine["window"]["title"], "space-rocks")
        self.assertEqual(mine["android"]["application_id"], "com.example.space_rocks")
        self.assertEqual(mine["ios"]["bundle_id"], "com.example.space-rocks")
        self.assertNotEqual(mine["resources"]["rres_password"], base["resources"]["rres_password"])
        # Ads are opt-in: the framework keeps them on so its Android job builds
        # the ads path, and a game starts without the SDK, AD_ID and INTERNET.
        self.assertIs(base["android"]["admob"]["enabled"], True)
        self.assertIs(mine["android"]["admob"]["enabled"], False)
        # ES 2.0 for a game; the framework compiles the ES 3.0 path in its CI.
        self.assertEqual(base["android"]["gl_version"], "ES30")
        self.assertEqual(mine["android"]["gl_version"], "ES20")
        # Sanitizers are the framework's always and a game's when it asks.
        self.assertEqual(base["dev"]["sanitize"], ["address", "undefined"])
        self.assertEqual(mine["dev"]["sanitize"], [])
        # tcc for a game's Debug C where it can work; the framework keeps its own.
        self.assertEqual(base["dev"]["c_compiler"], "same")
        self.assertEqual(mine["dev"]["c_compiler"], "auto")
        # RISE needs its GitHub App on the repository; a game starts on the
        # cross build, the framework on RISE (Omar, 2026-11-14).
        self.assertEqual(base["ci"]["riscv64"], "rise")
        self.assertEqual(mine["ci"]["riscv64"], "cross")
        # Omar, 2026-10-10: a new game letterboxes, like the framework.
        self.assertEqual(base["window"]["stretch"], "letterbox")
        self.assertEqual(mine["window"]["stretch"], "letterbox")
        for table in ("project", "window", "android", "ios", "resources", "dev", "ci"):
            mine[table] = dict(mine[table])
        mine["android"]["admob"] = dict(mine["android"]["admob"], enabled=True)
        mine["android"]["gl_version"] = base["android"]["gl_version"]
        mine["dev"]["sanitize"] = base["dev"]["sanitize"]
        mine["dev"]["c_compiler"] = base["dev"]["c_compiler"]
        mine["ci"]["riscv64"] = base["ci"]["riscv64"]
        for key in ("name",):
            mine["project"][key] = base["project"][key]
        mine["window"]["title"] = base["window"]["title"]
        mine["android"]["application_id"] = base["android"]["application_id"]
        mine["ios"]["bundle_id"] = base["ios"]["bundle_id"]
        mine["resources"]["rres_password"] = base["resources"]["rres_password"]
        self.assertEqual(mine, base)
        self.assertEqual(len((self.game / rmp.TOML).read_text().splitlines()),
                         len((REPO / rmp.TOML).read_text().splitlines()))

    def test_the_readme_describes_the_game_it_is_in(self):
        """It said "Your game is src/main.cpp", and src/main.cpp is one line
        naming the first scene: the game is in src/scenes/. Every path it names
        is in the game, and every part of the game a person edits is named."""
        readme = (self.game / "README.md").read_text()
        self.assertNotIn("Your game is `src/main.cpp`", readme)
        named = set(re.findall(r"`([^`\s]+/?)`", readme))
        for path in sorted(named):
            if "/" in path or path.endswith((".toml", ".png", ".cpp")):
                with self.subTest(named=path):
                    self.assertTrue((self.game / path).exists(), f"{path} is not in the game")
        for part in ("src/main.cpp", "src/scenes/", "resources/", "branding/icon.png",
                     "include/", rmp.TOML, "src/rmp/", "include/rmp/"):
            with self.subTest(part=part):
                self.assertIn(f"`{part}`", readme)
        self.assertIn("RMP_GAME", readme)

    def test_the_games_own_checks_pass(self):
        for check in (["tools/configure.py", "--check"], ["tools/license_db.py", "--check"]):
            got = subprocess.run([sys.executable, *check], cwd=self.game, capture_output=True,
                                 text=True)
            with self.subTest(check=check):
                self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_a_tag_build_refuses_its_placeholder_ids(self):
        got = subprocess.run([sys.executable, "tools/configure.py", "--print-config",
                              "--strict-release"], cwd=self.game, capture_output=True, text=True,
                             env=dict(os.environ, GITHUB_REF_TYPE="tag", GITHUB_REF_NAME="v1.0.0"))
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("placeholder identifiers", got.stdout + got.stderr)

    def test_rapidcheck_leaves_no_trace(self):
        """thirdparty/ goes to a game whole, so rapidcheck is taken out by
        FRAMEWORK_ONLY -- and with it its row, its paragraph and its pin, or
        the game's own license_db.py --check fails on a row with no files."""
        self.assertFalse((self.game / "thirdparty" / "rapidcheck").exists())
        self.assertTrue((REPO / "thirdparty" / "rapidcheck" / "include" / "rapidcheck.h").is_file())
        for rel in ("THIRD_PARTY_LICENSES.md", "thirdparty/FROZEN_VERSIONS.md"):
            with self.subTest(file=rel):
                self.assertIn("rapidcheck", (REPO / rel).read_text())
                self.assertNotIn("rapidcheck", (self.game / rel).read_text().lower())
        # The one line that brings the deep tests in is there, and is nothing.
        self.assertIn('include("${CMAKE_CURRENT_SOURCE_DIR}/tests/deep.cmake" OPTIONAL)',
                      (self.game / "CMakeLists.txt").read_text())
        self.assertFalse((self.game / "tests" / "deep.cmake").exists())

    def test_the_licences_credit_the_framework_and_keep_doctest_unshipped(self):
        """doctest is the game's now -- tests/game/ is built with it -- so its
        row and its pin stay, and it is linked into nothing that ships."""
        lic = (self.game / "THIRD_PARTY_LICENSES.md").read_text()
        self.assertRegex(lic, r"(?m)^rmp +thirdparty/rmp +MIT")
        self.assertTrue((self.game / "thirdparty" / "rmp" / "LICENSE").is_file())
        self.assertRegex(lic, r"(?m)^doctest +thirdparty/doctest +MIT +- +no +none +file$")
        self.assertIn("- **doctest**", lic)
        frozen = (self.game / "thirdparty" / "FROZEN_VERSIONS.md").read_text()
        self.assertRegex(frozen, r"(?m)^sha256_doctest +[0-9a-f]{64}$")

    def test_the_gitlink_and_the_exec_bits(self):
        pin = next(s for m, s, p in rmp.tracked(REPO) if p == "thirdparty/raylib-ios")
        self.assertIn(f"160000 {pin} 0\tthirdparty/raylib-ios",
                      self.git("ls-files", "-s", "thirdparty/raylib-ios"))
        self.assertTrue((self.game / "thirdparty" / "raylib-ios").is_dir())
        for path in ("rmp", "raymob/gradlew", "tools/render_check.sh"):
            with self.subTest(path=path):
                self.assertTrue(self.git("ls-files", "-s", path).startswith("100755"))
        status = self.git("status", "--porcelain")
        self.assertNotIn("?? ", status.replace("?? tools/__pycache__/", ""))
        self.assertNotIn(" D ", status)
        self.assertFalse((self.game / ".git" / "modules").exists())

    def test_it_is_a_game_and_its_rmp_knows(self):
        got = subprocess.run([sys.executable, "tools/rmp.py", "--mode"], cwd=self.game,
                             capture_output=True, text=True)
        self.assertEqual(got.stdout, "game\n")
        got = subprocess.run([sys.executable, "tools/rmp.py", "help"], cwd=self.game,
                             capture_output=True, text=True)
        self.assertNotIn("framework only", got.stdout)
        got = subprocess.run([sys.executable, "tools/rmp.py", "new", "x"], cwd=self.parent,
                             capture_output=True, text=True, env=dict(os.environ))
        got = subprocess.run([sys.executable, str(self.game / "tools" / "rmp.py"), "new", "y"],
                             cwd=self.parent, capture_output=True, text=True)
        self.assertEqual(got.returncode, 1)
        self.assertIn("belongs to the game", got.stdout)


class NewRefusesTest(unittest.TestCase):
    def new(self, cwd, *argv):
        return subprocess.run([sys.executable, str(RMP_PY), "new", *argv], cwd=cwd,
                              capture_output=True, text=True)

    def test_a_folder_that_is_not_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "full").mkdir()
            (Path(tmp) / "full" / ".hidden").write_text("x")
            got = self.new(tmp, "full")
            self.assertEqual(got.returncode, 1)
            self.assertIn("not empty", got.stdout)
            self.assertEqual(os.listdir(Path(tmp) / "full"), [".hidden"])

    def test_names_that_cannot_build(self):
        # "game\n": configure's NAME_RE ended in `$`, which matches before a
        # trailing newline, so the newline went into the executable's name.
        # It ends in \Z now. Seen red with `$` put back.
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("2048", "my game", "rmp", "con", "unit_test", "game\n"):
                with self.subTest(name=name):
                    got = self.new(tmp, name)
                    self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                    self.assertFalse((Path(tmp) / name).exists())

    def test_inside_the_framework(self):
        got = self.new(REPO / "examples", "nested_game")
        self.assertEqual(got.returncode, 1)
        self.assertIn("inside the framework", got.stdout)
        self.assertFalse((REPO / "examples" / "nested_game").exists())

    def test_a_failure_halfway_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            real_git = shutil.which("git")
            (bin_dir / "git").write_text(
                "#!/bin/sh\n"
                'case "$*" in *update-index*) echo boom >&2; exit 1 ;; esac\n'
                f'exec "{real_git}" "$@"\n')
            (bin_dir / "git").chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
            for existed in (False, True):
                with self.subTest(existed=existed):
                    target = Path(tmp) / f"g{int(existed)}"
                    if existed:
                        target.mkdir()
                    got = subprocess.run([sys.executable, str(RMP_PY), "new", target.name],
                                         cwd=tmp, capture_output=True, text=True, env=env)
                    self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                    if existed:
                        self.assertEqual(os.listdir(target), [])
                    else:
                        self.assertFalse(target.exists())


class CopyManifestTest(unittest.TestCase):
    """copy_manifest(), the part of `rmp new` that copies the framework's
    files into the game."""

    def test_two_files_for_one_place_in_the_game_are_refused(self):
        """Found by tests/rmp_property_test.py: LICENSE goes to
        thirdparty/rmp/LICENSE (RENAME), and a framework that
        also tracked a file there gave the game whichever was copied last, in
        silence. Refused, naming both."""
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "framework", Path(tmp) / "game"
            renamed = rmp.RENAME["LICENSE"]
            for path in ("LICENSE", renamed):
                (source / path).parent.mkdir(parents=True, exist_ok=True)
                (source / path).write_text(path)
            target.mkdir()
            entries = [("100644", "0" * 40, "LICENSE"), ("100644", "0" * 40, renamed)]
            with self.assertRaises(rmp.Refused) as said:
                rmp.copy_manifest(source, target, entries)
            self.assertIn(f"LICENSE and {renamed} would both be {renamed} in the game",
                          str(said.exception))


class MakeGameInProcessTest(unittest.TestCase):
    """make_game() itself, called in-process on a framework made here: the
    real .toml and licence records, a few files of each kind, and stand-ins
    for the two checks a new game must pass. NewTest makes a game from this
    framework with the real rmp as a program; this is the same promise where
    a test can see each line of make_game() run -- mutmut follows calls
    in-process, and found 242 of its mutants that no test reached."""

    FILES = {"src/main.cpp": "100644", "src/scenes/main_menu.cpp": "100644",
             "rmp": "100755", "tools/rmp.py": "100755", "LICENSE": "100644",
             "README.md": "100644", "tests/configure_test.py": "100644",
             "thirdparty/rapidcheck/LICENSE.md": "100644", "examples/a/src/main.cpp": "100644",
             "tools/fuzz.sh": "100755"}
    RECORDS = (rmp.TOML, "THIRD_PARTY_LICENSES.md", "thirdparty/FROZEN_VERSIONS.md")

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("make_game makes a git repository")
        tmp = Path(tempfile.mkdtemp(prefix="rmp-make-game-"))
        self.addCleanup(shutil.rmtree, tmp)
        self.framework, self.game = tmp / "framework", tmp / "space_rocks"
        for rel in (*self.FILES, *self.RECORDS):
            (self.framework / rel).parent.mkdir(parents=True, exist_ok=True)
            source = REPO / rel
            (self.framework / rel).write_bytes(source.read_bytes() if source.is_file()
                                               else f"{rel}\n".encode())
        # The two checks make_game runs on the game it made, as stand-ins.
        for check in ("tools/configure.py", "tools/license_db.py"):
            (self.framework / check).write_text("import sys\nsys.exit(0)\n")
        self.entries = [(mode, "0" * 40, rel) for rel, mode in self.FILES.items()]
        self.entries += [("100644", "0" * 40, rel) for rel in self.RECORDS]
        self.entries += [("100644", "0" * 40, c) for c in ("tools/configure.py",
                                                           "tools/license_db.py")]
        self.entries.append(("160000", "a" * 40, rmp.GITLINKS[0]))
        self.game.mkdir()
        env = {"GIT_CONFIG_GLOBAL": str(tmp / "none"), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t"}
        with environment(**env), quiet():
            rmp.make_game(self.framework, self.game, "space_rocks", "com.example.space_rocks",
                          "com.example.space-rocks", self.entries)
        self.index = subprocess.run(["git", "-C", str(self.game), "ls-files", "-s"],
                                    capture_output=True, text=True, check=True).stdout

    def text(self, rel):
        return (self.game / rel).read_text(encoding="utf-8")

    def test_the_index_is_the_manifest_with_its_modes(self):
        paths = sorted(line.split("\t", 1)[1] for line in self.index.splitlines())
        self.assertEqual(paths, rmp.new_game_paths(self.entries))
        modes = {line.split("\t", 1)[1]: line.split()[0] for line in self.index.splitlines()}
        self.assertEqual(modes["rmp"], "100755")
        self.assertEqual(modes["tools/rmp.py"], "100755")
        self.assertEqual(modes["src/main.cpp"], "100644")
        self.assertEqual(modes[rmp.GITLINKS[0]], "160000")
        self.assertTrue((self.game / rmp.GITLINKS[0]).is_dir())
        for gone in ("tests/configure_test.py", "tools/fuzz.sh",
                     "thirdparty/rapidcheck/LICENSE.md", "examples/a/src/main.cpp"):
            self.assertFalse((self.game / gone).exists(), gone)
        self.assertEqual((self.game / "thirdparty/rmp/LICENSE").read_bytes(),
                         (REPO / "LICENSE").read_bytes())

    def test_the_toml_is_this_game(self):
        toml = self.text(rmp.TOML)
        framework = (REPO / rmp.TOML).read_text(encoding="utf-8")
        for key, value in (("name", '"space_rocks"'), ("title", '"space_rocks"'),
                           ("application_id", '"com.example.space_rocks"'),
                           ("bundle_id", '"com.example.space-rocks"')):
            with self.subTest(key=key):
                self.assertRegex(toml, rf"(?m)^{key}\s*= {re.escape(value)}")
        password = re.search(r'(?m)^rres_password\s*= "([^"]*)"', toml).group(1)
        self.assertNotEqual(password, re.search(r'(?m)^rres_password\s*= "([^"]*)"',
                                                framework).group(1))
        self.assertGreaterEqual(len(password), 20)
        self.assertRegex(toml.split("[android.admob]")[1].split("\n[")[0],
                         r"(?m)^enabled\s*= false")
        self.assertRegex(toml.split("\n[android]")[1].split("\n[")[0],
                         r'(?m)^gl_version\s*= "ES20"')
        self.assertRegex(toml.split("\n[dev]")[1].split("\n[")[0], r"(?m)^sanitize\s*= \[\]")
        self.assertRegex(toml.split("\n[dev]")[1].split("\n[")[0],
                         r'(?m)^c_compiler\s*= "auto"')
        self.assertRegex(toml.split("\n[ci]")[1].split("\n[")[0],
                         r'(?m)^riscv64\s*= "cross"')
        # Nothing else moved: every other line is the framework's.
        changed = [a for a, b in zip(framework.splitlines(), toml.splitlines()) if a != b]
        self.assertEqual(len(framework.splitlines()), len(toml.splitlines()))
        self.assertEqual(len(changed), 10, changed)

    def test_the_licence_records_credit_the_framework_and_forget_rapidcheck(self):
        licences = self.text("THIRD_PARTY_LICENSES.md")
        self.assertRegex(licences, r"(?m)^rmp\s+thirdparty/rmp")
        self.assertNotIn("thirdparty/rapidcheck", licences)
        # Its paragraph, every line of it: the bullet and the lines under it.
        framework = (REPO / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8").splitlines()
        first = next(i for i, line in enumerate(framework) if line.startswith("- **rapidcheck**"))
        paragraph = [framework[first]]
        for line in framework[first + 1:]:
            if not line.startswith("  "):
                break
            paragraph.append(line)
        self.assertGreater(len(paragraph), 1, "the paragraph is one line: this checks less")
        for line in paragraph:
            self.assertNotIn(line, licences.splitlines())
        self.assertEqual(len(framework) - len(licences.splitlines()), len(paragraph) + 1)
        frozen = self.text("thirdparty/FROZEN_VERSIONS.md")
        self.assertNotIn("sha256_rapidcheck", frozen)
        self.assertNotIn("| rapidcheck |", frozen)
        self.assertIn("rapidcheck", (REPO / "thirdparty/FROZEN_VERSIONS.md").read_text())

    def test_the_readme_is_the_games(self):
        self.assertEqual(self.text("README.md"), rmp.game_readme("space_rocks"))

    def test_a_check_the_game_fails_is_refused(self):
        (self.framework / "tools" / "license_db.py").write_text(
            "print('a licence row with no files')\nraise SystemExit(1)\n")
        again = self.game.parent / "again"
        again.mkdir()
        with self.assertRaises(rmp.Refused) as said, quiet():
            rmp.make_game(self.framework, again, "again", "com.example.again",
                          "com.example.again", self.entries)
        self.assertIn("the new game failed tools/license_db.py --check", str(said.exception))
        self.assertIn("a licence row with no files", str(said.exception))


class StripComponentsTest(unittest.TestCase):
    """What FRAMEWORK_ONLY keeps under thirdparty/ leaves no record in a game:
    a licence row whose files are not there, or a pin with no row, fails the
    game's own license_db.py --check. rapidcheck is kept back -- only the
    framework's property tests build it -- and doctest ships, for tests/game/.
    The strip is run here on a copy of the two records."""

    def copy(self, root: Path) -> Path:
        (root / "thirdparty").mkdir(parents=True)
        shutil.copy(REPO / "THIRD_PARTY_LICENSES.md", root / "THIRD_PARTY_LICENSES.md")
        shutil.copy(REPO / "thirdparty" / "FROZEN_VERSIONS.md",
                    root / "thirdparty" / "FROZEN_VERSIONS.md")
        return root

    def test_every_trace_goes_and_nothing_else(self):
        for component, word in (("thirdparty/rapidcheck", "rapidcheck"),
                                ("thirdparty/doctest", "doctest")):
            with tempfile.TemporaryDirectory() as tmp:
                root = self.copy(Path(tmp))
                rmp.strip_components(root, [component])
                for rel in ("THIRD_PARTY_LICENSES.md", "thirdparty/FROZEN_VERSIONS.md"):
                    with self.subTest(component=component, file=rel):
                        after = (root / rel).read_text().splitlines()
                        before = (REPO / rel).read_text().splitlines()
                        self.assertIn(word, "\n".join(before))
                        self.assertNotIn(f"**{word}**", "\n".join(after))
                        self.assertNotIn(f"sha256_{word}", "\n".join(after))
                        self.assertFalse(any(line.split()[:2] == [word, component]
                                             for line in after if line.split()))
                        # Lines taken out, none changed or added.
                        gone = [line for line in before if line not in after]
                        self.assertEqual(len(before) - len(after), len(gone))
                        self.assertTrue(all(word in line or line.startswith("  ")
                                            for line in gone), gone)

    def test_a_record_that_is_not_there_is_a_bug_said_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.copy(Path(tmp))
            with self.assertRaises(rmp.Refused) as caught:
                rmp.strip_components(root, ["thirdparty/nothing_here"])
            self.assertIn("bug in the framework", str(caught.exception))
            rmp.strip_components(root, ["thirdparty/rapidcheck"])
            with self.assertRaises(rmp.Refused):
                rmp.strip_components(root, ["thirdparty/rapidcheck"])

    def test_the_components_are_read_from_framework_only(self):
        self.assertEqual(rmp.framework_only_components(), ["thirdparty/rapidcheck"])
        saved = dict(rmp.FRAMEWORK_ONLY)
        try:
            del rmp.FRAMEWORK_ONLY["thirdparty/rapidcheck/"]
            self.assertEqual(rmp.framework_only_components(), [])
            rmp.FRAMEWORK_ONLY["thirdparty/other_test_lib/"] = "a test-only library"
            self.assertEqual(rmp.framework_only_components(), ["thirdparty/other_test_lib"])
        finally:
            rmp.FRAMEWORK_ONLY.clear()
            rmp.FRAMEWORK_ONLY.update(saved)


class GameUnitStageTest(unittest.TestCase):
    """`rmp test unit` in a game builds tests/game/ into game_test and runs it;
    with no test there it says so and runs nothing. In the framework the unit
    stage runs the demo game's copy too, so the scaffold every game gets is
    tested on every `rmp test`."""

    def run_cmd(self, argv, cwd):
        out = io.StringIO()
        with recording({"--print-name": (0, "demo\n")}) as rec, \
                contextlib.redirect_stdout(out):
            code = rmp.main(argv, cwd=cwd)
        return code, [c for c, _ in rec.calls], out.getvalue()

    def test_with_a_test_it_builds_and_runs_game_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            (game / "tests" / "game").mkdir(parents=True)
            (game / "tests" / "game" / "rules_test.cpp").write_text("")
            code, calls, _ = self.run_cmd(["test", "unit"], game)
            self.assertEqual(code, 0)
            self.assertEqual(calls, [["cmake", "--preset", "debug", "-DBUILD_TESTS=ON"],
                                     ["cmake", "--build", "--preset", "debug", "--target",
                                      "game_test"],
                                     [str(game.resolve() / "build" / "debug" / "game_test")]])

    def test_without_one_it_says_so_and_runs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            (game / "tests" / "game").mkdir(parents=True)
            (game / "tests" / "game" / "notes.txt").write_text("")
            code, calls, out = self.run_cmd(["test", "unit"], game)
            self.assertEqual(code, 0)
            self.assertEqual(calls, [])
            self.assertIn("skip  nothing matches tests/game/*.cpp", out)

    def test_the_framework_runs_the_demo_games_copy(self):
        stage = next(s for s in rmp.stages_for("framework") if s.name == "unit")
        self.assertIn(("build", "game_test"), stage.steps)
        self.assertIn(("run", ["build/debug/game_test"]), stage.steps)
        self.assertIsNone(stage.when)
        self.assertTrue(any((REPO / "tests" / "game").glob("*.cpp")))
        names = [s.name for s in rmp.stages_for("game")]
        self.assertEqual(len(names), len(set(names)), "two stages of one name in a game")
        names = [s.name for s in rmp.stages_for("framework")]
        self.assertEqual(len(names), len(set(names)), "two stages of one name here")

    def test_a_game_formats_its_tests_and_not_the_frameworks_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            for rel in ("tests/game/rules_test.cpp", "tests/smoke_test.h", "src/main.cpp",
                        "src/rmp/app/app.cpp"):
                (game / rel).parent.mkdir(parents=True, exist_ok=True)
                (game / rel).write_text("")
            got = sorted(p.relative_to(game).as_posix() for p in rmp.our_sources(rmp.Ctx(game)))
            self.assertEqual(got, ["src/main.cpp", "tests/game/rules_test.cpp"])


class GameOnPushTest(unittest.TestCase):
    """[ci] on_push = false in a game made with rmp new, end to end and with
    nothing stood in for: the game's own configure.py writes ci.yml, the file
    differs from the framework's between the markers and nowhere else, its
    workflows still lint, --check refuses a ci.yml left behind, and its rmp
    push starts no run and asks about none. The rmp_new CI job does the same
    to the game it makes from every commit."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("git not installed")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.parent = Path(cls._tmp.name)
        made = subprocess.run([sys.executable, str(RMP_PY), "new", "quiet_game"], cwd=cls.parent,
                              capture_output=True, text=True)
        assert made.returncode == 0, made.stdout + made.stderr
        cls.game = cls.parent / "quiet_game"
        cls.env = dict(os.environ, RMP_NO_DELEGATE="1", GIT_TERMINAL_PROMPT="0",
                       GIT_CONFIG_GLOBAL=str(cls.parent / "gitconfig"), GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                       GIT_COMMITTER_EMAIL="t@t", GIT_ALLOW_PROTOCOL="file")
        # Generating writes ci.yml on a machine; inside GitHub Actions or
        # GitLab CI every run only compares, and this suite runs in both.
        cls.env.pop("GITHUB_ACTIONS", None)
        cls.env.pop("GITLAB_CI", None)
        toml = cls.game / rmp.TOML
        text = toml.read_text()
        assert text.count("\non_push = true\n") == 1
        toml.write_text(text.replace("\non_push = true\n", "\non_push = false\n"))
        cls.generated = cls.configure()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def configure(cls, *argv):
        return subprocess.run([sys.executable, "tools/configure.py", *argv], cwd=cls.game,
                              capture_output=True, text=True, env=cls.env)

    def git(self, *argv):
        return subprocess.run(["git", "-c", "safe.directory=*", *argv], cwd=self.game,
                              capture_output=True, text=True, env=self.env)

    def ci(self) -> Path:
        return self.game / ".github" / "workflows" / "ci.yml"

    def test_generating_rewrote_ci_yml_and_said_so(self):
        self.assertEqual(self.generated.returncode, 0,
                         self.generated.stdout + self.generated.stderr)
        self.assertIn("rewrote the triggers of .github/workflows/ci.yml", self.generated.stdout)
        again = self.configure()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("rewrote", again.stdout, "a second run rewrote it again")

    def test_only_the_toml_and_the_two_pipelines_changed(self):
        """[ci] on_push writes ci.yml's triggers and .gitlab-ci.yml's rules."""
        changed = self.git("diff", "--name-only").stdout.split()
        self.assertEqual(sorted(changed), [".github/workflows/ci.yml", ".gitlab-ci.yml", rmp.TOML])
        self.assertIn("rewrote the rules of .gitlab-ci.yml", self.generated.stdout)

    def test_ci_yml_is_the_frameworks_outside_the_markers(self):
        mine = self.ci().read_text().splitlines()
        theirs = (REPO / ".github" / "workflows" / "ci.yml").read_text().splitlines()
        begin = next(i for i, line in enumerate(theirs) if "# BEGIN generated" in line)
        end = next(i for i, line in enumerate(theirs) if "# END generated" in line)
        my_end = next(i for i, line in enumerate(mine) if "# END generated" in line)
        self.assertEqual(mine[:begin + 1], theirs[:begin + 1])
        self.assertEqual(mine[my_end:], theirs[end:])
        self.assertNotEqual(mine, theirs)
        inside = "\n".join(mine[begin:my_end])
        self.assertNotIn("branches:", inside)
        self.assertNotIn("pull_request", inside)
        self.assertIn("tags: ['v*']", inside)

    def test_the_workflows_still_lint(self):
        if shutil.which("actionlint") is None:
            if IN_BUILD_IMAGE:
                self.fail("actionlint is missing inside the build image")
            self.skipTest("actionlint not installed (it ships in the build image)")
        got = subprocess.run(["actionlint"], cwd=self.game, capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        got = subprocess.run([rmp.find_bash(), str(REPO / "tools" / "workflow_check.sh"),
                              str(self.game)], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_check_passes_and_a_ci_yml_left_behind_is_red(self):
        got = self.configure("--check")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        mine = self.ci().read_bytes()
        try:
            self.ci().write_bytes((REPO / ".github" / "workflows" / "ci.yml").read_bytes())
            got = self.configure("--check")
            self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
            self.assertIn("on_push = false", got.stderr)   # the .toml line, quoted
            self.assertIn(".github/workflows/ci.yml", got.stderr)
            got = self.configure("--print-name")
            self.assertEqual(got.returncode, 1)
        finally:
            self.ci().write_bytes(mine)

    def test_its_push_starts_no_run_and_asks_about_none(self):
        work = self.parent / "pushed"
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(self.game, work, symlinks=True)
        origin = self.parent / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=self.env)
        for argv in (["add", "-A"], ["commit", "-q", "-m", "New game"],
                     ["remote", "add", "origin", str(origin)]):
            subprocess.run(["git", *argv], cwd=work, check=True, env=self.env,
                           capture_output=True)
        bin_dir = self.parent / "bin"
        bin_dir.mkdir(exist_ok=True)
        log = bin_dir / "gh.log"
        (bin_dir / "gh").write_text(f"#!/bin/sh\necho \"$@\" >> '{log}'\n"
                                    "echo '[{\"databaseId\": 9, \"status\": \"queued\"}]'\n")
        (bin_dir / "gh").chmod(0o755)
        got = subprocess.run([sys.executable, "tools/rmp.py", "push"], cwd=work,
                             capture_output=True, text=True,
                             env=dict(self.env, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}"))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("gh workflow run ci.yml", got.stdout)
        self.assertFalse(log.exists(), "gh was asked about runs this push cannot cancel")
        remote = subprocess.run(["git", "--git-dir", str(origin), "rev-parse", "main"],
                                capture_output=True, text=True).stdout.strip()
        self.assertEqual(remote, subprocess.run(["git", "rev-parse", "HEAD"], cwd=work,
                                                capture_output=True, text=True).stdout.strip())


class SourceTest(unittest.TestCase):
    def test_it_parses_as_python_3_8_so_old_pythons_get_the_sentence(self):
        ast.parse(RMP_PY.read_text(), feature_version=(3, 8))

    def test_it_is_ascii(self):
        self.assertTrue(RMP_PY.read_bytes().isascii())

    def test_an_old_python_is_told_which_one_it_is(self):
        text = RMP_PY.read_text()
        first_import = text.index("\nimport ")
        self.assertLess(text.index("sys.version_info < (3, 11)"), text.index("\nimport difflib"))
        self.assertGreater(first_import, 0)


class ModeTest(unittest.TestCase):
    def test_the_framework_and_a_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(rmp.mode_of(fake_project(Path(tmp) / "f", framework=True)),
                             "framework")
            self.assertEqual(rmp.mode_of(fake_project(Path(tmp) / "g")), "game")
        self.assertEqual(rmp.mode_of(REPO), "framework")

    def test_mode_prints_exactly_one_word(self):
        got = subprocess.run([sys.executable, str(RMP_PY), "--mode"], cwd=REPO,
                             capture_output=True, text=True)
        self.assertEqual(got.stdout, "framework\n")
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            got = subprocess.run([sys.executable, str(RMP_PY), "--mode"], cwd=game,
                                 capture_output=True, text=True,
                                 env=dict(os.environ, RMP_NO_DELEGATE="1"))
            self.assertEqual(got.stdout, "game\n")


# ---------------------------------------------------------------------------
# The installers -- tools/install.sh, tools/install.ps1 -- and the two commands
# they run, `rmp install` and `rmp update`.
# ---------------------------------------------------------------------------

INSTALL_SH = REPO / "tools" / "install.sh"
INSTALL_PS1 = REPO / "tools" / "install.ps1"

# What a framework is, as far as installing it goes: the launchers, rmp.py and
# the installers AS THEY ARE IN THIS WORKING TREE (a clone of REPO would test
# the last commit), plus the marker and a .toml.
INSTALLED_FILES = ("rmp", "rmp.ps1", "rmp.cmd", "tools/rmp.py", "tools/install.sh",
                   "tools/install.ps1")

# install.sh may run these and nothing else: InstallTest's PATH is one folder
# holding exactly them and a python3.
INSTALL_TOOLS = ("git", "uname", "mkdir", "rmdir")


def git_identity(tmp: Path) -> dict:
    (tmp / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n")
    return {"GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git_in(where: Path, env: dict, *argv) -> str:
    got = subprocess.run(["git", "-C", str(where), *argv], capture_output=True, text=True,
                         env=dict(os.environ, **env))
    if got.returncode != 0:
        raise AssertionError(f"git {' '.join(argv)}: {got.stderr}")
    return got.stdout.strip()


def make_framework_source(src: Path, env: dict) -> Path:
    for rel in INSTALLED_FILES:
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, src / rel)
    (src / rmp.FRAMEWORK_MARKER).parent.mkdir(parents=True, exist_ok=True)
    (src / rmp.FRAMEWORK_MARKER).write_text("")
    (src / rmp.TOML).write_text('[project]\nname = "demo"\n')
    git_in(src, env, "init", "-q", "-b", "main")
    git_in(src, env, "add", "-A")
    git_in(src, env, "commit", "-q", "-m", "framework")
    return src


def tool_folder(where: Path, drain=False, without=(), stubs=None, python=None) -> Path:
    """One folder to be the whole PATH. `drain`: every tool is a stand-in that
    reads ALL of its stdin before it does its job -- what raylib's headless
    getchar() did to the BSD jobs' script. `stubs`: {name: sh script}."""
    where.mkdir(parents=True)
    real = {name: shutil.which(name) for name in INSTALL_TOOLS}
    real["python3"] = python or sys.executable
    cat = shutil.which("cat")
    for name, target in real.items():
        if name in without:
            continue
        if drain:
            (where / name).write_text(f'#!/bin/sh\n"{cat}" > /dev/null\nexec "{target}" "$@"\n')
            (where / name).chmod(0o755)
        else:
            (where / name).symlink_to(target)
    for name, text in (stubs or {}).items():
        (where / name).write_text(text)
        (where / name).chmod(0o755)
    return where


def home_snapshot(home: Path) -> dict:
    """Everything under HOME, except what any git fetch rewrites."""
    out = {}
    for path in sorted(home.rglob("*")):
        rel = path.relative_to(home).as_posix()
        if rel.startswith(".local/share/rmp/.git/") or "__pycache__" in rel:
            continue
        if path.is_symlink():
            out[rel] = "-> " + os.readlink(path)
        elif path.is_file():
            out[rel] = path.read_bytes()
        else:
            out[rel] = "folder"
    return out


class InstallFixture(unittest.TestCase):
    """A framework to install from, made once per class: a git repository on
    main holding what installing needs, from this working tree."""

    @classmethod
    def setUpClass(cls):
        if os.name == "nt":
            raise unittest.SkipTest("install.sh is POSIX; the Windows job runs install.ps1")
        if shutil.which("git") is None:
            raise unittest.SkipTest("git not installed")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.git_env = git_identity(cls.tmp)
        cls.src = make_framework_source(cls.tmp / "src", cls.git_env)
        cls.bin = tool_folder(cls.tmp / "bin")
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def fresh(self, name="home") -> Path:
        type(self).count += 1
        home = self.tmp / f"{name}{self.count}"
        home.mkdir()
        return home

    def env_for(self, home: Path, path=None, **extra) -> dict:
        env = dict(self.git_env, HOME=str(home), PATH=str(path or self.bin), SHELL="/bin/bash",
                   LANG="C", RMP_INSTALL_SOURCE=str(self.src))
        env.update({k: v for k, v in extra.items() if v is not None})
        return env

    def install(self, home: Path, shell="sh", path=None, script=None, piped=False, cwd=None,
                **extra) -> subprocess.CompletedProcess:
        """install.sh read from stdin: `sh -s < file`, or (piped) through a
        pipe, which is what `curl | sh` hands the shell."""
        data = (script or INSTALL_SH).read_bytes()
        argv = [shutil.which(shell) or shell, "-s"]
        env = self.env_for(home, path, **extra)
        if piped:
            return subprocess.run(argv, input=data, capture_output=True, env=env,
                                  cwd=cwd or self.tmp, timeout=120)
        with open(script or INSTALL_SH, "rb") as stdin:
            return subprocess.run(argv, stdin=stdin, capture_output=True, env=env,
                                  cwd=cwd or self.tmp, timeout=120)

    @staticmethod
    def said(got) -> str:
        return got.stdout.decode(errors="replace") + got.stderr.decode(errors="replace")

    def clone_of(self, home: Path) -> Path:
        return home / ".local" / "share" / "rmp"


class InstallTest(InstallFixture):
    """`curl -fsSL .../install.sh | sh`, end to end, into a temporary HOME."""

    shells = LauncherTest.shells

    def test_it_clones_links_and_puts_it_on_path_under_every_shell(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                home = self.fresh()
                got = self.install(home, shell=shell)
                self.assertEqual(got.returncode, 0, self.said(got))
                clone = self.clone_of(home)
                self.assertEqual(git_in(clone, self.git_env, "rev-parse", "HEAD"),
                                 git_in(self.src, self.git_env, "rev-parse", "HEAD"))
                link = home / ".local" / "bin" / "rmp"
                self.assertTrue(link.is_symlink())
                self.assertEqual(Path(os.readlink(link)), clone.resolve() / "rmp")
                ran = subprocess.run([str(link), "help"], cwd=home, capture_output=True,
                                     text=True, env=dict(os.environ, HOME=str(home)))
                self.assertTrue(ran.stdout.startswith("usage: rmp"), ran.stderr)
                rc, _ = rmp.rc_file(home, {"SHELL": "/bin/bash"}, platform_system())
                self.assertEqual(rc.read_text().count(rmp.RC_BEGIN), 1)
                self.assertIn("linked", self.said(got))

    def test_a_second_run_changes_nothing(self):
        home = self.fresh()
        self.assertEqual(self.install(home).returncode, 0)
        before = home_snapshot(home)
        again = self.install(home)
        self.assertEqual(again.returncode, 0, self.said(again))
        self.assertEqual(home_snapshot(home), before)
        self.assertIn("up to date", self.said(again))
        self.assertIn("already adds", self.said(again))

    def test_with_local_bin_on_path_no_startup_file_is_touched(self):
        home = self.fresh()
        got = self.install(home, path=f"{home}/.local/bin{os.pathsep}{self.bin}")
        self.assertEqual(got.returncode, 0, self.said(got))
        self.assertEqual(sorted(p.name for p in home.iterdir()), [".local"])
        self.assertIn("is on PATH", self.said(got))

    def test_each_login_shell_gets_the_file_it_reads(self):
        cases = [
            ("/bin/bash", {}, None, ".bashrc" if platform_system() != "Darwin"
             else ".bash_profile", "sh"),
            ("/usr/bin/zsh", {}, None, ".zshrc", "sh"),
            ("/usr/bin/zsh", {"ZDOTDIR": "{home}/zdot"}, None, "zdot/.zshrc", "sh"),
            ("/usr/bin/fish", {}, None, ".config/fish/conf.d/rmp.fish", "fish"),
            ("/usr/bin/fish", {"XDG_CONFIG_HOME": "{home}/cfg"}, None,
             "cfg/fish/conf.d/rmp.fish", "fish"),
            ("/bin/csh", {}, None, ".cshrc", "csh"),
            ("/bin/tcsh", {}, None, ".cshrc", "csh"),
            ("/bin/tcsh", {}, ".tcshrc", ".tcshrc", "csh"),
            ("/bin/ksh", {}, None, ".profile", "sh"),
            ("/bin/mksh", {"ENV": "$HOME/.mkshrc"}, None, ".mkshrc", "sh"),
            ("/bin/dash", {}, None, ".profile", "sh"),
            ("/bin/sh", {}, None, ".profile", "sh"),
            (None, {}, None, ".profile", "sh"),
        ]
        for shell, extra, existing, want, flavour in cases:
            with self.subTest(shell=shell, extra=extra, existing=existing):
                home = self.fresh()
                if existing:
                    (home / existing).write_text("# mine\n")
                extra = {k: v.replace("{home}", str(home)) for k, v in extra.items()}
                env = dict(extra, SHELL=shell or "")
                got = self.install(home, **env)
                self.assertEqual(got.returncode, 0, self.said(got))
                rc = home / want
                text = rc.read_text()
                self.assertEqual(text.count(rmp.RC_BEGIN), 1)
                self.assertIn(f"{rmp.RC_BEGIN}\n{rmp.RC_LINES[flavour]}\n{rmp.RC_END}\n", text)
                if existing:
                    self.assertTrue(text.startswith("# mine\n"))
                written = [p for p in home.rglob("*") if p.is_file()
                           and ".local" not in p.relative_to(home).parts]
                self.assertEqual(written, [rc])

    def test_the_line_puts_rmp_on_path_once_however_often_it_is_read(self):
        home = self.fresh()
        self.assertEqual(self.install(home, SHELL="/bin/sh").returncode, 0)
        rc = home / ".profile"
        for shell in self.shells():
            with self.subTest(shell=shell):
                got = subprocess.run([shutil.which(shell), "-c",
                                      '. "$1"; . "$1"; command -v rmp; echo "$PATH"', "sh",
                                      str(rc)], capture_output=True, text=True,
                                     env={"HOME": str(home), "PATH": str(self.bin)})
                found, path = got.stdout.splitlines()
                self.assertEqual(found, f"{home}/.local/bin/rmp")
                self.assertEqual(path.split(":").count(f"{home}/.local/bin"), 1)
        for shell, line in (("fish", rmp.RC_LINES["fish"]), ("tcsh", rmp.RC_LINES["csh"]),
                            ("csh", rmp.RC_LINES["csh"])):
            if shutil.which(shell) is None:
                continue
            with self.subTest(shell=shell):
                # Read twice, as a shell started from a shell reads it again:
                # the folder is on PATH once.
                got = subprocess.run([shutil.which(shell), "-c", f"{line}\n{line}\necho $PATH"],
                                     capture_output=True,
                                     text=True, env={"HOME": str(home), "PATH": str(self.bin)})
                self.assertTrue(got.stdout.startswith(f"{home}/.local/bin"), got.stdout)
                self.assertEqual(got.stdout.strip().split(":").count(f"{home}/.local/bin"), 1,
                                 got.stdout)

    def test_from_inside_a_game_it_installs_and_nothing_is_delegated(self):
        home = self.fresh()
        game = DelegationTest.game_with_recording_rmp(self, str(self.tmp / f"g{self.count}"))
        got = self.install(home, cwd=game)
        self.assertEqual(got.returncode, 0, self.said(got))
        self.assertNotIn('"argv"', self.said(got))
        again = subprocess.run([str(self.clone_of(home) / "rmp"), "install"], cwd=game,
                               capture_output=True, text=True, env=self.env_for(home))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn('"argv"', again.stdout)
        self.assertIn("is this framework's rmp", again.stdout)

    def assert_refused_and_nothing_installed(self, home, got, *says):
        self.assertEqual(got.returncode, 1, self.said(got))
        for text in says:
            self.assertIn(text, self.said(got))
        self.assertFalse(self.clone_of(home).exists(), "it cloned anyway")
        self.assertEqual(list(home.iterdir()), [], "it wrote into HOME anyway")

    def test_without_git_it_says_how_to_get_it_and_clones_nothing(self):
        bare = tool_folder(self.tmp / f"nogit{self.count}", without=("git",))
        home = self.fresh()
        self.assert_refused_and_nothing_installed(home, self.install(home, path=bare),
                                                  "rmp needs git")
        apt = tool_folder(self.tmp / f"nogit-apt{self.count}", without=("git",),
                          stubs={"apt-get": "#!/bin/sh\nexit 0\n", "sudo": "#!/bin/sh\nexit 0\n"})
        home = self.fresh()
        self.assert_refused_and_nothing_installed(home, self.install(home, path=apt),
                                                  "  sudo apt install git\n")

    def test_an_old_python_is_refused_by_name_and_nothing_is_cloned(self):
        # The real Python, told it is 3.9: it answers whatever it is asked the
        # way a 3.9 would, so a script that stopped asking would be let in.
        old = ("#!/bin/sh\n"
               'if [ "$1" = -c ]; then\n'
               f'    exec "{sys.executable}" -c \'import sys; code = sys.argv.pop(1); '
               'sys.version_info = (3, 9, 6, "final", 0); exec(code)\' "$2"\n'
               "fi\n"
               f'exec "{sys.executable}" "$@"\n')
        folder = tool_folder(self.tmp / f"py39-{self.count}", without=("python3",),
                             stubs={"python3": old, "dnf": "#!/bin/sh\nexit 0\n"})
        home = self.fresh()
        self.assert_refused_and_nothing_installed(
            home, self.install(home, path=folder), "Python 3.11 or newer",
            "python3 (3.9) is older", "Install it, as root, with:\n  dnf install python3.11\n")
        nothing = tool_folder(self.tmp / f"nopy-{self.count}", without=("python3",))
        home = self.fresh()
        self.assert_refused_and_nothing_installed(home, self.install(home, path=nothing),
                                                  "there is none on PATH")

    def test_a_windows_shell_is_sent_to_install_ps1(self):
        for system in ("MINGW64_NT-10.0-19045", "MSYS_NT-10.0-19045", "CYGWIN_NT-10.0"):
            with self.subTest(system=system):
                folder = tool_folder(self.tmp / f"win{self.count}", without=("uname",),
                                     stubs={"uname": f"#!/bin/sh\necho {system}\n"})
                home = self.fresh()
                self.assert_refused_and_nothing_installed(
                    home, self.install(home, path=folder),
                    "irm https://omardev29.github.io/rmp-docs/install.ps1 | iex")

    @staticmethod
    def rmp_refuses(env: dict, system: str) -> str:
        """What rmp says of this RMP_DRM: session_of()'s own words."""
        try:
            rmp.session_of(env, system, None)
        except rmp.Usage as e:
            return str(e)
        raise AssertionError(f"rmp takes {env} on {system}")

    def test_an_rmp_drm_rmp_refuses_is_refused_in_its_words_and_nothing_is_cloned(self):
        """session_of() refuses an RMP_DRM that is not 1 or 0, by its value,
        and RMP_DRM=1 where there is no DRM/KMS; install.sh read the first as
        unset -- the X11 headers on a console whose rmp then refused every
        build -- and the second as nothing. Seen red: both installed, and
        said nothing of it."""
        for value in ("2", "yes", "true", "on", "01", " 1", "1 ", "-1"):
            with self.subTest(value=value):
                home = self.fresh()
                says = self.rmp_refuses({rmp.DRM_ENV: value}, "Linux")
                self.assert_refused_and_nothing_installed(
                    home, self.install(home, RMP_DRM=value), f"FAIL: {says}\n",
                    "Nothing was installed.")
        folder = tool_folder(self.tmp / f"bsd-drm{self.count}", without=("uname",),
                             stubs={"uname": "#!/bin/sh\necho FreeBSD\n"})
        home = self.fresh()
        says = self.rmp_refuses({rmp.DRM_ENV: "1"}, "FreeBSD")
        self.assert_refused_and_nothing_installed(
            home, self.install(home, path=folder, RMP_DRM="1"), f"FAIL: {says}\n")
        # What rmp takes, it takes too: 0 anywhere, and empty is unset.
        for system, value in (("FreeBSD", "0"), ("FreeBSD", ""), (platform_system(), "")):
            with self.subTest(system=system, value=value):
                self.assertEqual(rmp.session_of({rmp.DRM_ENV: value}, system, None).drm, False)
                folder = tool_folder(self.tmp / f"drm-ok{self.count}", without=("uname",),
                                     stubs={"uname": f"#!/bin/sh\necho {system}\n"})
                type(self).count += 1
                home = self.fresh()
                got = self.install(home, path=folder, RMP_DRM=value)
                self.assertEqual(got.returncode, 0, self.said(got))
                self.assertNotIn("RMP_DRM", self.said(got).replace("(RMP_DRM=0 builds", ""))

    def strip_dev_null(self) -> Path:
        text = INSTALL_SH.read_text()
        stripped, count = re.subn(r"[ \t]*<[ \t]*/dev/null", "", text)
        self.assertGreaterEqual(count, 8, "the script stopped redirecting its commands' stdin")
        copy = self.tmp / f"stripped{self.count}.sh"
        copy.write_text(stripped + "echo RMP_INSTALL_TAIL\n")
        return copy

    def test_a_line_after_the_script_still_runs(self):
        """In `curl | sh` the script is the shell's stdin, and a command that
        reads stdin eats the rest of it. Every tool here reads ALL of its
        stdin, so the line appended after `main "$@"` prints only if each of
        them was handed /dev/null. Seen red: the same script without its
        redirections, under bash, which leaves the rest of a script on stdin
        for whoever reads it next (dash reads ahead into its own buffer and
        hides the mistake, which is why bash is the shell that must fail)."""
        drained = tool_folder(self.tmp / f"drain{self.count}", drain=True)
        copy = self.tmp / f"tail{self.count}.sh"
        copy.write_text(INSTALL_SH.read_text() + "echo RMP_INSTALL_TAIL\n")
        for shell in self.shells():
            for piped in (False, True):
                with self.subTest(shell=shell, piped=piped):
                    home = self.fresh()
                    got = self.install(home, shell=shell, path=drained, script=copy, piped=piped)
                    self.assertEqual(got.returncode, 0, self.said(got))
                    self.assertTrue(got.stdout.decode().endswith("RMP_INSTALL_TAIL\n"),
                                    self.said(got))
                    self.assertTrue((home / ".local" / "bin" / "rmp").is_symlink())
        red = self.strip_dev_null()
        for piped in (False, True):
            with self.subTest(red="bash", piped=piped):
                home = self.fresh()
                got = self.install(home, shell="bash", path=drained, script=red, piped=piped)
                self.assertNotIn("RMP_INSTALL_TAIL", self.said(got))

    def test_an_existing_clone_is_updated_and_not_cloned_again(self):
        home = self.fresh()
        self.assertEqual(self.install(home).returncode, 0)
        before = git_in(self.clone_of(home), self.git_env, "rev-parse", "--short", "HEAD")
        (self.src / "NEWS").write_text("one more\n")
        git_in(self.src, self.git_env, "add", "NEWS")
        git_in(self.src, self.git_env, "commit", "-q", "-m", "news")
        try:
            got = self.install(home)
            self.assertEqual(got.returncode, 0, self.said(got))
            after = git_in(self.clone_of(home), self.git_env, "rev-parse", "--short", "HEAD")
            self.assertEqual(git_in(self.clone_of(home), self.git_env, "rev-parse", "HEAD"),
                             git_in(self.src, self.git_env, "rev-parse", "HEAD"))
            self.assertIn(f"updated  {before} -> {after}, 1 commit(s)", self.said(got))
            self.assertNotIn("cloning", self.said(got))
        finally:
            git_in(self.src, self.git_env, "reset", "-q", "--hard", "HEAD~1")

    def test_a_folder_in_the_way_is_left_alone(self):
        home = self.fresh()
        dest = self.clone_of(home)
        dest.mkdir(parents=True)
        (dest / "mine.txt").write_text("keep me\n")
        got = self.install(home)
        self.assertEqual(got.returncode, 1, self.said(got))
        self.assertIn("is not a clone of the framework", self.said(got))
        self.assertEqual(os.listdir(dest), ["mine.txt"])
        self.assertFalse((home / ".local" / "bin").exists())
        (dest / "mine.txt").unlink()   # an empty folder is no obstacle
        got = self.install(home)
        self.assertEqual(got.returncode, 0, self.said(got))

    def test_what_a_build_still_needs_is_named_with_this_systems_command(self):
        yes, no = "#!/bin/sh\nexit 0\n", "#!/bin/sh\nexit 1\n"
        cases = [
            ({"apt-get": yes, "sudo": yes, "pkg-config": no},
             "this machine still needs: CMake, Ninja, a C++ compiler, the X11 development "
             "headers.\nInstall them with:\n  sudo apt install cmake ninja-build g++ libx11-dev "
             "libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev libgl1-mesa-dev\n"),
            ({"pacman": yes, "doas": yes, "pkg-config": yes, "c++": yes},
             "still needs: CMake, Ninja.\nInstall them with:\n  doas pacman -S --needed cmake "
             "ninja\n"),
            ({"zypper": yes, "cmake": yes, "ninja": yes, "g++": yes, "pkg-config": no},
             "still needs: the X11 development headers.\nInstall them, as root, with:\n"
             "  zypper install libX11-devel libXrandr-devel libXi-devel libXcursor-devel "
             "libXinerama-devel Mesa-libGL-devel\n"),
            ({"apk": yes, "doas": yes, "pkg-config": no},
             "still needs: CMake, Ninja, a C++ compiler, the X11 development headers.\n"
             "Install them with:\n  doas apk add cmake samurai build-base libx11-dev "
             "libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev mesa-dev linux-headers\n"),
            ({"apk": yes, "cmake": yes, "samu": yes, "c++": yes, "pkg-config": no},
             "still needs: the X11 development headers.\nInstall them, as root, with:\n"
             "  apk add libx11-dev libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev "
             "mesa-dev linux-headers\n"),
            ({"uname": "#!/bin/sh\necho FreeBSD\n", "pkg-config": no, "cmake": yes},
             "still needs: Ninja, a C++ compiler, the X11 development headers.\nInstall them, "
             "as root, with:\n  pkg install ninja libX11 libXrandr libXi libXcursor "
             "libXinerama libglvnd mesa-libs\n"),
            ({"pkg-config": no}, "still needs: CMake, Ninja, a C++ compiler, the X11 "
             "development headers.\nInstall them with your system's package manager.\n"),
            ({"cmake": yes, "ninja-build": yes, "clang++": yes, "pkg-config": yes},
             "\nEverything a build needs is here: CMake, Ninja and a C++ compiler.\n"),
        ]
        for stubs, says in cases:
            with self.subTest(stubs=sorted(stubs)):
                folder = tool_folder(self.tmp / f"needs{self.count}",
                                     without=("uname",) if "uname" in stubs else (), stubs=stubs)
                type(self).count += 1
                home = self.fresh()
                got = self.install(home, path=folder)
                self.assertEqual(got.returncode, 0, self.said(got))
                self.assertTrue(got.stdout.decode().endswith(says), self.said(got))


    def test_on_a_linux_console_it_names_the_drm_headers_and_never_x11(self):
        """Stage G: on a console with no desktop rmp builds for DRM/KMS, so what
        a build needs there is libdrm, gbm, EGL and GLES, per system, and no
        X11. Decided the way session_of() decides it. Seen red with the
        console branch taken out: every case below named the X11 headers."""
        if platform_system() != "Linux":
            self.skipTest("uname says Linux here only on Linux")
        yes, no = "#!/bin/sh\nexit 0\n", "#!/bin/sh\nexit 1\n"

        def ps(tty):
            # Only the question install.sh asks: the controlling terminal of $$.
            return (f'#!/bin/sh\n[ "$1 $2 $3" = "-o tty= -p" ] && [ -n "$4" ] || exit 9\n'
                    f'echo "{tty}"\n')
        note = ("This is a Linux console with no desktop: rmp builds games for DRM/KMS here,\n"
                "straight to the screen and with no X11 (RMP_DRM=0 builds for a desktop).\n")
        apt_drm = "libdrm-dev libgbm-dev libegl1-mesa-dev libgles2-mesa-dev"
        apt_x11 = ("libx11-dev libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev "
                   "libgl1-mesa-dev")
        cases = [
            ("logind's tty", {"apt-get": yes, "sudo": yes, "pkg-config": no},
             {"XDG_SESSION_TYPE": "tty"},
             note + "To build a game, this machine still needs: CMake, Ninja, a C++ compiler, "
             "the DRM/KMS development headers.\nInstall them with:\n  sudo apt install cmake "
             f"ninja-build g++ {apt_drm}\n"),
            ("a virtual console, no logind", {"dnf": yes, "pkg-config": no, "ps": ps("tty3")},
             {}, note + "To build a game, this machine still needs: CMake, Ninja, a C++ "
             "compiler, the DRM/KMS development headers.\nInstall them, as root, with:\n"
             "  dnf install cmake ninja-build gcc-c++ libdrm-devel mesa-libgbm-devel "
             "mesa-libEGL-devel mesa-libGLES-devel\n"),
            ("tty12, as ps pads it", {"pacman": yes, "doas": yes, "pkg-config": no,
                                      "cmake": yes, "ninja": yes, "c++": yes,
                                      "ps": ps("tty12   ")},
             {}, note + "To build a game, this machine still needs: the DRM/KMS development "
             "headers.\nInstall them with:\n  doas pacman -S --needed libdrm mesa libglvnd\n"),
            ("Alpine on a console", {"apk": yes, "doas": yes, "pkg-config": no,
                                     "cmake": yes, "samu": yes, "g++": yes},
             {"XDG_SESSION_TYPE": "tty"},
             note + "To build a game, this machine still needs: the DRM/KMS development "
             "headers.\nInstall them with:\n  doas apk add libdrm-dev mesa-dev linux-headers\n"),
            ("RMP_DRM=1 on a desktop", {"zypper": yes, "pkg-config": no, "cmake": yes,
                                        "ninja": yes, "g++": yes},
             {"RMP_DRM": "1", "DISPLAY": ":0"},
             note + "To build a game, this machine still needs: the DRM/KMS development "
             "headers.\nInstall them, as root, with:\n  zypper install libdrm-devel "
             "libgbm-devel Mesa-libEGL-devel Mesa-libGLESv2-devel\n"),
            ("everything there", {"pkg-config": yes, "cmake": yes, "ninja": yes, "g++": yes},
             {"XDG_SESSION_TYPE": "tty"},
             "\n" + note + "Everything a build needs is here: CMake, Ninja and a C++ compiler.\n"),
            # And the desktop, as before, whatever the console's word says.
            ("a display", {"apt-get": yes, "sudo": yes, "pkg-config": no},
             {"XDG_SESSION_TYPE": "tty", "DISPLAY": ":0"},
             "\nTo build a game, this machine still needs: CMake, Ninja, a C++ compiler, the "
             "X11 development headers.\nInstall them with:\n  sudo apt install cmake "
             f"ninja-build g++ {apt_x11}\n"),
            ("a Wayland display", {"apt-get": yes, "sudo": yes, "pkg-config": no, "ps": ps("tty2")},
             {"WAYLAND_DISPLAY": "wayland-0"}, f"g++ {apt_x11}\n"),
            ("SSH", {"apt-get": yes, "sudo": yes, "pkg-config": no, "ps": ps("tty2")},
             {"XDG_SESSION_TYPE": "tty", "SSH_CONNECTION": "10.0.0.2 1 10.0.0.1 22"},
             f"g++ {apt_x11}\n"),
            ("RMP_DRM=0", {"apt-get": yes, "sudo": yes, "pkg-config": no, "ps": ps("tty2")},
             {"XDG_SESSION_TYPE": "tty", "RMP_DRM": "0"}, f"g++ {apt_x11}\n"),
            ("a pts", {"apt-get": yes, "sudo": yes, "pkg-config": no, "ps": ps("pts/0")},
             {}, f"g++ {apt_x11}\n"),
            ("a serial line", {"apt-get": yes, "sudo": yes, "pkg-config": no,
                               "ps": ps("ttyS0")}, {}, f"g++ {apt_x11}\n"),
            ("no terminal", {"apt-get": yes, "sudo": yes, "pkg-config": no, "ps": ps("?")},
             {}, f"g++ {apt_x11}\n"),
            ("FreeBSD's tty", {"uname": "#!/bin/sh\necho FreeBSD\n", "pkg-config": no,
                               "cmake": yes, "ps": ps("ttyv0")},
             {"XDG_SESSION_TYPE": "tty"}, "libXinerama libglvnd mesa-libs\n"),
        ]
        for name, stubs, env, says in cases:
            with self.subTest(case=name):
                folder = tool_folder(self.tmp / f"console{self.count}",
                                     without=("uname",) if "uname" in stubs else (), stubs=stubs)
                type(self).count += 1
                home = self.fresh()
                got = self.install(home, path=folder, **env)
                self.assertEqual(got.returncode, 0, self.said(got))
                out = got.stdout.decode()
                self.assertTrue(out.endswith(says), self.said(got))
                if "DRM/KMS" in says:
                    self.assertNotIn("X11 development", out)
                    self.assertNotIn("libx11", out.lower())
                else:
                    self.assertNotIn("DRM/KMS", out)


def platform_system() -> str:
    import platform
    return platform.system()


class InstallerContractTest(unittest.TestCase):
    """The installers are served from the docs site at FRAMEWORK_REF, and the
    clone they make tracks main: what they ask of rmp has to keep working on
    both sides of that gap. And what they say is checked like the launchers."""

    def calls(self, pattern, text):
        return {m.group(1) for m in re.finditer(pattern, text)}

    def test_they_run_rmp_for_install_and_update_and_nothing_else(self):
        sh = self.calls(r'"\$dest/rmp" ([a-z-]+)', INSTALL_SH.read_text())
        ps1 = self.calls(r"& \$rmp ([a-z-]+)", INSTALL_PS1.read_text())
        self.assertEqual(sh, {"install", "update"})
        self.assertEqual(ps1, {"install", "update"})
        for name in sh:
            with self.subTest(command=name):
                spec = rmp.COMMANDS[name]
                self.assertFalse(spec.needs_project)
                self.assertFalse(spec.framework_only)
                self.assertTrue(all(w.startswith("[") for w in spec.usage.split()[1:]),
                                f"`rmp {name}` grew a required argument the installers do "
                                "not pass")
                self.assertIn(name, rmp.GLOBAL_COMMANDS)

    def test_the_default_source_is_the_frameworks_url_and_main(self):
        sh = INSTALL_SH.read_text()
        ps1 = INSTALL_PS1.read_text()
        self.assertEqual(re.search(r"(?m)^    url=(\S+)$", sh).group(1), rmp.FRAMEWORK_URL)
        self.assertIn("branch=${RMP_INSTALL_BRANCH:-main}", sh)
        self.assertIn("source=${RMP_INSTALL_SOURCE:-$url}", sh)
        self.assertEqual(re.search(r"\$url = '([^']+)'", ps1).group(1), rmp.FRAMEWORK_URL)
        self.assertIn("else { 'main' }", ps1)

    def test_they_look_for_python_like_the_launchers(self):
        launcher = re.search(r"for py in ([^;]+);", (REPO / "rmp").read_text()).group(1)
        self.assertEqual(re.search(r"for py in ([^;]+);", INSTALL_SH.read_text()).group(1),
                         launcher)
        pattern = r"foreach \(\$candidate in ([^)]+)\)"
        self.assertEqual(re.search(pattern, INSTALL_PS1.read_text()).group(1),
                         re.search(pattern, (REPO / "rmp.ps1").read_text()).group(1))

    def test_install_sh_is_ascii_lf_posix_and_one_function(self):
        data = INSTALL_SH.read_bytes()
        self.assertTrue(data.isascii())
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.startswith(b"#!/bin/sh\n"))
        eol = subprocess.run(["git", "-c", "safe.directory=*", "check-attr", "eol", "--",
                              "tools/install.sh"], cwd=REPO, capture_output=True, text=True)
        self.assertIn("eol: lf", eol.stdout)
        # Nothing runs before the last line has arrived: outside main() there
        # are comments, and the one call at the very end.
        lines = data.decode().splitlines()
        start = lines.index("main() {")
        end = lines.index("}", start)
        outside = [line for line in lines[:start] + lines[end + 1:]
                   if line.strip() and not line.startswith("#")]
        self.assertEqual(outside, ['main "$@"'])
        self.assertEqual(lines[-1], 'main "$@"')
        self.assertTrue(all(line == "" or line.startswith("    ") for line in lines[start + 1:end]),
                        "a line inside main() is not indented: is main() closed early?")

    def test_the_drm_probe_asks_for_what_raylib_builds_drm_against(self):
        """install.sh decides "the DRM/KMS headers are here" by pkg-config, or
        by headers without it, and either way must ask for every library
        raylib's PLATFORM=DRM links (find_library in its CMake) and a header
        of each that raylib includes -- or it says "everything is here" to a
        console that cannot build. Seen red with glesv2 left out of the
        pkg-config list, and with GLES2/gl2.h left out of the headers."""
        cmake = (REPO / "thirdparty" / "raylib" / "cmake" /
                 "LibraryConfigurations.cmake").read_text()
        branch = cmake[cmake.index('elseif ("${PLATFORM}" STREQUAL "DRM")'):]
        branch = branch[:branch.index("elseif", 10)]
        libraries = set(re.findall(r"find_library\(\w+ (\w+)\)", branch))
        # Each library raylib links, as pkg-config and a header name it.
        known = {"drm": ("libdrm", "xf86drm.h"), "gbm": ("gbm", "gbm.h"),
                 "EGL": ("egl", "EGL/egl.h"), "GLESv2": ("glesv2", "GLES2/gl2.h")}
        self.assertEqual(libraries, set(known), "raylib's DRM build links another library: "
                                                "name it here and in install.sh's probe")
        text = INSTALL_SH.read_text()
        probe = re.search(r"pkg-config --exists (libdrm[^<]*?) <", text)
        self.assertIsNotNone(probe, "install.sh has no pkg-config probe for the DRM headers")
        self.assertEqual(set(probe.group(1).split()), {pc for pc, _ in known.values()})
        headers = re.search(r"for h in (xf86drm\.h[^;]*); do", text)
        self.assertIsNotNone(headers, "install.sh has no header probe for the DRM headers")
        self.assertEqual(set(headers.group(1).split()), {h for _, h in known.values()})
        included = ((REPO / "thirdparty" / "raylib" / "src" / "platforms" / "rcore_drm.c")
                    .read_text() + (REPO / "thirdparty" / "raylib" / "src" / "rlgl.h").read_text())
        for _, header in known.values():
            self.assertRegex(included, rf'#include [<"]{re.escape(header)}[>"]',
                             f"raylib does not include {header}")

    def test_the_readme_and_install_sh_name_the_same_apt_packages(self):
        """The README shows the apt lines a person copies, install.sh prints the
        same lists: X11's for a desktop, DRM/KMS's on a console. Seen red with
        one package changed in either file."""
        readme = re.findall(r"(?m)^sudo apt install (.+)$", (REPO / "README.md").read_text())
        text = INSTALL_SH.read_text().replace("\\\n", " ")
        lists = {}
        for need in ("x11", "drm"):
            m = re.search(rf"apt-get:{need}\) say ([^;]+);;", text)
            self.assertIsNotNone(m, f"install.sh has no apt-get:{need} list")
            lists[need] = " ".join(m.group(1).split())
        self.assertEqual([" ".join(line.split()) for line in readme],
                         [lists["x11"], lists["drm"]])
        for package in ("libdrm-dev", "libgbm-dev", "libegl1-mesa-dev", "libgles2-mesa-dev"):
            self.assertIn(package, lists["drm"].split())
        self.assertNotIn("x11", lists["drm"].lower())

    def test_every_shell_parses_install_sh(self):
        for shell in LauncherTest.shells(self):
            with self.subTest(shell=shell):
                got = subprocess.run([shell, "-n", str(INSTALL_SH)], capture_output=True,
                                     text=True)
                self.assertEqual(got.returncode, 0, got.stderr)

    def test_shellcheck_reads_install_sh_as_posix_sh(self):
        if shutil.which("shellcheck") is None:
            if IN_BUILD_IMAGE:
                self.fail("shellcheck is missing inside the build image")
            self.skipTest("shellcheck not installed")
        got = subprocess.run(["shellcheck", "-s", "sh", str(INSTALL_SH)], capture_output=True,
                             text=True)
        self.assertEqual(got.returncode, 0, got.stdout)

    def test_install_ps1_is_ascii_crlf_and_never_exits(self):
        """Under `irm | iex` an exit closes the window the user typed into."""
        data = INSTALL_PS1.read_bytes()
        self.assertTrue(data.isascii())
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        eol = subprocess.run(["git", "-c", "safe.directory=*", "check-attr", "eol", "--",
                              "tools/install.ps1"], cwd=REPO, capture_output=True, text=True)
        self.assertIn("eol: crlf", eol.stdout)
        if b"\r\n" in data:   # a checkout made with the attribute
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        code = [line for line in data.decode().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
        # The statement, not Python's sys.exit( inside the probe's string.
        exits = [line for line in code if re.search(r"(?i)(?<![\w.$-])exit\b(?!\s*\()", line)]
        self.assertEqual(exits, [])
        self.assertEqual((code[0].strip(), code[-1].strip()), ("& {", "}"),
                         "all of it is one script block, so iex leaves no variable behind")
        self.assertGreaterEqual(sum("throw " in line for line in code), 4)

    def test_pwsh_parses_install_ps1_when_there(self):
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("pwsh not installed; the Windows job runs it for real")
        got = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command",
                              "$t = $null; $e = $null; [void][System.Management.Automation."
                              f"Language.Parser]::ParseFile('{INSTALL_PS1}', [ref]$t, [ref]$e); "
                              "$e.Count"], capture_output=True, text=True)
        self.assertEqual(got.stdout.strip(), "0", got.stdout + got.stderr)


class InstallPs1UnderIexTest(InstallFixture):
    """install.ps1 the way `irm | iex` runs it, where a pwsh is at hand. On
    Linux a stand-in rmp.cmd (an executable sh script) records what it was
    asked; the Windows job runs the real one, the registry and cmd.exe."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("pwsh") is None:
            raise unittest.SkipTest("pwsh not installed; the Windows job runs install.ps1")
        super().setUpClass()
        fake = cls.src / "rmp.cmd"
        fake.write_text('#!/bin/sh\necho "rmp.cmd $*" >> "$LOCALAPPDATA/calls.txt"\n')
        fake.chmod(0o755)
        git_in(cls.src, cls.git_env, "add", "-A")
        git_in(cls.src, cls.git_env, "commit", "-q", "-m", "a stand-in rmp.cmd")

    def iex(self, local: Path, path=None):
        env = dict(os.environ, **self.git_env, LOCALAPPDATA=str(local),
                   RMP_INSTALL_SOURCE=str(self.src))
        if path:
            env["PATH"] = path
        return subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-Command",
                               f"Get-Content -Raw '{INSTALL_PS1}' | Invoke-Expression; "
                               "'RMP_AFTER_IEX'"], capture_output=True, text=True, env=env,
                              timeout=180)

    def test_it_returns_to_its_caller_and_runs_install_then_update(self):
        local = self.fresh("local")
        got = self.iex(local)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertTrue(got.stdout.rstrip().endswith("RMP_AFTER_IEX"), got.stdout)
        self.assertTrue((local / "rmp" / ".git").is_dir())
        self.assertEqual((local / "calls.txt").read_text(), "rmp.cmd install\n")
        again = self.iex(local)
        self.assertTrue(again.stdout.rstrip().endswith("RMP_AFTER_IEX"), again.stdout)
        self.assertEqual((local / "calls.txt").read_text(),
                         "rmp.cmd install\nrmp.cmd update\nrmp.cmd install\n")

    def test_without_git_it_throws_and_clones_nothing(self):
        local = self.fresh("local")
        folder = tool_folder(self.tmp / f"ps-nogit{self.count}", without=("git",))
        got = self.iex(local, path=f"{folder}{os.pathsep}{Path(shutil.which('pwsh')).parent}")
        self.assertNotEqual(got.returncode, 0)
        self.assertNotIn("RMP_AFTER_IEX", got.stdout)
        self.assertIn("winget install --id Git.Git -e", got.stdout)
        self.assertFalse((local / "rmp").exists())


class UpdateTest(unittest.TestCase):
    """`rmp update`, on a clone made by git: main moves forward to origin's,
    or nothing moves and it says why."""

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.env = git_identity(self.tmp)
        self.src = make_framework_source(self.tmp / "src", self.env)
        git_in(self.tmp, self.env, "clone", "-q", str(self.src), "clone")
        self.clone = self.tmp / "clone"

    def tearDown(self):
        self._tmp.cleanup()

    def update(self, clone=None):
        return subprocess.run([sys.executable, str((clone or self.clone) / "tools" / "rmp.py"),
                               "update"], cwd=self.tmp, capture_output=True, text=True,
                              env=dict(os.environ, **self.env), stdin=subprocess.DEVNULL)

    def head(self, where=None):
        return git_in(where or self.clone, self.env, "rev-parse", "HEAD")

    def commit_in(self, where, name="NEWS"):
        (where / name).write_text("more\n")
        git_in(where, self.env, "add", name)
        git_in(where, self.env, "commit", "-q", "-m", name)

    def refused(self, *says):
        before = self.head()
        got = self.update()
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        for text in says:
            self.assertIn(text, got.stdout)
        self.assertEqual(self.head(), before, "it moved anyway")

    def test_up_to_date_says_so(self):
        got = self.update()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        short = git_in(self.clone, self.env, "rev-parse", "--short", "HEAD")
        self.assertIn(f"up to date at {short}", got.stdout)

    def test_a_new_commit_on_origin_is_a_fast_forward_and_says_from_what_to_what(self):
        before = git_in(self.clone, self.env, "rev-parse", "--short", "HEAD")
        self.commit_in(self.src)
        self.commit_in(self.src, "MORE")
        got = self.update()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.head(), self.head(self.src))
        after = git_in(self.clone, self.env, "rev-parse", "--short", "HEAD")
        self.assertIn(f"updated  {before} -> {after}, 2 commit(s)", got.stdout)
        self.assertEqual(len(git_in(self.clone, self.env, "log", "--merges", "--oneline")), 0)

    def test_changes_of_its_own_are_refused(self):
        self.commit_in(self.src)
        (self.clone / "rmp.cmd").write_text("changed\n")
        self.refused("changes of its own", "rmp.cmd", "stash")

    def test_an_untracked_file_is_no_change(self):
        self.commit_in(self.src)
        (self.clone / "notes.txt").write_text("mine\n")
        got = self.update()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(self.head(), self.head(self.src))

    def test_another_branch_or_no_branch_is_refused(self):
        self.commit_in(self.src)
        git_in(self.clone, self.env, "switch", "-q", "-c", "topic")
        self.refused("is on topic", "only moves main", "switch main")
        git_in(self.clone, self.env, "switch", "-q", "--detach", "main")
        self.refused("a detached HEAD")

    def test_no_origin_is_refused(self):
        git_in(self.clone, self.env, "remote", "remove", "origin")
        self.refused("no origin", f"remote add origin {rmp.FRAMEWORK_URL}")

    def test_commits_origin_does_not_have_are_never_merged(self):
        self.commit_in(self.clone, "LOCAL")
        self.refused("1 commit(s) that origin's main does not", "never merges")
        self.commit_in(self.src)    # diverged, not only ahead
        self.refused("never merges")

    def test_an_unreachable_origin_is_refused(self):
        git_in(self.clone, self.env, "remote", "set-url", "origin", str(self.tmp / "gone"))
        self.refused("could not fetch main from origin")

    def test_a_copy_that_is_not_a_clone_is_refused(self):
        copy = self.tmp / "copy"
        shutil.copytree(self.clone, copy, ignore=shutil.ignore_patterns(".git"))
        got = self.update(copy)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("is not a git clone", got.stdout)

    def test_a_games_copy_refuses_install_and_update(self):
        """A game keeps the framework it was made with: its own tools/rmp.py
        never moves it, and never puts itself on PATH."""
        game = fake_project(self.tmp / "game")
        shutil.copy2(RMP_PY, game / "tools" / "rmp.py")
        for command in ("update", "install"):
            with self.subTest(command=command):
                got = subprocess.run([sys.executable, str(game / "tools" / "rmp.py"), command],
                                     cwd=game, capture_output=True, text=True,
                                     env=dict(os.environ, HOME=str(self.tmp / "home")))
                self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
                self.assertIn("belongs to the game", got.stdout)
                self.assertFalse((self.tmp / "home").exists())


class GlobalCommandsTest(unittest.TestCase):
    """new, install and update are run by the rmp they are typed into, never
    handed to the game's copy that a framework rmp hands everything else to."""

    def test_they_are_three_and_need_no_project(self):
        self.assertEqual(rmp.GLOBAL_COMMANDS, ("new", "install", "update"))
        for name in rmp.GLOBAL_COMMANDS:
            with self.subTest(command=name):
                self.assertFalse(rmp.COMMANDS[name].needs_project)
                self.assertFalse(rmp.COMMANDS[name].framework_only)

    def test_none_of_them_is_delegated_inside_a_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = DelegationTest.game_with_recording_rmp(self, tmp)
            for name in rmp.GLOBAL_COMMANDS:
                with self.subTest(command=name):
                    got = DelegationTest.run_in(self, game, name, "--help")
                    self.assertNotIn('"argv"', got.stdout)
                    self.assertTrue(got.stdout.startswith(f"rmp {rmp.COMMANDS[name].usage}"),
                                    got.stdout + got.stderr)
            got = DelegationTest.run_in(self, game, "build", "--help")
            self.assertIn('"argv"', got.stdout, "and everything else still is")


@contextlib.contextmanager
def environment(**values):
    """os.environ with these set (None: removed), for an in-process main()."""
    saved = dict(os.environ)
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


class InstallCommandTest(unittest.TestCase):
    """`rmp install` in-process, run by this framework: the POSIX link and the
    rc file, and the Windows shim and User PATH with the registry stood in."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.link = self.home / ".local" / "bin" / "rmp"

    def tearDown(self):
        self._tmp.cleanup()

    def run_install(self, *args, path=None, shell="/bin/zsh"):
        with environment(HOME=str(self.home), PATH=path or "/usr/bin:/bin", SHELL=shell,
                         ZDOTDIR=None, ENV=None, XDG_CONFIG_HOME=None):
            return call(["install", *args])

    def test_it_links_this_frameworks_launcher(self):
        code, out, err = self.run_install()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(Path(os.readlink(self.link)), REPO / "rmp")
        self.assertIn("linked   ~/.local/bin/rmp ->", out)
        self.assertEqual((self.home / ".zshrc").read_text().count(rmp.RC_BEGIN), 1)
        self.assertIn("open a new terminal", out)

    def test_something_else_in_the_way_is_refused_and_force_replaces_it(self):
        self.link.parent.mkdir(parents=True)
        for kind in ("file", "link", "dangling", "loop"):
            with self.subTest(kind=kind):
                if self.link.is_symlink() or self.link.exists():
                    self.link.unlink()
                if kind == "file":
                    self.link.write_text("#!/bin/sh\necho mine\n")
                elif kind == "link":
                    self.link.symlink_to(self.tmp / "other")
                    (self.tmp / "other").write_text("x")
                elif kind == "dangling":
                    self.link.symlink_to(self.tmp / "gone")
                else:   # Python 3.12's resolve() raises on it
                    self.link.symlink_to(self.tmp / "loop")
                    (self.tmp / "loop").symlink_to(self.link)
                code, out, _ = self.run_install()
                self.assertEqual(code, 1, out)
                self.assertIn("install force", out)
                self.assertNotEqual(os.readlink(self.link) if self.link.is_symlink() else "",
                                    str(REPO / "rmp"))
                code, out, _ = self.run_install("force")
                self.assertEqual(code, 0, out)
                self.assertEqual(Path(os.readlink(self.link)), REPO / "rmp")

    def test_a_link_that_ends_at_this_launcher_is_already_installed(self):
        self.link.parent.mkdir(parents=True)
        hop = self.tmp / "hop"
        hop.symlink_to(REPO / "rmp")
        self.link.symlink_to(hop)
        code, out, _ = self.run_install()
        self.assertEqual(code, 0, out)
        self.assertIn("is this framework's rmp", out)
        self.assertEqual(os.readlink(self.link), str(hop))

    def test_on_path_already_it_writes_no_rc_file_and_names_a_shadowing_rmp(self):
        other = self.tmp / "first"
        other.mkdir()
        (other / "rmp").write_text("#!/bin/sh\n")
        (other / "rmp").chmod(0o755)
        bin_dir = self.home / ".local" / "bin"
        loop = self.tmp / "loop"    # a PATH entry Python 3.12 cannot resolve
        loop.symlink_to(loop)
        code, out, _ = self.run_install(path=f"{loop}{os.pathsep}{other}{os.pathsep}{bin_dir}/")
        self.assertEqual(code, 0, out)
        self.assertEqual([p.name for p in self.home.iterdir()], [".local"])
        self.assertIn(f"another rmp comes first on PATH: {other / 'rmp'}", out)
        code, out, _ = self.run_install(path=str(bin_dir))
        self.assertNotIn("another rmp", out)
        self.assertIn("rmp is ready", out)

    def test_the_rc_block_goes_in_once_and_after_what_is_there(self):
        rc = self.tmp / "rc"
        rc.write_text("alias x=y")     # no newline at the end
        self.assertTrue(rmp.add_rc_block(rc, "sh"))
        self.assertFalse(rmp.add_rc_block(rc, "sh"))
        self.assertEqual(rc.read_text(), f"alias x=y\n\n{rmp.RC_BEGIN}\n{rmp.RC_LINES['sh']}\n"
                                         f"{rmp.RC_END}\n")
        real = self.tmp / "dotfiles" / "zshrc"
        real.parent.mkdir()
        real.write_text("# mine\n")
        linked = self.tmp / ".zshrc"
        linked.symlink_to(real)
        self.assertTrue(rmp.add_rc_block(linked, "sh"))
        self.assertTrue(linked.is_symlink(), "the dotfiles link was replaced by a file")
        self.assertIn(rmp.RC_BEGIN, real.read_text())

    def test_a_bash_on_a_mac_keeps_the_file_its_login_already_reads(self):
        home = self.tmp / "mac"
        home.mkdir()
        self.assertEqual(rmp.rc_file(home, {"SHELL": "/bin/bash"}, "Darwin")[0],
                         home / ".bash_profile")
        for name in (".profile", ".bash_login", ".bash_profile"):
            (home / name).write_text("")
            with self.subTest(exists=name):
                self.assertEqual(rmp.rc_file(home, {"SHELL": "/bin/bash"}, "Darwin")[0],
                                 home / name)
        self.assertEqual(rmp.rc_file(home, {"SHELL": "/usr/local/bin/bash"}, "Linux")[0],
                         home / ".bashrc")
        self.assertEqual(rmp.rc_file(home, {"SHELL": "/bin/ksh", "ENV": "relative"}, "OpenBSD"),
                         (home / ".profile", "sh"))
        self.assertEqual(rmp.rc_file(home, {"SHELL": "/bin/ksh", "ENV": "~/.kshrc"}, "OpenBSD"),
                         (home / ".kshrc", "sh"))

    @contextlib.contextmanager
    def registry(self, value="", kind=2):
        state = {"value": value, "kind": kind, "writes": [], "broadcasts": 0}
        saved = (rmp.user_path_read, rmp.user_path_write, rmp.broadcast_environment,
                 rmp.on_windows)

        def write(new, new_kind):
            state["writes"].append((new, new_kind))
            state["value"], state["kind"] = new, new_kind

        def broadcast():
            state["broadcasts"] += 1
        rmp.user_path_read = lambda: (state["value"], state["kind"])
        rmp.user_path_write = write
        rmp.broadcast_environment = broadcast
        rmp.on_windows = lambda: True
        try:
            yield state
        finally:
            (rmp.user_path_read, rmp.user_path_write, rmp.broadcast_environment,
             rmp.on_windows) = saved

    def run_windows(self, *args, local=None):
        local = local or str(self.tmp / "Local")
        with environment(LOCALAPPDATA=local, HOME=str(self.home)):
            return call(["install", *args])

    def test_windows_writes_a_cmd_shim_and_appends_its_folder_to_the_user_path(self):
        folder = self.tmp / "Local" / "Programs" / "rmp"
        for kind in (2, 1):   # REG_EXPAND_SZ, REG_SZ: kept as they were
            with self.subTest(kind=kind), self.registry(r"%USERPROFILE%\bin;C:\tools", kind) as reg:
                code, out, _ = self.run_windows()
                self.assertEqual(code, 0, out)
                self.assertEqual(reg["writes"], [(rf"%USERPROFILE%\bin;C:\tools;{folder}", kind)])
                self.assertEqual(reg["broadcasts"], 1)
                shim = (folder / "rmp.cmd").read_bytes()
                self.assertEqual(shim, rmp.shim_text(REPO).encode("ascii"))
                self.assertIn(f'call "{REPO / "rmp.cmd"}" %*\r\n'.encode(), shim)
                self.assertTrue(shim.endswith(b"exit /b %ERRORLEVEL%\r\n"))
                self.assertNotIn(b"\n", shim.replace(b"\r\n", b""))
                self.assertFalse(self.link.exists(), "the POSIX link on Windows")
                code, out, _ = self.run_windows()
                self.assertEqual(len(reg["writes"]), 1, "a second run wrote the PATH again")
                self.assertEqual(reg["broadcasts"], 1)
                self.assertIn("is on your user PATH", out)
            (folder / "rmp.cmd").unlink()

    def test_windows_knows_its_folder_however_the_path_spells_it(self):
        local = str(self.tmp / "Local")
        folder = f"{local}/Programs/rmp"
        for spelling in (folder.upper(), folder + "\\", folder.replace("/", "\\"),
                         "%LOCALAPPDATA%/Programs/rmp", f'"{folder}"'):
            with self.subTest(spelling=spelling), self.registry(f"C:\\x;{spelling};") as reg:
                code, out, _ = self.run_windows(local=local)
                self.assertEqual(code, 0, out)
                self.assertEqual(reg["writes"], [])
        with self.registry("") as reg:
            self.run_windows(local=local)
            self.assertEqual(reg["writes"], [(str(Path(folder)), 2)])

    def test_windows_refuses_another_shim_without_force_and_a_missing_localappdata(self):
        folder = self.tmp / "Local" / "Programs" / "rmp"
        folder.mkdir(parents=True)
        (folder / "rmp.cmd").write_text("@echo off\r\necho mine\r\n")
        with self.registry() as reg:
            code, out, _ = self.run_windows()
            self.assertEqual(code, 1, out)
            self.assertIn("install force", out)
            self.assertEqual(reg["writes"], [])
            code, out, _ = self.run_windows("force")
            self.assertEqual(code, 0, out)
            self.assertEqual((folder / "rmp.cmd").read_bytes().decode("ascii"),
                             rmp.shim_text(REPO))
        with self.registry() as reg, environment(LOCALAPPDATA=None):
            code, out, _ = call(["install"])
            self.assertEqual(code, 1)
            self.assertIn("LOCALAPPDATA is not set", out)

    def test_a_shim_names_its_folder_by_variable_and_refuses_what_cmd_cannot_read(self):
        """cmd.exe reads a .cmd in the console's code page: an accented user
        name has to reach it through %LOCALAPPDATA%, not spelled out."""
        user = "/x/Jos\u00e9"
        with environment(LOCALAPPDATA=f"{user}/Local", USERPROFILE=user):
            text = rmp.shim_text(Path(f"{user}/Local/rmp"))
            self.assertIn('call "%LOCALAPPDATA%/rmp/rmp.cmd" %*', text)
            self.assertTrue(text.isascii())
            self.assertIn('call "%USERPROFILE%/src/rmp/rmp.cmd" %*',
                          rmp.shim_text(Path(f"{user}/src/rmp")))
            with self.assertRaises(rmp.Refused):
                rmp.shim_text(Path("/elsewhere/Jos\u00e9/rmp"))
        with environment(LOCALAPPDATA="/x/Local", USERPROFILE=None):
            # A name that only starts like the folder is another folder.
            self.assertIn('call "/x/LocalOther/rmp/rmp.cmd" %*',
                          rmp.shim_text(Path("/x/LocalOther/rmp")))


class InstallerCiTest(unittest.TestCase):
    """The installers run for real where they are meant to: install.ps1 under
    iex in the Windows job, install.sh under /bin/sh and zsh on the Mac. Both
    steps are the framework's: a game has no installer of its own."""

    def step(self, workflow, job, needle):
        steps = load_workflow(self, workflow)["jobs"][job]["steps"]
        found = [s for s in steps if needle in str(s.get("run", ""))]
        self.assertEqual(len(found), 1, f"{workflow}: {job} has no step running {needle}")
        self.assertTrue(gated(found[0].get("if")), f"{workflow}: the {needle} step is not gated")
        return code_lines(found[0]["run"])

    def test_apple_is_told_which_it_is(self):
        apple = load_workflow(self, "_apple.yml")
        on = apple.get("on", apple.get(True))
        spec = on["workflow_call"]["inputs"]["framework"]
        self.assertEqual((spec["type"], spec["required"], "default" in spec),
                         ("boolean", True, False))
        ci = load_workflow(self, "ci.yml")["jobs"]["apple"]["with"]["framework"]
        self.assertEqual(ci, "${{ needs.config.outputs.framework == 'true' }}")
        canary = load_workflow(self, "canary.yml")["jobs"]["apple"]["with"]["framework"]
        self.assertIs(canary, True)

    def test_the_mac_runs_install_sh_under_sh_and_zsh_from_stdin(self):
        steps = load_workflow(self, "_apple.yml")["jobs"]["macos"]["steps"]
        self.assertEqual([s["run"].strip() for s in steps if "rmp ci" in str(s.get("run"))],
                         ["./rmp ci apple macos"])
        code = (REPO / "tools" / "ci" / "apple.sh").read_text()
        body = re.search(r"(?ms)^install_sh\(\) \{\n.*?^\}\n", code).group(0)
        run = code_lines(body)
        # The framework's alone: a game's CI does not reach it.
        self.assertIn("tools/install.sh", run)
        self.assertNotIn("tools/install.sh", code_lines(game_view(body)))
        for needle in ("/bin/sh", "zsh", "RMP_INSTALL_TAIL", "RMP_INSTALL_SOURCE", "HOME=",
                       "git archive", ".bash_profile", ".zshrc", "help"):
            with self.subTest(needle=needle):
                self.assertIn(needle, run)

    def test_windows_runs_install_ps1_under_iex_in_both_powershells(self):
        steps = load_workflow(self, "_windows.yml")["jobs"]["rmp"]["steps"]
        self.assertEqual([s["run"].strip() for s in steps if "rmp.ps1 ci" in str(s.get("run"))],
                         ["./rmp.ps1 ci windows_native rmp"])
        body = ps1_job_body("rmp")
        run = code_lines(body)
        # The framework's alone: a game's CI does not reach it.
        self.assertIn("install.ps1", run)
        self.assertNotIn("install.ps1", code_lines(game_view(body + "}\n")))
        for needle in ("Invoke-Expression", "RMP_AFTER_IEX", "'powershell', 'pwsh'",
                       "LOCALAPPDATA", "RMP_INSTALL_SOURCE", "git archive",
                       "HKCU:\\Environment", "GetValueKind", "cmd /c rmp help", "where rmp"):
            with self.subTest(needle=needle):
                self.assertIn(needle, run)


# ---------------------------------------------------------------------------
# A Linux console with no desktop: DRM/KMS instead of a window
# ---------------------------------------------------------------------------

def setUpModule():
    """Every test that builds decides desktop or DRM/KMS for itself. Without
    this they would follow the session they run in, and `rmp test` started
    from a console would expect build/debug-drm everywhere a test says
    build/debug."""
    global _DRM_BEFORE
    _DRM_BEFORE = os.environ.get(rmp.DRM_ENV)
    os.environ[rmp.DRM_ENV] = "0"


def tearDownModule():
    if _DRM_BEFORE is None:
        os.environ.pop(rmp.DRM_ENV, None)
    else:
        os.environ[rmp.DRM_ENV] = _DRM_BEFORE


_DRM_BEFORE = None


@contextlib.contextmanager
def console(drm="1", system="Linux", euid=1000, dev=None, master=lambda card: True,
            access=lambda path, mode: True, terminal=None, stdin=None,
            resources=lambda card: True):
    """main() on a Linux console: RMP_DRM decides (None: unset, and then
    `terminal` and the environment do), with a /dev of the test's making and
    the doors to the real one stood in for."""
    with tempfile.TemporaryDirectory() as tmp, environment(**{rmp.DRM_ENV: drm}), \
            unittest.mock.patch.object(rmp, "system_name", lambda: system), \
            unittest.mock.patch.object(rmp, "effective_uid", lambda: euid), \
            unittest.mock.patch.object(rmp, "terminal_name", lambda: terminal), \
            unittest.mock.patch.object(rmp, "drm_master", master), \
            unittest.mock.patch.object(rmp, "drm_resources", resources), \
            unittest.mock.patch.object(rmp, "node_access", access), \
            unittest.mock.patch.object(rmp, "GAME_STDIN", -1 if stdin is None else stdin):
        root = Path(tmp) / "dev"
        if dev is None:
            dev = fake_dev(root)
        with unittest.mock.patch.object(rmp, "DEV", dev):
            yield dev


def fake_dev(root: Path, cards=("card0", "card1"), events=12) -> Path:
    """A /dev with the nodes a DRM/KMS game opens, as plain files: the cards,
    a render node and by-path links that are not cards, and event devices
    beside the mouse0 and js0 that are not events."""
    (root / "dri" / "by-path").mkdir(parents=True)
    (root / "input" / "by-id").mkdir(parents=True)
    for name in (*cards, "renderD128"):
        (root / "dri" / name).write_text("")
    if cards:
        (root / "dri" / "by-path" / "pci-0000:00:02.0-card").symlink_to(root / "dri" / cards[0])
    for n in range(events):
        (root / "input" / f"event{n}").write_text("")
    (root / "input" / "mouse0").write_text("")
    (root / "input" / "js0").write_text("")
    return root


class SessionTest(unittest.TestCase):
    """Desktop or DRM/KMS: Omar's rule (2026-10-11) -- a console when
    XDG_SESSION_TYPE=tty, or with no DISPLAY and no WAYLAND_DISPLAY on a
    virtual console; never over SSH; RMP_DRM=1 or 0 whatever else is true --
    over every combination of what decides it. Seen red with each rule taken
    out of session_of() in turn: SSH, the display before XDG_SESSION_TYPE,
    the empty values, the VT names, the system."""

    VALUES = {
        "DISPLAY": (None, "", ":0", "localhost:10.0"),
        "WAYLAND_DISPLAY": (None, "", "wayland-0"),
        "XDG_SESSION_TYPE": (None, "", "tty", "x11", "wayland", "TTY", "unspecified"),
        "SSH": (None, "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"),
        rmp.DRM_ENV: (None, "", "0", "1"),
    }
    # Every terminal name a session can have, and the three that are a virtual
    # console -- written out, not a pattern, so the test is not the code again.
    TERMINALS = (None, "", "/dev/tty1", "/dev/tty2", "/dev/tty63", "/dev/pts/0",
                 "/dev/pts/12", "/dev/ttyS0", "/dev/ttyUSB0", "/dev/ttyAMA0", "/dev/console",
                 "/dev/tty", "/dev/tty1x", "/dev/vc/1", "tty2")
    VIRTUAL = {"/dev/tty1", "/dev/tty2", "/dev/tty63"}
    SYSTEMS = ("Linux", "Darwin", "FreeBSD", "Windows")

    def expected(self, env, system, terminal):
        """The rule, as the plan states it: True for DRM/KMS, False for the
        desktop, "usage" for a refusal."""
        forced = env.get(rmp.DRM_ENV) or ""
        if forced == "1":
            return True if system == "Linux" else "usage"
        if forced == "0":
            return False
        if system != "Linux":
            return False
        if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
            return False
        if env.get("SSH_CONNECTION") or env.get("SSH_CLIENT") or env.get("SSH_TTY"):
            return False
        if env.get("XDG_SESSION_TYPE") == "tty":
            return True
        return terminal in self.VIRTUAL

    def test_every_combination(self):
        import itertools
        keys = list(self.VALUES)
        cases = wrong = 0
        report = []
        for values in itertools.product(*self.VALUES.values()):
            env = {}
            for key, value in zip(keys, values):
                if key == "SSH":
                    if value:
                        env[value] = "10.0.0.2 51000 10.0.0.1 22"
                elif value is not None:
                    env[key] = value
            for system in self.SYSTEMS:
                for terminal in self.TERMINALS:
                    cases += 1
                    want = self.expected(env, system, terminal)
                    try:
                        got = rmp.session_of(env, system, terminal)
                    except rmp.Usage:
                        got = None
                    ok = (got is None) if want == "usage" else (
                        got is not None and got.drm is want)
                    # What decided it is said when it is DRM/KMS; and SSH with no
                    # display is said too, because it may surprise.
                    if ok and got is not None and got.drm:
                        ok = bool(got.why)
                    if ok and got is not None and want is False and system == "Linux" and \
                            not env.get(rmp.DRM_ENV) and not env.get("DISPLAY") and \
                            not env.get("WAYLAND_DISPLAY") and \
                            any(env.get(v) for v in rmp.SSH_VARS):
                        ok = "SSH" in got.note and f"{rmp.DRM_ENV}=1" in got.note
                    if not ok:
                        wrong += 1
                        if len(report) < 10:
                            report.append(f"{env} {system} {terminal!r}: want {want}, got {got}")
        self.assertEqual(wrong, 0, "\n".join(report))
        self.assertEqual(cases, 4 * 3 * 7 * 4 * 4 * len(self.SYSTEMS) * len(self.TERMINALS))

    def test_the_sessions_people_have(self):
        S = rmp.session_of
        tty = {"XDG_SESSION_TYPE": "tty"}
        # Omar at Ctrl+Alt+F3, logged in by logind.
        got = S(dict(tty, TERM="linux"), "Linux", "/dev/tty3")
        self.assertTrue(got.drm)
        self.assertEqual(got.why, "XDG_SESSION_TYPE=tty")
        # A console with no logind: a getty of its own, a minimal system.
        got = S({}, "Linux", "/dev/tty2")
        self.assertTrue(got.drm)
        self.assertIn("/dev/tty2 is a virtual console", got.why)
        # tmux started on that console: a pts, and logind's word still says tty.
        self.assertTrue(S(dict(tty, TMUX="/tmp/tmux-1000/default,1,0"), "Linux",
                          "/dev/pts/4").drm)
        # A terminal on a Wayland or X11 desktop.
        for env in ({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1",
                     "DISPLAY": ":1"}, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}):
            got = S(env, "Linux", "/dev/pts/2")
            self.assertFalse(got.drm)
            self.assertEqual(got.note, "")
        # startx from a console keeps XDG_SESSION_TYPE=tty inside X.
        self.assertFalse(S(dict(tty, DISPLAY=":0"), "Linux", "/dev/pts/0").drm)
        # SSH: logind says tty for it too, and it is not a console.
        got = S(dict(tty, SSH_CONNECTION="10.0.0.2 51000 10.0.0.1 22",
                     SSH_TTY="/dev/pts/0"), "Linux", "/dev/pts/0")
        self.assertFalse(got.drm)
        self.assertIn("logged in over SSH (SSH_CONNECTION is set), with no display", got.note)
        self.assertIn("RMP_DRM=1", got.note)
        # SSH with X forwarding has a display, and says nothing.
        got = S(dict(tty, SSH_CONNECTION="x", DISPLAY="localhost:10.0"), "Linux", "/dev/pts/0")
        self.assertFalse(got.drm)
        self.assertEqual(got.note, "")
        # CI: no terminal, no display, nothing to say.
        got = S({}, "Linux", None)
        self.assertFalse(got.drm)
        self.assertEqual(got.note, "")
        # A container started with -t: a pts and no display.
        got = S({}, "Linux", "/dev/pts/0")
        self.assertFalse(got.drm)
        self.assertIn("/dev/pts/0 is not a virtual console", got.note)
        # The override, both ways, and for CI.
        got = S({rmp.DRM_ENV: "1"}, "Linux", None)
        self.assertTrue(got.drm)
        self.assertEqual(got.why, "RMP_DRM=1")
        self.assertTrue(S(dict(tty, SSH_TTY="x", DISPLAY=":0", RMP_DRM="1"), "Linux", None).drm)
        self.assertFalse(S(dict(tty, RMP_DRM="0"), "Linux", "/dev/tty1").drm)
        self.assertFalse(S({rmp.DRM_ENV: "0"}, "Darwin", None).drm)
        self.assertFalse(S({rmp.DRM_ENV: ""}, "Linux", "/dev/pts/1").drm)

    def test_an_override_that_is_neither_is_refused_by_value(self):
        for value in ("yes", "true", "on", "2", " 1", "1 ", "drm", "-1", "01"):
            with self.subTest(value=value):
                with self.assertRaises(rmp.Usage) as caught:
                    rmp.session_of({rmp.DRM_ENV: value}, "Linux", "/dev/tty1")
                self.assertIn(repr(value), str(caught.exception))
                self.assertIn("1 builds for DRM/KMS", str(caught.exception))
        with self.assertRaises(rmp.Usage) as caught:
            rmp.session_of({rmp.DRM_ENV: "1"}, "Darwin", None)
        self.assertIn("DRM/KMS is a Linux backend, and this is Darwin", str(caught.exception))
        # Through main(): exit 2, said once, and nothing built.
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with console(drm="maybe"), recording() as rec, quiet():
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = rmp.main(["build"], cwd=game)
            self.assertEqual(code, 2)
            self.assertIn("RMP_DRM='maybe'", err.getvalue())
            self.assertEqual(rec.calls, [])

    def test_only_linux_is_asked_for_its_terminal(self):
        """Windows has no os.ttyname(): asking it there was an AttributeError out
        of every `rmp build`. Seen red with the terminal asked before the system."""
        def no_terminal():
            raise AssertionError("the terminal was asked on a system that is not Linux")
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            for system in ("Windows", "Darwin", "FreeBSD"):
                with self.subTest(system=system), console(drm=None, system=system), \
                        unittest.mock.patch.object(rmp, "terminal_name", no_terminal), \
                        recording(CommandSequenceTest.NAME) as rec, quiet():
                    self.assertEqual(rmp.main(["build"], cwd=game), 0)
                    self.assertEqual(rec.calls[0][0], ["cmake", "--preset", "debug"])
        with unittest.mock.patch.object(rmp.os, "ttyname", None, create=True):
            del rmp.os.ttyname
            self.assertIsNone(rmp.terminal_name())

    def test_the_decision_is_said_once_and_only_when_it_is_news(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with console(drm=None, terminal="/dev/tty2"), environment(
                    DISPLAY=None, WAYLAND_DISPLAY=None, XDG_SESSION_TYPE="tty",
                    SSH_CONNECTION=None, SSH_CLIENT=None, SSH_TTY=None), \
                    recording(CommandSequenceTest.NAME), quiet() as out:
                self.assertEqual(rmp.main(["run"], cwd=game), 0)
            said = out.getvalue()
            self.assertEqual(said.count("  console  "), 1, said)
            self.assertIn("XDG_SESSION_TYPE=tty: building for DRM/KMS, in build/debug-drm and "
                          "build/release-drm (RMP_DRM=0 for the desktop)", said)
            with console(drm=None, terminal="/dev/pts/1"), environment(
                    DISPLAY=":0", XDG_SESSION_TYPE="x11"), \
                    recording(CommandSequenceTest.NAME), quiet() as out:
                self.assertEqual(rmp.main(["build"], cwd=game), 0)
            self.assertNotIn("console", out.getvalue())
            self.assertNotIn("note", out.getvalue())


class TerminalNameTest(unittest.TestCase):
    """The terminal rmp was started from, read off a real pseudo-terminal: a
    pts here, since nothing in a test may be a virtual console."""

    SCRIPT = ("import importlib.util, sys\n"
              "spec = importlib.util.spec_from_file_location('r', sys.argv[1])\n"
              "r = importlib.util.module_from_spec(spec); spec.loader.exec_module(r)\n"
              "print(repr(r.terminal_name()))\n")

    def ask(self, stdin, controlling=None):
        def setup():
            os.setsid()
            if controlling is not None:
                # The first terminal a session leader opens is its controlling one.
                os.close(os.open(controlling, os.O_RDWR))
        got = subprocess.run([sys.executable, "-c", self.SCRIPT, str(RMP_PY)], stdin=stdin,
                             capture_output=True, text=True, preexec_fn=setup, timeout=30)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout.strip()

    def setUp(self):
        if os.name == "nt":
            self.skipTest("no terminals of this kind on Windows")

    def test_stdin_first_then_the_controlling_terminal_then_none(self):
        main, sub = os.openpty()
        try:
            name = os.ttyname(sub)
            self.assertEqual(self.ask(sub), repr(name))
            with open(os.devnull, "rb") as null:
                self.assertEqual(self.ask(null), "None")
                # `rmp run < /dev/null` on a console still has the console.
                self.assertEqual(self.ask(null, controlling=name), repr(name))
        finally:
            os.close(main)
            os.close(sub)


    def test_the_controlling_terminal_is_named_from_its_device_number(self):
        """/proc/self/stat's tty_nr, the seventh field -- after a name that may
        hold spaces and parentheses of its own."""
        cases = ((os.makedev(4, 3), "/dev/tty3"), (os.makedev(4, 63), "/dev/tty63"),
                 (os.makedev(4, 64), "/dev/char/4:64"),  # ttyS0: a serial line, not a VT
                 (os.makedev(136, 5), "/dev/pts/5"), (os.makedev(137, 2), "/dev/pts/258"),
                 (os.makedev(5, 1), "/dev/char/5:1"), (0, None))
        with tempfile.TemporaryDirectory() as tmp:
            stat = Path(tmp) / "stat"
            for number, want in cases:
                with self.subTest(want=want):
                    stat.write_text(f"4242 (my game) (x)) S 1 4242 4242 {number} 4242 4194560 0\n")
                    self.assertEqual(rmp.controlling_terminal(stat), want)
            for text in ("", "4242 (rmp", "4242 (rmp) S 1 2 3\n", "4242 (rmp) S 1 2 3 x 5\n"):
                with self.subTest(text=text):
                    stat.write_text(text)
                    self.assertIsNone(rmp.controlling_terminal(stat))
            self.assertIsNone(rmp.controlling_terminal(Path(tmp) / "nothing"))
        for number, want in cases:
            if want and want.startswith("/dev/tty"):
                self.assertTrue(rmp.is_virtual_console(want), want)
            elif want:
                self.assertFalse(rmp.is_virtual_console(want), want)


class ConsoleFoldersTest(unittest.TestCase):
    """On a console every debug and release build is the -drm one: its preset,
    its folder, the programs it made. Seen red with build() still asking for
    the debug preset, and with run_step's build/debug/ not rewritten."""

    def run_cmd(self, argv, drm="1", cwd=REPO, **kw):
        with console(drm=drm, **kw), windows(False), \
                recording(CommandSequenceTest.NAME) as rec, quiet() as out, \
                unittest.mock.patch.object(rmp, "find_bash", lambda: "bash"):
            code = rmp.main(argv, cwd=cwd)
        return code, [c for c, _ in rec.calls if "--print-name" not in " ".join(c)], \
            out.getvalue()

    def test_build_run_pack_and_release_each_in_its_drm_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            code, calls, out = self.run_cmd(["build"], cwd=game)
            self.assertEqual(code, 0, out)
            self.assertEqual(calls, [["cmake", "--preset", "debug-drm"],
                                     ["cmake", "--build", "--preset", "debug-drm", "--target",
                                      "demo"]])
            self.assertIn("built  build/debug-drm/demo", out)
            _, calls, out = self.run_cmd(["build", "release"], cwd=game)
            self.assertEqual(calls, [["cmake", "--preset", "release-drm"],
                                     ["cmake", "--build", "--preset", "release-drm", "--target",
                                      "demo"]])
            self.assertIn("built  build/release-drm/demo", out)
            _, calls, _ = self.run_cmd(["run"], cwd=game)
            self.assertEqual(calls, [["cmake", "--preset", "debug-drm"],
                                     ["cmake", "--build", "--preset", "debug-drm", "--target",
                                      "demo"],
                                     [str(game.resolve() / "build" / "debug-drm" / "demo")]])
            _, calls, _ = self.run_cmd(["pack"], cwd=game)
            self.assertEqual(calls, [["cmake", "--preset", "debug-drm"],
                                     ["cmake", "--build", "--preset", "debug-drm", "--target",
                                      "pack_resources"]])
            # And the desktop's, with the override the other way.
            _, calls, out = self.run_cmd(["build"], drm="0", cwd=game)
            self.assertEqual(calls[0], ["cmake", "--preset", "debug"])
            self.assertNotIn("drm", out)

    def test_the_test_stages_build_and_run_in_the_drm_folder(self):
        debug = REPO / "build" / "debug-drm"
        code, calls, out = self.run_cmd(["test", "layout"])
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [["cmake", "--preset", "debug-drm", "-DBUILD_UI_TESTS=ON"],
                                 ["cmake", "--build", "--preset", "debug-drm", "--target",
                                  "ui_layout_test"],
                                 [str(debug / "ui_layout_test")]])
        _, calls, _ = self.run_cmd(["test", "unit"])
        self.assertIn([str(debug / "unit_test")], calls)
        self.assertIn([str(debug / "game_test")], calls)
        self.assertFalse([c for c in calls if any("build/debug/" in a or a.endswith("build/debug")
                                                  for a in c)], calls)

    def test_an_example_has_a_drm_folder_too(self):
        code, calls, out = self.run_cmd(["example", "games/01_pong"])
        self.assertEqual(calls[0][:5], ["cmake", "-S", ".", "-B", "build/examples-drm"])
        self.assertIn("-DRMP_TARGET_DRM=ON", calls[0])
        self.assertEqual(calls[1], ["cmake", "--build", "build/examples-drm", "--target",
                                    "example_games_01_pong"])
        self.assertEqual(calls[2], [str(REPO / "build" / "examples-drm" /
                                        "example_games_01_pong")])
        _, calls, _ = self.run_cmd(["example", "games/01_pong"], drm="0")
        self.assertEqual(calls[0][:5], ["cmake", "-S", ".", "-B", "build/examples"])
        self.assertNotIn("-DRMP_TARGET_DRM=ON", calls[0])

    def test_the_smoke_boots_from_the_drm_folder_after_the_same_check(self):
        booted = SmokeStepTest.BOOTED
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            answers = {"tools/configure.py --print-name": (0, "demo\n"),
                       str(Path("build") / "debug-drm" / "demo"): (0, booted)}
            with console(), windows(False), recording(answers) as rec, quiet() as out:
                self.assertEqual(rmp.main(["test", "smoke"], cwd=game), 0, )
            self.assertIn("booted and rendered", out.getvalue())
            self.assertEqual(rec.calls[-1], ([str(game.resolve() / "build" / "debug-drm" / "demo")],
                                             {"RAY_TEST_MAX_FRAMES": "10"}))
            with tempfile.TemporaryDirectory() as empty:
                with console(dev=Path(empty)), windows(False), recording(answers) as rec, \
                        quiet() as out:
                    self.assertEqual(rmp.main(["test", "smoke"], cwd=game), 1)
            self.assertIn("there is no", out.getvalue())
            self.assertFalse([c for c, _ in rec.calls if c[0].endswith("demo")])


class ConsoleDevicesTest(unittest.TestCase):
    """`rmp run` on a console asks /dev before it starts the game, and when the
    game would start blind it is refused, saying how to get it to start --
    sudo this once, or the video and input groups for good. Every refusal seen
    red with its check taken out: the game was started, and its screen went
    black on a real console."""

    def run_game(self, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with console(**kw), windows(False), environment(USER="omar"), \
                    recording(CommandSequenceTest.NAME) as rec, quiet() as out:
                code = rmp.main(["run"], cwd=game)
            started = [c for c, _ in rec.calls if c[-1].endswith("/demo")]
            return code, out.getvalue(), started, game.resolve() / "build" / "debug-drm" / "demo"

    def test_everything_within_reach_starts_it(self):
        code, out, started, exe = self.run_game()
        self.assertEqual(code, 0, out)
        self.assertEqual(started, [[str(exe)]])
        self.assertNotIn("FAIL", out)

    def test_cards_nobody_can_open_are_refused_with_both_ways_out(self):
        def access(path, mode):
            return "dri" not in str(path)
        code, out, started, exe = self.run_game(access=access)
        self.assertEqual(code, 1)
        self.assertEqual(started, [], "the game was started anyway")
        self.assertIn("the game could not reach the screen and the keyboard from here", out)
        self.assertIn("/dri/card0  ", out)
        self.assertIn("/dri/card1  ", out)
        self.assertIn("you cannot open it to draw", out)
        self.assertNotIn("renderD128", out)
        self.assertIn(f"  sudo {exe}\n", out)
        self.assertIn("`rmp run sudo`", out)
        self.assertIn("  sudo usermod -aG video,input omar", out)
        self.assertIn("log out\nand in again", out)

    def test_one_card_within_reach_is_enough(self):
        def access(path, mode):
            return Path(path).name != "card0"
        code, out, started, _ = self.run_game(access=access)
        self.assertEqual(code, 0, out)
        self.assertTrue(started)

    def test_input_nobody_can_read_is_refused_and_counted(self):
        def access(path, mode):
            return Path(path).name not in ("event3", "event7", "event10")
        code, out, started, _ = self.run_game(access=access)
        self.assertEqual(code, 1)
        self.assertEqual(started, [])
        self.assertIn("/input/event3  ", out)
        self.assertIn("you cannot read it, and 2 more -- the keyboard, the mouse and the gamepads",
                      out)
        self.assertNotIn("event7  ", out)
        self.assertNotIn("card", out.split("FAIL:", 1)[1].split("Start it")[0])

    def test_no_card_at_all_is_refused_and_says_why(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = fake_dev(Path(tmp) / "dev", cards=())
            code, out, started, _ = self.run_game(dev=dev)
        self.assertEqual(code, 1)
        self.assertEqual(started, [])
        self.assertIn("/dri/card0, card1 or card2, so no screen a game can draw on", out)
        self.assertIn("--device /dev/dri", out)
        self.assertNotIn("usermod", out, "no group gives a card that is not there")

    def test_a_screen_something_else_holds_is_refused_and_sudo_is_not_offered(self):
        code, out, started, _ = self.run_game(master=lambda card: False)
        self.assertEqual(code, 1)
        self.assertEqual(started, [])
        self.assertIn("something else draws on the screen: it is the DRM master of", out)
        self.assertIn("/dri/card1,", out, "card1 is the one raylib takes first")
        self.assertIn("sudo does not help", out)
        self.assertIn("RMP_DRM=0", out)
        self.assertNotIn("usermod", out)

    def test_the_card_raylib_takes_is_the_one_that_counts(self):
        """card1 before card0, as raylib opens them: a free card0 beside a held
        card1 is a game that fails to set a mode -- a Raspberry Pi's card0 is
        its 3D engine, with no screen."""
        asked = []

        def master(card, answers):
            asked.append(card.name)
            return answers.get(card.name)
        for answers, starts in (({"card1": True, "card0": False}, True),
                                ({"card1": None, "card0": False}, True),
                                ({"card1": False, "card0": True}, False)):
            with self.subTest(answers=answers):
                asked.clear()
                code, out, started, _ = self.run_game(master=lambda c, a=answers: master(c, a))
                self.assertEqual(code, 0 if starts else 1, out)
                self.assertEqual(bool(started), starts)
                self.assertEqual(asked, ["card1"])
        # A card1 this user cannot open: card0 is the one raylib gets.
        asked.clear()
        code, out, started, _ = self.run_game(
            access=lambda path, mode: Path(path).name != "card1",
            master=lambda c: master(c, {"card0": False}))
        self.assertEqual(code, 1)
        self.assertEqual(asked, ["card0"])

    def test_a_card_with_no_display_is_passed_over_as_raylib_passes_it(self):
        """raylib takes the first card it can open that answers
        drmModeGetResources(), and only that one: a card1 with no display (a
        Raspberry Pi's 3D engine, a render-only GPU) is passed over for card0.
        The check asked card1, the first this user could open, whether it
        had a display or not -- and vouched for a screen raylib never takes,
        or refused one it does. Seen red: the master was asked of card1."""
        asked = []

        def resources(card, answers):
            asked.append(("resources", card.name))
            return answers.get(card.name, True)

        def master(card, held):
            asked.append(("master", card.name))
            return card.name not in held
        cases = (
            # card1 has no display, card0 has one nobody holds: card0, and it starts.
            ({"card1": False}, (), True, "card0",
             [("resources", "card1"), ("resources", "card0"), ("master", "card0")]),
            # ... and something holds card0: refused, naming card0, not card1.
            ({"card1": False}, ("card0",), False, None,
             [("resources", "card1"), ("resources", "card0"), ("master", "card0")]),
            # card1 has one: card0 is never asked, held or not.
            ({}, ("card0",), True, "card1", [("resources", "card1"), ("master", "card1")]),
            # It cannot be told (another ioctl encoding): taken, as before.
            ({"card1": None}, (), True, "card1", [("resources", "card1"), ("master", "card1")]),
        )
        for answers, held, starts, card, order in cases:
            with self.subTest(answers=answers, held=held):
                asked.clear()
                code, out, started, _ = self.run_game(
                    resources=lambda c, a=answers: resources(c, a),
                    master=lambda c, h=held: master(c, h))
                self.assertEqual(code, 0 if starts else 1, out)
                self.assertEqual(bool(started), starts)
                if order is not None:
                    self.assertEqual(asked, order)
                if card:
                    self.assertIn(f"/dri/{card}, the first card raylib tries that it can "
                                  "open and that has a display", out)
                if not starts:
                    self.assertIn("/dri/card0,", out.split("FAIL:", 1)[1])
                if answers.get("card1") is False and starts:
                    self.assertIn("passed over: ", out)
                    self.assertIn("/dri/card1 has no display: it answers no "
                                  "drmModeGetResources()", out)

    def test_no_card_with_a_display_is_refused_and_sudo_is_not_offered(self):
        """Every card raylib tries opens and none has a display: no screen,
        for root too -- a GPU with no display engine, or nomodeset."""
        code, out, started, _ = self.run_game(resources=lambda card: False)
        self.assertEqual(code, 1, out)
        self.assertEqual(started, [])
        self.assertIn("no card raylib tries has a display: ", out)
        self.assertIn("/dri/card1, ", out)
        self.assertIn("/dri/card0 answered no drmModeGetResources()", out)
        self.assertIn("nomodeset", out)
        self.assertNotIn("usermod", out, "no group gives a card a display")
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            with console(resources=lambda card: False), windows(False), \
                    recording(CommandSequenceTest.NAME) as rec, quiet() as out:
                code = rmp.main(["run", "sudo"], cwd=game)
        self.assertEqual(code, 1, out.getvalue())
        self.assertEqual([c for c, _ in rec.calls if "sudo" in c], [],
                         "sudo was asked for a card it cannot give a display")

    def test_the_display_on_a_card_you_cannot_open_is_roots_to_find(self):
        """card1 shut to this user, card0 open with no display: raylib finds
        nothing as this user, and root may open card1 and find it there. So
        the refusal names card1 and offers both ways out; card0, which no
        group changes, is not among what to fix."""
        code, out, started, exe = self.run_game(
            access=lambda path, mode: Path(path).name != "card1",
            resources=lambda card: card.name != "card0")
        self.assertEqual(code, 1, out)
        self.assertEqual(started, [])
        refusal = out.split("FAIL:", 1)[1]
        self.assertIn("/dri/card1  ", refusal)
        self.assertNotIn("/dri/card0  ", refusal)
        self.assertIn(f"  sudo {exe}\n", refusal)
        self.assertIn("  sudo usermod -aG video,input omar", refusal)
        # With a display on card0 as well, as this user the game takes card0,
        # and says what it passed over.
        code, out, started, _ = self.run_game(
            access=lambda path, mode: Path(path).name != "card1")
        self.assertEqual(code, 0, out)
        self.assertIn("/dri/card0, the first card raylib tries", out)
        self.assertIn("passed over: you cannot open ", out)
        self.assertIn("/dri/card1 -- as root, the game may draw there instead", out)

    def test_the_cards_are_the_ones_raylib_opens_in_its_order(self):
        """RAYLIB_CARDS is read back out of raylib's InitPlatform: a card it
        stops trying would otherwise be one rmp still vouches for."""
        source = (REPO / "thirdparty" / "raylib" / "src" / "platforms" / "rcore_drm.c").read_text()
        body = source[source.index("int InitPlatform(void)"):]
        body = body[:body.index("if (platform.fd == -1)\n")]
        opened = re.findall(r'open\("/dev/(dri/[\w/-]+)", O_RDWR\)', body)
        self.assertEqual(tuple(opened), rmp.RAYLIB_CARDS)
        with tempfile.TemporaryDirectory() as tmp:
            dev = fake_dev(Path(tmp) / "dev", cards=("card3", "card4"))
            found = rmp.device_access(dev)
            self.assertIn("there is no", found.missing)
            self.assertIn("(this machine has card3, card4, which raylib never tries)",
                          found.missing)
            # A by-path link to card1 and card1 are one card, asked about once.
            dev = fake_dev(Path(tmp) / "dev2", cards=("card1",))
            (dev / "dri" / "by-path" / "platform-gpu-card").symlink_to(dev / "dri" / "card1")
            with unittest.mock.patch.object(rmp, "node_access", lambda p, m: False):
                found = rmp.device_access(dev)
            self.assertEqual(len([b for b in found.blocked if "draw" in b]), 1, found.blocked)

    def test_no_input_at_all_starts_it_and_says_what_it_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = fake_dev(Path(tmp) / "dev", events=0)
            code, out, started, _ = self.run_game(dev=dev)
        self.assertEqual(code, 0, out)
        self.assertTrue(started)
        self.assertIn("/input/event*: the game reads the keys of the terminal it runs on", out)

    def test_events_in_numeric_order_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = fake_dev(Path(tmp) / "dev", cards=("card10", "card2", "card0"))
            self.assertEqual([p.name for p in rmp.numbered(dev / "dri", "card")],
                             ["card0", "card2", "card10"])
            self.assertEqual([p.name for p in rmp.numbered(dev / "input", "event")],
                             [f"event{n}" for n in range(12)])
            self.assertEqual(rmp.numbered(dev / "nothing", "card"), [])

    def test_a_node_is_described_as_ls_would(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = Path(tmp) / "card0"
            node.write_text("")
            node.chmod(0o660)
            said = rmp.describe_node(node)
            self.assertTrue(said.startswith("-rw-rw---- "), said)
            self.assertEqual(said.count(":"), 1)
            self.assertIn("No such file", rmp.describe_node(Path(tmp) / "nothing"))

    def test_the_resources_probe_reads_what_the_kernel_answers(self):
        """drm_resources() against a stand-in for the ioctl: an answer is a
        display, any error none -- drmModeGetResources() returns NULL on
        every one and raylib goes on -- and it cannot be told for a card that
        does not open or another ioctl encoding. The number and the buffer
        are DRM_IOCTL_MODE_GETRESOURCES's."""
        import errno
        asked = []
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card0"
            card.write_text("")

            def answers(fd, request, arg):
                asked.append((request, bytes(arg)))
                return 0
            with unittest.mock.patch("fcntl.ioctl", answers), \
                    unittest.mock.patch.object(rmp.platform, "machine", lambda: "aarch64"):
                self.assertIs(rmp.drm_resources(card), True)
            for err in (errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY, errno.EIO):
                def refuses(fd, request, arg, err=err):
                    raise OSError(err, os.strerror(err))
                with self.subTest(errno=errno.errorcode[err]), \
                        unittest.mock.patch("fcntl.ioctl", refuses), \
                        unittest.mock.patch.object(rmp.platform, "machine", lambda: "x86_64"):
                    self.assertIs(rmp.drm_resources(card), False)
            with unittest.mock.patch.object(rmp.platform, "machine", lambda: "ppc64le"):
                self.assertIsNone(rmp.drm_resources(card), "another ioctl encoding")
            self.assertIsNone(rmp.drm_resources(Path(tmp) / "nothing"))
        # _IOWR('d', 0xA0, struct drm_mode_card_res): read and write, 64 bytes
        # (four __u64 pointers, eight __u32), type 'd', number 0xA0 -- and
        # every byte 0, so the kernel writes the counts through no pointer.
        self.assertEqual(rmp.DRM_IOCTL_MODE_GETRESOURCES,
                         (3 << 30) | (64 << 16) | (ord("d") << 8) | 0xA0)
        self.assertEqual(asked, [(rmp.DRM_IOCTL_MODE_GETRESOURCES, bytes(64))])

    def test_the_master_probe_reads_what_the_kernel_answers(self):
        """drm_master() against a stand-in for the ioctl: EINVAL is the master,
        EACCES is not, anything else cannot be told; and the number it asks is
        DRM_IOCTL_AUTH_MAGIC's."""
        import errno
        asked = []
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card0"
            card.write_text("")
            for err, want in ((errno.EINVAL, True), (errno.EACCES, False),
                              (errno.ENOTTY, None), (errno.EIO, None)):
                def ioctl(fd, request, arg, err=err):
                    asked.append((request, bytes(arg)))
                    raise OSError(err, os.strerror(err))
                with self.subTest(errno=errno.errorcode[err]), \
                        unittest.mock.patch("fcntl.ioctl", ioctl), \
                        unittest.mock.patch.object(rmp.platform, "machine", lambda: "x86_64"):
                    self.assertIs(rmp.drm_master(card), want)
            with unittest.mock.patch("fcntl.ioctl", lambda *a: 0), \
                    unittest.mock.patch.object(rmp.platform, "machine", lambda: "x86_64"):
                self.assertIsNone(rmp.drm_master(card), "an answer that is not an error")
            with unittest.mock.patch.object(rmp.platform, "machine", lambda: "ppc64le"):
                self.assertIsNone(rmp.drm_master(card), "another ioctl encoding")
            self.assertIsNone(rmp.drm_master(Path(tmp) / "nothing"))
        # _IOW('d', 0x11, 4 bytes): write, size 4, type 'd', number 0x11.
        self.assertEqual(rmp.DRM_IOCTL_AUTH_MAGIC, (1 << 30) | (4 << 16) | (ord("d") << 8) | 0x11)
        self.assertEqual(asked[0], (rmp.DRM_IOCTL_AUTH_MAGIC, b"\0\0\0\0"))


class ConsoleSudoTest(unittest.TestCase):
    """`rmp run sudo`: the build as you, the game alone as root, the command
    said before it runs. rmp never asks for sudo by itself, never on a
    desktop, and never builds as root."""

    def run_cmd(self, argv, euid=1000, sudo="/usr/bin/sudo", drm="1", env=None, cwd=None, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            game = cwd or fake_project(Path(tmp) / "g")
            which = shutil.which

            def fake_which(name, *a, **k):
                return sudo if name == "sudo" else which(name, *a, **k)
            with console(drm=drm, euid=euid, **kw), windows(False), \
                    environment(**(env or {})), \
                    unittest.mock.patch.object(rmp.shutil, "which", fake_which), \
                    recording(CommandSequenceTest.NAME) as rec, quiet() as out:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = rmp.main(argv, cwd=game)
            calls = [c for c, _ in rec.calls if "--print-name" not in " ".join(c)]
            return code, calls, out.getvalue() + err.getvalue(), \
                game.resolve() / "build" / "debug-drm" / "demo"

    def test_the_game_alone_goes_through_sudo_and_the_build_does_not(self):
        # A /dev this user can open nothing of: sudo is how the game gets
        # there, so what only root can open is not asked about.
        code, calls, out, exe = self.run_cmd(["run", "sudo"], access=lambda path, mode: False)
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertEqual(calls, [["cmake", "--preset", "debug-drm"],
                                 ["cmake", "--build", "--preset", "debug-drm", "--target",
                                  "demo"],
                                 ["sudo", "--", str(exe)]])
        self.assertIn(f"sudo -- {exe}", out)
        self.assertIn("the game, and only the game, as root", out)
        self.assertIn("root's home folder", out)

    def test_what_sudo_cannot_fix_is_refused_before_sudo_asks_for_a_password(self):
        """No card, or a card something else is the master of: root cannot
        start that game either. Seen red with `rmp run sudo` checking nothing:
        sudo asked for a password and the game died without a screen."""
        with tempfile.TemporaryDirectory() as tmp:
            code, calls, out, _ = self.run_cmd(["run", "sudo"],
                                               dev=fake_dev(Path(tmp) / "dev", cards=()))
        self.assertEqual(code, 1, out)
        self.assertEqual(calls[-1][:2], ["cmake", "--build"], "sudo ran")
        self.assertIn("/dri/card0, card1 or card2, so no screen a game can draw on", out)
        self.assertNotIn("sudo -- ", out)
        code, calls, out, _ = self.run_cmd(["run", "sudo"], master=lambda card: False)
        self.assertEqual(code, 1, out)
        self.assertEqual(calls[-1][:2], ["cmake", "--build"], "sudo ran")
        self.assertIn("something else draws on the screen", out)
        self.assertIn("sudo does not help", out)
        # And what is true and stops nothing is still said.
        with tempfile.TemporaryDirectory() as tmp:
            code, calls, out, exe = self.run_cmd(["run", "sudo"],
                                                 dev=fake_dev(Path(tmp) / "dev", events=0))
        self.assertEqual(code, 0, out)
        self.assertEqual(calls[-1], ["sudo", "--", str(exe)])
        self.assertIn("/input/event*: the game reads the keys of the terminal it runs on", out)

    def test_on_a_desktop_it_is_refused_before_anything_is_built(self):
        code, calls, out, _ = self.run_cmd(["run", "sudo"], drm="0")
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])
        self.assertIn("a window needs no root", out)

    def test_root_already_needs_no_sudo_and_no_sudo_is_said(self):
        code, calls, out, exe = self.run_cmd(["run", "sudo"], euid=0)
        self.assertEqual(code, 0, out)
        self.assertEqual(calls[-1], [str(exe)])
        self.assertIn("rmp is root already", out)
        code, calls, out, exe = self.run_cmd(["run", "sudo"], sudo=None)
        self.assertEqual(code, 1)
        self.assertEqual(calls[-1][:2], ["cmake", "--build"], "the game was started")
        self.assertIn(f"there is no sudo here. Start the game as root some other way:\n  {exe}",
                      out)

    def test_run_takes_sudo_and_nothing_else(self):
        code, calls, _, _ = self.run_cmd(["run", "root"])
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_rmp_under_sudo_never_builds(self):
        """Seen red: `sudo rmp build` configured and built build/ as root; and,
        refused only where it configures, `sudo rmp test` wrote the generated
        files as root in its config stage and `sudo rmp test examples` built
        every example as root."""
        for argv in (["build"], ["build", "release"], ["run"], ["run", "sudo"], ["pack"],
                     ["test", "smoke"], ["test"], ["test", "config"], ["test", "examples"],
                     ["lint"], ["fmt"], ["web"], ["android"]):
            with self.subTest(argv=argv):
                code, calls, out, _ = self.run_cmd(argv, euid=0, env={"SUDO_USER": "omar"})
                self.assertEqual(code, 1, out)
                self.assertEqual(calls, [])
                self.assertIn("rmp is running as root through sudo, and would build as root", out)
                self.assertIn("`sudo rmp clean` removes what an earlier one left as root", out)
        # Every command but the two that write nothing of the project as root.
        self.assertEqual(set(rmp.ROOT_COMMANDS), {"help", "clean"})
        for name in rmp.COMMANDS:
            with self.subTest(command=name), tempfile.TemporaryDirectory() as tmp:
                code, calls, out, _ = self.run_cmd([name, str(Path(tmp) / "x")], euid=0,
                                                   env={"SUDO_USER": "omar"})
                if name in rmp.ROOT_COMMANDS:
                    self.assertNotIn("would build as root", out)
                else:
                    self.assertEqual((code, calls), (1, []), out)
                    self.assertIn("would build as root", out)
        # What sudo still may: clean away what root left, and read a page.
        with tempfile.TemporaryDirectory() as tmp:
            game = fake_project(Path(tmp) / "g")
            (game / "build" / "debug").mkdir(parents=True)
            code, _, out, _ = self.run_cmd(["clean"], euid=0, env={"SUDO_USER": "omar"}, cwd=game)
            self.assertEqual(code, 0, out)
            self.assertFalse((game / "build").exists())
        for argv in (["help"], ["help", "run"], ["build", "--help"]):
            with self.subTest(argv=argv):
                code, calls, out, _ = self.run_cmd(argv, euid=0, env={"SUDO_USER": "omar"})
                self.assertEqual((code, calls), (0, []), out)
        code, calls, out, _ = self.run_cmd(["example", "01_pong"], euid=0,
                                           env={"SUDO_USER": "omar"}, cwd=REPO)
        self.assertEqual(code, 1, out)
        self.assertIn("would build as root", out)
        self.assertNotIn("cmake", " ".join(" ".join(c) for c in calls))
        # Root with nobody behind it -- a container, CI -- builds; so does a
        # user who came through sudo as themselves.
        for euid, env in ((0, {"SUDO_USER": None}), (0, {"SUDO_USER": "root"}),
                          (1000, {"SUDO_USER": "omar"})):
            with self.subTest(euid=euid, env=env):
                code, calls, out, _ = self.run_cmd(["build"], euid=euid, env=env)
                self.assertEqual(code, 0, out)
                self.assertEqual(calls[0], ["cmake", "--preset", "debug-drm"])


class TerminalRestoreTest(unittest.TestCase):
    """What raylib's DRM backend does to the terminal, done to a real
    pseudo-terminal, and put back. Seen red with restore() a no-op: the
    terminal stayed with no echo, no line editing, no Ctrl+C and O_NONBLOCK."""

    def setUp(self):
        if os.name == "nt":
            self.skipTest("POSIX terminals")
        import termios
        self.termios = termios
        self.main, self.sub = os.openpty()

    def tearDown(self):
        os.close(self.main)
        os.close(self.sub)

    def break_it(self, fd):
        """InitKeyboard in rcore_drm.c: ICANON, ECHO and ISIG off, O_NONBLOCK on."""
        import fcntl
        t = self.termios
        attrs = t.tcgetattr(fd)
        attrs[3] &= ~(t.ICANON | t.ECHO | t.ISIG)
        t.tcsetattr(fd, t.TCSANOW, attrs)
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)

    def test_what_the_game_changed_comes_back(self):
        import fcntl
        before = (self.termios.tcgetattr(self.sub), fcntl.fcntl(self.sub, fcntl.F_GETFL))
        saved = rmp.TerminalState.save(self.sub)
        self.assertIsNotNone(saved)
        self.assertIsNone(saved.kbmode, "a pts has no keyboard mode")
        self.assertEqual(saved.restore(), [], "nothing had changed")
        self.break_it(self.sub)
        self.assertNotEqual(self.termios.tcgetattr(self.sub), before[0])
        self.assertEqual(saved.restore(), ["its settings (echo, line editing, Ctrl+C)",
                                           "its flags (O_NONBLOCK)"])
        self.assertEqual((self.termios.tcgetattr(self.sub), fcntl.fcntl(self.sub, fcntl.F_GETFL)),
                         before)

    def test_the_keyboard_mode_of_a_virtual_console(self):
        modes = iter([3, 1])  # K_UNICODE when saved, K_XLATE after the game
        set_to = []

        def ioctl(fd, request, arg=0, *rest):
            set_to.append((request, arg))
            return 0
        with unittest.mock.patch.object(rmp.TerminalState, "keyboard_mode",
                                        staticmethod(lambda fd: next(modes))):
            saved = rmp.TerminalState.save(self.sub)
            with unittest.mock.patch("fcntl.ioctl", ioctl):
                self.assertEqual(saved.restore(), ["its keyboard mode"])
        self.assertEqual(set_to, [(rmp.KDSKBMODE, 3)])
        self.assertEqual((rmp.KDGKBMODE, rmp.KDSKBMODE), (0x4B44, 0x4B45))

    def test_what_is_not_a_terminal_is_left_alone(self):
        read, write = os.pipe()
        try:
            self.assertIsNone(rmp.TerminalState.save(read))
        finally:
            os.close(read)
            os.close(write)
        self.assertIsNone(rmp.TerminalState.save(-1))

    def test_run_puts_back_what_a_crashed_game_left(self):
        """`rmp run` on a console, with a game that breaks the terminal and dies
        the way a crash does -- before raylib's atexit could put it back."""
        broke = []

        def game(ctx, argv, cwd=None, env=None, check=True, capture=False):
            argv = [str(a) for a in argv]
            if argv[-1].endswith("/demo"):
                self.break_it(self.sub)
                broke.append(argv)
                return subprocess.CompletedProcess(argv, -11, "", "")
            return subprocess.CompletedProcess(argv, 0, "demo\n", "")
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = fake_project(Path(tmp) / "g")
            before = self.termios.tcgetattr(self.sub)
            original = rmp.Ctx.run
            rmp.Ctx.run = lambda self_, *a, **k: game(self_, *a, **k)
            try:
                with console(stdin=self.sub), windows(False), quiet() as out:
                    code = rmp.main(["run"], cwd=game_dir)
            finally:
                rmp.Ctx.run = original
        self.assertEqual(code, -11, "the game's own status is rmp's")
        self.assertTrue(broke)
        self.assertEqual(self.termios.tcgetattr(self.sub), before)
        self.assertIn("the game left the terminal changed -- its settings (echo, line editing, "
                      "Ctrl+C), its flags (O_NONBLOCK) -- and rmp put it back", out.getvalue())


class ConsoleInCiTest(unittest.TestCase):
    """drm-x64-run runs rmp the way somebody at a console does, on the vkms
    card, and checks that it decided DRM/KMS by itself, built build/debug-drm
    and booted it through `rmp run`'s own path. What it greps for is what rmp
    says, read from rmp here, so a sentence reworded in one place is red.
    Seen red with the step's XDG_SESSION_TYPE taken out, and with an
    RMP_DRM=1 put in (the override would hide the detection)."""

    LINUX = REPO / "tools" / "ci" / "linux.sh"
    STAGE = 'ci_stage "rmp run on a console -- chose DRM/KMS, built, booted"'

    def step(self, script: str | None = None):
        """The stage of tools/ci/linux.sh's drm_run that runs ./rmp run, and
        the drm-x64-run job that runs it."""
        jobs = load_workflow(self, "_linux.yml")["jobs"]
        job = jobs["drm-x64-run"]
        self.assertTrue(any("rmp ci linux run linux-x64-glibc-drm" in str(s.get("run", ""))
                            for s in job["steps"]), "drm-x64-run does not run drm_run")
        text = code_lines(script if script is not None else self.LINUX.read_text())
        self.assertEqual(text.count(self.STAGE), 1, "drm_run has no stage that runs ./rmp run")
        stage = text[text.index(self.STAGE):]
        stage = stage[:stage.index('echo "PASS: rmp chose DRM/KMS on a console')]
        return stage, job

    @staticmethod
    def said():
        """What rmp prints on a console with no /dev/input: the decision and
        the device check's note, from rmp itself."""
        decision = rmp.drm_line(rmp.session_of({"XDG_SESSION_TYPE": "tty"}, "Linux", None))
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(rmp, "drm_resources", lambda card: True), \
                unittest.mock.patch.object(rmp, "drm_master", lambda card: True):
            note = rmp.device_access(fake_dev(Path(tmp) / "dev", events=0)).notes[0]
        return decision, note.replace(tmp + "/dev", "/dev")

    @staticmethod
    def rmp_run_command(run: str) -> str:
        """The one `docker run ... ./rmp run` command, continuation lines and all."""
        end = run.index("./rmp run")
        return run[run.rindex("docker run", 0, end):end]

    def problems(self, run: str) -> list[str]:
        decision, note = self.said()
        try:
            command = self.rmp_run_command(run)
        except ValueError:
            return ["no `docker run ... ./rmp run`"]
        flags = {
            "the build image": '"$image"',
            "the vkms card, and no other": '--device "$VKMS_CARD:/dev/dri/card0"',
            "no network": "--network none",
            "a console's session": "-e XDG_SESSION_TYPE=tty",
            "ten frames": "-e RAY_TEST_MAX_FRAMES=10",
            "sanitizers required": "-e RMP_REQUIRE_SANITIZERS=1",
        }
        found = [f"missing on the rmp container {what}: {text}" for what, text in flags.items()
                 if text not in command]
        wanted = {
            "rmp run itself": './rmp run > "$out" 2>&1 < /dev/null',
            "the decision, as rmp says it": decision.split(" and ")[0],
            "PLATFORM=DRM in CMake": "=== PLATFORM: DRM/KMS, no X11 and no Wayland ===",
            "the framework held to its sanitizers": (
                'mode=$(python3 tools/rmp.py --mode)\n  if [ "$mode" = framework ]; then\n'
                '    grep -qF "=== SANITIZERS: address, undefined ===" "$out" \\\n'),
            "the folder": '[ -x "build/debug-drm/$name" ]',
            "not the desktop's": "[ ! -e build/debug ]",
            "the cache": "PLATFORM:STRING=DRM",
            "libdrm linked": "grep -q libdrm",
            "no X11 linked": "libX11|libwayland",
            "the device check": note.split(" of the terminal")[0],
            "the card it takes": rmp.CARD_TAKEN,
            "every marker, and no mistake of the game's": 'ci_boot_check "$out"',
            "no sanitizer report": "ERROR: (Address|Leak)Sanitizer|runtime error:",
            "its status": '[ "$rc" -eq 0 ]',
        }
        found += [f"missing {what}: {text}" for what, text in wanted.items() if text not in run]
        if run.count("=== SANITIZERS:") != 1:
            found.append("the sanitizers' line is required outside the framework's branch")
        for forbidden in ("RMP_DRM", "-e DISPLAY", "WAYLAND_DISPLAY", "SSH_"):
            if forbidden in run:
                found.append(f"{forbidden} in the step: the detection is what is under test")
        return found

    def test_the_step_runs_rmp_on_a_console_and_checks_what_it_did(self):
        run, job = self.step()
        self.assertEqual(self.problems(run), [])
        self.assertGreaterEqual(job["timeout-minutes"], 30, "a sanitized debug build needs time")
        self.assertEqual(job["needs"], "drm-x64")
        self.assertIn("image=$(build_image)", shell_function(self.LINUX.read_text(), "drm_run"))

    def test_the_check_sees_what_it_is_for(self):
        run, _ = self.step()
        command = self.rmp_run_command(run)
        for broken in (run.replace("-e XDG_SESSION_TYPE=tty", ""),
                       run.replace("./rmp run", "-e RMP_DRM=1 ./rmp run"),
                       run.replace("build/debug-drm/$name", "build/debug/$name"),
                       run.replace("there is no /dev/input/event*", "no input"),
                       run.replace(rmp.CARD_TAKEN, "a card"),
                       run.replace('--device "$VKMS_CARD:/dev/dri/card0"', ""),
                       run.replace('--device "$VKMS_CARD:/dev/dri/card0"', "--device /dev/dri"),
                       run.replace(command, command.replace("--network none ", "")),
                       run.replace('if [ "$mode" = framework ]; then', "if true; then"),
                       run.replace('ci_boot_check "$out"', "true"),
                       run.replace("=== PLATFORM:", "=== SANITIZERS: address, undefined ===\n"
                                   "=== PLATFORM:")):
            with self.subTest():
                self.assertNotEqual(broken, run, "the mutation did not apply")
                self.assertNotEqual(self.problems(broken), [])

    def play(self, framework: bool, sanitized: bool, reports="0") -> subprocess.CompletedProcess:
        """`rmp ci linux run linux-x64-glibc-drm`, all of it, in a project of
        its own: sudo, modprobe and the vkms finder stand-ins, and a docker
        that boots the archive on the card, fails it with none, and prints for
        `./rmp run` what it would -- the framework's output, or a game's, with
        or without the sanitizers, and the count of the game's mistakes the
        framework reported (None: no count, a game in plain C, no src/rmp/)."""
        decision, note = self.said()
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        project = fake_project(tmp / "p", framework=framework)
        shutil.copytree(REPO / "tools" / "ci", project / "tools" / "ci")
        (project / "thirdparty").mkdir()
        (project / "thirdparty" / "FROZEN_VERSIONS.md").write_text("build_image_digest sha256:1\n")
        if reports is not None:
            (project / "src" / "rmp").mkdir(parents=True)
        build = project / "build" / "debug-drm"
        build.mkdir(parents=True)
        (build / "demo").write_text("")
        (build / "demo").chmod(0o755)
        (build / "CMakeCache.txt").write_text("PLATFORM:STRING=DRM\n")
        artifact = project / "build" / "ci" / "linux-x64-glibc-drm"
        artifact.mkdir(parents=True)
        (artifact / "linux-x64-glibc-drm-build.zip").write_text("zip")
        out = tmp / "out.txt"
        boot = ("RAY_TEST_BOOT_OK assets_failed=0 frames=10\nRAY_TEST_RENDER_OK pixels=1\n"
                "RAY_TEST_DONE_FRAMES 10\n"
                + ("" if reports is None else f"INFO: RAY_TEST_REPORTS={reports}\n"))
        out.write_text("\n".join([
            f"  console  {decision}",
            "-- === PLATFORM: DRM/KMS, no X11 and no Wayland ===",
            *(["-- === SANITIZERS: address, undefined ==="] if sanitized else []),
            f"  screen   the game draws on /dev/dri/card0, {rmp.CARD_TAKEN}",
            f"  note     {note}", ""]) + boot)
        (tmp / "boot.txt").write_text(boot)
        stubs = tmp / "bin"
        stubs.mkdir()
        programs = {
            "docker": f"""case "$*" in
  pull*|*"--entrypoint ls"*) exit 0 ;;
  *"--entrypoint ldd"*) echo "libdrm.so.2 => /usr/lib/libdrm.so.2"; exit 0 ;;
  *"./rmp run"*) cat "{out}"; exit 0 ;;
  *--device*) cat "{tmp / 'boot.txt'}"; exit 0 ;;
  *) echo "RAY_TEST_BOOT_FAIL no window"; exit 1 ;;
esac""",
            "sudo": 'exec "$@"', "modinfo": "exit 0", "modprobe": "exit 0", "ls": "exit 0",
            "unzip": 'mkdir -p "$4" && : > "$4/demo"',
            "python3": f"""case "$1 $2" in
  "tools/configure.py --print-name") echo demo ;;
  "tools/rmp.py --mode") echo {"framework" if framework else "game"} ;;
  "tools/vkms_display.py --github-env") echo "VKMS_CARD=/dev/dri/card1" >> "$3" ;;
esac""",
        }
        for name, body in programs.items():
            (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
            (stubs / name).chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_ACTIONS", "GITLAB_CI")}
        return subprocess.run(["bash", "tools/ci/linux.sh", "run", "linux-x64-glibc-drm"],
                              cwd=project, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL,
                              env={**env, "PATH": f"{stubs}:{os.environ['PATH']}"}, timeout=60)

    def test_a_game_passes_and_the_framework_is_held_to_its_sanitizers(self):
        """The step runs in every game that ships linux-x64-glibc-drm, and a
        game's [dev] sanitize is []. Seen red with the sanitizers' line
        required of every project: a game's release would have failed here."""
        if os.name == "nt":
            self.skipTest("bash")
        for framework, sanitized, passes in ((True, True, True), (False, False, True),
                                             (False, True, True), (True, False, False)):
            with self.subTest(framework=framework, sanitized=sanitized):
                got = self.play(framework, sanitized)
                said = got.stdout + got.stderr
                self.assertEqual(got.returncode == 0, passes, said)
                if passes:
                    self.assertIn("PASS: rmp chose DRM/KMS on a console", got.stdout)
                else:
                    self.assertIn("FAIL: the framework's debug build was not sanitized",
                                  got.stdout)

    def test_a_mistake_of_the_games_fails_it_and_plain_c_counts_none(self):
        """RAY_TEST_REPORTS=0, as `rmp test`'s smoke step requires: a count
        that is not 0, or none at all, fails a game with src/rmp/; a game in
        plain C has no framework to count. Seen red: the step passed both."""
        if os.name == "nt":
            self.skipTest("bash")
        for reports, passes in (("0", True), ("1", False), ("10", False), ("", False),
                                (None, True)):
            with self.subTest(reports=reports):
                got = self.play(True, True, reports=reports)
                self.assertEqual(got.returncode == 0, passes, got.stdout + got.stderr)
                if not passes:
                    self.assertIn("FAIL: the framework reported a mistake in the game",
                                  got.stdout)


def shell_function(text: str, name: str) -> str:
    """The body of `name() {` ... `}` at the left margin of a shell script."""
    m = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{\n(.*?)^\}}$", text)
    return m.group(1) if m else ""


if __name__ == "__main__":
    unittest.main()
