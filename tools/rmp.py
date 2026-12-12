#!/usr/bin/env python3
"""rmp -- build, run, test and ship an rmp project.

`rmp help` lists the commands and `rmp help <command>` explains one. This file
is the whole implementation; the `rmp`, `rmp.ps1` and `rmp.cmd` launchers at
the root of a project only find a Python 3.11+ and hand it every argument.

Inside a project, a framework `rmp` on PATH runs that project's OWN
tools/rmp.py, so a game keeps the rmp it was made with when the framework moves
on (RMP_NO_DELEGATE=1 turns that off). `rmp new`, `rmp install` and
`rmp update` are the exceptions (GLOBAL_COMMANDS): they act on the framework
that ships the rmp being run.

The project is the nearest folder, from here upwards, holding
rmp.toml. It is the framework itself when it also holds
tests/configure_test.py (which `rmp new` never copies), and a game otherwise;
`python3 tools/rmp.py --mode` prints which, and CI reads it.

Exit codes: 0 done (or help), 1 a check failed or something was refused,
2 the command line was wrong, 130 interrupted.

Written for Python 3.11+, and kept parseable by 3.8 so that an older Python
gets the sentence below instead of a SyntaxError.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.stderr.write("rmp needs Python 3.11 or newer; this is %d.%d (%s)\n"
                     % (sys.version_info[0], sys.version_info[1], sys.executable))
    sys.exit(1)

import base64
import contextlib
import difflib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path

TOML = "rmp.toml"
FRAMEWORK_MARKER = "tests/configure_test.py"
FRAMEWORK_URL = "https://github.com/omardev29/rmp"

OK, FAILED, USAGE, INTERRUPTED = 0, 1, 2, 130

# Where the builds go. build/ holds one folder per build and is never a build
# itself -- CMakeLists.txt refuses to configure there. Debug and release used
# to share it, and a reconfigure does not take the compiler back out of the
# cache ([dev] compiler is written with FORCE), so `rmp build release` after
# `rmp test` built with clang instead of the platform default; and switching
# rebuilt everything. CMakePresets.json says the same two folders, and
# tests/rmp_test.py holds it to these.
BUILD_ROOT = "build"
DEBUG_DIR = "build/debug"
RELEASE_DIR = "build/release"
# The same two for a Linux console with no desktop, DRM/KMS: raylib's
# PLATFORM=DRM instead of GLFW, so neither X11 nor Wayland is asked for. In
# folders of their own for the reason above -- a console and a desktop session
# on one machine would otherwise take turns reconfiguring one cache -- and in
# presets of their own, debug-drm and release-drm. session_of() says which.
DEBUG_DRM_DIR = "build/debug-drm"
RELEASE_DRM_DIR = "build/release-drm"
EXAMPLES_DIR = "build/examples"
EXAMPLES_DRM_DIR = "build/examples-drm"
REPORT_DIR = "build/report"

# Every folder anything here writes under build/, and what writes it. The
# layout gate in tests/rmp_test.py fails on a workflow, a tool or a page that
# names any other folder of build/: the game, the test binaries and the
# CMakeCache.txt straight under it are where the old layout put them.
BUILD_DIRS = {
    "debug": "the debug preset: rmp build, rmp run, rmp test",
    "release": "the release preset: rmp build release, and every release CI ships",
    "debug-drm": "the debug-drm preset: rmp build, rmp run, rmp test on a Linux console",
    "release-drm": "the release-drm preset: rmp build release on a Linux console",
    "web": "the web preset: rmp web",
    "memory": "the memory preset, tools/render_check.sh, the musl job's headless build",
    "lint": "the lint preset: the compile database clang-tidy reads",
    "sanitize": "tools/sanitize_check.sh: the unit tests under gcc's ASan and UBSan",
    "coverage": "tools/coverage_check.sh: the tests under clang's coverage, and its report",
    "examples": "rmp example",
    "examples-drm": "rmp example on a Linux console",
    "examples-check": "tools/examples_build.sh: every example, built, booted and played",
    "windows": "the windows preset: rmp build windows, the .exe made on Linux with MinGW-w64",
    "windows-clang-cl": "the windows-clang-cl preset: rmp build windows clang-cl",
    "package": "rmp package: what a release ships, zipped, made on this machine",
    "deploy": "rmp deploy VERSION --local or --ssh: a release made here, its SHA256SUMS beside it",
    "report": "rmp doctor report: one run of the game and what this machine said about it",
    "rr": "rmp run rr: the recordings rr made of the game, the newest one latest-trace",
    "memory-release": "tools/shipped_check.sh: a release, started from another folder",
    "test-locales": "tools/test_locales.sh: the locales the unit tests read",
    "ksh": "the OpenBSD job: what `ksh ./rmp help` printed in the VM",
    "fuzz": "tools/fuzz.sh: the fuzz targets, with libFuzzer where clang has it, and what it found",
    "mutation": "tools/mutation.sh: Mull's and mutmut's builds, copies and reports",
    "hypothesis": "tests/hypothesis_profiles.py's nightly profile: the examples Hypothesis keeps",
    "findings": "tools/finding.py: what a deep run found, before it is an issue",
    "warnings": "tools/upx_pack.sh: a target it left unpacked, for CI's warnings zip",
    "ci": "rmp ci: what a CI job leaves for the next -- its outputs and its summary",
    "rmp-docs": "rmp ci docs: rmp-docs' main, cloned when no checkout of it was given",
}

# What `rmp clean` deletes: every build, and everything generated from the
# .toml. tests/rmp_test.py checks this against the generated block of
# .gitignore. The icons stay: making them again needs Pillow.
CLEAN_PATHS = (BUILD_ROOT, "raymob/app/generated", "raymob/generated.properties",
               "cmake/generated", "include/rmp/generated", "ios/project.yml")

# What `rmp fmt` formats. A game formats its own code and not the framework's:
# a different clang-format would rewrite src/rmp/ for no reason of its own.
FMT_ROOTS = {"framework": ("include", "src", "tests", "examples"),
             "game": ("include", "src", "tests")}
FMT_SKIP = ("src/rmp/", "include/rmp/", "tests/smoke_test.h")


class Usage(Exception):
    """A command line rmp cannot run. Printed, and exit code 2."""


class Refused(Exception):
    """A check that failed or a precondition that does not hold. Exit code 1."""


# ---------------------------------------------------------------------------
# Where we are
# ---------------------------------------------------------------------------

def find_root(start: Path) -> Path | None:
    """The nearest folder, from `start` upwards, holding the project's .toml."""
    here = start.resolve()
    for folder in (here, *here.parents):
        if (folder / TOML).is_file():
            return folder
    return None


def mode_of(root: Path) -> str:
    return "framework" if (root / FRAMEWORK_MARKER).is_file() else "game"


def on_windows() -> bool:
    # The same rule as configure.py's: MSYS2 and Cygwin are Windows too, and
    # neither reports itself as "Windows".
    system = platform.system()
    return os.name == "nt" or system.startswith(("MSYS", "MINGW", "CYGWIN"))


# ---------------------------------------------------------------------------
# A Linux console with no desktop: DRM/KMS instead of a window
# ---------------------------------------------------------------------------
#
# On a bare virtual console there is no X11 and no Wayland for GLFW to open a
# window on, and often no X11 headers to build GLFW against. raylib's DRM
# backend draws straight to the screen through the kernel instead. So rmp
# decides, once per command, which of the two it builds for (session_of()),
# and every debug and release build follows: build/debug-drm and
# build/release-drm on a console, build/debug and build/release otherwise.

# The override, both ways, for a person and for CI: 1 builds for DRM/KMS, 0
# for the desktop, whatever rmp would have decided. Empty is unset.
DRM_ENV = "RMP_DRM"

# A login over SSH sets these, and logind calls that session a "tty" too.
SSH_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")


class Session:
    """What rmp builds for here: `drm` is True for DRM/KMS. `why` is what
    decided it, when that is worth saying, and `note` a sentence for someone
    who might have expected the other."""

    def __init__(self, drm: bool, why: str = "", note: str = ""):
        self.drm = drm
        self.why = why
        self.note = note

    def __repr__(self) -> str:
        return f"Session(drm={self.drm}, why={self.why!r}, note={self.note!r})"


def is_virtual_console(name) -> bool:
    """/dev/tty1, /dev/tty2 ...: a Linux virtual console. Not /dev/pts/N (a
    terminal window, SSH, tmux), not /dev/ttyS0 (a serial line), not
    /dev/console or /dev/tty (aliases that name no console of their own)."""
    return bool(name) and re.fullmatch(r"/dev/tty[0-9]+", name) is not None


def session_of(env, system: str, terminal) -> Session:
    """Desktop or DRM/KMS, from the environment, the system and the name of the
    terminal rmp was started from (None when there is none). In this order:

    1. RMP_DRM=1 or 0 decides, whatever else is true. Anything else in it is
       refused, rather than read as one of the two.
    2. Not Linux: the desktop. DRM/KMS is a Linux backend.
    3. DISPLAY or WAYLAND_DISPLAY set: the desktop, there is one to open a
       window on. Before XDG_SESSION_TYPE, because startx keeps the console's
       "tty" in a desktop it starts.
    4. SSH: the desktop, as before, and saying so. logind calls an SSH login a
       "tty" session too, and the screen of a machine somebody is logged into
       from elsewhere is not theirs to take.
    5. XDG_SESSION_TYPE=tty: DRM/KMS. logind's word for a text login.
    6. The terminal is a virtual console (/dev/ttyN): DRM/KMS, for a console
       logind did not set up (no systemd, a getty of its own).
    7. Otherwise the desktop; with a terminal but no display, saying so."""
    forced = env.get(DRM_ENV, "")
    if forced:
        if forced not in ("0", "1"):
            raise Usage(f"{DRM_ENV}={forced!r}: 1 builds for DRM/KMS (a Linux console with no "
                        "desktop), 0 for the desktop; unset, rmp decides")
        if forced == "0":
            return Session(False, f"{DRM_ENV}=0")
        if system != "Linux":
            raise Usage(f"{DRM_ENV}=1: DRM/KMS is a Linux backend, and this is {system}")
        return Session(True, f"{DRM_ENV}=1")
    if system != "Linux":
        return Session(False)
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return Session(False)
    ssh = next((name for name in SSH_VARS if env.get(name)), "")
    if ssh:
        return Session(False, note=f"logged in over SSH ({ssh} is set), with no display: "
                                   f"building for the desktop, as before. On the machine's own "
                                   f"console, or with {DRM_ENV}=1, rmp builds for DRM/KMS.")
    if env.get("XDG_SESSION_TYPE") == "tty":
        return Session(True, "XDG_SESSION_TYPE=tty")
    if is_virtual_console(terminal):
        return Session(True, f"{terminal} is a virtual console")
    if terminal:
        return Session(False, note=f"no display, and {terminal} is not a virtual console: "
                                   f"building for the desktop, as before. {DRM_ENV}=1 builds "
                                   f"for DRM/KMS.")
    return Session(False)


def drm_line(session: Session) -> str:
    """What rmp says when it builds for DRM/KMS -- and what the drm-x64-run
    CI job looks for to know it did."""
    return (f"{session.why}: building for DRM/KMS, in {DEBUG_DRM_DIR} and {RELEASE_DRM_DIR} "
            f"({DRM_ENV}=0 for the desktop)")


def terminal_name():
    """The terminal rmp was started from: stdin's, or else the controlling
    terminal's, which `rmp run < /dev/null > log` still has. None when there
    is neither -- CI, a service, `setsid`."""
    if not hasattr(os, "ttyname"):
        return None
    try:
        if os.isatty(0):
            return os.ttyname(0)
    except OSError:
        pass
    return controlling_terminal()


def controlling_terminal(stat: Path = Path("/proc/self/stat")):
    """The controlling terminal by name, from its device number in
    /proc/self/stat (tty_nr): ttyname() of an open /dev/tty only says
    "/dev/tty". Virtual consoles are major 4, minors 1-63; pseudo-terminals
    136-143. None with no controlling terminal, or no /proc to ask."""
    try:
        fields = stat.read_text().rsplit(")", 1)[1].split()
        number = int(fields[4])
    except (OSError, IndexError, ValueError):
        return None
    if number == 0:
        return None
    major, minor = os.major(number), os.minor(number)
    if major == 4 and 1 <= minor <= 63:
        return f"/dev/tty{minor}"
    if 136 <= major <= 143:
        return f"/dev/pts/{(major - 136) * 256 + minor}"
    return f"/dev/char/{major}:{minor}"


def system_name() -> str:
    """platform.system(), behind a door the tests can stand in for."""
    return platform.system()


def effective_uid() -> int:
    """The user rmp runs as; -1 where there are no users of that kind."""
    return os.geteuid() if hasattr(os, "geteuid") else -1


def refuse_building_as_root(env) -> None:
    """`sudo rmp ...` would build as root, and leave build/ to root: the next
    `rmp build` as yourself could not write it, and `rmp clean` could not
    remove it. A root that came through sudo is refused; root on its own -- a
    container, CI -- is somebody who has no other user, and builds."""
    sudo_user = env.get("SUDO_USER", "")
    if effective_uid() == 0 and sudo_user and sudo_user != "root":
        raise Refused(f"rmp is running as root through sudo, and would build as root: build/ "
                      f"would be root's, and the next `rmp build` as {sudo_user} could not "
                      "write it. Run rmp as yourself. On a console, `rmp run sudo` builds as "
                      "you and starts only the game with sudo; `sudo rmp clean` removes what "
                      "an earlier one left as root.")


# What `sudo rmp` may still do: everything else writes the project as root --
# build/ and the generated files (`rmp test`'s config stage runs before any
# build), the sources (`rmp fmt`), .git (`rmp push`, `rmp deploy`) -- or a
# home folder that is root's and not yours (`rmp new`, `install`, `update`).
# main() asks before it hands a command to anything, a game's own rmp included.
ROOT_COMMANDS = {
    "help": "reads nothing and writes nothing",
    "clean": "removes build/, which is how a build an earlier root left goes away",
}


class Ctx:
    """The project rmp is working on, and the one door every command goes
    through to run something -- which is what lets the tests record what a
    command would have run, without a compiler."""

    def __init__(self, root: Path):
        self.root = root
        self.mode = mode_of(root)
        self.python = sys.executable
        self._session = None

    def session(self) -> Session:
        """Desktop or DRM/KMS, decided once per command and said once."""
        if self._session is None:
            system = system_name()
            # The terminal is asked of Linux only: Windows has no ttyname().
            terminal = terminal_name() if system == "Linux" else None
            self._session = session_of(os.environ, system, terminal)
            if self._session.drm:
                print(f"  console  {drm_line(self._session)}")
            elif self._session.note:
                print(f"  note     {self._session.note}")
        return self._session

    def preset(self, release: bool = False) -> str:
        """The configure and build preset of a debug or release build here."""
        name = "release" if release else "debug"
        return name + "-drm" if self.session().drm else name

    def build_dir(self, release: bool = False) -> str:
        if self.session().drm:
            return RELEASE_DRM_DIR if release else DEBUG_DRM_DIR
        return RELEASE_DIR if release else DEBUG_DIR

    def run(self, argv, cwd=None, env=None, check=True, capture=False):
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        try:
            done = subprocess.run([str(a) for a in argv], cwd=str(cwd or self.root),
                                  env=full_env, text=True,
                                  stdout=subprocess.PIPE if capture else None,
                                  stderr=subprocess.STDOUT if capture else None)
        except FileNotFoundError:
            raise Refused(f"{argv[0]} is not installed, or not on PATH")
        if check and done.returncode != 0:
            if capture and done.stdout:
                sys.stdout.write(done.stdout)
            raise Refused(f"`{' '.join(str(a) for a in argv)}` failed (exit {done.returncode})")
        return done

    def name(self) -> str:
        """[project] name: the executable, and every artefact's name."""
        got = self.run([self.python, "tools/configure.py", "--print-name"],
                       check=False, capture=True)
        name = (got.stdout or "").strip()
        return name if got.returncode == 0 and name else "game"

    def exe(self, path: str) -> Path:
        path = self.root / path
        return path.with_name(path.name + ".exe") if on_windows() else path

    def bash(self) -> str:
        return find_bash()


def find_bash() -> str:
    """A bash for the tools/*.sh scripts. On Windows, Git's: System32's
    bash.exe is the WSL launcher, which runs a different machine."""
    if on_windows() and os.name == "nt":
        git = shutil.which("git")
        if git:
            got = subprocess.run([git, "--exec-path"], capture_output=True, text=True)
            exec_path = Path(got.stdout.strip())
            # <git>/mingw64/libexec/git-core -> <git>/bin/bash.exe
            for candidate in (exec_path.parents[2] / "bin" / "bash.exe",
                              exec_path.parents[2] / "usr" / "bin" / "bash.exe"):
                if candidate.is_file():
                    return str(candidate)
        found = shutil.which("bash")
        if found and "system32" not in found.lower():
            return found
        raise Refused("this needs bash: install Git for Windows, which brings one")
    return shutil.which("bash") or "bash"


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def retire_old_build(ctx: Ctx) -> None:
    """Remove the build an older checkout left at the top of build/.

    build/ was the debug and the release build at once, before each had a
    folder of its own. What that left straight under build/ -- a
    CMakeCache.txt, the game, the test binaries -- is read by nothing now, and
    CMakeLists.txt refuses to configure there; the game left there is an old
    game somebody runs by mistake. It goes once, saying so, and the folders of
    BUILD_DIRS, each a build of its own, stay."""
    root = ctx.root / BUILD_ROOT
    if not (root / "CMakeCache.txt").is_file():
        return
    print("  build/ is a build from before debug and release had folders of their own")
    print("  (a CMakeCache.txt at its top), and nothing reads it now: removing it. The")
    print("  builds in build/debug, build/release and the other folders stay.")
    for entry in sorted(root.iterdir()):
        if entry.is_symlink() or not (entry.is_dir() and entry.name in BUILD_DIRS):
            remove_tree(entry)


def configure(ctx: Ctx, preset: str, *extra: str, capture: bool = False) -> None:
    """`cmake --preset`, the one way rmp configures: the preset says the
    folder, and CMakePresets.json says the same ones as DEBUG_DIR,
    RELEASE_DIR and their -drm twins (ctx.preset() picks)."""
    refuse_building_as_root(os.environ)
    retire_old_build(ctx)
    ctx.run(["cmake", "--preset", preset, *extra], capture=capture)


def remove_tree(path: Path) -> None:
    def make_writable(func, target, _info):
        os.chmod(target, 0o700)
        func(target)
    if path.is_symlink():
        # The link, never what it points at: rmtree refuses a link anyway.
        path.unlink()
    elif path.is_dir():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=make_writable)
        else:
            shutil.rmtree(path, onerror=make_writable)
    elif path.exists():
        path.unlink()


def build(ctx: Ctx, release: bool = False, extra: tuple[str, ...] = ()) -> str:
    """Configure and build the game: debug in DEBUG_DIR, release in
    RELEASE_DIR (on a Linux console, DEBUG_DRM_DIR and RELEASE_DRM_DIR).
    None ever configures another's folder, so a release never inherits the
    [dev] compiler a debug configure FORCEd into its cache, and switching
    between them rebuilds nothing. `extra` is handed to the configure."""
    preset = ctx.preset(release)
    configure(ctx, preset, *extra)
    name = ctx.name()
    # --target is not a detail: without it this builds whatever else the
    # directory has configured -- the tests `rmp test` asked for -- and a test
    # binary in a release tree cannot read raylib's LTO archive.
    ctx.run(["cmake", "--build", "--preset", preset, "--target", name])
    return name


# ---------------------------------------------------------------------------
# Starting the game on a Linux console
# ---------------------------------------------------------------------------
#
# A DRM/KMS game opens the screen through /dev/dri/card*, which it has to be
# able to read and write and be the DRM master of -- the kernel makes the
# first program to open a card nobody else draws on its master -- and reads
# the keyboard, the mouse and the gamepads from /dev/input/event*. Those are
# root's and a group's (video, input), and logind lets the user at the console
# open the card but not read the keyboard. The game finds out after the screen
# has gone black; rmp asks first, and says what to do.

DEV = Path("/dev")

# The terminal the game is started on: rmp's own stdin, which it inherits.
GAME_STDIN = 0


def node_access(path: Path, mode: int) -> bool:
    """Whether this user may open `path` so -- os.access, which asks with the
    real user, and a door the tests can stand in for, since root may open
    anything whatever its mode says."""
    return os.access(path, mode)


# The cards raylib's DRM backend opens, in its order (InitPlatform in
# rcore_drm.c; tests/rmp_test.py reads them back out of it): the first it can
# open that answers drmModeGetResources() is the screen, and it never looks
# past it. card1 before card0 because on a Raspberry Pi card0 is the 3D engine
# and card1 the display.
RAYLIB_CARDS = ("dri/by-path/platform-gpu-card", "dri/card1", "dri/card0", "dri/card2")
# What `rmp run` says of the card it found -- and what drm-x64-run looks for.
CARD_TAKEN = "the first card raylib tries that it can open and that has a display"

# DRM_IOCTL_AUTH_MAGIC, _IOW('d', 0x11, struct drm_auth): only a DRM master may
# ask it, so anyone else gets EACCES, and the master EINVAL for magic 0. It is
# how libdrm's own drmIsMaster() tells. The number is asm-generic's encoding,
# which these machines use; powerpc, mips and sparc encode it differently.
DRM_IOCTL_AUTH_MAGIC = 0x40046411
GENERIC_IOCTL_MACHINES = ("x86_64", "amd64", "i386", "i686", "aarch64", "arm64", "armv6l",
                          "armv7l", "riscv64")

# DRM_IOCTL_MODE_GETRESOURCES, _IOWR('d', 0xA0, struct drm_mode_card_res):
# what libdrm's drmModeGetResources() asks, and what raylib's card probe takes
# a card by. The struct is four __u64 and eight __u32, 64 bytes on every
# machine, and with its pointers 0 the kernel fills in the counts and nothing
# else. A card with no display -- a render-only GPU, a Raspberry Pi's 3D
# engine, a driver loaded without modesetting -- refuses it (EOPNOTSUPP, or
# EINVAL on older kernels), and raylib goes on to the next.
DRM_IOCTL_MODE_GETRESOURCES = 0xC04064A0
DRM_MODE_CARD_RES_SIZE = 64

# <linux/kd.h>: get and set a virtual console's keyboard mode.
KDGKBMODE, KDSKBMODE = 0x4B44, 0x4B45


def drm_master(card: Path):
    """True when opening `card` makes this process its DRM master -- nothing
    else draws on that screen -- False when something else is its master, None
    when that cannot be told. Closing it gives the mastery back up."""
    if platform.machine().lower() not in GENERIC_IOCTL_MACHINES:
        return None
    import errno
    import fcntl
    try:
        fd = os.open(card, os.O_RDWR | os.O_CLOEXEC | os.O_NOCTTY)
    except OSError:
        return None
    try:
        fcntl.ioctl(fd, DRM_IOCTL_AUTH_MAGIC, bytearray(4))
    except OSError as e:
        return {errno.EACCES: False, errno.EINVAL: True}.get(e.errno)
    finally:
        os.close(fd)
    return None


def drm_resources(card: Path):
    """True when `card` answers drmModeGetResources() -- it has a display,
    and raylib's probe stops at it -- False when it refuses, as raylib finds
    it refuses, None when that cannot be told: another ioctl encoding, or a
    card this process cannot open."""
    if platform.machine().lower() not in GENERIC_IOCTL_MACHINES:
        return None
    import fcntl
    try:
        fd = os.open(card, os.O_RDWR | os.O_CLOEXEC | os.O_NOCTTY)
    except OSError:
        return None
    try:
        fcntl.ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, bytearray(DRM_MODE_CARD_RES_SIZE))
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def describe_node(path: Path) -> str:
    """A device node as `ls -l` says who may use it: crw-rw---- root:video."""
    import grp
    import pwd
    import stat
    try:
        st = path.stat()
    except OSError as e:
        return e.strerror or "cannot be read"
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return f"{stat.filemode(st.st_mode)} {owner}:{group}"


def numbered(folder: Path, prefix: str) -> list[Path]:
    """folder/prefix0, prefix1 ... prefix10, in that order."""
    found = [p for p in folder.glob(prefix + "*") if re.fullmatch(prefix + r"[0-9]+", p.name)]
    return sorted(found, key=lambda p: int(p.name[len(prefix):]))


class Devices:
    """What a DRM/KMS game would meet on this machine. `missing` and `held`
    are reasons it cannot start whoever runs it; `blocked` are the nodes this
    user cannot open, which root or the video and input groups can; `notes`
    are true and do not stop it. `card` is the one raylib would draw on, run
    as this user, or None; `passed` the cards it tries before that one and
    passes over, each with why."""

    def __init__(self):
        self.missing = ""
        self.held: list[Path] = []
        self.blocked: list[str] = []
        self.notes: list[str] = []
        self.card = None
        self.passed: list[str] = []


def device_access(dev: Path) -> Devices:
    found = Devices()
    # A by-path link and the card it names are one card.
    cards = []
    for rel in RAYLIB_CARDS:
        card = dev / rel
        if card.exists() and all(not card.samefile(c) for c in cards):
            cards.append(card)
    if not cards:
        others = [p.name for p in numbered(dev / "dri", "card")]
        found.missing = (f"there is no {dev}/dri/card0, card1 or card2, so no screen a game can "
                         "draw on: no display driver with modesetting has loaded -- a virtual "
                         "machine without a display device, or a container started without "
                         "--device /dev/dri")
        if others:
            found.missing += f" (this machine has {', '.join(others)}, which raylib never tries)"
    else:
        # The card raylib takes, asked as raylib asks: in its order, the first
        # this user can open that answers drmModeGetResources(). One it cannot
        # open, or one with no display, it passes over -- and never looks
        # past the one that answers, so neither does this.
        closed = []
        for card in cards:
            if not node_access(card, os.R_OK | os.W_OK):
                closed.append(card)
                found.passed.append(f"you cannot open {card} -- as root, the game may draw "
                                    "there instead")
            elif drm_resources(card) is False:
                found.passed.append(f"{card} has no display: it answers no "
                                    "drmModeGetResources()")
            else:
                found.card = card
                break
        if found.card is None and closed:
            # Root may open these, and find the display there.
            found.blocked += [f"{c}  {describe_node(c)}: you cannot open it to draw"
                              for c in closed]
        elif found.card is None:
            tried = ", ".join(str(c) for c in cards)
            found.missing = (f"no card raylib tries has a display: {tried} answered no "
                             "drmModeGetResources() -- a GPU with no display engine, or a "
                             "display driver loaded without modesetting (nomodeset on the "
                             "kernel's command line)")
        elif drm_master(found.card) is False:
            found.held = [found.card]
    events = numbered(dev / "input", "event")
    if not events:
        found.notes.append(f"there is no {dev}/input/event*: the game reads the keys of the "
                           "terminal it runs on, and no mouse or gamepad")
    else:
        unreadable = [e for e in events if not node_access(e, os.R_OK)]
        if unreadable:
            more = f", and {len(unreadable) - 1} more" if len(unreadable) > 1 else ""
            found.blocked.append(f"{unreadable[0]}  {describe_node(unreadable[0])}: you cannot "
                                 f"read it{more} -- the keyboard, the mouse and the gamepads")
    return found


def quoted(path) -> str:
    import shlex
    return shlex.quote(str(path))


def refuse_devices(found: Devices, exe: Path) -> None:
    """Refused, saying what to do, when the game would start blind."""
    if found.missing:
        raise Refused(found.missing + ".")
    if found.held:
        raise Refused(
            f"something else draws on the screen: it is the DRM master of {found.held[0]}, and "
            "a game can only take a screen nobody holds. A desktop, most likely, on another "
            "virtual console: log out of it or stop it. sudo does not help -- root cannot take "
            f"the screen from it either. Inside that desktop, {DRM_ENV}=0 builds a game that "
            "opens a window.")
    if found.blocked:
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or "$USER"
        raise Refused("\n".join([
            "the game could not reach the screen and the keyboard from here (DRM/KMS):",
            *("  " + line for line in found.blocked),
            "Start it as root, this once:",
            f"  sudo {quoted(exe)}",
            "  (`rmp run sudo` does that: it builds as you and starts only the game with sudo.)",
            "Or, once and for good, put yourself in the video and input groups, then log out",
            "and in again, and `rmp run` starts it as you, without root:",
            f"  sudo usermod -aG video,input {user}"]))


class TerminalState:
    """The terminal the game shares with rmp, as it was before the game: its
    termios settings, its file status flags and, on a virtual console, its
    keyboard mode. raylib's DRM backend changes all three (InitKeyboard in
    rcore_drm.c: no echo, no line editing, no Ctrl+C, O_NONBLOCK, K_XLATE) and
    puts them back from an atexit handler, which a crash, a sanitizer's report
    or a kill never runs -- and the shell after it is left with no echo and
    no Ctrl+C. src/rmp/app/console.cpp puts them back from inside the game; this
    is what still does it after a SIGKILL, which nothing inside can catch."""

    def __init__(self, fd: int, attrs, flags: int, kbmode):
        self.fd = fd
        self.attrs = attrs
        self.flags = flags
        self.kbmode = kbmode

    @classmethod
    def save(cls, fd: int = 0):
        """The state of `fd`, or None when it is not a terminal."""
        if os.name == "nt":
            return None
        import fcntl
        import termios
        try:
            if not os.isatty(fd):
                return None
            attrs = termios.tcgetattr(fd)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        except (OSError, termios.error):
            return None
        return cls(fd, attrs, flags, cls.keyboard_mode(fd))

    @staticmethod
    def keyboard_mode(fd: int):
        """A virtual console's keyboard mode; None on any other terminal."""
        import fcntl
        mode = bytearray(4)
        try:
            fcntl.ioctl(fd, KDGKBMODE, mode)
        except OSError:
            return None
        return int.from_bytes(mode, sys.byteorder)

    def restore(self) -> list[str]:
        """Put it back. What had changed, by name; empty when nothing had."""
        import fcntl
        import termios
        changed = []
        try:
            if termios.tcgetattr(self.fd) != self.attrs:
                termios.tcsetattr(self.fd, termios.TCSANOW, self.attrs)
                changed.append("its settings (echo, line editing, Ctrl+C)")
            if fcntl.fcntl(self.fd, fcntl.F_GETFL) != self.flags:
                fcntl.fcntl(self.fd, fcntl.F_SETFL, self.flags)
                changed.append("its flags (O_NONBLOCK)")
            if self.kbmode is not None and self.keyboard_mode(self.fd) != self.kbmode:
                fcntl.ioctl(self.fd, KDSKBMODE, self.kbmode)
                changed.append("its keyboard mode")
        except (OSError, termios.error):
            pass
        return changed


def sudo_argv(exe: Path) -> list[str]:
    """`sudo -- GAME`, said before it runs: root for the game and nothing
    else. Never asked for by rmp on its own -- `rmp run sudo` is typed."""
    if effective_uid() == 0:
        print("  sudo     rmp is root already: starting the game as it is")
        return [str(exe)]
    if shutil.which("sudo") is None:
        raise Refused(f"there is no sudo here. Start the game as root some other way:\n"
                      f"  {quoted(exe)}")
    print("  sudo     starting the game, and only the game, as root:")
    print(f"           sudo -- {quoted(exe)}")
    print("  note     as root, the game saves in root's home folder and not in yours: with")
    print("           sudo's defaults, /root/.local/share/. The video and input groups avoid it.")
    return ["sudo", "--", str(exe)]


def refuse_sudo_for_a_window(ctx: Ctx) -> None:
    if not ctx.session().drm:
        raise Usage(f"sudo is for a game built for a Linux console (DRM/KMS), which takes the "
                    f"screen and the keyboard from /dev; a window needs no root. {DRM_ENV}=1 "
                    "builds for DRM/KMS.")


# [dev] sanitize = ["valgrind"] (Omar, 2026-12-11): what goes before every
# Debug program rmp starts. A definite or indirect leak and every bad read or
# write is the program's exit status, 99; what a system library keeps until
# the process ends is not a leak (CLAUDE.md, "No memory is lost").
VALGRIND = ("valgrind", "--leak-check=full", "--show-leak-kinds=definite,indirect",
            "--errors-for-leak-kinds=definite,indirect", "--error-exitcode=99",
            "--num-callers=40")
VALGRIND_SYSTEMS = ("Linux", "FreeBSD")
said_without_valgrind: set[Path] = set()


def under_valgrind(ctx: Ctx) -> list[str]:
    """valgrind and its options when the project's [dev] sanitize lists it and
    this machine can run it; nothing otherwise. Missing, it is said once and
    the program starts without it -- unless RMP_REQUIRE_SANITIZERS=1, where a
    run without it is refused, as CMake refuses a build without the others."""
    sanitize = read_toml_quietly(ctx.root).get("dev", {}).get("sanitize", [])
    if not isinstance(sanitize, list) or "valgrind" not in sanitize:
        return []
    if system_name() not in VALGRIND_SYSTEMS:
        return []
    if shutil.which("valgrind"):
        return list(VALGRIND)
    if os.environ.get("RMP_REQUIRE_SANITIZERS") == "1":
        raise Refused("[dev] sanitize lists valgrind, and valgrind is not installed here; "
                      "RMP_REQUIRE_SANITIZERS=1 refuses a run without it. `rmp doctor` says "
                      "how to get it")
    if ctx.root not in said_without_valgrind:
        said_without_valgrind.add(ctx.root)
        print("  warning  [dev] sanitize lists valgrind, which is not installed here: the "
              "program starts without it (rmp doctor says how to get it)")
    return []


# rmp run rr (Omar, 2026-12-12): the game recorded by rr, the developer's own
# tool -- not in the image, never in CI -- so a bug that happened once can be
# replayed, backwards too, with `rr replay`. rr needs the CPU's performance
# counters: native Linux, not WSL2, not most virtual machines.
RR_DIR = "build/rr"
RR_CANNOT = ("rr needs the processor's performance counters, which native Linux has and WSL2, "
             "most virtual machines and some newer processors do not give it; `rr record` "
             "said why above")


def rr_record(ctx: Ctx) -> tuple[list[str], dict[str, str]]:
    """The words that put the game under `rr record`, and what its environment
    gains: the recordings in build/rr/, and no leak check at exit -- LeakSanitizer
    stops the process with ptrace, which rr holds."""
    if system_name() != "Linux":
        raise Refused(f"rr records on Linux only, and this is {system_name()}")
    if shutil.which("rr") is None:
        raise Refused("rr is not installed: `rmp doctor` says how to install it here")
    asan = os.environ.get("ASAN_OPTIONS", "")
    return (["rr", "record"],
            {"_RR_TRACE_DIR": str(ctx.root / RR_DIR),
             "ASAN_OPTIONS": f"{asan}:detect_leaks=0" if asan else "detect_leaks=0"})


def start_game(ctx: Ctx, exe: Path, env=None, capture: bool = False, sudo: bool = False,
               record: bool = False, debug: bool = True):
    """Start a game a build made, and hand back how it ended. On a Linux
    console, ask first whether it can reach the screen and the keyboard --
    refused, with what to do, when it cannot -- and put the terminal back
    afterwards, whatever the game did to it. A debug build under valgrind when
    [dev] sanitize says so; under `rr record` when `record` does."""
    if sudo:
        refuse_sudo_for_a_window(ctx)
    under = under_valgrind(ctx) if debug else []
    if record:
        if under:
            raise Refused('valgrind and rr cannot both run the game: [dev] sanitize = '
                          '["valgrind"] is set, so record a release (`rmp run rr release`) or '
                          'take valgrind out of [dev] sanitize')
        under, more = rr_record(ctx)
        env = {**(env or {}), **more}
    if not ctx.session().drm:
        done = ctx.run([*under, exe], env=env, check=False, capture=capture)
        if record:
            said_how_to_replay(ctx, done.returncode)
        return done
    found = device_access(DEV)
    if sudo:
        # Root opens every node, which is what sudo is for; it does not make a
        # card that is not there, or take one something else holds -- refused
        # before sudo asks for a password, as for anyone.
        found.blocked = []
    refuse_devices(found, exe)
    if found.card is not None:
        print(f"  screen   the game draws on {found.card}, {CARD_TAKEN}")
        for passed in found.passed:
            print(f"           passed over: {passed}")
    for note in found.notes:
        print(f"  note     {note}")
    argv = sudo_argv(exe) if sudo else [str(exe)]
    # After sudo, before the game: valgrind cannot start a set-uid sudo.
    argv = [*argv[:-1], *under, argv[-1]]
    terminal = TerminalState.save(GAME_STDIN)
    try:
        done = ctx.run(argv, env=env, check=False, capture=capture)
        if record:
            said_how_to_replay(ctx, done.returncode)
        return done
    finally:
        changed = terminal.restore() if terminal is not None else []
        if changed:
            print(f"  console  the game left the terminal changed -- {', '.join(changed)} -- "
                  "and rmp put it back")


def said_how_to_replay(ctx: Ctx, code: int) -> None:
    """After `rr record`: where the recording is and the one command that
    replays it, or why there is none."""
    latest = ctx.root / RR_DIR / "latest-trace"
    if latest.exists():
        print(f"  recorded  {RR_DIR}/latest-trace (the game ended with {code})")
        print(f"  replay    rr replay {RR_DIR}/latest-trace")
    else:
        print(f"  nothing recorded: {RR_CANNOT}")


# ---------------------------------------------------------------------------
# Test stages, as data: tests/rmp_test.py compares them with the CI lint job.
# ---------------------------------------------------------------------------

class Stage:
    def __init__(self, name, summary, steps, scope="framework", in_all=True, when=None):
        self.name = name
        self.summary = summary
        self.steps = steps
        self.scope = scope  # "framework", "game" or "both"
        self.in_all = in_all
        # A glob under the project: with nothing matching, the stage has
        # nothing to check and says so instead of failing.
        self.when = when


def run_step(ctx: Ctx, step) -> None:
    kind = step[0]
    if kind == "run":
        argv = [ctx.python if a == "{python}" else ctx.bash() if a == "bash" else a
                for a in step[1]]
        # A program the debug build made -- .exe on Windows, and the one in
        # build/debug-drm on a Linux console -- under valgrind when [dev]
        # sanitize says so.
        built = isinstance(argv[0], str) and argv[0].startswith(DEBUG_DIR + "/")
        argv = [str(ctx.exe(ctx.build_dir() + a[len(DEBUG_DIR):]))
                if isinstance(a, str) and a.startswith(DEBUG_DIR + "/") else a for a in argv]
        if built:
            argv = [*under_valgrind(ctx), *argv]
        env = step[2] if len(step) > 2 else None
        ctx.run(argv, env=env)
    elif kind == "configure":
        configure(ctx, ctx.preset(), *step[1], capture=True)
    elif kind == "build":
        ctx.run(["cmake", "--build", "--preset", ctx.preset(),
                 *(["--target", step[1]] if step[1] else [])], capture=True)
    elif kind == "smoke":
        name = ctx.name()
        # On a console the boot is on its screen, and asks what `rmp run` asks.
        got = start_game(ctx, ctx.exe(f"{ctx.build_dir()}/{name}"),
                         env={"RAY_TEST_MAX_FRAMES": "10"}, capture=True)
        out = got.stdout or ""
        # The report and the exit status first, and both are verdicts: the
        # markers are printed before the process ends, and LeakSanitizer
        # reports at exit, after them, with a status this used to ignore.
        report = sanitizer_report(out)
        if report:
            sys.stdout.write(report)
            raise Refused(f"a sanitizer reported the run above (exit {got.returncode})")
        if got.returncode != 0:
            sys.stdout.write(out[-4000:])
            raise Refused(f"the game exited with status {got.returncode}")
        if "RAY_TEST_BOOT_OK assets_failed=0 " not in out:
            sys.stdout.write(out)
            raise Refused("the game did not boot, or an asset failed to load")
        if "RAY_TEST_RENDER_OK" not in out:
            sys.stdout.write(out)
            raise Refused("the game booted and drew nothing")
        # The mistakes of the game's that the framework said once
        # (RMP_REPORT_ONCE: a widget outside begin()/end(), an action nobody
        # defined...), counted and printed after the last frame. A report is
        # by definition a mistake in the game, in a game made with `rmp new`
        # as in the framework (Omar, 2026-10-11): it fails here. A game in
        # plain C -- examples/plain_c's recipe takes src/rmp/ away -- has no
        # framework to report anything, and prints no count.
        if not (ctx.root / "src" / "rmp").is_dir():
            print("  ok    booted and rendered (plain C: no framework to report a mistake)")
            return
        if not re.search(r"RAY_TEST_REPORTS=0$", out, re.M):
            sys.stdout.write("".join(line for line in out.splitlines(keepends=True)
                                     if "WARNING" in line or "RAY_TEST_REPORTS" in line))
            raise Refused("the framework reported a mistake in the game (the WARNING lines "
                          "above, said once each) -- or the run printed no RAY_TEST_REPORTS "
                          "line at all")
        print("  ok    booted and rendered, and the framework reported no mistake in it")
        boot_without_a_screen(ctx)
    elif kind == "fmt-check":
        fmt(ctx, check=True)
    elif kind == "render":
        ctx.run(["sh", "tools/render_check.sh", "Ninja", "", ctx.name(), step[1]])
    else:  # pragma: no cover - a typo in STAGES
        raise AssertionError(f"unknown step {kind!r}")


SANITIZER_MARKS = ("ERROR: AddressSanitizer", "ERROR: LeakSanitizer", "runtime error:",
                   # ThreadSanitizer, under [dev] sanitize = ["thread"]
                   "WARNING: ThreadSanitizer:", "ERROR: ThreadSanitizer",
                   # valgrind's memcheck, under [dev] sanitize = ["valgrind"]
                   "are definitely lost in loss record", "are indirectly lost in loss record",
                   "Invalid read of size", "Invalid write of size", "Invalid free()",
                   "Mismatched free()", "depends on uninitialised value",
                   "Use of uninitialised value")

# What a game says when no window could open (src/rmp/app/app.cpp).
BOOT_FAIL = "RAY_TEST_BOOT_FAIL"


def boot_without_a_screen(ctx: Ctx) -> None:
    """A desktop Linux game started where no window can open -- no X server,
    no Wayland compositor -- says so and ends with 1. raylib's CloseWindow()
    after a failed InitWindow() called OpenGL through function pointers nobody
    had loaded, and the game died of SIGSEGV on its way out instead
    (thirdparty/raylib/PATCHES.md) -- as it did on any machine whose window
    could not open: no OpenGL 3.3, a driver that refused. Linux's desktop only:
    nowhere else can a run be given no screen, and a console's game is DRM's."""
    if system_name() != "Linux" or ctx.session().drm:
        return
    # Empty, not unset: GLFW and RGFW read both, and a name that is there and
    # names nothing is what a machine with neither server gives them.
    got = ctx.run([*under_valgrind(ctx), ctx.exe(f"{ctx.build_dir()}/{ctx.name()}")],
                  env={"RAY_TEST_MAX_FRAMES": "10", "DISPLAY": "", "WAYLAND_DISPLAY": ""},
                  check=False, capture=True)
    out = got.stdout or ""
    report = sanitizer_report(out)
    if report:
        sys.stdout.write(report)
        raise Refused(f"with no screen to open a window on, a sanitizer reported the run "
                      f"above (exit {got.returncode})")
    if got.returncode != 1 or BOOT_FAIL not in out:
        sys.stdout.write(out[-4000:])
        raise Refused(f"with no screen to open a window on, the game ended with "
                      f"{got.returncode}: it must say {BOOT_FAIL} and end with 1")
    print("  ok    and with no screen to open a window on, it said so and ended with 1")


def sanitizer_report(out: str) -> str:
    """The first sanitizer report in a run's output -- its first forty lines,
    the error and the stack that got there -- or "" when there is none."""
    lines = out.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if any(mark in line for mark in SANITIZER_MARKS):
            return "".join(lines[i:i + 40])
    return ""


LOCALES_ENV = {"LOCPATH": "build/test-locales"}

STAGES = [
    Stage("fmt", "every file is clang-format clean", [("fmt-check",)]),
    Stage("config", "the .toml, the pinned versions and every licence",
          [("run", ["{python}", "tools/configure.py", "--check"]),
           ("run", ["bash", "tools/versions_check.sh"]),
           ("run", ["{python}", "tools/license_db.py", "--check"])], scope="both"),
    Stage("repo", "the index tracks sources, not build output",
          [("run", ["bash", "tools/repo_check.sh"])]),
    Stage("seam", "nothing in src/rmp reads the clock, input or rand() itself",
          [("run", ["bash", "tools/seam_check.sh"])]),
    Stage("workflows", "every reusable workflow gets what it asks for",
          [("run", ["bash", "tools/workflow_check.sh"])]),
    Stage("portable", "the scripts run on macOS's bash 3.2 and the BSDs",
          [("run", ["bash", "tools/portable_check.sh"])]),
    Stage("shell", "no `A && B || C` in the shell",
          [("run", ["bash", "tools/shell_pattern_check.sh"])]),
    Stage("naming", "the names follow the convention, every #if branch",
          [("run", ["bash", "tools/naming_check.sh"])]),
    Stage("style", "the style rules clang-tidy cannot see, every #if branch",
          [("run", ["bash", "tools/style_check.sh"])]),
    Stage("ownership", "nothing owned by hand: new/delete, raylib's Load*/Unload*",
          [("run", ["bash", "tools/ownership_check.sh"])]),
    Stage("pointers", "no raw pointer and no C string a game can name",
          [("run", ["{python}", "tools/pointer_check.py"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "pointer_check_test.py"])]),
    Stage("cppcheck", "cppcheck: no finding in our code, every suppression says why",
          [("run", ["bash", "tools/cppcheck_check.sh"])], scope="both"),
    Stage("headers", "every public header stands alone",
          [("run", ["bash", "tools/header_check.sh"])]),
    Stage("cost", "what each public header costs to include",
          [("run", ["bash", "tools/header_cost_check.sh"])]),
    # The gates above, each seen red: copied with what it reads into a scratch
    # tree, a mistake of its kind planted, and FAIL said and named -- and
    # green on the tree as it is (tests/gates_red_test.py lists every one).
    Stage("gates", "each tools/*_check.sh seen red on a planted mistake",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "gates_red_test.py"])]),
    Stage("text", "every language [lang] ships has every text",
          [("run", ["{python}", "tools/text_tool.py", "check"])], scope="both"),
    Stage("yarn", "every Yarn script compiles, against what the C++ registers",
          [("configure", []),
           ("build", "rmp_yarnc"),
           ("run", ["{python}", "tools/yarn_tool.py", "check", "--yarnc",
                    "build/debug/rmp_yarnc"])], scope="both", when="**/resources/**/*.yarn"),
    Stage("text-tool", "rmp text's and rmp yarn's tools, each mistake seen",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "text_tool_test.py"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "yarn_tool_test.py"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "ink_to_yarn_test.py"])]),
    Stage("configure", "tools/configure.py, every rejection",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "configure_test.py"])]),
    Stage("rmp", "this command itself",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "rmp_test.py"])]),
    # tools/api_change.py, the judge of the `api` job of ci.yml.
    Stage("api", "the API-change gate: what a pull request changes of the API",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "api_change_test.py"])]),
    Stage("binaries", "the readers that judge a shipped .exe and Mac binary",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "binary_check_test.py"])]),
    Stage("size", "every shipped binary has a size budget, and its reader works",
          [("run", ["{python}", "tools/size_check.py", "--check-file"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "size_check_test.py"])]),
    Stage("unit", "the unit tests in two orders, and tests/game/",
          [("configure", ["-DBUILD_TESTS=ON", "-DRMP_WERROR=ON"]),
           ("build", "unit_test"),
           ("run", ["bash", "tools/test_locales.sh", "build/test-locales"]),
           ("run", ["build/debug/unit_test"], LOCALES_ENV),
           ("run", ["build/debug/unit_test", "--order-by=rand", "--rand-seed=1337",
                    "--test-suite-exclude=audio: device"], LOCALES_ENV),
           # The demo game's tests: the copy every game starts from.
           ("build", "game_test"),
           ("run", ["build/debug/game_test"])]),
    Stage("unit", "your tests in tests/game/, with no window",
          [("configure", ["-DBUILD_TESTS=ON"]),
           ("build", "game_test"),
           ("run", ["build/debug/game_test"])], scope="game", when="tests/game/*.cpp"),
    Stage("layout", "the UI layout at four resolutions, headless",
          [("configure", ["-DBUILD_UI_TESTS=ON"]),
           ("build", "ui_layout_test"),
           ("run", ["build/debug/ui_layout_test"])]),
    # The deep test campaign (tests/deep.cmake, tools/fuzz.sh, tools/mutation.sh).
    # property: the campaign's own gates, then RapidCheck at the fixed seed
    # tests/property/main.cpp sets, then Hypothesis at its `ci` profile -- which
    # says so and skips without hypothesis installed, unless
    # RMP_REQUIRE_HYPOTHESIS=1 (CI, the image has it). The configure comes
    # first: it writes include/rmp/generated/config.h, which the resilience
    # list reads the headers with, and `rmp test property` on a fresh checkout
    # failed on its absence.
    Stage("property", "properties: RapidCheck on the C++, Hypothesis on the Python",
          [("configure", ["-DBUILD_TESTS=ON", "-DRMP_WERROR=ON"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "campaign_test.py"]),
           ("build", "property_test"),
           ("run", ["build/debug/property_test"]),
           ("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "*_property_test.py"])]),
    Stage("ui-render", "the UI on a real GPU: a hidden window, read back",
          [("configure", ["-DBUILD_UI_TESTS=ON"]),
           ("build", "ui_render_test"),
           ("run", ["build/debug/ui_render_test"])]),
    Stage("render", "draw a frame in software and check it",
          [("render", "check")], scope="both"),
    Stage("smoke", "build the game, boot it, see it draw",
          [("configure", []), ("build", None), ("smoke",)], scope="both"),
    # The two halves of the script, one after the other: CI runs them side by
    # side, `boot` in the examples job and `e2e` in a job of its own.
    Stage("examples", "boot every example, play the platformer and the e2e scripts",
          [("run", ["{python}", "tools/configure.py"]),
           ("run", ["bash", "tools/examples_build.sh", "boot"]),
           ("run", ["bash", "tools/examples_build.sh", "e2e"])], in_all=False),
    Stage("sanitize", "the unit and layout tests again, under gcc's ASan and UBSan",
          [("run", ["bash", "tools/test_locales.sh", "build/test-locales"]),
           ("run", ["bash", "tools/sanitize_check.sh"])], in_all=False),
    # A second instrumented tree (build/fuzz) and minutes of Mull: by name.
    Stage("fuzz", "every fuzz target built, and every committed input replayed",
          [("run", ["bash", "tools/fuzz.sh", "build"]),
           ("run", ["bash", "tools/fuzz.sh", "replay"])], in_all=False),
    Stage("mutation", "Mull and mutmut against every floor (build image, hours)",
          [("run", ["bash", "tools/mutation.sh", "all"])], in_all=False),
    Stage("coverage", "what the tests run of src/rmp, against its floors",
          [("run", ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p",
                    "coverage_report_test.py"]),
           ("run", ["bash", "tools/coverage_check.sh"])], in_all=False),
    Stage("render-update", "record the frame as the new golden hash",
          [("render", "update")], in_all=False),
    # Inside the pinned build image only: the goldens are compared exactly,
    # so they are drawn by the compiler and renderer that compares them. The
    # script and the driver both refuse anywhere else, and say how to run it.
    Stage("e2e-update", "record every e2e shot as its golden (inside the build image)",
          [("run", ["{python}", "tools/configure.py"]),
           ("run", ["bash", "tools/examples_build.sh", "e2e"], {"RMP_E2E_UPDATE": "1"})],
          in_all=False),
]


def stages_for(mode: str) -> list[Stage]:
    return [s for s in STAGES if s.scope in (mode, "both")]


def all_stages(mode: str) -> list[Stage]:
    return [s for s in stages_for(mode) if s.in_all]


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------

def no_args(args):
    if args:
        raise Usage(f"unexpected: {' '.join(args)}")


def one_of(args, allowed, default):
    if not args:
        return default
    if len(args) > 1 or args[0] not in allowed:
        raise Usage(f"expected one of {', '.join(allowed)}, not {' '.join(args)}")
    return args[0]


RUN_WORDS = ("rr", "release", "sudo")


def cmd_run(ctx, args):
    if args and args[0] == "windows":
        return run_windows(ctx, windows_toolchain(args[1:]))
    # Debug by default; `release` the build a player gets; `rr` recorded; in any
    # order, each once.
    for word in args:
        if word not in RUN_WORDS:
            raise Usage(f"rmp run takes {', '.join(RUN_WORDS)} or windows, not {word!r}")
    if len(set(args)) != len(args):
        raise Usage(f"rmp run was given {' '.join(args)}: each word once")
    sudo, record, release = "sudo" in args, "rr" in args, "release" in args
    if sudo and record:
        raise Usage("rmp run takes sudo or rr, not both: rr does not record through sudo")
    if sudo:
        # Before the build, not after it: nothing is built for a refusal.
        refuse_sudo_for_a_window(ctx)
    if record:
        rr_record(ctx)  # refused before anything is built
    name = build(ctx, release)
    # The game's own exit code is rmp's: a crash is not a success.
    return start_game(ctx, ctx.exe(f"{ctx.build_dir(release)}/{name}"), sudo=sudo,
                      record=record, debug=not release).returncode


def cmd_build(ctx, args):
    if args and args[0] == "windows":
        exe = build_windows(ctx, windows_toolchain(args[1:]))
        print(f"  built  {exe.relative_to(ctx.root)}")
        return OK
    release = one_of(args, ("release",), "debug") == "release"
    name = build(ctx, release)
    print(f"  built  {ctx.exe(f'{ctx.build_dir(release)}/{name}').relative_to(ctx.root)}")
    return OK


def cmd_web(ctx, args):
    no_args(args)
    emsdk = os.environ.get("EMSDK", "")
    if not emsdk or not Path(emsdk).is_dir():
        raise Refused("the web build needs the emsdk: activate it first (source "
                      "emsdk_env.sh, or emsdk_env.ps1 on Windows), so that EMSDK is set")
    configure(ctx, "web")
    ctx.run(["cmake", "--build", "--preset", "web"])
    name = ctx.name()
    print(f"build/web/{name}.html -- serve it, do not open the file directly:")
    print(f"  {Path(ctx.python).name} -m http.server 8000 --directory build/web")
    return OK


def gradle_flags(ctx: Ctx) -> list[str]:
    """`--offline` inside the build image, whose Gradle home (GRADLE_USER_HOME)
    is warmed for this project and must be all Gradle reads: [android]
    gradle_offline, which tools/configure.py writes to generated.properties.
    Anywhere else Gradle fetches what it lacks, as it always has."""
    if not os.environ.get("GRADLE_USER_HOME"):
        return []
    props = ctx.root / "raymob/generated.properties"
    text = props.read_text(encoding="utf-8") if props.is_file() else ""
    return ["--offline"] if "gradle.offline=true" in text.splitlines() else []


def cmd_android(ctx, args):
    no_args(args)
    start = time.time()
    ctx.run([ctx.python, "tools/configure.py"])
    raymob = ctx.root / "raymob"
    if os.name == "nt":
        ctx.run([str(raymob / "gradlew.bat"), "assembleDebug", *gradle_flags(ctx)], cwd=raymob)
    else:
        # sh ./gradlew and not ./gradlew: a checkout without the exec bit
        # (a zip, a copy) still builds.
        ctx.run(["sh", "./gradlew", "assembleDebug", *gradle_flags(ctx)], cwd=raymob)
    apks = sorted(raymob.rglob("*.apk"))
    if not apks:
        raise Refused("Gradle finished and wrote no APK")
    for apk in apks:
        mark = "new " if apk.stat().st_mtime >= start - 1 else "    "
        print(f"  {mark} {apk.relative_to(ctx.root)}")
    return OK


# ---------------------------------------------------------------------------
# Windows, from Linux
# ---------------------------------------------------------------------------
#
# The .exe a player gets, made on this machine: MinGW-w64's GCC by default, or
# clang-cl, which builds against Microsoft's own C runtime and links with
# lld-link, as MSVC builds on Windows. Both are release builds of the
# windows-x64 target, each in a folder of its own (BUILD_DIRS).

# Each toolchain's preset (CMakePresets.json), and the folder it builds into.
WINDOWS_TOOLCHAINS = {"mingw": "windows", "clang-cl": "windows-clang-cl"}
WINDOWS_DIRS = {"mingw": "build/windows", "clang-cl": "build/windows-clang-cl"}

# xwin's default C++ library wants a clang-cl at least as new as the Visual
# Studio it comes from (yvals_core.h says which, and cmake/windows_clang_cl.cmake
# checks): an older clang-cl gets the newest library it can compile.
CRT_FOR_CLANG = {16: "14.39.17.9", 17: "14.42.17.12", 18: "14.43.17.13"}


def windows_toolchain(args) -> str:
    if not args:
        return "mingw"
    if len(args) > 1 or args[0] not in WINDOWS_TOOLCHAINS:
        raise Usage(f"expected `windows` or `windows clang-cl`, not "
                    f"`windows {' '.join(args)}`")
    return args[0]


def xwin_dir() -> Path:
    return Path(os.environ.get("XWIN_DIR") or Path.home() / ".xwin")


def clang_cl_major() -> int:
    """The major version of the clang-cl the toolchain file will find: on PATH,
    or the newest of Debian's and Ubuntu's /usr/lib/llvm-*/bin."""
    found = shutil.which("clang-cl")
    if not found:
        dirs = sorted(Path("/usr/lib").glob("llvm-*/bin/clang-cl"),
                      key=lambda p: [int(x) for x in re.findall(r"\d+", p.parts[3])],
                      reverse=True)
        found = str(dirs[0]) if dirs else ""
    if not found:
        raise Refused("clang-cl is not installed: it comes with LLVM (Debian and Ubuntu: "
                      "the clang and lld packages); the build image has it")
    got = subprocess.run([found, "--version"], capture_output=True, text=True)
    match = re.search(r"clang version (\d+)", got.stdout)
    return int(match.group(1)) if match else 0


def ensure_xwin(ctx: Ctx) -> None:
    """Microsoft's C runtime and Windows SDK, for clang-cl, in XWIN_DIR
    (~/.xwin): downloaded once, by xwin, after the licence is accepted --
    their licence does not allow anyone else to hand them out, the build
    image included."""
    where = xwin_dir()
    if ((where / "crt/include/yvals_core.h").is_file()
            and (where / "crt/lib/x86_64/libcmtd.lib").is_file()
            and (where / "sdk/include/um/windows.h").is_file()):
        return
    xwin = shutil.which("xwin")
    if not xwin:
        raise Refused("clang-cl needs Microsoft's C runtime and Windows SDK, which xwin "
                      "downloads, and xwin is not installed: `cargo install --locked xwin`, "
                      "or build inside the build image, which has it")
    print("  clang-cl builds against Microsoft's C runtime and the Windows SDK, which")
    print("  xwin downloads from Microsoft into " + str(where) + " (about 800 MB). That")
    print("  is accepting Microsoft's licence for them, the one of Visual Studio's Build")
    print("  Tools: https://go.microsoft.com/fwlink/?LinkId=2086102")
    if os.environ.get("RMP_ACCEPT_MICROSOFT_LICENSE") != "1":
        if not sys.stdin.isatty():
            raise Refused("not asked on a terminal: run it on one, or set "
                          "RMP_ACCEPT_MICROSOFT_LICENSE=1 to say you accept it")
        answer = input("  Accept Microsoft's licence and download? Type yes: ")
        if answer.strip().lower() != "yes":
            raise Refused("not accepted: nothing was downloaded")
    crt = CRT_FOR_CLANG.get(clang_cl_major())
    ctx.run([xwin, "--accept-license", *(["--crt-version", crt] if crt else []),
             "splat", "--include-debug-libs", "--output", str(where)])


def build_windows(ctx: Ctx, toolchain: str) -> Path:
    if on_windows():
        raise Refused("this is Windows already: `rmp build release` builds the .exe here")
    if toolchain == "clang-cl":
        ensure_xwin(ctx)
    preset = WINDOWS_TOOLCHAINS[toolchain]
    configure(ctx, preset)
    name = ctx.name()
    ctx.run(["cmake", "--build", "--preset", preset, "--target", name])
    return ctx.root / WINDOWS_DIRS[toolchain] / f"{name}.exe"


def run_windows(ctx: Ctx, toolchain: str) -> int:
    """The .exe, built and started here under Wine: a quick look, not a proof
    of Windows -- Wine is not Windows."""
    exe = build_windows(ctx, toolchain)
    wine = shutil.which("wine64") or shutil.which("wine")
    if not wine:
        raise Refused(f"built {exe.relative_to(ctx.root)}; Wine is not installed to start "
                      "it here (x86-64 only: there is no Wine for x86 programs on ARM)")
    return ctx.run([wine, exe], env={"WINEDEBUG": "-all"}, check=False).returncode


# ---------------------------------------------------------------------------
# What a release ships, made here
# ---------------------------------------------------------------------------
#
# The archive CI would upload for a target, made on this machine into
# build/package/: the binary, the resource pack and the licences, packed with
# UPX where [upx] asks -- the same scripts the release jobs run.



def linux_libc() -> str:
    """This Linux's C library, glibc or musl -- two libraries, and a binary
    of one does not start on the other, so the archive's name says which.
    glibc answers confstr() with its version; musl knows the question and
    has no answer. A door the tests can stand in for."""
    try:
        if os.confstr("CS_GNU_LIBC_VERSION"):
            return "glibc"
    except (ValueError, OSError):
        pass
    return "musl"


def host_target(ctx: Ctx) -> str:
    """This machine's target name, as the release jobs name theirs."""
    system = system_name()
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64",
            "riscv64": "riscv64"}.get(machine, machine)
    if system == "Darwin":
        return "macos"
    if system == "Windows":
        return f"windows-{arch}"
    if system == "Linux":
        return f"linux-{arch}-{linux_libc()}" + ("-drm" if ctx.session().drm else "")
    return f"{system.lower()}-{arch}"


# What the macos job hands its configure (tools/ci/apple.sh): one binary for both
# kinds of Mac. `rmp package` on a Mac built for the one it ran on, and called
# the archive by the release's name.
MACOS_UNIVERSAL = "-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64"


def upx_wanted(ctx: Ctx, target: str) -> bool:
    """Whether [upx] enabled names this target. Asked here, before
    tools/upx_pack.sh, which is bash: FreeBSD, OpenBSD and NetBSD ship none,
    and `rmp package` there stopped on "bash: not found" to be told by the
    script that there was nothing to pack."""
    got = ctx.run([ctx.python, "tools/configure.py", "--print-upx"], check=False, capture=True)
    if got.returncode != 0:
        raise Refused("tools/configure.py --print-upx failed, so [upx] enabled could not be "
                      "read:\n" + (got.stderr or got.stdout or "").strip())
    try:
        return target in json.loads(got.stdout or "[]")
    except json.JSONDecodeError as e:
        raise Refused(f"tools/configure.py --print-upx did not print a list: {e}") from e


def make_pack(ctx: Ctx) -> None:
    """resources/resources.rres, which a framework game's release ships alone:
    made with this machine's own tools, whatever the archive is for."""
    if (ctx.root / "src/rmp").is_dir():
        cmd_pack(ctx, [])


def stage_and_zip(ctx: Ctx, target: str, files: list[Path], licences: Path,
                  ship_resources: bool = True) -> Path:
    name = ctx.name()
    out = ctx.root / "build/package"
    stage = out / f"{name}-{target}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    for f in files:
        if not f.is_file():
            raise Refused(f"{f.relative_to(ctx.root)} is not there: the build wrote no such file")
        shutil.copy2(f, stage / f.name)
    if licences.is_file():
        shutil.copy2(licences, stage / "LICENSES.txt")
    if ship_resources:
        ctx.run(["sh", "tools/ship_resources.sh", stage])
    archive = shutil.make_archive(str(out / f"{name}-{target}"), "zip", stage)
    print(f"  packed {Path(archive).relative_to(ctx.root)}")
    return Path(archive)


def cmd_package(ctx, args):
    target = one_of(args[:1], ("desktop", "windows", "web", "android"), "desktop")
    rest = args[1:]
    licences = ctx.root / "cmake/generated/LICENSES.txt"
    if target == "desktop":
        no_args(rest)
        make_pack(ctx)
        universal = (MACOS_UNIVERSAL,) if system_name() == "Darwin" else ()
        name = build(ctx, release=True, extra=universal)
        exe = ctx.exe(f"{ctx.build_dir(release=True)}/{name}")
        if not exe.is_file():
            raise Refused(f"{exe.relative_to(ctx.root)} is not there: the build wrote no such file")
        where = host_target(ctx)
        shipped = ctx.root / "build/package" / exe.name
        shipped.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exe, shipped)
        if not on_windows() and upx_wanted(ctx, where):
            if shutil.which("bash") is None:
                raise Refused(f"[upx] enabled names {where}, and tools/upx_pack.sh, which packs "
                              "it, needs bash, which is not installed here.\nInstall bash, or "
                              f"take {where} out of [upx] enabled.")
            ctx.run([ctx.bash(), "tools/upx_pack.sh", where, shipped])
        stage_and_zip(ctx, where, [shipped], licences)
        shipped.unlink()
    elif target == "windows":
        toolchain = windows_toolchain(rest)
        make_pack(ctx)
        exe = build_windows(ctx, toolchain)
        stage_and_zip(ctx, "windows-x64" + ("-clang-cl" if toolchain == "clang-cl" else ""),
                      [exe], licences)
    elif target == "web":
        no_args(rest)
        cmd_web(ctx, [])
        name = ctx.name()
        web = ctx.root / "build/web"
        stage_and_zip(ctx, "web", [web / f"{name}.{ext}" for ext in ("html", "js", "wasm", "data")],
                      ctx.root / "cmake/generated/web/LICENSES.txt", ship_resources=False)
    else:
        no_args(rest)
        package_android(ctx)
    return OK


ANDROID_SIGNING = ("ANDROID_KEYSTORE_FILE", "ANDROID_KEYSTORE_PASSWORD", "ANDROID_KEY_ALIAS",
                   "ANDROID_KEY_PASSWORD")


def package_android(ctx: Ctx) -> None:
    """The release bundle (.aab, what Google Play takes) and a release APK
    (what a phone installs from a file), signed with your upload key."""
    missing = [v for v in ANDROID_SIGNING if not os.environ.get(v)]
    if missing:
        raise Refused("a release for Android is signed with your upload key, and "
                      f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set: "
                      "ANDROID_KEYSTORE_FILE is the .jks or .keystore file, and the other "
                      "three its passwords and alias. `rmp android` builds a debug APK "
                      "without them")
    keystore = Path(os.environ["ANDROID_KEYSTORE_FILE"]).expanduser().resolve()
    if not keystore.is_file():
        raise Refused(f"ANDROID_KEYSTORE_FILE is {keystore}, and there is no such file")
    ctx.run([ctx.python, "tools/configure.py"])
    raymob = ctx.root / "raymob"
    gradle = ([str(raymob / "gradlew.bat")] if os.name == "nt" else ["sh", "./gradlew"])
    ctx.run([*gradle, "bundleRelease", "assembleRelease", *gradle_flags(ctx)], cwd=raymob,
            env={"ANDROID_KEYSTORE_FILE": str(keystore)})
    out = ctx.root / "build/package"
    out.mkdir(parents=True, exist_ok=True)
    name = ctx.name()
    found = 0
    for kind, ext in (("bundle", "aab"), ("apk", "apk")):
        for f in sorted((raymob / "app/build/outputs" / kind / "release").glob(f"*.{ext}")):
            dest = out / f"{name}-android.{ext}"
            shutil.copy2(f, dest)
            print(f"  packed {dest.relative_to(ctx.root)}")
            found += 1
    if found < 2:
        raise Refused("Gradle finished without both the release .aab and .apk")


def cmd_pack(ctx, args):
    no_args(args)
    configure(ctx, ctx.preset())
    ctx.run(["cmake", "--build", "--preset", ctx.preset(), "--target", "pack_resources"])
    return OK


def cmd_yarn(ctx, args):
    if not args or args[0] not in ("check", "ysls") or (args[0] == "ysls" and len(args) > 1):
        raise Usage("rmp yarn takes check [FILE.yarn ...] or ysls")
    tool = ctx.root / "tools" / "yarn_tool.py"
    if args[0] == "ysls":
        ctx.run([ctx.python, tool, "ysls"])
        return OK
    configure(ctx, ctx.preset())
    ctx.run(["cmake", "--build", "--preset", ctx.preset(), "--target", "rmp_yarnc"])
    ctx.run([ctx.python, tool, "check", "--yarnc", ctx.exe(f"{ctx.build_dir()}/rmp_yarnc"),
             *args[1:]])
    return OK


def cmd_text(ctx, args):
    if len(args) != 1 or args[0] not in ("scan", "check"):
        raise Usage("rmp text takes scan or check")
    ctx.run([ctx.python, ctx.root / "tools" / "text_tool.py", args[0]])
    return OK


def cmd_unpack(ctx, args):
    no_args(args)
    pack = ctx.root / "resources" / "resources.rres"
    if pack.exists():
        pack.unlink()
        print("  removed resources/resources.rres: the game reads resources/ again")
    else:
        print("  there was no pack: the game already reads resources/")
    return OK


def cmd_clean(ctx, args):
    no_args(args)
    for rel in CLEAN_PATHS:
        remove_tree(ctx.root / rel)
    print("clean. the next configure regenerates all of it.")
    return OK


def our_sources(ctx) -> list[Path]:
    files = []
    for root in FMT_ROOTS[ctx.mode]:
        for path in sorted((ctx.root / root).rglob("*")):
            rel = path.relative_to(ctx.root).as_posix()
            if path.suffix not in (".h", ".cpp", ".c") or "generated" in path.parts:
                continue
            if ctx.mode == "game" and rel.startswith(FMT_SKIP):
                continue
            files.append(path)
    return files


def fmt(ctx, check: bool) -> int:
    if shutil.which("clang-format") is None:
        raise Refused("clang-format is not installed (the version pinned in "
                      "thirdparty/FROZEN_VERSIONS.md)")
    files = our_sources(ctx)
    if not check:
        for i in range(0, len(files), 100):
            ctx.run(["clang-format", "-i", *files[i:i + 100]])
        print(f"formatted {len(files)} files")
        return OK
    bad = []
    for path in files:
        got = ctx.run(["clang-format", path], capture=True)
        if got.stdout != path.read_text(encoding="utf-8"):
            bad.append(path.relative_to(ctx.root).as_posix())
    for rel in bad:
        print(f"  unformatted  {rel}")
    if bad:
        raise Refused("run `rmp fmt` and commit the result")
    print("  ok    every file is formatted")
    return OK


def cmd_fmt(ctx, args):
    return fmt(ctx, check=one_of(args, ("check",), "write") == "check")


def cmd_lint(ctx, args):
    what = one_of(args, ("fix",), "check")
    ctx.run([ctx.bash(), "tools/lint.sh", what])
    if what == "fix":
        fmt(ctx, check=False)
    return OK


def cmd_test(ctx, args):
    stages = {s.name: s for s in stages_for(ctx.mode)}
    if len(args) > 1:
        raise Usage("one stage at a time; `rmp help test` names them")
    if args and args[0] not in stages:
        raise Usage(f"no stage called {args[0]!r}; `rmp help test` names them")
    chosen = all_stages(ctx.mode) if not args else [stages[args[0]]]
    for stage in chosen:
        print(f"== {stage.name} ==")
        if stage.when and not any(ctx.root.glob(stage.when)):
            print(f"  skip  nothing matches {stage.when}")
            continue
        for step in stage.steps:
            run_step(ctx, step)
    print("PASS")
    return OK


def examples(ctx) -> list[str]:
    found = set()
    for main in list(ctx.root.glob("examples/**/src/main.cpp")) + \
            list(ctx.root.glob("examples/**/src/main.c")):
        found.add(main.parent.parent.relative_to(ctx.root / "examples").as_posix())
    return sorted(found)


def ci_jobs(root: Path) -> list[str]:
    """The jobs `rmp ci` runs: tools/ci/<job>.sh, and tools/ci/<job>.ps1 for
    the jobs that run on Windows, but for what those scripts share (lib.sh,
    lib.ps1, stages.sh) and what runs inside a BSD VM (bsd_vm.sh, POSIX sh,
    called by its job's step itself, in the VM)."""
    folder = root / "tools" / "ci"
    if not folder.is_dir():
        return []
    return sorted({p.stem for p in [*folder.glob("*.sh"), *folder.glob("*.ps1")]
                   if p.stem not in CI_NOT_JOBS})


CI_NOT_JOBS = ("lib", "stages", "bsd_vm")


def find_pwsh() -> str:
    """PowerShell 7, for a job written in it (tools/ci/<job>.ps1): pwsh, never
    Windows PowerShell 5.1, whose native commands' stderr under 2>&1 stops a
    script that asked to stop on errors."""
    found = shutil.which("pwsh")
    if not found:
        raise Refused("this job is written for PowerShell 7, and pwsh is not on PATH: "
                      "https://aka.ms/powershell")
    return found


def cmd_ci(ctx, args):
    jobs = ci_jobs(ctx.root)
    if not args or args == ["list"]:
        print("\n".join(jobs))
        return OK
    job = args[0]
    if job not in jobs:
        raise Refused(f"no CI job called {job!r}. These exist:\n  " + "\n  ".join(jobs))
    if (ctx.root / "tools" / "ci" / f"{job}.ps1").is_file():
        return ctx.run([find_pwsh(), "-NoProfile", "-NonInteractive", "-File",
                        f"tools/ci/{job}.ps1", *args[1:]], check=False).returncode
    return ctx.run([ctx.bash(), f"tools/ci/{job}.sh", *args[1:]], check=False).returncode


def cmd_example(ctx, args):
    every = examples(ctx)
    if not args or args == ["list"]:
        print("\n".join(every))
        return OK
    if len(args) > 1:
        raise Usage("one example at a time")
    want = args[0].removeprefix("examples/").rstrip("/")
    matches = [e for e in every if e == want] or \
        [e for e in every if e.endswith("/" + want)]
    if len(matches) != 1:
        raise Refused(f"no single example called {args[0]!r}. These exist:\n  "
                      + "\n  ".join(every))
    target = "example_" + matches[0].replace("/", "_")
    refuse_building_as_root(os.environ)
    retire_old_build(ctx)
    # On a Linux console, for DRM/KMS and in a folder of its own, like the game.
    folder, drm = (EXAMPLES_DRM_DIR, ["-DRMP_TARGET_DRM=ON"]) if ctx.session().drm \
        else (EXAMPLES_DIR, [])
    ctx.run(["cmake", "-S", ".", "-B", folder, "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Debug",
             "-DPRODUCTION_BUILD=OFF", "-DRMP_BUILD_EXAMPLES=ON", *drm], capture=True)
    ctx.run(["cmake", "--build", folder, "--target", target])
    print(f"  built  {folder}/{target}")
    return start_game(ctx, ctx.exe(f"{folder}/{target}")).returncode


def live_runs(ctx) -> list[dict]:
    """The CI runs a push would cancel: every one not completed. cancel-in-
    progress kills queued, requested, pending and waiting runs too, and the BSD
    legs sit queued for minutes -- exactly when somebody pushes again."""
    if shutil.which("gh") is None:
        print("  note: gh is not installed, so a running CI could not be checked")
        return []
    got = ctx.run(["gh", "run", "list", "--workflow", "ci.yml", "--limit", "20",
                   "--json", "databaseId,status,event"], check=False, capture=True)
    if got.returncode != 0:
        print("  warning: gh could not list the CI runs; pushing without checking")
        return []
    try:
        runs = json.loads(got.stdout or "[]")
    except json.JSONDecodeError:
        print("  warning: gh answered something that is not JSON; pushing without checking")
        return []
    # JSON of another shape is the same case: nothing could be checked.
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        print("  warning: gh answered something that is not a list of runs; "
              "pushing without checking")
        return []
    return [r for r in runs if r.get("status") != "completed"]


def push_starts_a_run(ctx) -> bool:
    """Whether the commit being pushed starts a CI run: [ci] on_push.

    Asked of configure.py, which refuses an invalid .toml and a ci.yml whose
    triggers disagree with it -- CI's first step would refuse that run too, so
    the push stops here. And of git: the run follows the ci.yml that is
    COMMITTED, so one rewritten for on_push = false and not committed yet still
    runs, and is checked like any other."""
    got = ctx.run([ctx.python, "tools/configure.py", "--print-ci"], check=False, capture=True)
    if got.returncode != 0:
        sys.stdout.write(got.stdout or "")
        raise Refused("tools/configure.py refused the project, and CI's first step would too")
    if "on_push=false" not in (got.stdout or "").splitlines():
        return True
    if git_out(ctx, "diff", "--quiet", "HEAD", "--", ".github/workflows/ci.yml").returncode != 0:
        print("  note: .github/workflows/ci.yml has changes that are not committed, and the")
        print("        commit being pushed may still run CI on a push: checking for a run")
        return True
    return False


def cmd_push(ctx, args):
    force = one_of(args, ("force",), "") == "force"
    if not force and not push_starts_a_run(ctx):
        # Nothing to cancel: concurrency cancels a run only by starting another.
        print("  [ci] on_push = false: a push starts no CI run, so none is checked.")
        print("  gh workflow run ci.yml     # runs the fast lane, when you want it")
    elif not force:
        live = live_runs(ctx)
        if live:
            print("a CI run is in flight, and pushing cancels it:")
            for r in live:
                print(f"  {r.get('databaseId')}  {r.get('status')}  {r.get('event')}")
            print()
            print(f"  gh run watch {live[0].get('databaseId')}")
            print("  rmp push force     # if killing it is what you meant")
            return FAILED
    # The first push of a branch sets its upstream. A game from `rmp new` has
    # `main` and, after `git remote add origin URL`, a remote, but nothing that
    # ties the two: a bare `git push` stops at "has no upstream branch".
    branch = git_out(ctx, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if branch and git_out(ctx, "config", f"branch.{branch}.merge").returncode != 0:
        remotes = git_out(ctx, "remote").stdout.split()
        if "origin" in remotes:
            ctx.run(["git", "push", "-u", "origin", branch])
            return OK
        if not remotes:
            raise Refused("there is no remote to push to. Make the repository on GitHub, then:\n"
                          "  git remote add origin https://github.com/YOU/GAME.git\n"
                          "  rmp push")
    ctx.run(["git", "push"])
    return OK


def git_out(ctx, *argv) -> subprocess.CompletedProcess:
    return ctx.run(["git", *argv], check=False, capture=True)


# ---------------------------------------------------------------------------
# [ci] riscv64 = "rise" on a private repository (Omar, 2026-11-15): RISE lends
# its boards free to open source, and its pages say nothing of a private
# repository's jobs -- one may wait a day in GitHub's queue before the cross
# build takes over. Said at `rmp deploy`, never refused: the release still
# ships, through the fallback, and whether RISE serves it is RISE's to say.
# ---------------------------------------------------------------------------

def github_repo_of(url: str) -> tuple[str, str] | None:
    """(owner, repo) of a github.com remote, in any of the spellings git takes,
    or None for any other host -- a local path, GitLab, a mirror."""
    got = re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|"
                   r"git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
                   url.strip())
    return (got.group(1), got.group(2)) if got else None


def repo_visibility(owner: str, repo: str, gh=None, fetch=None) -> str | None:
    """"public", "private", or None when it cannot be told. gh first, when it
    is installed and signed in: it sees a private repository its user owns.
    Otherwise GitHub's public API, with no token: a public repository answers,
    a private one is a 404 -- or one that is gone, which the remote says is
    not the case. No network, a rate limit or anything else: None."""
    if gh is None:
        gh = shutil.which("gh")
    if gh:
        try:
            done = subprocess.run([gh, "api", f"repos/{owner}/{repo}", "--jq", ".private"],
                                  capture_output=True, text=True, timeout=15,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None and done.returncode == 0:
            said = done.stdout.strip()
            if said in ("true", "false"):
                return "private" if said == "true" else "public"
    if fetch is None:
        fetch = _github_status
    status, body = fetch(f"https://api.github.com/repos/{owner}/{repo}")
    if status == 404:
        return "private"
    if status == 200:
        try:
            return "private" if json.loads(body).get("private") else "public"
        except (ValueError, AttributeError):
            return None
    return None


def _github_status(url: str) -> tuple[int | None, str]:
    """One GET with no token: (status, body), or (None, "") with no answer."""
    import urllib.error
    import urllib.request
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "rmp"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as refused:
        return refused.code, ""
    except (OSError, ValueError):
        return None, ""


def rise_on_private_warning(riscv64: str, visibility: str | None) -> str | None:
    """What `rmp deploy` says about [ci] riscv64, or None for nothing."""
    if riscv64 != "rise":
        return None
    if visibility == "private":
        return ('[ci] riscv64 = "rise", and this repository is private. RISE lends its\n'
                "  RISC-V boards to open source; its job may wait up to a day in GitHub's queue\n"
                "  before the cross build ships linux-riscv64-glibc instead. For a private game,\n"
                '  [ci] riscv64 = "cloud-v" (with Cloud-V\'s GitHub App) or "cross".')
    if visibility is None:
        return ('[ci] riscv64 = "rise", and whether this repository is public could not be\n'
                "  told (no gh, no network, or not GitHub). RISE lends its boards to open\n"
                '  source; a private game takes "cloud-v" or "cross".')
    return None


def deploy_riscv64_note(ctx) -> None:
    got = ctx.run([ctx.python, "tools/configure.py", "--print-ci"], check=False, capture=True)
    riscv64 = ""
    for line in (got.stdout or "").splitlines():
        if line.startswith("riscv64="):
            riscv64 = line.split("=", 1)[1].strip()
    if riscv64 != "rise":
        return
    url = git_out(ctx, "remote", "get-url", "origin").stdout or ""
    where = github_repo_of(url)
    visibility = repo_visibility(*where) if where else None
    said = rise_on_private_warning(riscv64, visibility)
    if said:
        print(f"  warning: {said}")


DEPLOY_WHERE = ("--local", "--ssh")


def deploy_preflight(ctx, tag: str) -> None:
    """What every deploy asks first: a clean tree, and a tag not made yet."""
    # A tag on a dirty tree is a lie about what shipped: CI builds the commit.
    if git_out(ctx, "diff", "--quiet").returncode != 0 or \
            git_out(ctx, "diff", "--cached", "--quiet").returncode != 0:
        print(git_out(ctx, "status", "--short").stdout or "", end="")
        raise Refused("uncommitted changes. Commit or stash them first.")
    if git_out(ctx, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0:
        raise Refused(f"the tag {tag} already exists here.\n"
                      f"  git tag -d {tag}     # if it was never pushed")


def github_preflight(ctx, tag: str) -> None:
    """What pushing the tag to origin needs: a tag the remote has not got, and
    the commit already there, since CI checks the tag out from it."""
    remote = git_out(ctx, "ls-remote", "--exit-code", "--tags", "origin", tag)
    if remote.returncode == 0:
        raise Refused(f"{tag} is already on the remote. Releases are not re-cut; bump the version.")
    if remote.returncode != 2:
        raise Refused("could not ask origin whether the tag exists:\n"
                      + (remote.stdout or "").strip())

    # CI checks out the tag from the remote, so a tag on a commit that only
    # exists here builds nothing -- or the wrong thing.
    branch = git_out(ctx, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if git_out(ctx, "rev-parse", "-q", "--verify", f"origin/{branch}").returncode != 0:
        raise Refused(f"origin/{branch} does not exist. Push the branch first:\n"
                      "  rmp push")
    head = git_out(ctx, "rev-parse", "HEAD").stdout.strip()
    upstream = git_out(ctx, "rev-parse", f"origin/{branch}").stdout.strip()
    if head != upstream:
        raise Refused(f"HEAD is not what origin/{branch} points at (as of your last fetch).\n"
                      "  rmp push     # then try again")


def deploy_destinations(resolved: dict, flags: list[str]) -> list[str]:
    """[deploy] destinations, or the one a flag names for this run."""
    if flags:
        return ["local" if flags[0] == "--local" else "ssh"]
    return list(resolved["config"]["deploy"].get("destinations") or ["github"])


def cmd_deploy(ctx, args):
    words = [a for a in args if not a.startswith("--")]
    flags = [a for a in args if a.startswith("--")]
    for flag in flags:
        if flag not in DEPLOY_WHERE:
            raise Usage(f"rmp deploy knows --local and --ssh, not {flag}")
    if len(set(flags)) > 1:
        raise Usage("rmp deploy takes --local or --ssh, not both: --ssh makes what --local "
                    "makes, then copies it to the server")
    if len(words) != 1:
        raise Usage("rmp deploy VERSION [--local|--ssh], for example: rmp deploy 1.2.0")
    tag = words[0] if words[0].startswith("v") else "v" + words[0]

    deploy_preflight(ctx, tag)
    # The gate CI runs on a tag: an invalid .toml, a tag that is not
    # vMAJOR.MINOR.PATCH and, in a game, a placeholder id (a Play id is
    # permanent) all fail here instead of twenty minutes and one dead tag
    # later. The framework's demo keeps its com.example id on purpose: no
    # store ever gets it, and every game starts from it.
    print(f"== checking {tag} the way CI will ==")
    resolved = print_config(ctx, tag)
    destinations = deploy_destinations(resolved, flags)
    settings = None
    if "ssh" in destinations:
        settings = ssh_settings(resolved)
        ssh_tools(settings)
    if "github" in destinations:
        github_preflight(ctx, tag)
    print(f"  ok    {tag} is release-ready, for {', '.join(destinations)}")

    here = None
    if "local" in destinations or "ssh" in destinations:
        here = make_release_here(ctx, tag, resolved, settings)
    if "github" in destinations:
        deploy_riscv64_note(ctx)
    message = f"Release {tag}"
    if here is not None:
        message += ", made here by rmp deploy (" + ", ".join(destinations) + ")"
    ctx.run(["git", "tag", "-a", tag, "-m", message])
    if "github" in destinations:
        ctx.run(["git", "push", "origin", tag])

    print()
    if here is not None:
        out, signed = here
        print(f"tagged {tag}. The release made here is in {out.relative_to(ctx.root)}/.")
        print(f"  sha256sum -c {SUMS}            # in that folder: every file is what was made")
        if signed:
            print(f"  ssh-keygen -Y verify -f allowed_signers -I <you> -n {SIGNATURE_NAMESPACE} "
                  f"-s {SUMS}.sig < {SUMS}")
    if "github" in destinations:
        print(f"pushed {tag}. CI builds every target and attaches them to the release.")
        print("  gh run watch")
        print()
        print("to undo, if you were quick enough:")
        print(f"  git push --delete origin {tag} && git tag -d {tag}")
    else:
        print(f"nothing was pushed; `git push origin {tag}` when CI should build the rest too.")
    return OK


# ---------------------------------------------------------------------------
# rmp deploy VERSION --local / --ssh: a release made on this machine
# ---------------------------------------------------------------------------
#
# Omar, 2026-12-08: a release must not depend on one CI provider. --local makes
# every package this machine can make -- what `rmp package` makes, one kind at
# a time -- into build/deploy/<tag>/, with a SHA256SUMS file (signed when
# RMP_DEPLOY_SIGNING_KEY is set), says what it could not make and why, and
# tags the commit here; nothing is pushed. --ssh does the same and copies the
# folder to a server of the game's own ([deploy.ssh]) before it tags.
#
# What one kind needs and does not find is a skip with its reason, never a
# failure: a Linux laptop without MinGW still releases for Linux. A kind that
# was attempted and failed fails the deploy, and nothing is tagged.

SUMS = "SHA256SUMS"
SIGNATURE_NAMESPACE = "rmp-release"
# The variables a deploy reads its keys from. Never written to the .toml, never
# printed: a CI secret, or a variable of the developer's shell.
DEPLOY_SSH_KEY_ENV = "RMP_DEPLOY_SSH_KEY"
DEPLOY_SIGNING_KEY_ENV = "RMP_DEPLOY_SIGNING_KEY"


class PlanItem:
    """One package `rmp deploy --local` makes, or the reason it cannot."""

    def __init__(self, target: str, args: list[str] | None, reason: str = ""):
        self.target = target
        self.args = args          # what `rmp package` is given; None: skipped
        self.reason = reason
        self.outcome = "skipped" if args is None else "planned"
        self.files: list[Path] = []


def print_config(ctx, tag: str) -> dict:
    """configure.py's resolved config and enabled targets, checked the way CI
    checks a tag."""
    strict = ["--strict-release"] if ctx.mode == "game" else []
    got = ctx.run([ctx.python, "tools/configure.py", "--print-config", *strict],
                  env={"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": tag}, capture=True)
    try:
        resolved = json.loads(got.stdout or "")
        resolved["config"]["deploy"]
        list(resolved["targets"])
    except (ValueError, KeyError, TypeError) as e:
        raise Refused(f"tools/configure.py --print-config did not print the config: {e}") from e
    return resolved


def mingw_compiler() -> str | None:
    return shutil.which("x86_64-w64-mingw32-g++-posix") or shutil.which("x86_64-w64-mingw32-g++")


def android_missing() -> str:
    """Why an Android release cannot be made here, or "" when it can."""
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    if not sdk or not Path(sdk).is_dir():
        return "no Android SDK: set ANDROID_HOME to it (Android Studio installs one)"
    if not shutil.which("java") and not os.environ.get("JAVA_HOME"):
        return "no Java: Gradle needs a JDK, 17 or newer"
    missing = [v for v in ANDROID_SIGNING if not os.environ.get(v)]
    if missing:
        return ("the upload key is not set: " + ", ".join(missing) +
                " (the four ANDROID_KEY* variables `rmp package android` signs with)")
    return ""


LOCAL_TARGETS = ("machine", "windows", "web", "android")


def local_plan(ctx, targets: list[str], wanted=LOCAL_TARGETS) -> tuple[list[PlanItem], list[str]]:
    """What this machine can make of the enabled targets that [deploy]
    local_targets asks for, and what it cannot."""
    items: list[PlanItem] = []

    def unasked(target: str, kind: str) -> PlanItem:
        return PlanItem(target, None, f'not asked: [deploy] local_targets has no "{kind}"')

    here = host_target(ctx)
    if here in targets:
        asked = "machine" in wanted or (on_windows() and "windows" in wanted)
        items.append(PlanItem(here, ["desktop"]) if asked else unasked(here, "machine"))
    if not on_windows() and "windows-x64" in targets:
        if "windows" not in wanted:
            items.append(unasked("windows-x64", "windows"))
        elif mingw_compiler():
            items.append(PlanItem("windows-x64", ["windows"]))
        else:
            items.append(PlanItem(
                "windows-x64", None, "no MinGW-w64 cross compiler, x86_64-w64-mingw32-g++ "
                "(Debian and Ubuntu: sudo apt install mingw-w64)"))
    if "web" in targets:
        emsdk = os.environ.get("EMSDK", "")
        if "web" not in wanted:
            items.append(unasked("web", "web"))
        elif emsdk and Path(emsdk).is_dir():
            items.append(PlanItem("web", ["web"]))
        else:
            items.append(PlanItem("web", None, "no emsdk: activate it first (source "
                                               "emsdk_env.sh), so EMSDK is set"))
    if "android" in targets:
        why = android_missing()
        if "android" not in wanted:
            items.append(unasked("android", "android"))
        else:
            items.append(PlanItem("android", None, why) if why else PlanItem("android",
                                                                             ["android"]))
    made = {item.target for item in items}
    return items, [t for t in targets if t not in made]


def package_files(ctx) -> dict[Path, int]:
    folder = ctx.root / "build/package"
    if not folder.is_dir():
        return {}
    return {f: f.stat().st_mtime_ns for f in folder.iterdir()
            if f.is_file() and f.suffix in (".zip", ".aab", ".apk")}


def make_packages(ctx, items: list[PlanItem], out: Path) -> None:
    """Each planned package, made by `rmp package`, copied into `out`."""
    for item in items:
        if item.args is None:
            continue
        print(f"== {item.target}: rmp package {' '.join(item.args)} ==")
        before = package_files(ctx)
        try:
            cmd_package(ctx, list(item.args))
        except (Refused, Usage) as e:
            item.outcome, item.reason = "failed", str(e)
            continue
        made = [f for f, stamp in package_files(ctx).items() if before.get(f) != stamp]
        if not made:
            item.outcome, item.reason = "failed", "rmp package finished and wrote no archive"
            continue
        for f in sorted(made):
            shutil.copy2(f, out / f.name)
            item.files.append(out / f.name)
        item.outcome = "made"


def write_sums(out: Path) -> Path:
    """SHA256SUMS: one line per file, as `sha256sum -c` reads it."""
    lines = []
    for f in sorted(out.iterdir()):
        if f.is_file() and not f.name.startswith(SUMS):
            digest = hashlib.sha256()
            with f.open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(block)
            lines.append(f"{digest.hexdigest()}  {f.name}\n")
    sums = out / SUMS
    sums.write_text("".join(lines), encoding="ascii", newline="\n")
    return sums


@contextlib.contextmanager
def private_folder():
    """A folder only this user can read, gone when the block ends, however it
    ends: where a key from the environment is written for one run."""
    folder = Path(tempfile.mkdtemp(prefix="rmp-deploy-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def key_from_environment(var: str, folder: Path) -> Path | None:
    """The private key in $var -- the key itself, or base64 of it, as a CI
    secret holds it -- written to a file of mode 0600 in `folder`. None when
    the variable is empty. Its value is never printed, not even in part."""
    value = os.environ.get(var, "")
    if not value.strip():
        return None
    text = value
    if "-----BEGIN" not in text:
        try:
            text = base64.b64decode("".join(value.split()), validate=True).decode("ascii")
        except (ValueError, UnicodeDecodeError):
            text = ""
    if "-----BEGIN" not in text or "PRIVATE KEY-----" not in text:
        raise Refused(f"{var} is set, and it holds neither a private key nor base64 of one: "
                      "it has to be the whole key file, from -----BEGIN to -----END. (Its value "
                      "is not printed.)")
    path = folder / var.lower()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
        stream.write(text.replace("\r\n", "\n").strip() + "\n")
    return path


def capture(argv: list[str], stdin: str = "") -> subprocess.CompletedProcess:
    """A program's output, for the ones deploy reads (ssh-keyscan, ssh-keygen)."""
    try:
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise Refused(f"{argv[0]} is not installed, or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise Refused(f"{argv[0]} did not answer in a minute") from None


def names_a_file(value: str) -> Path | None:
    """The file `value` names, or None: a key pasted into a variable is not a
    path, and asking the system about a few hundred characters of base64 as one
    raises rather than answering no."""
    if "\n" in value or "-----BEGIN" in value:
        return None
    try:
        path = Path(value.strip()).expanduser()
        return path if path.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def sign_sums(ctx, sums: Path, folder: Path) -> bool:
    """SHA256SUMS.sig, made with the SSH key RMP_DEPLOY_SIGNING_KEY names (a
    file) or holds. False, and a note, when it is not set."""
    setting = os.environ.get("RMP_DEPLOY_SIGNING_KEY", "")
    if not setting.strip():
        print(f"  note  {SUMS} is not signed: set RMP_DEPLOY_SIGNING_KEY to an SSH key, the "
              "file or the key itself, to sign it")
        return False
    key = names_a_file(setting) or key_from_environment(DEPLOY_SIGNING_KEY_ENV, folder)
    if shutil.which("ssh-keygen") is None:
        raise Refused("RMP_DEPLOY_SIGNING_KEY is set, and ssh-keygen, which signs with it, is "
                      "not installed (it comes with OpenSSH)")
    ctx.run(["ssh-keygen", "-q", "-Y", "sign", "-f", key, "-n", SIGNATURE_NAMESPACE, sums])
    return True


def ssh_settings(resolved: dict) -> dict:
    ssh = resolved["config"]["deploy"].get("ssh") or {}
    if not ssh.get("host"):
        raise Refused("rmp deploy --ssh copies the release to [deploy.ssh] host, and it is "
                      "empty: set host, user, path and host_key in rmp.toml")
    return ssh


def ssh_tools(ssh: dict) -> None:
    needed = ["ssh", "rsync" if ssh["method"] == "rsync" else "sftp"]
    if ssh.get("host_key"):
        needed += ["ssh-keyscan", "ssh-keygen"]
    missing = [tool for tool in needed if shutil.which(tool) is None]
    if missing:
        raise Refused("rmp deploy --ssh needs " + ", ".join(missing) + ", which "
                      + ("is" if len(missing) == 1 else "are") + " not installed: OpenSSH "
                      "(and rsync, for method = \"rsync\"); on Windows, method = \"sftp\"")


def pinned_known_hosts(ssh: dict, folder: Path) -> Path:
    """A known_hosts holding the server's key only when its fingerprint is the
    one [deploy.ssh] host_key pins: the key is fetched without trust, and
    trusted only because it matches."""
    host = ssh["host"].strip("[]")
    scan = capture(["ssh-keyscan", "-T", "15", "-p", str(ssh["port"]), "--", host])
    keep = []
    for line in (scan.stdout or "").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fingerprint = capture(["ssh-keygen", "-l", "-f", "-"], stdin=line + "\n").stdout.split()
        if len(fingerprint) >= 2 and fingerprint[1] == ssh["host_key"]:
            keep.append(line)
    if not keep:
        raise Refused(f"{ssh['host']} did not answer with the key [deploy.ssh] host_key pins "
                      f"({ssh['host_key']}), so nothing was sent: the server's key changed, or "
                      "something stands between this machine and it. Ask the server itself:\n"
                      f"  ssh-keyscan -p {ssh['port']} {host} | ssh-keygen -lf -")
    path = folder / "known_hosts"
    path.write_text("\n".join(keep) + "\n", encoding="ascii")
    return path


def ssh_options(ssh: dict, folder: Path) -> list[str]:
    """What every connection of the upload is opened with: no password, no
    prompt, no forwarding, and a host key that has to be known already."""
    opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
            "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
            "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
            "-o", "StrictHostKeyChecking=yes"]
    key = key_from_environment(DEPLOY_SSH_KEY_ENV, folder)
    if key is None and os.environ.get("RMP_DEPLOY_SSH_KEY_FILE", "").strip():
        key = Path(os.environ["RMP_DEPLOY_SSH_KEY_FILE"]).expanduser()
        if not key.is_file():
            raise Refused(f"RMP_DEPLOY_SSH_KEY_FILE is {key}, and there is no such file")
    if key is not None:
        opts += ["-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none"]
    if ssh.get("host_key"):
        known = pinned_known_hosts(ssh, folder)
        opts += ["-o", f"UserKnownHostsFile={known}", "-o", f"GlobalKnownHostsFile={known}"]
    else:
        print("  note  [deploy.ssh] host_key is empty: the server has to be in your "
              "known_hosts already. Pin it for a machine that has never connected (CI).")
    return opts


def remote_folder(path: str, tag: str) -> str:
    """<path>/<tag> on the server: "." is the folder the login lands in (the
    one rrsync is given), "/" the root."""
    if path in (".", "./"):
        return tag
    base = path.rstrip("/")
    return f"{base}/{tag}" if base else f"/{tag}"


def ssh_upload(ctx, out: Path, tag: str, ssh: dict, folder: Path) -> str:
    """Copy `out` into <path>/<tag>/ on the server, SHA256SUMS last, so a
    folder with its sums in it is a folder that arrived whole."""
    opts = ssh_options(ssh, folder)
    remote = remote_folder(ssh["path"], tag)
    sums = sorted(f.name for f in out.iterdir() if f.name.startswith(SUMS))
    files = sorted(f.name for f in out.iterdir() if f.is_file() and f.name not in sums)
    where = f"{ssh['user']}@{ssh['host']}"
    if ssh["method"] == "rsync":
        shell = "ssh -p " + str(ssh["port"]) + " " + " ".join(shlex.quote(o) for o in opts)
        dest = f"{where}:{remote}/"
        ctx.run(["rsync", "-rt", "--chmod=D755,F644", "--delay-updates", "-e", shell,
                 *(f"--exclude={name}" for name in sums), "--", f"{out}/", dest])
        ctx.run(["rsync", "-t", "--chmod=F644", "-e", shell, "--",
                 *(str(out / name) for name in sums), dest])
    else:
        # sftp: each file under a .part name, renamed once it is all there.
        local = str(out).replace("\\", "\\\\").replace('"', '\\"')
        batch = [f'lcd "{local}"', f"-mkdir {remote}"]
        for name in files + sums:
            batch += [f"put {name} {remote}/{name}.part", f"-rm {remote}/{name}",
                      f"rename {remote}/{name}.part {remote}/{name}"]
        script = folder / "batch"
        script.write_text("\n".join(batch) + "\n", encoding="utf-8")
        ctx.run(["sftp", "-b", script, "-P", str(ssh["port"]), *opts, where])
    return f"{where}:{remote}/"


def glibc_note(target: str, resolved: dict) -> str:
    """What a Linux package made here asks of the player's glibc."""
    if not target.endswith(("-glibc", "-glibc-drm")):
        return ""
    try:
        have = os.confstr("CS_GNU_LIBC_VERSION").split()[-1]
    except (AttributeError, ValueError, OSError, IndexError):
        return ""
    floor = resolved["config"].get("linux", {}).get("glibc", "")
    if not floor or have == floor:
        return ""
    return (f"{target} was built against this machine's glibc {have}: it starts where glibc "
            f"is {have} or newer; CI's build asks only {floor} ([linux] glibc)")


def make_release_here(ctx, tag: str, resolved: dict, ssh: dict | None) -> tuple[Path, bool]:
    """Every package [deploy] local_targets asks for and this machine can make,
    into build/deploy/<tag>/ with its SHA256SUMS (signed when a key is set),
    copied to [deploy.ssh] when `ssh` is given. Refused, before anything is
    tagged, when a package fails or none could be made."""
    wanted = list(resolved["config"]["deploy"].get("local_targets") or LOCAL_TARGETS)
    items, elsewhere = local_plan(ctx, list(resolved["targets"]), wanted)
    out = ctx.root / "build/deploy" / tag
    remove_tree(out)
    out.mkdir(parents=True)
    make_packages(ctx, items, out)

    print()
    print(f"== {tag}, made here ==")
    for item in items:
        if item.outcome == "made":
            print(f"  made    {item.target:22} " + ", ".join(f.name for f in item.files))
            note = glibc_note(item.target, resolved)
            if note:
                print(f"          {note}")
        else:
            print(f"  {item.outcome:7} {item.target:22} {item.reason}")
    if elsewhere:
        print(f"  not here {', '.join(elsewhere)}: another machine or CI makes them")
    failed = [i for i in items if i.outcome == "failed"]
    if failed:
        raise Refused(f"{len(failed)} package(s) failed, above, so {tag} was not tagged")
    if not any(i.outcome == "made" for i in items):
        raise Refused("nothing could be made here, so there is no release to tag; the reasons "
                      "are above")
    sums = write_sums(out)
    print(f"  ok    {sums.relative_to(ctx.root)}")
    with private_folder() as folder:
        signed = sign_sums(ctx, sums, folder)
        if signed:
            print(f"  ok    {sums.relative_to(ctx.root)}.sig")
        if ssh is not None:
            print(f"== copying {tag} to {ssh['host']} ==")
            sent = ssh_upload(ctx, out, tag, ssh, folder)
            print(f"  ok    {sent}")
    return out, signed


# ---------------------------------------------------------------------------
# rmp new: a game, made from this framework
# ---------------------------------------------------------------------------
#
# The copy is an explicit list of what a game needs, not "everything except".
# An exclude list fails silently and for good: the next gate, fixture or
# canary script added to the framework would ride along into every game and
# nothing would say so. This one fails loudly instead -- a file a game needs
# and does not get is a game that does not build in the rmp_new CI job -- and
# tests/rmp_test.py makes every file the framework tracks be classified here,
# so a new one forces the question. The longest pattern that matches wins.

INCLUDE = (
    ".clang-format", ".clang-format-ignore", ".clangd", ".gitattributes", ".gitignore",
    ".devcontainer/devcontainer.json", ".gitmodules", ".github/scripts/web_boot_test.js",
    ".gitlab-ci.yml",
    ".github/workflows/ci.yml", ".github/workflows/_android.yml",
    ".github/workflows/_apple.yml", ".github/workflows/_bsd.yml",
    ".github/workflows/_firebase.yml", ".github/workflows/_itch.yml",
    ".github/workflows/_linux.yml", ".github/workflows/_release.yml",
    ".github/workflows/_web.yml", ".github/workflows/_windows.yml",
    "CMakeLists.txt", "CMakePresets.json", "THIRD_PARTY_LICENSES.md", TOML,
    "branding/", "cmake/configure_hook.cmake", "cmake/degraded.cmake", "cmake/find_python.cmake",
    "cmake/game_resources.cmake", "cmake/game_tests.cmake", "cmake/linux_protocols.cmake",
    "cmake/sanitize.cmake",
    "cmake/sanitizer_hooks.c", "cmake/sanitize_ignore.txt", "cmake/tcc.cmake",
    "cmake/tcc_fixup.c", "cmake/windows_clang_cl.cmake", "cmake/windows_cross.cmake",
    "cmake/toolchain-riscv64-linux.cmake", "cmake/web/",
    "include/", "ios/ANGLE-LICENSE.txt", "ios/README.md",
    "package.json", "package-lock.json", "raymob/", "resources/", "src/",
    "tests/smoke_test.h", "tests/game/", "thirdparty/",
    "tools/configure.py", "tools/license_db.py", "tools/rres_pack.c", "tools/md5.c",
    "tools/md5.h", "tools/linux_build.sh", "tools/glibc_check.sh", "tools/upx_pack.sh",
    "tools/render_check.sh", "tools/shipped_check.sh", "tools/ship_resources.sh",
    "tools/versions_check.sh", "tools/cppcheck_check.sh",
    "tools/dev_shell.sh",
    "tools/android_release_check.py", "tools/binary_check.py", "tools/build_noise.py",
    "tools/build_warnings.py",
    "tools/size_check.py", "tools/toml_check.py", "tools/vkms_display.py",
    "tools/ci/",
    "tools/rmp.py", "tools/text_tool.py", "tools/yarn_tool.py", "tools/ink_to_yarn.py", "tools/rmp_yarnc.cpp",
    "rmp", "rmp.ps1", "rmp.cmd",
)

# The framework's MIT licence travels as a component of the game, where every
# other one lives: its row in THIRD_PARTY_LICENSES.md puts it in LICENSES.txt.
# Not a LICENSE at the root, which would make GitHub call every game MIT.
RENAME = {"LICENSE": "thirdparty/rmp/LICENSE"}

GITLINKS = ("thirdparty/raylib-ios",)

FRAMEWORK_ONLY = {
    "tools/ci/rmp_new.sh": "CI's rmp_new job: what the framework's rmp new makes, checked; a game has no rmp new",
    "tools/ci/tidy.sh": "CI's tidy job: clang-tidy over the framework's sources, held to its "
                        "lint debt; a game gets .clang-format, not .clang-tidy",
    "tools/ci/examples.sh": "CI's examples job: the framework's examples, built and booted",
    "tools/ci/e2e.sh": "CI's e2e job: the framework's examples played from tests/e2e/",
    "tools/ci/coverage.sh": "CI's coverage job: src/rmp against the framework's floors",
    "tools/ci/deep.sh": "CI's deep job: the framework's test campaign",
    "tools/ci/docs.sh": "CI's docs job: rmp-docs against the framework's commit",
    "README.md": "a game gets its own, written by rmp new",
    "TECHNICAL.md": "the framework's notes for whoever maintains it",
    "CLAUDE.md": "the framework's instructions for an agent working on it",
    ".claude/": "the framework's agent skills",
    ".clang-tidy": "the framework's lint rules, run by its own tidy job",
    ".github/dependabot.yml": "bumps the framework's pins; a game takes them from the framework",
    ".github/pull_request_template.md": "the framework's pull-request checklist: its ladder, "
                                        "its gates and its labels",
    ".github/known-breakage.md": "the framework's canary",
    ".github/img/": "the framework README's screenshots; a game gets its own README",
    ".github/scripts/": "the framework's canary scripts",
    ".github/workflows/": "the framework's canary, deep and web-backends workflows",
    "examples/": "the framework's examples",
    "tests/": "the framework's tests",
    "tools/": "the framework's gates and generators",
    "tools/size_budget.txt": "the demo game's sizes; a game measures its own, and its CI "
                             "prints the lines that would start a budget",
    "tools/install.sh": "the installer: rmp goes on PATH from the framework, never from a game",
    "tools/install.ps1": "the installer for Windows; a game is never what gets installed",
    # Longer than thirdparty/, which INCLUDE takes whole, so it wins; and
    # ManifestTest cannot notice it missing, because thirdparty/ already
    # classifies every file in it. NewTest looks for it in a made game.
    "thirdparty/rapidcheck/": "the property-testing library of the framework's deep tests "
                              "(tests/deep.cmake); no game builds them",
}


def classify(path: str):
    """(kind, pattern) for a tracked path: the longest pattern that matches."""
    best = None
    for kind, patterns in (("include", INCLUDE), ("rename", tuple(RENAME)),
                           ("gitlink", GITLINKS), ("framework", tuple(FRAMEWORK_ONLY))):
        for pattern in patterns:
            hit = path == pattern or (pattern.endswith("/") and path.startswith(pattern))
            if hit and (best is None or len(pattern) > len(best[1])):
                best = (kind, pattern)
    return best


def tracked(framework: Path):
    """(mode, sha, path) for every path the framework's index holds."""
    got = subprocess.run(["git", "-C", str(framework), "ls-files", "-s", "-z"],
                         capture_output=True, text=True)
    if got.returncode != 0:
        raise Refused("rmp new needs a git clone of the framework: " + got.stderr.strip())
    out = []
    for entry in got.stdout.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, sha, _stage = meta.split()
        out.append((mode, sha, path))
    return out


def load_configure(framework: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("rmp_new_configure",
                                                  framework / "tools" / "configure.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(framework / "tools"))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(framework / "tools"))
    return module


def edit_lines(path: Path, edits) -> None:
    """Apply (match, replace) pairs to a file, line by line, line endings kept.
    `match(line)` must be true of exactly one line, or nothing is written:
    a template that drifted is a bug to report, not to paper over. `replace`
    returns the new line, or None to delete it."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for match, replace in edits:
        hits = [i for i, line in enumerate(lines) if match(line)]
        if len(hits) != 1:
            raise Refused(f"rmp new: expected one line to change in {path.name}, "
                          f"found {len(hits)}. This is a bug in the framework.")
        new = replace(lines[hits[0]])
        if new is None:
            del lines[hits[0]]
        else:
            lines[hits[0]] = new
    path.write_text("".join(lines), encoding="utf-8")


def drop_bullet(path: Path, start: str) -> None:
    """Remove one `- **x**` bullet from a Markdown list, all of its lines."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    first = [i for i, line in enumerate(lines) if line.startswith(start)]
    if len(first) != 1:
        raise Refused(f"rmp new: expected one bullet starting {start!r} in {path.name}")
    end = first[0] + 1
    while end < len(lines) and lines[end].startswith("  "):
        end += 1
    del lines[first[0]:end]
    path.write_text("".join(lines), encoding="utf-8")


def game_readme(name: str) -> str:
    return f"""# {name}

A game made with [rmp]({FRAMEWORK_URL}).

    rmp run          build it and play it
    rmp test         check it: the config, the boot, the pixels
    rmp help         everything else

What is yours:

    src/main.cpp     RMP_GAME(MainMenuScene); -- the first scene, and nothing else
    src/scenes/      the game: a scene per screen, starting with the main menu
    include/         your headers, when the game has some
    resources/       the art, sounds, fonts and levels the game loads
    tests/game/      your tests, with no window: rmp test unit
    branding/icon.png  the app icon on Android, iOS and Windows
    {TOML}  the name, the app ids, the platforms

`src/main.cpp` names the first scene with `RMP_GAME`, and the game is in
`src/scenes/` -- an object of your own goes in a folder of its own beside it.
Every .cpp under `src/` is built. The rest is `include/` for your headers,
`resources/`, `branding/icon.png` and `{TOML}`. `src/rmp/` and
`include/rmp/` are the framework: you include its headers and never edit it.

`tests/game/` holds the game's own tests, doctest cases built with `src/` and
run with no window by `rmp test unit` and by CI; it starts with one for the
main menu. Delete the folder and nothing asks for them.
"""


def setting(key: str):
    """A matcher for `key = ...` at the start of a line."""
    return lambda line: line.split("=", 1)[0].strip() == key and "=" in line


def setting_in(section: str, key: str):
    """A matcher for `key = ...` inside `[section]` only, for a key that more
    than one table has -- `enabled` is in [targets], [upx] and [android.admob].
    edit_lines() asks it about every line in order, so it can follow the
    headers as it goes."""
    state = {"section": ""}

    def match(line: str) -> bool:
        stripped = line.strip()
        if stripped.startswith("[") and "]" in stripped:
            state["section"] = stripped[1:stripped.index("]")].strip()
            return False
        return state["section"] == section and setting(key)(line)
    return match


def assign_raw(value: str):
    """Replace an unquoted value -- `true`, a number -- keeping any comment."""
    def replace(line: str) -> str:
        head, rest = line.split("=", 1)
        comment = rest[rest.index("#"):] if "#" in rest else ""
        end = "\n" if line.endswith("\n") else ""
        if comment:
            return f"{head}= {value}  {comment.rstrip()}{end}"
        return f"{head}= {value}{end}"
    return replace


def assign(value: str):
    """Replace the value of `key = "..."`, keeping the alignment and any comment."""
    def replace(line: str) -> str:
        head, rest = line.split("=", 1)
        quote_end = rest.index('"', rest.index('"') + 1)
        return f'{head}= "{value}"{rest[quote_end + 1:]}'
    return replace


def cmd_new(_ctx, args):
    if len(args) != 1:
        raise Usage("rmp new DIR, for example: rmp new my_game")
    framework = Path(__file__).resolve().parents[1]
    if mode_of(framework) != "framework":
        raise Refused(f"this rmp belongs to the game in {framework}; `rmp new` needs the "
                      "framework's rmp on PATH")
    if args == ["--list"]:
        # What a new game gets, without making one -- or, as below, the file
        # nobody classified, which is what a framework developer asks it for.
        for path in new_game_paths(classified(tracked(framework))):
            print(path)
        return OK
    if shutil.which("git") is None:
        raise Refused("rmp new needs git")
    top = subprocess.run(["git", "-C", str(framework), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != framework:
        raise Refused(f"rmp new needs a git clone of the framework, and {framework} is not one")

    target = (Path.cwd() / args[0]).resolve()
    name = target.name
    configure = load_configure(framework)
    if not configure.NAME_RE.match(name) or name in configure.RESERVED_NAMES or \
            name.lower() in configure.WINDOWS_DEVICES:
        suggestion = "".join(c if c.isalnum() or c in "_-" else "_" for c in name)
        if not suggestion[:1].isalpha():
            suggestion = "game_" + suggestion
        raise Usage(f"{name!r} cannot be a game's name -- it becomes the executable on five "
                    f"operating systems. Letters, digits, _ and -, starting with a letter; "
                    f"for instance {suggestion!r}.")
    if target == framework or framework in target.parents:
        raise Refused(f"{target} is inside the framework; make the game somewhere else")
    if target.exists() and not target.is_dir():
        raise Refused(f"{target} exists and is not a folder")
    if target.is_dir() and any(target.iterdir()):
        raise Refused(f"{target} is not empty")

    # Android ids take `_` and not `-`; Apple bundle ids take `-` and not `_`.
    app_id = "com.example." + name.lower().replace("-", "_")
    bundle_id = "com.example." + name.lower().replace("_", "-")
    assert configure.APPID_RE.match(app_id) and configure.BUNDLE_RE.match(bundle_id)

    entries = classified(tracked(framework))

    created = not target.exists()
    target.mkdir(parents=True, exist_ok=True)
    try:
        make_game(framework, target, name, app_id, bundle_id, entries)
    except BaseException:
        if created:
            remove_tree(target)
        else:
            for child in target.iterdir():
                remove_tree(child)
        raise

    pin = next(sha for mode, sha, path in entries if path == GITLINKS[0])
    count = sum(1 for _ in target.rglob("*") if _.is_file() and ".git" not in _.parts)
    print(f"created {target.name}/ from rmp "
          f"({count} files; raylib-iOS pinned at {pin[:8]})")
    print()
    print(f"  [project] name     {name:12} the executable, save folder and store names")
    print(f"  android id         {app_id}")
    print(f"  ios bundle id      {bundle_id}")
    print()
    print("  Those ids are placeholders, and a tag build refuses them. Set real ones in")
    print(f"  {TOML} before your first release: a Google Play id is")
    print("  permanent.")
    print()
    print("next:")
    print(f"  cd {args[0]}")
    print("  rmp run")
    print('  git commit -m "New game"')
    print("  git submodule update --init      only to build for iOS")
    print()
    print("The game has no licence of its own; choosing one is yours. The framework's")
    print("MIT notice ships with every build, in LICENSES.txt.")
    return OK


def classified(entries):
    """The index, once every path in it is known to the manifest."""
    for _mode, _sha, path in entries:
        if classify(path) is None:
            raise Refused(f"{path} is not in rmp new's manifest. This is a bug in the framework.")
    return entries


def new_game_paths(entries) -> list[str]:
    """Every path a new game's index holds: the manifest's, renamed where it
    says, plus the README rmp new writes and the submodule."""
    want = {RENAME.get(p, p) for m, s, p in entries if classify(p)[0] in ("include", "rename")}
    want |= {"README.md", GITLINKS[0]}
    return sorted(want)


def copy_manifest(framework: Path, target: Path, entries) -> list[str]:
    """Copy what the manifest gives a game -- INCLUDE, and RENAME under its
    new name -- from the framework's checkout into `target`; the paths of the
    executable ones, as the game will track them."""
    executable = []
    # Where each file lands: two of them in one place would leave the game
    # whichever was copied last.
    landed: dict[str, str] = {}
    for mode, _sha, path in entries:
        kind, _pattern = classify(path)
        if kind not in ("include", "rename"):
            continue
        rel = RENAME[path] if kind == "rename" else path
        if rel in landed:
            raise Refused(f"rmp new: {landed[rel]} and {path} would both be {rel} in the game. "
                          "This is a bug in the framework's manifest.")
        landed[rel] = path
        dest = target / rel
        source = framework / path
        if not source.is_file():
            raise Refused(f"{path} is tracked and missing from the framework's checkout:\n"
                          f"  git -C {framework} checkout -- {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        if mode == "100755":
            executable.append(dest.relative_to(target).as_posix())
    return executable


def make_game(framework: Path, target: Path, name: str, app_id: str, bundle_id: str,
              entries) -> None:
    executable = copy_manifest(framework, target, entries)

    edit_lines(target / TOML, [
        (setting("name"), assign(name)),
        (setting("title"), assign(name)),
        (setting("application_id"), assign(app_id)),
        (setting("bundle_id"), assign(bundle_id)),
        # Obfuscation, as the .toml says -- and one shared password across
        # every game made from this framework would be less than that.
        (setting("rres_password"), assign(secrets_token())),
        # Ads are opt-in. The framework keeps them on so its CI builds the ads
        # path; a game starts without the SDK, AD_ID and INTERNET, and turns
        # them on when it has an ad to show.
        (setting_in("android.admob", "enabled"), assign_raw("false")),
        # ES 2.0, which every Android device has. The framework compiles the
        # ES 3.0 path in its own CI; a game asks for it when it needs it.
        (setting_in("android", "gl_version"), assign("ES20")),
        # No sanitizer. The framework's Debug builds always have both; a game
        # turns them on, and a fresh clone builds on a compiler without the
        # runtime without a warning to explain.
        (setting_in("dev", "sanitize"), assign_raw("[]")),
        # tcc for the C of a Debug build, where it is installed and can work:
        # raylib and GLFW in a second instead of ten. The framework keeps
        # "same", so its Debug builds sanitize raylib too.
        (setting_in("dev", "c_compiler"), assign("auto")),
        # The cross build: RISE and Cloud-V give a RISC-V board only to a
        # repository with their GitHub App, and a game's repository starts
        # without either. The .toml's comment says how to move to "cloud-v"
        # (a private game) or "rise" (an open-source one) once it is installed.
        (setting_in("ci", "riscv64"), assign("cross")),
    ])
    edit_lines(target / "THIRD_PARTY_LICENSES.md", [
        (lambda line: line.startswith("rmp "),
         lambda line: line.replace("LICENSE                     ",
                                   "thirdparty/rmp", 1)),
    ])
    strip_components(target, framework_only_components())
    (target / "README.md").write_text(game_readme(name), encoding="utf-8")
    # The submodule's folder, empty, as a clone without --recursive has it:
    # without it, `git add -A` would stage the gitlink's deletion.
    (target / GITLINKS[0]).mkdir(parents=True, exist_ok=True)

    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def git(*argv):
        got = subprocess.run(["git", "-C", str(target), *argv], capture_output=True,
                             text=True, env=env)
        if got.returncode != 0:
            raise Refused(f"git {' '.join(argv)} failed: {got.stderr.strip()}")
        return got.stdout

    git("init", "-q", "-b", "main")
    git("add", "-A")
    pin = next(sha for mode, sha, path in entries if path == GITLINKS[0])
    git("update-index", "--add", "--cacheinfo", f"160000,{pin},{GITLINKS[0]}")
    # Windows has no exec bit to read, so the index is told: rmp, gradlew and
    # the scripts are executable in the game's history too.
    for rel in executable:
        git("update-index", "--chmod=+x", rel)

    # Nothing but what the manifest says, and everything it says.
    want = set(new_game_paths(entries))
    have = set(git("ls-files", "-z").split("\0")) - {""}
    if have != want:
        missing, extra = sorted(want - have), sorted(have - want)
        raise Refused(f"the new game's index is not the manifest: missing {missing[:5]}, "
                      f"extra {extra[:5]}. This is a bug in the framework.")

    # The game's own tools say it is valid, or there is no game.
    for check in (["tools/configure.py", "--check"], ["tools/license_db.py", "--check"]):
        got = subprocess.run([sys.executable, *check], cwd=str(target), capture_output=True,
                             text=True)
        if got.returncode != 0:
            raise Refused(f"the new game failed {' '.join(check)}:\n{got.stdout}{got.stderr}")


def framework_only_components() -> list[str]:
    """The vendored components a game does not get: FRAMEWORK_ONLY's entries
    under thirdparty/, which INCLUDE takes whole -- rapidcheck, which only the
    framework's property tests build. doctest ships, so a game's tests/game/
    builds. The next test-only library is one line in FRAMEWORK_ONLY, and its
    record is taken out below."""
    return [p.rstrip("/") for p in FRAMEWORK_ONLY
            if p.startswith("thirdparty/") and p.endswith("/")]


def strip_components(target: Path, paths) -> None:
    """Take a component the game does not get out of its licence record: its
    row and its paragraph in THIRD_PARTY_LICENSES.md, its pin and its row in
    FROZEN_VERSIONS.md. The game's license_db.py --check fails on a row whose
    files are not there and on a pin with no row, so a component left half in
    is a game that does not pass its own checks. Each piece has to be there
    exactly once: a record that drifted is a bug to report."""
    licences = target / "THIRD_PARTY_LICENSES.md"
    for path in paths:
        rows = [line.split()[0] for line in licences.read_text(encoding="utf-8").splitlines()
                if len(line.split()) > 1 and line.split()[1] == path]
        if len(rows) != 1:
            raise Refused(f"rmp new: expected one row for {path} in THIRD_PARTY_LICENSES.md, "
                          f"found {len(rows)}. This is a bug in the framework.")
        name = rows[0]
        pin = "sha256_" + "".join(c if c.isalnum() else "_" for c in name.lower())
        edit_lines(licences, [(lambda line, p=path: len(line.split()) > 1
                               and line.split()[1] == p, lambda line: None)])
        drop_bullet(licences, f"- **{name}**")
        edit_lines(target / "thirdparty" / "FROZEN_VERSIONS.md", [
            (lambda line, k=pin: line.split()[:1] == [k], lambda line: None),
            (lambda line, n=name: line.startswith(f"| {n} |"), lambda line: None),
        ])


def secrets_token() -> str:
    import secrets
    return secrets.token_urlsafe(18)


# ---------------------------------------------------------------------------
# rmp install, rmp update: the rmp on your PATH
# ---------------------------------------------------------------------------
#
# tools/install.sh and tools/install.ps1 clone the framework into
# ~/.local/share/rmp (%LOCALAPPDATA%\rmp on Windows) and then run exactly these
# two: `rmp update` when the clone is already there, `rmp install` after. The
# installers are served from the docs site at FRAMEWORK_REF while the clone
# tracks main, so what these two take and do is a contract (InstallTest pins
# it). Both act on the framework that ships the rmp being run, never on a
# game's copy, which is why neither is delegated (GLOBAL_COMMANDS).

RC_BEGIN = "# added by rmp install: ~/.local/bin on PATH"
RC_END = "# end of rmp install"

# The one line each family of shells needs. $HOME is written, not the path it
# has today, and the POSIX one adds the folder only once however often the
# file is read (a shell started from a shell reads it again).
RC_LINES = {
    "sh": 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; '
          '*) export PATH="$HOME/.local/bin:$PATH" ;; esac',
    "fish": "contains -- $HOME/.local/bin $PATH; or set -gx PATH $HOME/.local/bin $PATH",
    # csh and tcsh alike (OpenBSD's csh is the classic one, FreeBSD's is tcsh):
    # a pattern match, so a second read adds nothing.
    "csh": 'if ( ":${PATH}:" !~ *":${HOME}/.local/bin:"* ) '
           'setenv PATH "${HOME}/.local/bin:${PATH}"',
}

KSH_NAMES = ("ksh", "ksh93", "mksh", "lksh", "oksh", "pdksh")


def this_framework(command: str) -> Path:
    """The framework this rmp.py belongs to; a game's copy refuses."""
    framework = Path(__file__).resolve().parents[1]
    if mode_of(framework) != "framework":
        raise Refused(f"this rmp belongs to the game in {framework}, which keeps the framework "
                      f"it was made with. Run {command} with the rmp on your PATH.")
    return framework


def tilde(path: Path) -> str:
    """A path as a person reads it: ~ for the home folder."""
    home = str(Path.home())
    text = str(path)
    if home not in ("", "/") and (text == home or text.startswith(home + os.sep)):
        return "~" + text[len(home):]
    return text


def resolved(path: Path) -> Path:
    """path.resolve(), or the path as it is when a symlink loop leaves nothing
    to resolve it to: 3.11 and 3.12 raise there, 3.13 gives the path back."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def rc_file(home: Path, env, system: str) -> tuple[Path, str]:
    """The startup file of the login shell ($SHELL) that will put ~/.local/bin
    on PATH, and which family of syntax it reads."""
    shell = Path(env.get("SHELL") or "sh").name
    if shell == "zsh":
        return Path(env.get("ZDOTDIR") or home) / ".zshrc", "sh"
    if shell == "bash":
        if system == "Darwin":
            # Terminal opens a login shell, which reads the FIRST of these that
            # exists and no other: a new ~/.bash_profile beside an existing
            # ~/.profile would quietly stop the profile from being read.
            for name in (".bash_profile", ".bash_login", ".profile"):
                if (home / name).exists():
                    return home / name, "sh"
            return home / ".bash_profile", "sh"
        return home / ".bashrc", "sh"
    if shell == "fish":
        config = env.get("XDG_CONFIG_HOME") or ""
        base = Path(config) if config.startswith("/") else home / ".config"
        return base / "fish" / "conf.d" / "rmp.fish", "fish"
    if shell in ("csh", "tcsh"):
        if shell == "tcsh" and (home / ".tcshrc").exists():
            return home / ".tcshrc", "csh"   # tcsh reads it INSTEAD of .cshrc
        return home / ".cshrc", "csh"
    if shell in KSH_NAMES:
        # An interactive ksh reads the file $ENV names; a login one, ~/.profile.
        named = (env.get("ENV") or "").replace("${HOME}", str(home)).replace("$HOME", str(home))
        if named.startswith("~/"):
            named = str(home) + named[1:]
        if named.startswith("/"):
            return Path(named), "sh"
    return home / ".profile", "sh"


def add_rc_block(rc: Path, flavour: str) -> bool:
    """Append the marked block once. False when the file already has it."""
    try:
        text = rc.read_text(encoding="utf-8", errors="replace") if rc.is_file() else ""
        if RC_BEGIN in text:
            return False
        rc.parent.mkdir(parents=True, exist_ok=True)
        lead = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
        # "a" follows a symlinked rc file (a dotfiles repository) instead of
        # replacing the link with a file.
        with open(rc, "a", encoding="utf-8", newline="\n") as out:
            out.write(f"{lead}{RC_BEGIN}\n{RC_LINES[flavour]}\n{RC_END}\n")
    except OSError as e:
        raise Refused(f"could not add ~/.local/bin to PATH in {rc}: {e}")
    return True


def install_posix(framework: Path, force: bool) -> int:
    home = Path.home()
    bin_dir = home / ".local" / "bin"
    link = bin_dir / "rmp"
    target = framework / "rmp"
    if link.is_symlink() or link.exists():
        if resolved(link) == resolved(target):
            print(f"  ok       {tilde(link)} is this framework's rmp")
        elif not force:
            what = f"a link to {os.readlink(link)}" if link.is_symlink() else "a file"
            raise Refused(f"{link} is already there, and it is {what}, not this framework's "
                          f"rmp.\n  {target} install force     # to replace it")
        else:
            try:
                link.unlink()
            except OSError as e:
                raise Refused(f"could not remove {link}: {e}")
    if not link.is_symlink():
        try:
            bin_dir.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
        except OSError as e:
            raise Refused(f"could not link {link} to {target}: {e}")
        print(f"  linked   {tilde(link)} -> {tilde(target)}")

    folder = resolved(bin_dir)
    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e]
    if any(resolved(Path(e)) == folder for e in entries):
        print(f"  ok       {tilde(bin_dir)} is on PATH")
        found = shutil.which("rmp")
        if found and resolved(Path(found)) != resolved(target):
            print(f"  note     another rmp comes first on PATH: {found}")
        print("rmp is ready: rmp help")
        return OK
    rc, flavour = rc_file(home, os.environ, platform.system())
    if add_rc_block(rc, flavour):
        print(f"  added    {tilde(bin_dir)} to PATH, in {tilde(rc)}")
    else:
        print(f"  ok       {tilde(rc)} already adds {tilde(bin_dir)} to PATH")
    print("open a new terminal, then: rmp help")
    return OK


# Windows: a .cmd shim in its own folder, and that folder on the User PATH.
# Not the clone's folder on PATH: PowerShell would find rmp.ps1 there first,
# and its default execution policy refuses to run a local script. The three
# registry doors are module functions so that the tests can stand in for them.

def windows_registry():
    try:
        import winreg
    except ImportError:
        raise Refused("this Python cannot reach the Windows registry -- it is MSYS2's or "
                      "Cygwin's. Run rmp.cmd install from PowerShell or cmd, with a Windows "
                      "Python (py -3).")
    return winreg


def user_path_read() -> tuple[str, int]:
    """HKCU\\Environment's Path as stored -- %VARIABLES% unexpanded -- and its
    registry type; REG_EXPAND_SZ when there is none yet."""
    winreg = windows_registry()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                value, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return "", winreg.REG_EXPAND_SZ
    except OSError as e:
        raise Refused(f"could not read the user PATH from the registry: {e}")
    return str(value), kind


def user_path_write(value: str, kind: int) -> None:
    winreg = windows_registry()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "Path", 0, kind, value)
    except OSError as e:
        raise Refused(f"could not write the user PATH to the registry: {e}")


def broadcast_environment() -> None:
    """WM_SETTINGCHANGE "Environment": Explorer, and every terminal it opens
    from now on, reads the new PATH without a log out."""
    import ctypes
    result = ctypes.c_size_t()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000,
                                             ctypes.byref(result))


def same_folder(entry: str, folder: str) -> bool:
    """Two PATH entries name one folder, the way Windows compares them: any
    case, either slash, a trailing backslash or not, %VARIABLES% expanded."""
    import re

    def norm(path: str) -> str:
        path = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m.group(1), m.group(0)),
                      path.strip().strip('"'))
        return path.replace("/", "\\").rstrip("\\").lower()
    return norm(entry) == norm(folder)


def shim_text(framework: Path) -> str:
    where = str(framework / "rmp.cmd")
    # The folder by its variable when it is under one: cmd.exe reads a .cmd in
    # the console's code page, and C:\Users\Jose with an accent is not ASCII.
    for var in ("LOCALAPPDATA", "USERPROFILE"):
        base = os.environ.get(var, "").rstrip("\\/")
        if base and where.lower().startswith(base.lower()) and \
                where[len(base):len(base) + 1] in ("\\", "/"):
            where = f"%{var}%" + where[len(base):]
            break
    if not where.isascii():
        raise Refused(f"{framework} is not an ASCII path, and a .cmd file cannot name it. "
                      "Install it with install.ps1, into %LOCALAPPDATA%\\rmp.")
    return f'@echo off\r\nrem Written by rmp install.\r\ncall "{where}" %*\r\nexit /b %ERRORLEVEL%\r\n'


def install_windows(framework: Path, force: bool) -> int:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise Refused("LOCALAPPDATA is not set, so there is no folder to put rmp in")
    folder = Path(local) / "Programs" / "rmp"
    shim = folder / "rmp.cmd"
    text = shim_text(framework)
    have = shim.read_bytes().decode("ascii", "replace") if shim.is_file() else None
    if have == text:
        print(f"  ok       {shim} runs this framework's rmp")
    elif have is not None and not force:
        raise Refused(f"{shim} is already there, and it does not run this framework's rmp.\n"
                      f"  {framework / 'rmp.cmd'} install force     # to replace it")
    else:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shim.write_bytes(text.encode("ascii"))
        except OSError as e:
            raise Refused(f"could not write {shim}: {e}")
        print(f"  wrote    {shim}")
    value, kind = user_path_read()
    if any(same_folder(entry, str(folder)) for entry in value.split(";") if entry.strip()):
        print(f"  ok       {folder} is on your user PATH")
    else:
        user_path_write(value.rstrip(";") + (";" if value.strip(";") else "") + str(folder), kind)
        broadcast_environment()
        print(f"  added    {folder} to your user PATH")
    print("open a new terminal, then: rmp help")
    return OK


def cmd_install(_ctx, args):
    force = one_of(args, ("force",), "") == "force"
    framework = this_framework("rmp install")
    if on_windows():
        return install_windows(framework, force)
    return install_posix(framework, force)


def cmd_update(_ctx, args):
    no_args(args)
    framework = this_framework("rmp update")
    if shutil.which("git") is None:
        raise Refused("rmp update needs git")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def git(*argv):
        return subprocess.run(["git", "-C", str(framework), *argv], capture_output=True,
                              text=True, env=env, stdin=subprocess.DEVNULL)

    top = git("rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != framework:
        raise Refused(f"{framework} is not a git clone, so there is nothing to update it "
                      "from. Update it the way you got it.")
    branch = git("symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if branch != "main":
        raise Refused(f"{framework} is on {branch or 'a detached HEAD'}, and rmp update only "
                      f"moves main:\n  git -C {framework} switch main")
    if "origin" not in git("remote").stdout.split():
        raise Refused(f"{framework} has no origin to update from:\n"
                      f"  git -C {framework} remote add origin {FRAMEWORK_URL}")
    changed = git("status", "--porcelain", "--untracked-files=no").stdout.rstrip()
    if changed:
        raise Refused(f"{framework} has changes of its own, and an update would have to mix "
                      f"them in:\n{changed}\n  git -C {framework} stash     # to set them aside")
    before = git("rev-parse", "--short", "HEAD").stdout.strip()
    fetched = git("fetch", "--quiet", "origin", "main")
    if fetched.returncode != 0:
        raise Refused("could not fetch main from origin:\n" + fetched.stderr.strip())
    if git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD").returncode != 0:
        ahead = git("rev-list", "--count", "FETCH_HEAD..HEAD").stdout.strip()
        raise Refused(f"main in {framework} has {ahead} commit(s) that origin's main does not, "
                      "and rmp update never merges. Push them, or move them to a branch.")
    merged = git("merge", "--ff-only", "--quiet", "FETCH_HEAD")
    if merged.returncode != 0:
        raise Refused("git merge --ff-only failed:\n" + (merged.stderr or merged.stdout).strip())
    after = git("rev-parse", "--short", "HEAD").stdout.strip()
    if before == after:
        print(f"  ok       up to date at {after}  ({tilde(framework)})")
    else:
        count = git("rev-list", "--count", f"{before}..{after}").stdout.strip()
        print(f"  updated  {before} -> {after}, {count} commit(s)  ({tilde(framework)})")
    return OK


def cmd_help(ctx_or_none, args):
    mode = ctx_or_none.mode if ctx_or_none else "game"
    if args == ["--json"]:
        # Every command and every test stage, framework-only ones marked: what
        # the docs site checks every rmp command line it shows against.
        print(json.dumps({
            "commands": [{"name": name, "usage": c.usage, "summary": c.summary,
                          "sentence": c.sentence, "framework_only": c.framework_only,
                          "examples": [{"line": line, "note": note} for line, note in c.examples]}
                         for name, c in COMMANDS.items()],
            "stages": [{"name": s.name, "summary": s.summary, "scope": s.scope,
                        "in_all": s.in_all} for s in STAGES],
        }, indent=1))
        return OK
    if not args:
        print(usage_text(mode))
        return OK
    if len(args) > 1 or args[0] not in COMMANDS:
        raise Usage(f"no command called {' '.join(args)!r}; `rmp help` lists them")
    print(page(args[0], mode))
    return OK


# ---------------------------------------------------------------------------
# rmp doctor: what this machine has to build with rmp, what it lacks, and the
# command that gets it here. It asks each tool its version and changes nothing.
# ---------------------------------------------------------------------------

# CMakeLists.txt's cmake_minimum_required(), which DoctorTest holds this to.
CMAKE_FLOOR = (3, 30)

# What install.sh calls each system's package manager, and the command it
# prints for it; DoctorTest holds the names below to install.sh's own table,
# so the two never tell somebody different things.
INSTALLERS = {
    "apt-get": "apt install", "dnf": "dnf install", "pacman": "pacman -S --needed",
    "zypper": "zypper install", "apk": "apk add", "brew": "brew install",
    "pkg": "pkg install", "pkg_add": "pkg_add", "pkgin": "pkgin install",
    "winget": "winget install -e --id",
}
# What each need is called by each manager, when it is not the need's own name.
PACKAGES = {
    "git": {"winget": "Git.Git"},
    "cmake": {"winget": "Kitware.CMake"},
    "ninja": {"apt-get": "ninja-build", "dnf": "ninja-build", "apk": "samurai",
              "pkgin": "ninja-build", "winget": "Ninja-build.Ninja"},
    "cxx": {"apt-get": "g++", "dnf": "gcc-c++", "pacman": "gcc", "zypper": "gcc-c++",
            "apk": "build-base", "brew": None, "pkg": None, "pkg_add": None, "pkgin": None,
            "winget": "Microsoft.VisualStudio.2022.BuildTools"},
    "x11": {"apt-get": "libx11-dev libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev "
                       "libgl1-mesa-dev",
            "dnf": "libX11-devel libXrandr-devel libXi-devel libXcursor-devel libXinerama-devel "
                   "mesa-libGL-devel",
            "pacman": "libx11 libxrandr libxi libxcursor libxinerama mesa",
            "zypper": "libX11-devel libXrandr-devel libXi-devel libXcursor-devel "
                      "libXinerama-devel Mesa-libGL-devel",
            "apk": "libx11-dev libxrandr-dev libxi-dev libxcursor-dev libxinerama-dev mesa-dev "
                   "linux-headers",
            "pkg": "libX11 libXrandr libXi libXcursor libXinerama libglvnd mesa-libs"},
    "wayland": {"apt-get": "libwayland-dev libxkbcommon-dev wayland-protocols",
                "dnf": "wayland-devel libxkbcommon-devel wayland-protocols-devel",
                "pacman": "wayland libxkbcommon wayland-protocols",
                "zypper": "wayland-devel libxkbcommon-devel wayland-protocols-devel",
                "apk": "wayland-dev libxkbcommon-dev wayland-protocols",
                "pkg": "wayland libxkbcommon wayland-protocols"},
    "drm": {"apt-get": "libdrm-dev libgbm-dev libegl1-mesa-dev libgles2-mesa-dev",
            "dnf": "libdrm-devel mesa-libgbm-devel mesa-libEGL-devel mesa-libGLES-devel",
            "pacman": "libdrm mesa libglvnd",
            "zypper": "libdrm-devel libgbm-devel Mesa-libEGL-devel Mesa-libGLESv2-devel",
            "apk": "libdrm-dev mesa-dev linux-headers"},
    "podman": {"winget": "RedHat.Podman"},
    "ccache": {"winget": "Ccache.Ccache"},
    "mold": {"brew": None, "pkg_add": None, "pkgin": None, "winget": None},
    "lld": {"pkg_add": None, "pkgin": None, "winget": "LLVM.LLVM"},
    "tcc": {"dnf": None, "zypper": None, "brew": None, "pkg": None, "pkg_add": None,
            "pkgin": None, "winget": None},
    "mingw": {"apt-get": "mingw-w64", "dnf": "mingw64-gcc-c++", "pacman": "mingw-w64-gcc",
              "zypper": "mingw64-cross-gcc-c++", "apk": "mingw-w64-gcc", "brew": "mingw-w64",
              "pkg": "mingw-w64", "pkg_add": None, "pkgin": None, "winget": None},
    "wine": {"brew": None, "pkg_add": None, "pkgin": None, "winget": None},
    "upx": {"apt-get": "upx-ucl", "winget": "UPX.UPX"},
    "gh": {"pacman": "github-cli", "apk": "github-cli", "zypper": "gh", "winget": "GitHub.cli"},
    "clangd": {"dnf": "clang-tools-extra", "pacman": "clang", "zypper": "clang-tools",
               "brew": "llvm", "pkg": "llvm", "winget": "LLVM.LLVM"},
    "clang-format": {"dnf": "clang-tools-extra", "pacman": "clang", "zypper": "clang-tools",
                     "pkg": "llvm", "winget": "LLVM.LLVM"},
    "rsync": {"winget": None},
    # Linux and the BSDs that port it; never macOS's or Windows's.
    "valgrind": {"brew": None, "pkg_add": None, "pkgin": None, "winget": None},
    # x86-64 and arm64 Linux only, and packaged by these four (Omar, 2026-12-11).
    "rr": {"pacman": None, "apk": None, "brew": None, "pkg": None, "pkg_add": None,
           "pkgin": None, "winget": None},
    "emsdk": dict.fromkeys(INSTALLERS),
    "android": dict.fromkeys(INSTALLERS),
    "xwin": dict.fromkeys(INSTALLERS),
    "clang-cl": {"apt-get": "clang lld", "dnf": "clang lld", "pacman": "clang lld",
                 "zypper": "clang lld", "apk": "clang lld", "brew": "llvm lld", "pkg": "llvm",
                 "pkg_add": None, "pkgin": None, "winget": None},
    "jdk": {"apt-get": "openjdk-17-jdk", "dnf": "java-17-openjdk-devel",
            "pacman": "jdk17-openjdk", "zypper": "java-17-openjdk-devel", "apk": "openjdk17",
            "brew": "openjdk@17", "pkg": "openjdk17", "winget": "Microsoft.OpenJDK.17"},
}
# Where to get what no package manager here has, or what is not a package.
LINKS = {
    "cmake": "https://cmake.org/download/ (or: pipx install cmake)",
    "cxx": "https://visualstudio.microsoft.com/visual-cpp-build-tools/",
    "podman": "https://podman.io/docs/installation",
    "emsdk": "https://emscripten.org/docs/getting_started/downloads.html",
    "android": "https://developer.android.com/studio#command-line-tools-only",
    "xwin": "https://github.com/Jake-Shadle/xwin (rmp build windows clang-cl offers to fetch it)",
    "gh": "https://cli.github.com",
    "wine": "https://www.winehq.org/download",
    "valgrind": "https://valgrind.org/downloads/",
    "rr": "https://rr-project.org (Linux on the machine itself: WSL2 and most virtual "
          "machines do not give it the processor's performance counters)",
}


def package_manager(system: str) -> str | None:
    """The system's package manager, as install.sh decides it."""
    known = {"Darwin": "brew", "FreeBSD": "pkg", "OpenBSD": "pkg_add", "NetBSD": "pkgin",
             "Windows": "winget"}
    if system in known:
        return known[system]
    if system.startswith(("MSYS_NT", "MINGW", "CYGWIN")):
        return "winget"
    for manager in ("apt-get", "dnf", "pacman", "zypper", "apk"):
        if shutil.which(manager):
            return manager
    return None


def install_hint(need: str, manager: str | None) -> str:
    """The command that gets NEED here, or where to get it; "" when neither
    is known."""
    names = PACKAGES.get(need, {}).get(manager, need) if manager else None
    if names:
        root = ""
        if manager not in ("brew", "winget"):
            root = "sudo " if shutil.which("sudo") else "doas " if shutil.which("doas") else ""
        return f"{root}{INSTALLERS[manager]} {names}"
    return LINKS.get(need, "")


def tool_version(argv: list[str]) -> str | None:
    """The first line a tool prints when asked its version, or None when it
    does not answer. cl prints its banner on stderr and fails on no input."""
    try:
        got = subprocess.run(argv, capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    # The JVM says "Picked up JAVA_TOOL_OPTIONS: ..." before its version.
    lines = [line.strip() for line in (got.stdout + "\n" + got.stderr).splitlines()
             if line.strip() and not line.startswith("Picked up ")]
    if not lines or (got.returncode != 0 and Path(argv[0]).stem.lower() != "cl"):
        return None
    return lines[0] if len(lines[0]) <= 72 else lines[0][:69] + "..."


def first_tool(names: tuple[str, ...]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def version_numbers(text: str) -> tuple[int, ...]:
    found = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(n) for n in found.groups() if n is not None) if found else ()


HEADER_ROOTS = ("/usr/include", "/usr/local/include")


def headers_present(modules: list[str], headers: list[str]) -> bool:
    """pkg-config's answer for MODULES, or each of HEADERS in /usr/include or
    /usr/local/include where there is no pkg-config: install.sh's test."""
    if shutil.which("pkg-config"):
        return subprocess.run(["pkg-config", "--exists", *modules], capture_output=True,
                              stdin=subprocess.DEVNULL).returncode == 0
    return all(any(Path(root, h).is_file() for root in HEADER_ROOTS) for h in headers)


class Finding:
    """One line of the report: what, whether it is here, and what it is for."""

    def __init__(self, name, present, detail="", need="", purpose=""):
        self.name = name
        self.present = present
        self.detail = detail
        self.need = need
        self.purpose = purpose


def project_protocols(root: Path | None) -> list[str]:
    """[linux] protocol of the project rmp is in, or the default."""
    if root is not None:
        try:
            import tomllib
            with open(root / TOML, "rb") as f:
                value = tomllib.load(f).get("linux", {}).get("protocol", ["x11"])
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                return value
        except (OSError, ValueError):
            pass
    return ["x11"]


def doctor_findings(system: str, session: Session, protocols: list[str]):
    """(required, optional): what a build here needs, and what some commands
    or speed-ups need."""
    windows = system == "Windows" or system.startswith(("MSYS_NT", "MINGW", "CYGWIN"))
    required, optional = [], []

    version = ".".join(str(n) for n in sys.version_info[:3])
    required.append(Finding("Python 3.11+", sys.version_info >= (3, 11),
                            f"{version}, {sys.executable}", "python"))
    git = shutil.which("git")
    required.append(Finding("git", git is not None,
                            git and (tool_version([git, "--version"]) or git), "git"))
    cmake = shutil.which("cmake")
    said = tool_version([cmake, "--version"]) if cmake else None
    floor = ".".join(str(n) for n in CMAKE_FLOOR)
    new_enough = version_numbers(said)[:2] >= CMAKE_FLOOR if said else False
    required.append(Finding(f"CMake {floor}+", new_enough,
                            said if new_enough else (f"{said}: older than {floor}" if said else ""),
                            "cmake"))
    ninja = first_tool(("ninja", "ninja-build", "samu"))
    required.append(Finding("Ninja", ninja is not None,
                            ninja and f"{tool_version([ninja, '--version']) or '?'}, {ninja}",
                            "ninja"))
    names = ("cl", "clang++", "g++", "x86_64-w64-mingw32-g++") if windows \
        else ("c++", "clang++", "g++")
    cxx = first_tool(names)
    required.append(Finding("a C++ compiler", cxx is not None,
                            cxx and f"{tool_version([cxx] if Path(cxx).stem.lower() == 'cl' else [cxx, '--version']) or '?'}, {cxx}",
                            "cxx"))
    if session.drm:
        required.append(Finding("DRM/KMS headers (libdrm, gbm, EGL, GLES)",
                                headers_present(["libdrm", "gbm", "egl", "glesv2"],
                                                ["xf86drm.h", "gbm.h", "EGL/egl.h",
                                                 "GLES2/gl2.h"]), "", "drm"))
    elif system in ("Linux", "FreeBSD"):
        if "x11" in protocols:
            required.append(Finding("X11 headers", headers_present(
                ["x11", "xrandr", "xi", "xcursor", "xinerama", "gl"],
                ["X11/Xlib.h", "X11/extensions/Xrandr.h", "X11/extensions/XInput2.h",
                 "X11/Xcursor/Xcursor.h", "X11/extensions/Xinerama.h", "GL/gl.h"]),
                "", "x11"))
        if "wayland" in protocols:
            required.append(Finding("Wayland headers and wayland-scanner", headers_present(
                ["wayland-client", "wayland-cursor", "wayland-egl", "xkbcommon"],
                ["wayland-client.h", "wayland-cursor.h", "wayland-egl.h",
                 "xkbcommon/xkbcommon.h"]) and shutil.which("wayland-scanner") is not None,
                "", "wayland"))

    def tool(name, commands, need, purpose, version_flag="--version"):
        found = first_tool(commands)
        detail = found and f"{tool_version([found, version_flag]) or '?'}, {found}"
        optional.append(Finding(name, found is not None, detail, need, purpose))

    tool("podman or docker", ("podman", "docker"), "podman",
         "the build image: build and test exactly as CI does (tools/dev_shell.sh)")
    tool("ccache", ("ccache",), "ccache", "rebuilds that compile only what changed")
    if not windows and system != "Darwin":
        tool("mold", ("mold",), "mold", "the fastest linker, [dev] linker = \"auto\"")
    tool("lld", ("ld.lld", "lld-link", "ld64.lld"), "lld", "a faster linker, [dev] linker")
    if system == "Linux" and platform.machine() in ("x86_64", "AMD64"):
        tool("tcc", ("tcc",), "tcc", "[dev] c_compiler = \"auto\": raylib's C in a second")
    emcc = shutil.which("emcc")
    optional.append(Finding("emsdk (Emscripten)", bool(os.environ.get("EMSDK")) and emcc is not None,
                            emcc and f"{tool_version([emcc, '--version']) or '?'}, {emcc}",
                            "emsdk", "rmp web: the game in a browser"))
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    ndk = sorted(Path(sdk, "ndk").glob("*")) if sdk and Path(sdk, "ndk").is_dir() else []
    optional.append(Finding("Android SDK and NDK", bool(sdk) and bool(ndk),
                            f"{sdk}, NDK {ndk[-1].name}" if sdk and ndk else
                            (f"{sdk}, no NDK in it" if sdk else "ANDROID_HOME is not set"),
                            "android", "rmp android and rmp package android"))
    java = shutil.which("java") or (os.environ.get("JAVA_HOME") and
                                    shutil.which("java", path=str(Path(os.environ["JAVA_HOME"], "bin"))))
    said = tool_version([java, "-version"]) if java else None
    new_enough = bool(said) and version_numbers(said)[:1] >= (17,)
    optional.append(Finding("JDK 17+", new_enough,
                            java and (f"{said}, {java}" if new_enough
                                      else f"{said or '?'}: older than 17, {java}"),
                            "jdk", "Gradle, for rmp android"))
    if not windows:
        tool("MinGW-w64", ("x86_64-w64-mingw32-g++-posix", "x86_64-w64-mingw32-g++"), "mingw",
             "rmp build windows: the Windows .exe from here")
        tool("clang-cl and lld-link", ("clang-cl",), "clang-cl",
             "rmp build windows clang-cl, with Microsoft's own runtime (xwin fetches it)")
        tool("Wine", ("wine64", "wine"), "wine", "rmp run windows: the .exe started here")
    tool("UPX", ("upx",), "upx", "releases packed as CI packs them")
    tool("GitHub CLI", ("gh",), "gh", "rmp push and rmp deploy to GitHub")
    if system in ("Linux", "FreeBSD"):
        tool("valgrind", ("valgrind",), "valgrind",
             "[dev] sanitize = [\"valgrind\"]: every leak and bad read, without ASan")
    if system == "Linux":
        tool("rr", ("rr",), "rr", "record a run and replay it in gdb, backwards too")
    tool("clangd", ("clangd",), "clangd", "completion and diagnostics in the editor")
    tool("clang-format", ("clang-format",), "clang-format", "rmp fmt")
    if not windows:
        both = shutil.which("rsync") and shutil.which("ssh")
        optional.append(Finding("rsync and ssh", bool(both),
                                both and f"{tool_version(['rsync', '--version']) or '?'}",
                                "rsync", "rmp deploy --ssh"))
    return required, optional


def colours_on(stream) -> bool:
    """ANSI colours: on a terminal, unless NO_COLOR says otherwise
    (https://no-color.org); on Windows, only in a terminal that says it reads
    them (Windows Terminal, or TERM set)."""
    if os.environ.get("NO_COLOR") or not stream.isatty():
        return False
    if os.name == "nt":
        return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM"))
    return os.environ.get("TERM") != "dumb"


# rmp doctor report (Omar, 2026-12-11): what a run on a machine nobody here can
# reach -- a classroom's WSL, a player's laptop -- needs to say, in one file to
# paste or attach. The variables are named one by one: the environment can hold
# a token, and nothing outside this list is written.
REPORT_FRAMES = 600
REPORT_ENV = ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
              "XDG_RUNTIME_DIR", "WSL_DISTRO_NAME", "WSL_INTEROP", "WSLENV", "PULSE_SERVER",
              "GALLIUM_DRIVER", "MESA_LOADER_DRIVER_OVERRIDE", "MESA_D3D12_DEFAULT_ADAPTER_NAME",
              "LIBGL_ALWAYS_SOFTWARE", "LIBGL_ALWAYS_INDIRECT", "LIBGL_DRI3_DISABLE",
              "__GLX_VENDOR_LIBRARY_NAME", "__EGL_VENDOR_LIBRARY_FILENAMES", "vblank_mode",
              "__GL_SYNC_TO_VBLANK", "RMP_DRM", "ASAN_OPTIONS", "LSAN_OPTIONS")
# The packages of the GL stack, where dpkg says them.
REPORT_PACKAGES = ("libglx-mesa0", "libgl1-mesa-dri", "libegl-mesa0", "mesa-libGL",
                   "libglvnd0", "libx11-6", "libwayland-client0", "xwayland")
monotonic = time.monotonic


def report_section(title: str, body: str) -> str:
    return f"== {title} ==\n{body.rstrip()}\n\n"


def first_line_of(path: str) -> str:
    try:
        return Path(path).read_text(errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return "(none)"


def os_release() -> str:
    try:
        for line in Path("/etc/os-release").read_text(errors="replace").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    return "(no /etc/os-release)"


def command_output(argv: list[str]) -> str:
    """What a tool printed, or why there is nothing: for the report, which
    says what it could not find rather than leaving it out."""
    if not shutil.which(argv[0]):
        return f"({argv[0]} is not installed)"
    try:
        got = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL, errors="replace")
    except (OSError, subprocess.SubprocessError) as e:
        return f"({argv[0]} did not answer: {e})"
    return (got.stdout + got.stderr).strip() or f"({argv[0]} printed nothing)"


def doctor_report(ctx: Ctx) -> int:
    """`rmp doctor report`: the game's debug build, run REPORT_FRAMES frames
    with the sanitizers' stacks whole, and everything about the machine that
    explains how it went, in build/report/report.txt."""
    run_step(ctx, ("configure", []))
    name = ctx.name()
    run_step(ctx, ("build", name))
    exe = ctx.exe(f"{ctx.build_dir()}/{name}")
    env = {"RAY_TEST_MAX_FRAMES": str(REPORT_FRAMES),
           # The whole stack of every allocation a leak report names, not the
           # two frames the fast unwinder gets through a library built without
           # frame pointers -- the first question asked of a leak in Mesa.
           "ASAN_OPTIONS": "fast_unwind_on_malloc=0:malloc_context_size=64"}
    print(f"  run      {name}, {REPORT_FRAMES} frames, its log and its sanitizers' whole stacks")
    start = monotonic()
    got = start_game(ctx, exe, env=env, capture=True)
    seconds = max(monotonic() - start, 1e-6)
    out = got.stdout or ""
    frames = re.search(r"RAY_TEST_DONE_FRAMES rendered=(\d+)", out)
    drawn = int(frames.group(1)) if frames else 0
    rate = (f"{drawn / seconds:.1f} frames a second ({drawn} in {seconds:.2f} s, the start "
            "included)") if drawn else "no frame was drawn"
    toml = read_toml_quietly(ctx.root)
    window, dev = toml.get("window", {}), toml.get("dev", {})
    lines = [f"Made by `rmp doctor report` on {time.strftime('%Y-%m-%d %H:%M:%S %Z')}.",
             "Paste it, or attach the file, where you were asked for it.\n"]
    text = "\n".join(lines) + "\n"
    text += report_section("the machine", "\n".join((
        f"system    {platform.platform()}",
        f"kernel    {first_line_of('/proc/version')}",
        f"os        {os_release()}",
        f"python    {platform.python_version()}",
        f"session   {'DRM/KMS' if ctx.session().drm else 'desktop'}")))
    text += report_section("the environment", "\n".join(
        f"{key}={os.environ[key]}" if key in os.environ else f"{key} (not set)"
        for key in REPORT_ENV))
    text += report_section("the GL stack", command_output(["glxinfo", "-B"]).replace(
        "(glxinfo is not installed)", "(glxinfo is not installed: mesa-utils has it)"))
    if shutil.which("dpkg-query"):
        text += report_section("its packages", command_output(
            ["dpkg-query", "-W", "-f=${Package}:${Architecture} ${Version}\n",
             *REPORT_PACKAGES]))
    text += report_section("the game", "\n".join((
        f"name      {name}",
        f"vsync     {window.get('vsync', True)}  fps {window.get('fps', 0)}",
        f"sanitize  {dev.get('sanitize', [])}",
        f"exit      {got.returncode}",
        f"speed     {rate}")))
    report = sanitizer_report(out)
    text += report_section("what a sanitizer said",
                           out[out.index(report.splitlines()[0]):] if report
                           else "nothing: no sanitizer reported this run")
    text += report_section("the whole log", out)
    folder = ctx.root / REPORT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.txt").write_text(text)
    print(f"  ok       {rate}; exit {got.returncode}"
          + ("; a sanitizer reported" if report else ""))
    print(f"  wrote    {folder / 'report.txt'}")
    return OK


def read_toml_quietly(root: Path) -> dict:
    """The project's rmp.toml, or {} when it cannot be read: the report says
    what it can."""
    try:
        import tomllib
        with open(root / TOML, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):
        return {}


def cmd_doctor(ctx, args):
    if args == ["report"]:
        if ctx is None:
            raise Refused("rmp doctor report runs this project's game: run it inside a "
                          "project, a game made with rmp new or the framework itself")
        return doctor_report(ctx)
    no_args(args)
    system = system_name()
    terminal = terminal_name() if system == "Linux" else None
    session = session_of(os.environ, system, terminal)
    required, optional = doctor_findings(system, session,
                                         project_protocols(ctx.root if ctx else None))
    manager = package_manager(system)
    colour = colours_on(sys.stdout)

    def paint(text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if colour else text

    where = "a Linux console, DRM/KMS" if session.drm else "the desktop"
    print(f"rmp doctor: {system}, {where}"
          + (f", {manager}" if manager else "") + "\n")
    for title, findings, missing_word, missing_code in (
            ("Required, to build and run a game here", required, "MISSING", "31"),
            ("Optional, for what the right column says", optional, "--", "33")):
        print(title)
        for f in findings:
            if f.present:
                print(f"  {paint('ok', '32'):<{7 + (9 if colour else 0)}} {f.name}"
                      + (f"  ({f.detail})" if f.detail else ""))
            else:
                print(f"  {paint(missing_word, missing_code):<{7 + (9 if colour else 0)}} {f.name}"
                      + (f"  -- {f.purpose}" if f.purpose else "")
                      + (f"\n           {f.detail}" if f.detail else ""))
                hint = install_hint(f.need, manager)
                if hint:
                    print(f"           get it: {hint}")
                link = LINKS.get(f.need)
                if link and link not in hint:
                    print(f"           {link}")
        print()
    lacking = [f.name for f in required if not f.present]
    if lacking:
        print(paint(f"A build here still needs: {', '.join(lacking)}.", "31"))
        return FAILED
    print(paint("Everything a build needs is here.", "32"))
    return OK


# ---------------------------------------------------------------------------
# Help, as data. Every command has a page; tests/rmp_test.py checks that every
# example line on it parses as a real command line.
# ---------------------------------------------------------------------------

class Command:
    def __init__(self, usage, summary, sentence, examples, handler,
                 framework_only=False, needs_project=True):
        self.usage = usage
        self.summary = summary
        self.sentence = sentence
        self.examples = examples
        self.handler = handler
        self.framework_only = framework_only
        self.needs_project = needs_project


COMMANDS = {
    "run": Command(
        "run [rr|release|sudo|windows] [release]", "build the game (debug) and play it",
        "Build the game in debug, then play it; only what changed is compiled again. "
        "release plays the build a player gets. rr records the run with rr into "
        "build/rr/, for `rr replay build/rr/latest-trace` to play back, backwards too "
        "(Linux, with rr installed and the processor's counters: not WSL2 or most "
        "virtual machines). On a Linux console with no desktop it builds for DRM/KMS "
        "(build/debug-drm/) and first checks that the game can open the screen and "
        "read the keyboard, saying what to do when it cannot; sudo builds as you and "
        "starts only the game as root. windows, on Linux, builds the .exe with "
        "MinGW-w64 and starts it under Wine. RMP_DRM=1 or 0 overrides what rmp decides.",
        [("rmp run", "build, then start the game"),
         ("rmp run release", "the release build, as a player gets it"),
         ("rmp run rr", "recorded by rr: rr replay build/rr/latest-trace"),
         ("rmp run sudo", "on a console: the game as root, the build as you")],
        cmd_run),
    "build": Command(
        "build [release|windows]", "compile the game: debug, release, Windows",
        "Compile the game without running it: debug into build/debug/ by default, "
        "or release into build/release/ (optimised, reading ./resources/: the one "
        "next to the executable when there is one, as in a shipped package, and the "
        "working directory's otherwise -- so run it from the project folder). Each "
        "has its folder: switching between them rebuilds nothing. On a Linux console "
        "with no desktop, build/debug-drm/ and build/release-drm/, for DRM/KMS. "
        "On Linux, `windows` builds the release .exe for Windows: with MinGW-w64 into "
        "build/windows/, or with `windows clang-cl` into build/windows-clang-cl/, against "
        "Microsoft's own C runtime, which xwin downloads into ~/.xwin (XWIN_DIR) the first "
        "time, once you accept Microsoft's licence.",
        [("rmp build", "writes build/debug/<name>"),
         ("rmp build release", "writes build/release/<name>, as CI ships it"),
         ("rmp build windows", "on Linux: build/windows/<name>.exe (MinGW-w64)"),
         ("rmp build windows clang-cl", "the same with clang-cl and lld-link")],
        cmd_build),
    "web": Command(
        "web", "build for the browser (needs the emsdk)",
        "Build build/web/<name>.html with Emscripten; activate the emsdk first, "
        "so that EMSDK is set.",
        [("rmp web", "writes build/web/<name>.html"),
         ("python3 -m http.server -d build/web", "then open localhost:8000/<name>.html")],
        cmd_web),
    "package": Command(
        "package [desktop|windows|web|android]", "zip what a release ships, made here",
        "Make, on this machine, the archive a release job would upload, into "
        "build/package/: the release binary, the resource pack and LICENSES.txt, packed "
        "with UPX where [upx] asks, zipped. desktop is this machine's own target; "
        "windows is the .exe made on Linux (add clang-cl for clang-cl); web is the page, "
        "zipped; android is the release .aab and .apk, signed with your upload key: set "
        "ANDROID_KEYSTORE_FILE, ANDROID_KEYSTORE_PASSWORD, ANDROID_KEY_ALIAS and "
        "ANDROID_KEY_PASSWORD.",
        [("rmp package", "build/package/<name>-<this machine's target>.zip"),
         ("rmp package windows", "build/package/<name>-windows-x64.zip, made on Linux"),
         ("rmp package web", "build/package/<name>-web.zip, ready to upload"),
         ("rmp package android", "build/package/<name>-android.aab and .apk, signed")],
        cmd_package),
    "android": Command(
        "android", "build the Android APK (needs the SDK and NDK)",
        "Build a debug APK with Gradle; it needs the Android SDK and NDK.",
        [("rmp android", "prints the APK it wrote"),
         ("adb install -r <apk>", "puts it on a connected phone")],
        cmd_android),
    "test": Command(
        "test [stage]", "check the project; `rmp help test` names the stages",
        "Check the project. With no stage, every one of them; name a stage to "
        "run only that one.",
        [("rmp test", "everything"),
         ("rmp test smoke", "build, boot and see it draw"),
         ("rmp test config", "the .toml, the pinned versions, the licences")],
        cmd_test),
    "fmt": Command(
        "fmt [check]", "format your C and C++ with clang-format",
        "Format your C and C++ with clang-format -- the version pinned in "
        "thirdparty/FROZEN_VERSIONS.md.",
        [("rmp fmt", "rewrite what needs it"),
         ("rmp fmt check", "only report what it would change")],
        cmd_fmt),
    "pack": Command(
        "pack", "bundle resources/ into resources.rres, as a release does",
        "Bundle resources/ into resources/resources.rres, encrypted, the way a "
        "release ships it.",
        [("rmp pack", "the game reads the pack from now on"),
         ("rmp unpack", "back to the loose files while you add art")],
        cmd_pack),
    "text": Command(
        "text scan|check", "the translation tables: add the game's texts, check them",
        "scan reads src/ and include/ for every literal the framework translates -- the "
        "first argument of rmp::ui's text functions and of rmp::Text, the .text, "
        ".placeholder and .items of a kept widget -- the line ids of resources/**/*.yarn "
        "and what a debug build saw that the tables lack (build/debug/lang_seen.tsv), and adds "
        "a row to [lang] file for each that is not there. It never deletes a translation: "
        "a row nothing uses any more gets an x in its unused column. check fails on a text "
        "a language of [lang] languages lacks, a placeholder a translation lost or added, "
        "and a plural with the wrong number of forms; `rmp test` runs it.",
        [("rmp text scan", "add the new texts to resources/lang.tsv"),
         ("rmp text check", "what a translation lacks or got wrong")],
        cmd_text),
    "yarn": Command(
        "yarn check|ysls", "the Yarn scripts, checked against the C++; the editor told",
        "check compiles every resources/**/*.yarn with the framework's own compiler "
        "(rmp_yarnc --check), each error as file:line:column, with the types of the "
        "functions the C++ registers (on_function(\"name\", [&](std::string s) -> bool "
        "{...})) told to it; a function a script calls that nothing registers is an error, a "
        "command nothing handles a warning. Name files to check only those. `rmp test` runs "
        "it. ysls writes rmp.ysls.json beside resources/: the commands and functions the "
        "C++ registers, typed and with the comment above each, which the Yarn Spinner "
        "extension for VS Code reads to complete and check them.",
        [("rmp yarn check", "every script, against the game's C++"),
         ("rmp yarn check resources/intro.yarn", "one script"),
         ("rmp yarn ysls", "VS Code learns the C++ commands")],
        cmd_yarn),
    "unpack": Command(
        "unpack", "delete the pack; the game reads resources/ again",
        "Delete resources/resources.rres, so that the game reads the loose files "
        "in resources/ again.",
        [("rmp unpack", "loose files again"),
         ("rmp pack", "bundle them again")],
        cmd_unpack),
    "clean": Command(
        "clean", "delete every build and everything generated from the .toml",
        "Delete build/ -- every build in it: debug, release, web and the rest -- "
        "and every file generated from rmp.toml; the next build "
        "makes them again.",
        [("rmp clean", "everything, gone"),
         ("rmp run", "rebuild from nothing, and play")],
        cmd_clean),
    "push": Command(
        "push [force]", "git push, unless it would cancel a running CI",
        "Run git push -- refused while a CI run is in flight, because the push "
        "would cancel it; with [ci] on_push = false a push starts no run, and "
        "nothing is checked. The first push of a branch sets its upstream on origin.",
        [("rmp push", "push, or say which run it would kill"),
         ("rmp push force", "push anyway, and cancel the run")],
        cmd_push),
    "deploy": Command(
        "deploy VERSION [--local|--ssh]", "release a version: CI, here, your server",
        "Release a version: check it the way CI will, then send it where [deploy] "
        "destinations says, every one in one run. github (the default) pushes the "
        "tag, and CI builds every target and publishes them; local makes here every "
        "package [deploy] local_targets asks for and this machine can make, into "
        "build/deploy/<tag>/ with a SHA256SUMS, and says what it skipped and why; ssh "
        "makes them and copies them to [deploy.ssh]. --local or --ssh is that one "
        "alone, for this run. The key is RMP_DEPLOY_SSH_KEY, RMP_DEPLOY_SSH_KEY_FILE "
        "or ssh-agent; RMP_DEPLOY_SIGNING_KEY signs the sums.",
        [("rmp deploy 1.2.0", "tags v1.2.0 and sends it where [deploy] says"),
         ("rmp deploy 1.2.0 --local", "makes it here, tags here, pushes nothing"),
         ("rmp deploy 1.2.0 --ssh", "makes it here and copies it to your server"),
         ("rmp push", "first, if your last commit is not on GitHub yet")],
        cmd_deploy),
    "ci": Command(
        "ci JOB [ARGS]", "run one of CI's jobs here, the way CI runs it",
        "Run one of CI's jobs here: the same script GitHub Actions and GitLab CI "
        "call, tools/ci/JOB.sh, so a red job is reproduced on your machine -- in the "
        "build image, for the Linux ones, as CI runs them. Each job says what it "
        "takes; with no job, the list.",
        [("rmp ci", "the jobs there are"),
         ("rmp ci bsd prepare freebsd x86-64", "can this machine hold the FreeBSD VM?"),
         ("tools/dev_shell.sh ./rmp ci ...", "a Linux job, in CI's image")],
        cmd_ci),
    "new": Command(
        "new DIR", "make a new game in DIR",
        "Make a new game in DIR: a copy of what a game needs from this framework, "
        "named after the folder, ready to build and to ship.",
        [("rmp new my_game", "makes my_game/, here"),
         ("rmp new ~/games/space_rocks", "anywhere; the name is the folder's"),
         ("rmp new --list", "what a new game gets, without making one")],
        cmd_new, needs_project=False),
    "install": Command(
        "install [force]", "put this framework's rmp on your PATH",
        "Put this framework's rmp on your PATH: a link in ~/.local/bin, and a line "
        "in your shell's startup file only when that folder is not on PATH yet. On "
        "Windows, a shim in %LOCALAPPDATA%\\Programs\\rmp and that folder on your "
        "user PATH. Running it again changes nothing; force replaces another rmp "
        "that is in the way. The installer runs it for you.",
        [("rmp install", "link it, or say it already is"),
         ("rmp install force", "replace a different rmp that is in the way"),
         ("rmp help", "then, in a new terminal")],
        cmd_install, needs_project=False),
    "update": Command(
        "update", "update the framework this rmp comes from",
        "Update the framework that this rmp comes from: fetch origin and move main "
        "forward to it. A clone with changes of its own, on another branch or with "
        "commits origin does not have is refused, never merged. A game is not "
        "touched: it keeps the framework it was made with.",
        [("rmp update", "prints the commit before and after"),
         ("rmp new my_game", "a new game gets the updated framework")],
        cmd_update, needs_project=False),
    "doctor": Command(
        "doctor [report]", "what this machine has to build with rmp, and what it lacks",
        "Check this machine for what a build needs -- Python, git, CMake, Ninja, a C++ "
        "compiler and, on a Linux desktop, the display headers -- and for what some "
        "commands or a faster build need: the build image's podman or docker, ccache, "
        "a faster linker, emsdk for the web, the Android SDK, NDK and JDK, MinGW-w64 "
        "and Wine for Windows, UPX, gh, clangd. What is here is green, with its "
        "version; what is missing says what it is for and the command that installs "
        "it here. It installs nothing, and fails only when a build cannot run. "
        "`rmp doctor report` runs the game's debug build and writes one file -- the "
        "machine, its GL stack and display variables, the frames a second, the log "
        "and any sanitizer's report with its whole stack -- to send to whoever asked.",
        [("rmp doctor", "what is here, what is not, and how to get it"),
         ("NO_COLOR=1 rmp doctor", "the same, without colours"),
         ("rmp doctor report", "one run of the game, in build/report/report.txt")],
        cmd_doctor, needs_project=False),
    "help": Command(
        "help [command]", "this list, or one command in detail",
        "Show the commands, or one command in detail.",
        [("rmp help", "every command"),
         ("rmp help deploy", "one of them"),
         ("rmp help --json", "every command and test stage, for a tool to read")],
        cmd_help, needs_project=False),
    "lint": Command(
        "lint [fix]", "clang-tidy over src/, tests/ and examples/",
        "Run clang-tidy over src/, tests/ and examples/; a warning tools/lint_debt.txt does not owe fails.",
        [("rmp lint", "report"),
         ("rmp lint fix", "apply what clang-tidy is sure of, then format")],
        cmd_lint, framework_only=True),
    "example": Command(
        "example [name]", "build and run one example; no name lists them",
        "Build and run one example from examples/, by name or by path.",
        [("rmp example", "list them"),
         ("rmp example 01_pong", "a bare name, when it is unique"),
         ("rmp example games/01_pong", "or the path under examples/")],
        cmd_example, framework_only=True),
}


USAGE_COLUMN = 15


def usage_text(mode: str) -> str:
    lines = ["usage: rmp <command> [args]", ""]
    # A usage longer than USAGE_COLUMN takes a line of its own, its summary
    # under it in the column, so one long usage does not push every summary
    # past 78 columns.
    width = USAGE_COLUMN + 2

    def entry(c: Command) -> list[str]:
        if len(c.usage) <= USAGE_COLUMN:
            return [f"  {c.usage:{width}} {c.summary}"]
        return [f"  {c.usage}", f"  {'':{width}} {c.summary}"]

    for c in COMMANDS.values():
        if not c.framework_only:
            lines += entry(c)
    if mode == "framework":
        lines += ["", "framework only:"]
        for c in COMMANDS.values():
            if c.framework_only:
                lines += entry(c)
    lines += ["", "rmp help <command> explains one, with examples."]
    return "\n".join(lines)


def page(name: str, mode: str) -> str:
    c = COMMANDS[name]
    lines = [f"rmp {c.usage}", *textwrap.wrap(c.sentence, 78), ""]
    width = max(len(cmdline) for cmdline, _ in c.examples) + 2
    for cmdline, note in c.examples:
        lines.append(f"  {cmdline:{width}} {note}")
    if name == "test":
        lines += ["", "stages (all of them, in this order, unless one is named):"]
        for s in stages_for(mode):
            if s.in_all:
                lines.append(f"  {s.name:15} {s.summary}")
        rest = [s for s in stages_for(mode) if not s.in_all]
        if rest:
            lines += ["", "only by name:"]
            for s in rest:
                lines.append(f"  {s.name:15} {s.summary}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

HELP_FLAGS = ("-h", "--help")

# Run by the rmp they are typed into, never handed to a game's copy: each acts
# on the framework that ships this file -- a new game made from it, the link
# that puts it on PATH, the clone that updates -- and a game's copy of the
# framework is never updated (it keeps the one it was made with).
GLOBAL_COMMANDS = ("new", "install", "update")


def delegate(root: Path, argv: list[str]) -> int | None:
    """Run the project's own tools/rmp.py when it is not this file."""
    theirs = root / "tools" / "rmp.py"
    if os.environ.get("RMP_DELEGATED") or os.environ.get("RMP_NO_DELEGATE"):
        return None
    if not theirs.is_file() or theirs.resolve() == Path(__file__).resolve():
        return None
    env = dict(os.environ, RMP_DELEGATED="1")
    return subprocess.run([sys.executable, str(theirs), *argv], env=env).returncode


def main(argv: list[str], cwd: Path | None = None) -> int:
    cwd = cwd or Path.cwd()
    if argv[:1] == ["--mode"]:
        root = find_root(cwd)
        if root is None:
            print(f"rmp: not inside a project (no {TOML} here or above {cwd})", file=sys.stderr)
            return USAGE
        print(mode_of(root))
        return OK

    root = find_root(cwd)
    command = argv[0] if argv else "help"
    if command in COMMANDS and command not in ROOT_COMMANDS \
            and not any(a in HELP_FLAGS for a in argv[1:]):
        try:
            refuse_building_as_root(os.environ)
        except Refused as e:
            print(f"FAIL: {e}")
            return FAILED
    if root is not None and command not in GLOBAL_COMMANDS:
        delegated = delegate(root, argv)
        if delegated is not None:
            return delegated
    ctx = Ctx(root) if root is not None else None
    mode = ctx.mode if ctx else "game"

    if command in HELP_FLAGS:
        command, argv = "help", ["help"]
    rest = argv[1:]
    if command not in COMMANDS:
        # A command with the same letters swapped first: "tset" is test, not text.
        guess = sorted(difflib.get_close_matches(command, list(COMMANDS), n=2),
                       key=lambda c: sorted(c) != sorted(command))
        hint = f" (did you mean {' or '.join(guess)}?)" if guess else ""
        print(f"rmp: unknown command {command!r}{hint}. Run rmp help.", file=sys.stderr)
        return USAGE
    spec = COMMANDS[command]
    if command != "help" and any(a in HELP_FLAGS for a in rest):
        print(page(command, mode))
        return OK
    if spec.framework_only and mode != "framework":
        where = f" ({root})" if root else ""
        print(f"rmp: {command} is a framework command; this is a game{where}.", file=sys.stderr)
        return USAGE
    if spec.needs_project and ctx is None:
        print(f"rmp: not inside a project (no {TOML} here or above {cwd}). "
              "`rmp new DIR` makes one.", file=sys.stderr)
        return USAGE
    try:
        return spec.handler(ctx, rest)
    except Usage as e:
        print(f"rmp {command}: {e}", file=sys.stderr)
        return USAGE
    except Refused as e:
        print(f"FAIL: {e}")
        return FAILED
    except KeyboardInterrupt:
        return INTERRUPTED


def streams() -> None:
    """stdout as rmp writes it: line by line, so what rmp says and what the
    tools it runs say come out in the order they happened; and anything at
    all, so that saying it is never the error. A byte typed that is not
    UTF-8 reaches argv as a lone surrogate (surrogateescape), and rmp says
    words back -- `rmp deploy` the tag. Python opens stdout strict on a UTF-8
    terminal, and the sentence that should have said FAIL was a
    UnicodeEncodeError instead; backslashreplace, which stderr already has,
    writes it as an escape."""
    sys.stdout.reconfigure(line_buffering=True, errors="backslashreplace")


if __name__ == "__main__":
    streams()
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(INTERRUPTED)
    except BrokenPipeError:
        # `rmp new --list | head`: the reader left; there is nobody to tell.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(OK)
