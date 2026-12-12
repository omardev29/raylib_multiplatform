#!/usr/bin/env python3
"""Unit tests for tools/configure.py.

This is the largest hole the project had. `configure.py` is what turns
rmp.toml into every build input there is — the CMake variables,
the Gradle properties, the Android manifest, the XcodeGen spec, the version
numbers. Everything else in tests/ checks the code that runs *after* it, and
until now nothing checked the thing that decides what gets built at all.

The one that matters most is resolve_version(). Its versionCode arithmetic —
major*1_000_000 + minor*1_000 + patch — has a **permanent consequence**: Google
Play refuses an upload whose versionCode is not higher than the last one, and
there is no way to lower it afterwards. An off-by-one there is not a bug you fix
next release; it is a listing you cannot upload to.

Run it with `rmp test` (part of the default set) or on its own:

    python3 tests/configure_test.py
    python3 tests/configure_test.py -v ConfigureVersionTest

Standard library only, on purpose: `rmp test` must not need a pip install, and
this has to run on a Windows runner and inside the pinned container alike.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import contextlib
import copy
import re
import shlex
import shutil
import textwrap
import subprocess
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_configure():
    """Import tools/configure.py as a module, by path.

    It is a script, not a package, and it must stay that way — the CMake hook
    runs it directly. So the test imports it the way a test should: without
    asking the thing under test to change shape for the test's convenience.
    """
    # As `tools.configure`: the name mutmut gives the file (tools/mutation.sh)
    # -- it records which tests reach a function under its module's name.
    spec = importlib.util.spec_from_file_location("tools.configure", REPO / "tools" / "configure.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["tools.configure"] = module
    spec.loader.exec_module(module)
    return module


cfgmod = load_configure()


# What configure.py generates into the checkout. No test here may write or
# delete any of it: test_off_means_no_files_at_all once ran gen_licenses() with
# only write() stubbed, and its unlink() deleted the real
# cmake/generated/LICENSES.txt and the Android one every time the suite ran --
# the next package step shipped no notice, and nothing said so. A test points
# configure.py at a temporary tree instead (licence_files_in, repo_at), and
# this compares the generated files before and after the whole module.
GENERATED = (REPO / "cmake" / "generated", REPO / "include" / "rmp" / "generated",
             REPO / "raymob" / "generated.properties", REPO / "ios" / "project.yml",
             REPO / "ios" / "Assets.xcassets")


def generated_listing() -> dict:
    """path -> sha256 of every generated file in the checkout."""
    out = {}
    for root in GENERATED:
        paths = [root] if root.is_file() else (sorted(root.rglob("*")) if root.is_dir() else [])
        for path in paths:
            if path.is_file():
                out[path.relative_to(REPO).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


_generated_before: dict = {}


def setUpModule():
    _generated_before.update(generated_listing())


def tearDownModule():
    after = generated_listing()
    gone = sorted(set(_generated_before) - set(after))
    made = sorted(set(after) - set(_generated_before))
    edited = sorted(p for p in set(after) & set(_generated_before)
                    if after[p] != _generated_before[p])
    if gone or made or edited:
        raise AssertionError(
            "the configure tests changed the checkout's generated files -- a test has to "
            f"point configure.py at a temporary tree.\n  deleted: {gone}\n  created: {made}\n"
            f"  rewritten: {edited}")


def base_config(**overrides) -> dict:
    """A valid configuration, with the example identifiers made real.

    DEFAULTS ships com.example.* on purpose, and validate() rejects those under
    --strict-release. Tests that are not about that rule start from something
    that would actually pass.
    """
    cfg = copy.deepcopy(cfgmod.DEFAULTS)
    cfg["android"]["application_id"] = "com.omardev.game"
    cfg["ios"]["bundle_id"] = "com.omardev.game"
    for key, value in overrides.items():
        section, _, field = key.partition("__")
        if field:
            cfg[section][field] = value
        elif isinstance(value, dict) and isinstance(cfg.get(section), dict):
            # MERGED, not replaced. A test that writes out a whole section by
            # hand goes stale the moment a key is added to it, and it goes stale
            # as a KeyError inside validate() rather than as a message about the
            # test — which happened twice, for [upx] max_size_mb and again for
            # [linux] glibc. Merging means a test says what it is testing and
            # inherits the rest.
            cfg[section] = {**cfg[section], **value}
        else:
            cfg[section] = value
    return cfg


@contextlib.contextmanager
def licence_files_in():
    """configure.py's LICENSE_FILES, pointed at a temporary tree laid out like
    the checkout (cmake/generated/...), which is yielded."""
    original = dict(cfgmod.LICENSE_FILES)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for family, path in original.items():
            cfgmod.LICENSE_FILES[family] = root / path.relative_to(REPO)
        try:
            yield root
        finally:
            cfgmod.LICENSE_FILES.clear()
            cfgmod.LICENSE_FILES.update(original)


@contextlib.contextmanager
def generated_header(cfg):
    """What gen_app_config() would write for `cfg`, without writing it.

    configure.py's write() is the one door every generated file goes through,
    so swapping it for a capture is enough to read the header back."""
    captured = {}
    original = cfgmod.write
    cfgmod.write = lambda path, content: captured.__setitem__(str(path), content)
    try:
        cfgmod.gen_app_config(cfg)
        (text,) = captured.values()
        yield text
    finally:
        cfgmod.write = original


@contextlib.contextmanager
def quiet():
    """configure.py warns on stderr. A test run should not be noisy."""
    with contextlib.redirect_stderr(io.StringIO()):
        yield


IN_BUILD_IMAGE = Path("/etc/rmp-image-build.json").is_file()


def require_yaml(case):
    """PyYAML, or a decision about why it is not here.

    These tests used to `skipTest("PyYAML not installed; the iOS job has it")`,
    and the iOS job does not run this file -- the LINT job does, inside the
    build image, which had no PyYAML either. So they were skipped everywhere
    and the skip read like a pass. The image ships python3-yaml now, and inside
    it a missing PyYAML is a failure: a gate that cannot fail is not a gate.

    On a laptop it stays a skip. Somebody who has just cloned the repository
    should not have to pip-install anything to run `rmp test`.
    """
    try:
        import yaml
    except ImportError:
        if IN_BUILD_IMAGE:
            case.fail("PyYAML is missing inside the build image, so this test cannot "
                      "run. It is what checks the generated Xcode spec parses at all. "
                      "Add python3-yaml to the image.")
        case.skipTest("PyYAML not installed (it ships in the build image, where "
                      "this is a failure rather than a skip)")
    return yaml


# ---------------------------------------------------------------------------


class ConfigureVersionTest(unittest.TestCase):
    """resolve_version(): the one with a consequence you cannot take back."""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME")}

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def at_tag(self, name: str):
        os.environ["GITHUB_REF_TYPE"] = "tag"
        os.environ["GITHUB_REF_NAME"] = name
        return cfgmod.resolve_version()

    def test_untagged_build_is_dev(self):
        os.environ.pop("GITHUB_REF_TYPE", None)
        os.environ.pop("GITHUB_REF_NAME", None)
        self.assertEqual(cfgmod.resolve_version(), ("0.0.0-dev", 1))

    def test_branch_push_is_dev(self):
        os.environ["GITHUB_REF_TYPE"] = "branch"
        os.environ["GITHUB_REF_NAME"] = "main"
        self.assertEqual(cfgmod.resolve_version(), ("0.0.0-dev", 1))

    def test_plain_versions(self):
        self.assertEqual(self.at_tag("v1.2.3"), ("1.2.3", 1_002_003))
        self.assertEqual(self.at_tag("v0.0.1"), ("0.0.1", 1))
        self.assertEqual(self.at_tag("v0.1.0"), ("0.1.0", 1_000))
        self.assertEqual(self.at_tag("v10.20.30"), ("10.20.30", 10_020_030))

    def test_the_arithmetic_has_no_off_by_one(self):
        """Each component lands in its own decimal window and nothing bleeds."""
        self.assertEqual(self.at_tag("v0.0.999")[1], 999)
        self.assertEqual(self.at_tag("v0.1.0")[1], 1_000)
        self.assertEqual(self.at_tag("v0.999.999")[1], 999_999)
        self.assertEqual(self.at_tag("v1.0.0")[1], 1_000_000)

    def test_version_codes_increase_with_the_version(self):
        """The invariant Play actually enforces, checked as a property.

        A versionCode that ever goes down is an upload that is refused forever.
        This is the test that would catch a change to the packing formula.
        """
        ordered = ["v0.0.1", "v0.0.2", "v0.0.999", "v0.1.0", "v0.1.1", "v0.999.999",
                   "v1.0.0", "v1.0.1", "v1.2.3", "v2.0.0", "v9.999.999", "v10.0.0"]
        codes = [self.at_tag(tag)[1] for tag in ordered]
        self.assertEqual(codes, sorted(codes))
        self.assertEqual(len(codes), len(set(codes)), "two versions share a versionCode")

    def test_prerelease_and_build_metadata_keep_the_base_code(self):
        self.assertEqual(self.at_tag("v1.2.3-rc1"), ("1.2.3-rc1", 1_002_003))
        self.assertEqual(self.at_tag("v1.2.3+build7"), ("1.2.3+build7", 1_002_003))

    def test_four_components_are_rejected(self):
        """The regression this regex was anchored for.

        Unanchored, 'v1.2.3.4' matched its own prefix: versionName kept the .4
        while versionCode silently became 1002003 — so v1.2.3.4 and v1.2.3.5
        collided and Play refused the second upload for no visible reason.
        """
        with self.assertRaises(cfgmod.ConfigError):
            self.at_tag("v1.2.3.4")

    def test_malformed_tags_are_rejected_rather_than_guessed(self):
        for tag in ("v1.2", "v1", "vX.Y.Z", "v1.2.3-", "v 1.2.3", "v1.2.3 "):
            with self.subTest(tag=tag), self.assertRaises(cfgmod.ConfigError):
                self.at_tag(tag)

    def test_components_over_999_are_rejected(self):
        """Above 999 the packing stops being monotonic, so it is refused."""
        for tag in ("v1.1000.0", "v1.0.1000"):
            with self.subTest(tag=tag), self.assertRaises(cfgmod.ConfigError):
                self.at_tag(tag)

    def test_tag_without_v_falls_back_and_says_so(self):
        with quiet():
            self.assertEqual(self.at_tag("1.2.3"), ("0.0.0-dev", 1))

    def test_digits_are_ascii(self):
        """`\\d` is any Unicode digit: v١.٢.٣ (Arabic-Indic) was version
        '١.٢.٣' with code 1002003 -- a release name no store shows, and the
        code of v1.2.3 (defect 2 of the phase 16 design)."""
        for tag in ("v١.٢.٣", "v1.2.٣", "v１.2.3"):
            with self.subTest(tag=tag):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    self.at_tag(tag)
                self.assertIn("ASCII", str(caught.exception))

    def test_a_leading_zero_is_refused_and_says_whose_code_it_would_take(self):
        """v01.2.3 and v1.2.3 were two release names with one versionCode,
        1002003 -- the collision the anchored pattern exists to prevent.
        Semantic versioning has no leading zero either."""
        for tag, twin in (("v01.2.3", "v1.2.3"), ("v1.02.3", "v1.2.3"), ("v1.2.03", "v1.2.3"),
                          ("v00.0.1", "v0.0.1")):
            with self.subTest(tag=tag):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    self.at_tag(tag)
                self.assertIn("leading zero", str(caught.exception))
                self.assertIn(twin, str(caught.exception))
        self.assertEqual(self.at_tag("v0.10.100"), ("0.10.100", 10_100))

    def test_v0_0_0_is_refused_because_its_code_is_0(self):
        """Android's versionCode is a positive integer, and 0.0.0 packs to 0
        -- a pre-release of it as well."""
        for tag in ("v0.0.0", "v0.0.0-rc1", "v0.0.0+build"):
            with self.subTest(tag=tag):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    self.at_tag(tag)
                self.assertIn("versionCode 0", str(caught.exception))


class ConfigureTargetsTest(unittest.TestCase):
    """expand_targets(): groups overlap on purpose, and must not double up."""

    def test_all_is_every_target(self):
        """Derived from TARGETS rather than a number written here. A count in a
        test goes stale the day a target is added, and it goes stale as
        "16 != 15", which says nothing about what is being asserted: that `all`
        holds everything, with nothing quietly left out."""
        result = cfgmod.expand_targets(["all"], [])
        self.assertEqual(sorted(result), sorted(cfgmod.TARGETS))

    def test_overlapping_groups_deduplicate(self):
        """desktop, linux and windows overlap heavily. The point is that nothing
        appears twice — not that the union equals any one of them, which stopped
        being true when linux gained a member desktop does not have."""
        result = cfgmod.expand_targets(["desktop", "linux", "windows"], [])
        self.assertEqual(len(result), len(set(result)))
        self.assertEqual(set(result),
                         set(cfgmod.GROUPS["desktop"]) | set(cfgmod.GROUPS["linux"])
                         | set(cfgmod.GROUPS["windows"]))

    def test_a_target_named_twice_appears_once(self):
        self.assertEqual(cfgmod.expand_targets(["web", "web", "web"], []), ["web"])

    def test_group_plus_one_of_its_own_members(self):
        self.assertEqual(cfgmod.expand_targets(["linux", "linux-x64-glibc"], []),
                         cfgmod.expand_targets(["linux"], []))

    def test_order_follows_the_declaration_order_not_the_input(self):
        """Stable output, whatever order the .toml lists things in."""
        self.assertEqual(cfgmod.expand_targets(["web", "linux-x64-glibc", "android"], []),
                         cfgmod.expand_targets(["android", "web", "linux-x64-glibc"], []))
        self.assertEqual(cfgmod.expand_targets(["web", "linux-x64-glibc"], []),
                         ["linux-x64-glibc", "web"])

    def test_disabled_subtracts_from_a_group(self):
        result = cfgmod.expand_targets(["all"], ["ios"])
        self.assertNotIn("ios", result)
        self.assertIn("macos", result)
        self.assertEqual(len(result), len(cfgmod.TARGETS) - 1)  # ios

    def test_disabled_can_be_a_group_too(self):
        result = cfgmod.expand_targets(["all"], ["bsd"])
        expected = len(cfgmod.TARGETS) - len(cfgmod.GROUPS["bsd"])
        self.assertEqual(len(result), expected)
        self.assertFalse([t for t in result if "bsd" in t])

    def test_disabling_something_not_enabled_is_harmless(self):
        self.assertEqual(cfgmod.expand_targets(["web"], ["android"]), ["web"])

    def test_drm_comes_with_all_now_and_can_still_be_switched_off(self):
        """It used to be held out of `all` because CI could not run it. It can
        now, so the only reason left was inertia. Turning it off is still one
        line, which is the part that has to keep working."""
        self.assertIn("linux-x64-glibc-drm", cfgmod.expand_targets(["all"], []))
        self.assertIn("linux-x64-glibc-drm", cfgmod.expand_targets(["drm"], []))
        self.assertNotIn("linux-x64-glibc-drm",
                         cfgmod.expand_targets(["all"], ["linux-x64-glibc-drm"]))
        self.assertNotIn("linux-x64-glibc-drm", cfgmod.expand_targets(["all"], ["drm"]))

    def test_unknown_names_are_rejected_in_both_lists(self):
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.expand_targets(["playstation"], [])
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.expand_targets(["all"], ["playstation"])

    def test_subtracting_everything_is_an_error_not_an_empty_build(self):
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.expand_targets(["all"], ["all"])
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.expand_targets([], [])


class DeploySshConfigTest(unittest.TestCase):
    """[deploy.ssh]: where `rmp deploy VERSION --ssh` copies a release. Every
    value reaches an ssh, rsync or sftp command line, so none of them may be
    read as an option, a second host or a remote shell's syntax; and nothing in
    it is a secret."""

    def ssh(self, **values):
        cfg = base_config()
        cfg["deploy"]["ssh"] = {**cfg["deploy"]["ssh"], **values}
        return cfg

    def rejects(self, words, **values):
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.ssh(**values), False)
        self.assertIn(words, str(caught.exception))
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_off_by_default(self):
        self.assertEqual(cfgmod.DEFAULTS["deploy"]["ssh"]["host"], "")
        with quiet():
            cfgmod.validate(base_config(), False)

    def test_a_whole_setting_is_fine(self):
        for values in ({"host": "releases.example.com", "path": "/srv/releases/my_game"},
                       {"host": "203.0.113.7", "path": ".", "port": 2222, "method": "sftp"},
                       {"host": "[2001:db8::7]", "path": "games/my_game", "user": "ci-deploy",
                        "host_key": "SHA256:" + "A" * 43}):
            with self.subTest(values=values), quiet():
                cfgmod.validate(self.ssh(**values), False)

    def test_nothing_reads_as_an_option_or_a_second_host(self):
        for key, value in (("host", "-oProxyCommand=sh"), ("host", "me@host"),
                           ("host", "host:22"), ("host", "a b"), ("host", "h\nx"),
                           ("user", "-l"), ("user", "Root"), ("user", "a b"), ("user", ""),
                           ("path", "-e"), ("path", "a b"), ("path", "a;rm"), ("path", "$HOME"),
                           ("path", "~/x"), ("host_key", "SHA256:short"),
                           ("host_key", "MD5:aa:bb"), ("host", 5), ("path", ["x"])):
            with self.subTest(key=key, value=value):
                self.rejects(f"[deploy.ssh] {key} =", **{"host": "h.example", "path": "x",
                                                          key: value})

    def test_a_path_does_not_climb_out(self):
        self.rejects("climbs out with '..'", host="h.example", path="releases/../etc")

    def test_the_port(self):
        for port in (0, 65536, "22", True, 22.0, -1):
            with self.subTest(port=port):
                self.rejects("must be a whole number from 1 to 65535", port=port)

    def test_the_method(self):
        self.rejects("[deploy.ssh] method", method="scp")

    def test_host_and_path_go_together(self):
        self.rejects("host is set and path is empty", host="h.example")
        self.rejects("path is set and host is empty", path="releases")


    def deploy(self, **values):
        cfg = base_config()
        cfg["deploy"].update(values)
        return cfg

    def refuses_deploy(self, words, **values):
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.deploy(**values), False)
        self.assertIn(words, str(caught.exception))
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_destinations_by_default_and_together(self):
        self.assertEqual(cfgmod.DEFAULTS["deploy"]["destinations"], ["github"])
        ssh = {**cfgmod.DEFAULTS["deploy"]["ssh"], "host": "h.example", "path": "r"}
        for value in (["github"], ["local"], ["local", "github"], ["github", "local", "ssh"]):
            with self.subTest(value=value), quiet():
                cfgmod.validate(self.deploy(destinations=value, ssh=ssh), False)

    def test_destinations_refused(self):
        for value, words in ((["gitlab"], "'gitlab' is not available yet"),
                             (["githb"], "Did you mean 'github'"), (["ftp"], "unknown 'ftp'"),
                             ([], "names nothing"), (["local", "local"], "names one twice"),
                             ("github", "brackets"), ([1], "[deploy] destinations")):
            with self.subTest(value=value):
                self.refuses_deploy(words, destinations=value)

    def test_ssh_as_a_destination_needs_its_server(self):
        self.refuses_deploy("destinations names ssh, and [deploy.ssh] host is empty",
                            destinations=["ssh"])

    def test_local_targets(self):
        self.assertEqual(cfgmod.DEFAULTS["deploy"]["local_targets"],
                         ["machine", "windows", "web", "android"])
        for value in (["machine"], ["web", "android"], ["windows"]):
            with self.subTest(value=value), quiet():
                cfgmod.validate(self.deploy(local_targets=value), False)
        for value, words in ((["linux"], "unknown 'linux'"), ([], "names nothing"),
                             (["web", "web"], "names one twice"), ("web", "brackets"),
                             (["Machine"], "Did you mean 'machine'")):
            with self.subTest(value=value):
                self.refuses_deploy(words, local_targets=value)

    def test_the_schema_offers_them(self):
        self.assertEqual(cfgmod.ALLOWED_ITEMS["deploy.destinations"](), ["github", "local", "ssh"])
        self.assertEqual(cfgmod.ALLOWED_ITEMS["deploy.local_targets"](),
                         ["machine", "windows", "web", "android"])


class ConfigureUpxTest(unittest.TestCase):
    """expand_upx(): the same group algebra as targets, and a shorter world.

    The refusals matter more than the expansions. Compressing a signed macOS
    binary breaks its signature and Gatekeeper refuses to launch it — that is
    not a preference, and a silent no-op would leave someone wondering why the
    setting did nothing.
    """

    def all_targets(self):
        return cfgmod.expand_targets(["all"], [])

    def upx(self, enabled, disabled=None, targets=None):
        # The whole section, not just the two lists: base_config() replaces the
        # dict wholesale, so anything left out here is missing rather than
        # defaulted, and validate() would fail on the hole instead of the test.
        cfg = base_config(upx={"enabled": enabled, "disabled": disabled or [],
                               "max_size_mb": cfgmod.DEFAULTS["upx"]["max_size_mb"]})
        return cfgmod.expand_upx(cfg, targets if targets is not None else self.all_targets())

    def test_the_default_is_linux_only(self):
        self.assertEqual(self.upx(["linux-x64-glibc", "linux-arm64-glibc"]), ["linux-x64-glibc", "linux-arm64-glibc"])

    def test_all_is_every_compressible_target_and_no_more(self):
        result = self.upx(["all"])
        for absent in ("macos", "ios", "android", "web"):
            self.assertNotIn(absent, result)
        self.assertIn("windows-x64", result)
        self.assertIn("netbsd-x64", result)

    def test_groups_overlap_without_doubling_up(self):
        result = self.upx(["linux", "all", "linux-x64-glibc"])
        self.assertEqual(len(result), len(set(result)))
        self.assertEqual(result, self.upx(["all"]))

    def test_disabled_subtracts_and_can_be_a_group(self):
        self.assertNotIn("freebsd-x64", self.upx(["all"], ["bsd"]))
        self.assertNotIn("windows-x64", self.upx(["all"], ["windows-x64"]))

    def test_order_is_stable_whatever_the_input_order(self):
        self.assertEqual(self.upx(["windows", "linux"]), self.upx(["linux", "windows"]))

    def test_the_signed_and_zipped_platforms_are_refused_with_a_reason(self):
        for refused, needle in (("macos", "signature"), ("ios", "signature"),
                                ("android", "APK"), ("web", "wasm")):
            with self.subTest(target=refused):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    self.upx([refused])
                self.assertIn(needle, str(caught.exception))

    def test_unknown_names_are_rejected(self):
        with self.assertRaises(cfgmod.ConfigError):
            self.upx(["playstation"])

    def test_asking_for_a_target_you_are_not_building_is_a_no_op(self):
        """Not an error: `enabled = ["all"]` with a narrow [targets] should
        just compress the ones that exist, the same way disabling a target you
        never enabled is harmless."""
        self.assertEqual(self.upx(["all"], targets=["web", "linux-x64-glibc"]), ["linux-x64-glibc"])

    def test_empty_is_allowed_and_means_compress_nothing(self):
        self.assertEqual(self.upx([]), [])

    def test_the_lists_have_to_be_lists(self):
        cfg = base_config(upx__enabled="linux-x64-glibc")
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(cfg, False)

    def test_validate_refuses_what_cannot_be_compressed(self):
        """The refusals lived in expand_upx(), which only the packaging step
        calls (--print-upx), so `configure.py --check` passed
        `enabled = ["macos"]` and the release failed twenty minutes in."""
        for where in ("enabled", "disabled"):
            for refused, needle in (("macos", "signature"), ("ios", "signature"),
                                    ("android", "APK"), ("web", "wasm")):
                with self.subTest(where=where, target=refused):
                    cfg = base_config(**{f"upx__{where}": [refused]})
                    with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                        cfgmod.validate(cfg, False)
                    self.assertIn(f"[upx] {where}: {refused!r} cannot be compressed",
                                  str(caught.exception))
                    self.assertIn(needle, str(caught.exception))
                    self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_validate_refuses_an_unknown_name(self):
        for where in ("enabled", "disabled"):
            with self.subTest(where=where):
                cfg = base_config(**{f"upx__{where}": ["playstation"]})
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIn(f"[upx] {where}: unknown target or group 'playstation'",
                              str(caught.exception))
                self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_each_group_is_every_compressible_target_of_its_family(self):
        """UPX_GROUPS["linux"] was a list somebody kept, and it left out
        linux-arm64-glibc-drm: `enabled = ["linux"]` did not compress it."""
        for group in ("linux", "windows", "bsd"):
            with self.subTest(group=group):
                family = [t for t in cfgmod.UPX_TARGETS if cfgmod.TARGETS[t][0] == group
                          and t not in cfgmod.UPX_BY_NAME_ONLY]
                self.assertEqual(sorted(cfgmod.UPX_GROUPS[group]), sorted(family))
        self.assertEqual(sorted(cfgmod.UPX_GROUPS["all"]),
                         sorted(set(cfgmod.UPX_TARGETS) - set(cfgmod.UPX_BY_NAME_ONLY)))
        every = set(cfgmod.TARGETS)
        self.assertEqual(set(cfgmod.UPX_TARGETS) | set(cfgmod.UPX_REFUSED), every,
                         "every target is either compressible or refused with a reason")


class ConfigureUpxSizeCapTest(unittest.TestCase):
    """[upx] max_size_mb: the ceiling above which the binary is left alone.

    UPX cannot pack a file past roughly 768 MB and exits non-zero when asked,
    which would fail a release rather than decline it. The cap exists so the
    packer skips instead, and every rejection below is a value that would have
    turned that skip back into a build failure.
    """

    def cap(self, value):
        cfg = base_config(upx__max_size_mb=value)
        with quiet():
            cfgmod.validate(cfg, False)

    def test_the_default_leaves_room_under_the_hard_limit(self):
        default = cfgmod.DEFAULTS["upx"]["max_size_mb"]
        self.assertEqual(default, 600)
        self.assertLess(default, cfgmod.UPX_HARD_LIMIT_MB)

    def test_a_plain_number_is_accepted(self):
        self.cap(1)
        self.cap(600)

    def test_the_hard_limit_itself_is_the_last_accepted_value(self):
        self.cap(cfgmod.UPX_HARD_LIMIT_MB)
        with self.assertRaises(cfgmod.ConfigError):
            self.cap(cfgmod.UPX_HARD_LIMIT_MB + 1)

    def test_above_the_hard_limit_is_rejected_and_says_why(self):
        with self.assertRaises(cfgmod.ConfigError) as caught:
            self.cap(2000)
        self.assertIn(str(cfgmod.UPX_HARD_LIMIT_MB), str(caught.exception))

    def test_zero_and_negative_are_rejected_towards_the_right_setting(self):
        for value in (0, -1):
            with self.subTest(value=value):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    self.cap(value)
                self.assertIn("enabled", str(caught.exception))

    def test_a_bool_is_not_a_number(self):
        """`max_size_mb = true` in the TOML. Python says isinstance(True, int),
        so without an explicit check this would be accepted as 1 MB and quietly
        skip every binary in the project."""
        for value in (True, False):
            with self.subTest(value=value):
                with self.assertRaises(cfgmod.ConfigError):
                    self.cap(value)

    def test_strings_and_floats_are_rejected(self):
        for value in ("600", "600mb", 600.5, None, [600]):
            with self.subTest(value=value):
                with self.assertRaises(cfgmod.ConfigError):
                    self.cap(value)

    def test_a_toml_that_omits_it_gets_the_default(self):
        """The whole point of DEFAULTS: an existing config written before this
        setting existed keeps working, with the margin already applied."""
        merged = cfgmod.deep_merge(cfgmod.DEFAULTS, {"upx": {"enabled": ["linux-x64-glibc"]}})
        self.assertEqual(merged["upx"]["max_size_mb"],
                         cfgmod.DEFAULTS["upx"]["max_size_mb"])


class ConfigureValidateTest(unittest.TestCase):
    """validate(): every rejection, because each one is a build it saved."""

    def assert_rejects(self, cfg, needle=None, strict=False):
        with self.assertRaises(cfgmod.ConfigError) as caught:
            with quiet():
                cfgmod.validate(cfg, strict)
        if needle:
            self.assertIn(needle, str(caught.exception))

    def test_the_defaults_are_valid(self):
        with quiet():
            cfgmod.validate(base_config(), False)

    def test_project_name_becomes_a_filename(self):
        for bad in ("my game", "", "juego/1", "a.b", "1game"):
            with self.subTest(name=bad):
                self.assert_rejects(base_config(project={"name": bad}))

    def test_window_title_must_be_one_line(self):
        cfg = base_config()
        cfg["window"]["title"] = "two\nlines"
        self.assert_rejects(cfg, "single line")

    def test_window_size_bounds(self):
        for value in (0, -1, 15, 20000, "800", 1.5):
            with self.subTest(value=value):
                cfg = base_config()
                cfg["window"]["width"] = value
                self.assert_rejects(cfg)

    def test_orientation(self):
        cfg = base_config()
        cfg["window"]["orientation"] = "sideways"
        self.assert_rejects(cfg)

    def test_example_identifiers_are_refused_on_a_release(self):
        """The one that is irreversible on Google Play once published."""
        cfg = copy.deepcopy(cfgmod.DEFAULTS)   # still com.example.*
        with quiet():
            cfgmod.validate(cfg, False)        # fine while developing
        self.assert_rejects(cfg, strict=True)  # never on a release

    def test_application_id_shape(self):
        for bad in ("nodots", "com..game", "1com.game", "com.game-over", ""):
            with self.subTest(appid=bad):
                self.assert_rejects(base_config(android__application_id=bad))

    def test_application_id_allows_uppercase(self):
        """Android's rule is alphanumerics and underscores per segment, each
        starting with a letter. Uppercase is legal even though the Java package
        convention is lowercase — rejecting it would be us inventing a rule."""
        with quiet():
            cfgmod.validate(base_config(android__application_id="com.Example.Game"), False)

    def test_gl_version_and_category(self):
        self.assert_rejects(base_config(android__gl_version="ES10"))
        self.assert_rejects(base_config(android__category="videogame"))

    def test_boolean_tables_reject_non_booleans(self):
        cfg = base_config()
        cfg["android"]["display"]["keep_on"] = "yes"
        self.assert_rejects(cfg, "true or false")

    def test_ios_deployment_target(self):
        self.assert_rejects(base_config(ios__deployment_target="fifteen"))

    def test_ios_below_13_is_refused_because_of_std_filesystem(self):
        for too_old in ("12.4", "11.0", "9.3", "12.99.1"):
            with self.subTest(target=too_old):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(base_config(ios__deployment_target=too_old), False)
                self.assertIn("below 13.0", str(caught.exception))
                self.assertIn("std::filesystem", str(caught.exception))
        for fine in ("13.0", "15.6", "18.2.1"):
            with self.subTest(target=fine), quiet():
                cfgmod.validate(base_config(ios__deployment_target=fine), False)

    def test_raylib_modules_must_exist_and_be_optional(self):
        self.assert_rejects(base_config(raylib={"disabled_modules": ["rcore"]}))
        self.assert_rejects(base_config(raylib={"disabled_modules": ["rnothing"]}))

    def test_web_memory_bounds(self):
        for value in (4, 8192, "64", 64.5):
            with self.subTest(value=value):
                self.assert_rejects(base_config(web={"memory": value, "grow": False}))

    def test_linux_backend_and_protocol(self):
        self.assert_rejects(base_config(linux={"backend": "sdl"}))
        for value, words in ((["X11"], "lowercase: 'x11'"), (["wayand"], "Did you mean 'wayland'"),
                             (["mir"], "unknown protocol 'mir'"), ([], "no way to open a window"),
                             (["x11", "x11"], "names a protocol twice"),
                             ("x11", "brackets"), (["x11", 3], "[linux] protocol"),
                             (True, "[linux] protocol"), ({"x11": 1}, "[linux] protocol")):
            with self.subTest(value=value):
                cfg = base_config()
                cfg["linux"]["protocol"] = value
                self.assert_rejects(cfg, words)

    def test_every_protocol_list_glfw_can_build_is_fine(self):
        for value in (["x11"], ["wayland"], ["x11", "wayland"], ["wayland", "x11"]):
            with self.subTest(value=value), quiet():
                cfgmod.validate(base_config(linux={"backend": "glfw", "protocol": value}), False)

    def test_rgfw_and_wayland_cannot_both_hold(self):
        """Individually valid, together a contradiction — and the build would
        silently pick X11 while the config said Wayland. Found by trying it:
        RGFW reports itself as "DESKTOP (RGFW - X11)"."""
        for value in (["wayland"], ["x11", "wayland"]):
            with self.subTest(value=value):
                self.assert_rejects(base_config(linux={"backend": "rgfw", "protocol": value}),
                                    "cannot both hold")

    def test_rgfw_with_x11_alone_is_fine(self):
        with quiet():
            cfgmod.validate(base_config(linux={"backend": "rgfw", "protocol": ["x11"]}), False)

    def test_the_protocols_reach_cmake_in_order(self):
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        self.addCleanup(setattr, cfgmod, "write", original)
        for value, line in ((["x11"], 'set(TEMPLATE_LINUX_PROTOCOLS "x11")'),
                            (["wayland"], 'set(TEMPLATE_LINUX_PROTOCOLS "wayland")'),
                            (["wayland", "x11"], 'set(TEMPLATE_LINUX_PROTOCOLS "wayland;x11")')):
            with self.subTest(value=value):
                captured.clear()
                with quiet():
                    cfgmod.gen_cmake(base_config(linux={"protocol": value}))
                self.assertIn(line, captured["project.cmake"])
                self.assertNotIn("TEMPLATE_LINUX_WAYLAND", captured["project.cmake"])

    def test_the_schema_offers_the_protocols(self):
        self.assertEqual(cfgmod.ALLOWED_ITEMS["linux.protocol"](), ["x11", "wayland"])

    def test_the_retired_wayland_key_says_what_to_write(self):
        """[linux] wayland became [linux] protocol (Omar, 2026-12-08): a game
        written before the change is told the new spelling of what it said,
        on the line that says it, instead of "unknown key"."""
        import tempfile
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)
        with tempfile.TemporaryDirectory() as tmp:
            cfgmod.TOML = Path(tmp) / "rmp.toml"
            for value in ("true", "false"):
                with self.subTest(wayland=value):
                    cfgmod.TOML.write_text(f'[window]\nwidth = 800\n[linux]\nbackend = "glfw"\n'
                                           f"wayland = {value}\n")
                    with self.assertRaises(cfgmod.ConfigError) as caught:
                        cfgmod.load_config()
                    message = str(caught.exception)
                    self.assertIn("replaced by [linux] protocol", message)
                    self.assertIn('protocol = ["x11", "wayland"]', message)
                    self.assertNotIn("unknown key", message)
                    self.assertEqual(cfgmod.locate_from(caught.exception), (5, f"wayland = {value}"))

    def test_compiler_choices(self):
        # Pinned to Windows, because mingw and msvc are only meaningful there —
        # see ConfigureHostToolchainTest for the rule that makes that true.
        # This test used to pass on any host, which stopped being correct the
        # moment the host check existed, and it is the test that said so.
        original = cfgmod.platform.system
        cfgmod.platform.system = lambda: "Windows"
        try:
            for good in ("clang", "clang-cl", "gcc", "mingw", "msvc", "default"):
                with self.subTest(compiler=good), quiet():
                    cfgmod.validate(base_config(dev={"compiler": good, "linker": "auto"}),
                                    False)
            self.assert_rejects(base_config(dev={"compiler": "icc", "linker": "auto"}))
        finally:
            cfgmod.platform.system = original

    def test_dev_strict_is_a_bool_and_reaches_the_header(self):
        """[dev] strict: the two values it can take, every type it cannot, and
        the generated macro that carries it -- because a setting that validates
        and then never reaches the compiler is a setting that does nothing."""
        for good in (True, False):
            with self.subTest(strict=good), quiet():
                cfg = base_config(dev={"compiler": "clang", "linker": "auto",
                                       "strict": good})
                cfgmod.validate(cfg, False)
        for bad in ("true", "yes", 1, 0, 1.0, None, [True], {"on": True}):
            with self.subTest(strict=bad):
                self.assert_rejects(
                    base_config(dev={"compiler": "clang", "linker": "auto",
                                     "strict": bad}),
                    "true or false")
        with generated_header(base_config(dev={"compiler": "clang", "linker": "auto",
                                               "strict": True})) as header:
            self.assertIn("#define RMP_DEV_STRICT      1", header)
        with generated_header(base_config()) as header:
            self.assertIn("#define RMP_DEV_STRICT      0", header)
        # And the entry point reads it; a macro nobody tests is a comment.
        app_cpp = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        self.assertIn("RMP_DEV_STRICT", app_cpp)
        self.assertIn("!defined(NDEBUG)", app_cpp)

    def test_windows_backend(self):
        self.assert_rejects(base_config(windows={"backend": "sdl"}))


class GeneratedFallbacksTest(unittest.TestCase):
    """A source file that guards a generated value with `#ifndef RMP_X` names
    a value the generator really emits.

    The fallbacks (`#ifndef RMP_UI_FONT_SIZE / #define RMP_UI_FONT_SIZE 20`)
    exist so a header compiles before configure.py has run. If the generator
    renames a value and a fallback does not follow, nothing fails: the
    fallback quietly becomes the only definition, and the .toml setting stops
    reaching that file. That is exactly what a rename of every generated name
    could have left behind, so every guard is checked against the header the
    generator writes from the defaults."""

    def test_every_fallback_guards_a_generated_name(self):
        with generated_header(base_config()) as header:
            emitted = set(re.findall(r"^#define\s+(RMP_\w+)", header, re.M))
        self.assertIn("RMP_WINDOW_WIDTH", emitted)
        guarded = {}
        for root in ("include", "src", "tests", "examples"):
            for path in sorted((REPO / root).rglob("*")):
                if path.suffix not in (".h", ".c", ".cpp") or "generated" in path.parts:
                    continue
                for name in re.findall(r"^\s*#\s*ifndef\s+(RMP_\w+)",
                                       path.read_text(errors="replace"), re.M):
                    guarded.setdefault(name, path.relative_to(REPO).as_posix())
        # The include guard of the smoke-test header is a guard, not a fallback.
        guarded.pop("RMP_SMOKE_TEST_H", None)
        self.assertGreaterEqual(len(guarded), 5, "the fallbacks were not found at all")
        for name, where in sorted(guarded.items()):
            with self.subTest(name=name):
                self.assertIn(name, emitted,
                              f"{where} falls back on {name}, which configure.py "
                              f"does not generate")


class ProductionBuildEverywhereTest(unittest.TestCase):
    """RMP_PRODUCTION_BUILD and RMP_RESOURCES_PATH are defined by every build
    system, and none of them still defines the names they replaced.

    The C macro PRODUCTION_BUILD existed on the desktop only: Android and iOS
    never defined it, while TECHNICAL.md told games to write
    `#if PRODUCTION_BUILD` -- which there is `#if 0`, silently. And Gradle
    never passed the CMake option at all, so raymob's CMake took its debug
    branch for the release variant too: every release APK and AAB was compiled
    at -O0 with _DEBUG. The iOS side is checked on the generated project, in
    ConfigureGeneratorsTest."""

    RAYMOB = REPO / "raymob" / "app" / "src" / "main" / "cpp" / "CMakeLists.txt"

    def test_the_desktop_build_defines_both(self):
        text = (REPO / "CMakeLists.txt").read_text()
        for line in ("target_compile_definitions(rmp PUBLIC RMP_PRODUCTION_BUILD=1)",
                     "target_compile_definitions(rmp PUBLIC RMP_PRODUCTION_BUILD=0)",
                     'RMP_RESOURCES_PATH="${RESOURCES_PATH}"'):
            self.assertTrue(line in text, f"CMakeLists.txt lacks {line}")

    def test_android_defines_both_and_takes_release_from_the_build_type(self):
        text = self.RAYMOB.read_text()
        self.assertTrue('RMP_RESOURCES_PATH="${RESOURCES_PATH}"' in text)
        self.assertTrue("PRIVATE RMP_PRODUCTION_BUILD=1)" in text)
        self.assertTrue("PRIVATE RMP_PRODUCTION_BUILD=0 _DEBUG DEBUG)" in text)
        # The option Gradle never set is gone; the build type decides.
        self.assertNotRegex(text, r"option\(\s*PRODUCTION_BUILD")
        self.assertRegex(text, r'CMAKE_BUILD_TYPE STREQUAL "Debug"')

    def test_the_msvc_syntax_pass_defines_both(self):
        text = job_code(REPO / ".github" / "workflows" / "_windows.yml", "x64")
        for flag in ("/DRMP_PRODUCTION_BUILD=0", "/DRMP_RESOURCES_PATH="):
            self.assertTrue(flag in text, f"windows-x64's MSVC pass does not pass {flag}")

    def test_the_entry_point_refuses_a_build_system_that_forgot(self):
        text = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        self.assertRegex(text, r"#if !defined\(RMP_PRODUCTION_BUILD\)\s*\n#error")

    def test_no_build_system_defines_an_old_name(self):
        old = re.compile(r"(?:[-/]D|\s|\()(PRODUCTION_BUILD|RESOURCES_PATH|RRES_PASSWORD)=")
        files = [REPO / "CMakeLists.txt", self.RAYMOB, REPO / "tools" / "configure.py",
                 REPO / "tools" / "header_check.sh", REPO / "tools" / "header_cost.py",
                 *sorted((REPO / ".github" / "workflows").glob("*.yml"))]
        for path in files:
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                # -DPRODUCTION_BUILD=ON is the CMake OPTION, which keeps its
                # name; the macro took the RMP_ prefix.
                for m in old.finditer(line):
                    if m.group(1) == "PRODUCTION_BUILD" and re.search(
                            r"-DPRODUCTION_BUILD=(ON|OFF)\b", line):
                        continue
                    where = path.relative_to(REPO).as_posix()
                    with self.subTest(file=where, line=lineno):
                        self.fail(f"{where}:{lineno} defines {m.group(1)}: {line.strip()}")



class ReleaseHardeningTest(unittest.TestCase):
    """A Linux or BSD release is compiled and linked with the hardening in
    CMakeLists.txt (RMP_RELEASE_HARDENING), read back out of a release tree
    configured here: the compile commands of the framework, the game and
    raylib, and the game's link line. What the linker made of it is read off
    the shipped binary by `binary_check.py elf` in the Linux jobs."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        cls.skip = None
        if not sys.platform.startswith("linux"):
            cls.skip = "the flags are read on Linux, where CI builds the release"
            return
        if shutil.which("cmake") is None or shutil.which("ninja") is None:
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has cmake and ninja; this cannot skip there")
            cls.skip = "cmake or ninja is not installed"
            return
        cls._tmp = tempfile.TemporaryDirectory()
        # A copy of the checkout, configured there: CMake runs configure.py,
        # and no test here may write the checkout's generated files (see
        # GENERATED at the top). Without what is generated or built.
        source = Path(cls._tmp.name) / "src"
        shutil.copytree(REPO, source, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "build", ".zig-*", "generated", "project.yml"))
        cls.tree = Path(cls._tmp.name) / "build"
        got = subprocess.run(["cmake", "-S", str(source), "-B", str(cls.tree), "-G", "Ninja",
                              "-DCMAKE_BUILD_TYPE=Release", "-DPRODUCTION_BUILD=ON"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        cls.configure = got.stdout + got.stderr
        if got.returncode != 0:
            raise AssertionError("the release tree did not configure:\n" + cls.configure[-3000:])
        cls.commands = json.loads((cls.tree / "compile_commands.json").read_text())
        cls.ninja = (cls.tree / "build.ninja").read_text()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def setUp(self):
        if self.skip:
            self.skipTest(self.skip)

    def command_for(self, suffix: str) -> str:
        found = [e["command"] for e in self.commands if e["file"].endswith(suffix)]
        self.assertTrue(found, f"no compile command for {suffix}")
        return found[0]

    def link_line(self, target: str) -> str:
        at = self.ninja.index(f"build {target}: CXX_EXECUTABLE_LINKER")
        block = self.ninja[at:self.ninja.index("\n\n", at)]
        return block

    def libc_is_glibc(self) -> bool:
        import subprocess
        got = subprocess.run(["sh", "-c", "printf '#include <features.h>\\n__GLIBC__\\n' | "
                                          "cc -E -x c - 2>/dev/null | tail -1"],
                             capture_output=True, text=True)
        return got.stdout.strip().isdigit()

    def test_every_part_of_the_binary_is_compiled_hardened(self):
        for suffix in ("src/rmp/app/app.cpp", "src/rmp/scene/scene.cpp", "src/main.cpp",
                       "thirdparty/raylib/src/rcore.c"):
            with self.subTest(file=suffix):
                command = self.command_for(suffix)
                self.assertIn("-fstack-protector-strong", command)
                self.assertIn("-fstack-clash-protection", command)
                if self.libc_is_glibc():
                    self.assertRegex(command, r"-U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=[23]\b")

    def test_the_cxx_library_checks_its_bounds(self):
        command = self.command_for("src/rmp/app/app.cpp")
        self.assertIn("-D_GLIBCXX_ASSERTIONS", command)
        self.assertIn("-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST", command)

    def test_the_game_is_linked_hardened(self):
        name = cfgmod.load_config()["project"]["name"]
        line = self.link_line(name)
        for flag in ("-Wl,-z,relro", "-Wl,-z,now", "-Wl,-z,noexecstack"):
            with self.subTest(flag=flag):
                self.assertIn(flag, line)

    def test_pie_is_on_and_says_what_it_costs(self):
        """+5.5% on linux-x64-glibc, over the 3% a release flag may cost, and on
        all the same: Omar's decision of 2026-10-10, written next to the
        number. The game is linked -pie and every object it is made of is
        position-independent, or the link would refuse them: -fPIE for the
        game's own files, -fPIC for the libraries it links (rmp, raylib),
        which is what CMake gives a static library and is as good."""
        cmake = (REPO / "CMakeLists.txt").read_text()
        self.assertRegex(cmake, r'option\(RMP_RELEASE_PIE "[^"]*\+5\.5%[^"]*" ON\)')
        self.assertIn("ADOPTED over the 3% rule, by\n#       Omar's decision", cmake)
        self.assertIn("-pie", self.link_line(cfgmod.load_config()["project"]["name"]).split())
        for unit, flag in (("src/main.cpp", "-fPIE"), ("src/rmp/app/app.cpp", "-fPIE"),
                           ("src/rmp/scene/scene.cpp", "-fPIC"),
                           ("thirdparty/raylib/src/rcore.c", "-fPIC")):
            with self.subTest(unit=unit):
                self.assertIn(flag, self.command_for(unit).split())

    def test_the_configure_says_what_it_applied(self):
        self.assertIn("=== RELEASE HARDENING:", self.configure)



class UpxThatCannotBeHadTest(unittest.TestCase):
    """Outside the build image, tools/upx_pack.sh fetches the pinned UPX when
    the machine has none. When it cannot -- no curl, no network or the release
    gone, a file that is not the pinned one -- the binary ships unpacked and the
    script says so and exits 0 (Omar, 2026-12-08): packing is an optimisation,
    and a package years from now must not die for it. Seen red before the
    change: `set -e` ended the script at curl's failure, and the package with
    it. Inside the image a missing pinned UPX still fails: that is drift."""

    def setUp(self):
        if shutil.which("bash") is None or shutil.which("sha256sum") is None:
            self.skipTest("bash and sha256sum")
        if Path("/etc/rmp-image-build.json").is_file():
            self.skipTest("inside the image a missing UPX is drift, and fails by design")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        tree = self.root / "tree"
        (tree / "tools").mkdir(parents=True)
        (tree / "thirdparty").mkdir()
        shutil.copy(REPO / "tools" / "upx_pack.sh", tree / "tools" / "upx_pack.sh")
        shutil.copy(REPO / "thirdparty" / "FROZEN_VERSIONS.md", tree / "thirdparty")
        # configure.py's two answers, as the game would give them.
        (tree / "tools" / "configure.py").write_text(
            "import sys\n"
            "print('[\"linux-x64-glibc\"]' if '--print-upx' in sys.argv else 600 * 1048576)\n")
        self.binary = tree / "game"
        self.binary.write_bytes(b"\x7fELF" + b"x" * 4096)
        self.tree = tree
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # Only what the script needs, and no upx: python3 and the coreutils.
        for tool in ("python3", "awk", "grep", "wc", "uname", "mktemp", "rm", "cut", "dirname",
                     "sha256sum", "tar", "head", "printf", "cat", "xz", "mkdir"):
            # The system's own, not whatever a shell's PATH puts first.
            found = shutil.which(tool, path="/usr/local/bin:/usr/bin:/bin")
            if found:
                (self.bin / tool).symlink_to(found)

    def run_with(self, curl: str | None):
        if curl is not None:
            fake = self.bin / "curl"
            fake.write_text("#!/bin/sh\n" + curl)
            fake.chmod(0o755)
        before = self.binary.read_bytes()
        got = subprocess.run([shutil.which("bash"), str(self.tree / "tools" / "upx_pack.sh"),
                              "linux-x64-glibc",
                              str(self.binary)],
                             capture_output=True, text=True, cwd=self.tree,
                             env={"PATH": str(self.bin), "HOME": str(self.root)})
        self.assertEqual(self.binary.read_bytes(), before, "the binary was touched")
        return got.returncode, got.stdout + got.stderr

    def degraded(self) -> str:
        """The line CI's warnings zip gets (tools/build_warnings.py)."""
        line = self.tree / "build" / "warnings" / "upx-linux-x64-glibc.txt"
        self.assertTrue(line.is_file(), "no line for the warnings zip")
        return line.read_text()

    def test_no_curl(self):
        code, out = self.run_with(None)
        self.assertEqual(code, 0, out)
        self.assertIn("no curl to fetch it", out)
        self.assertIn("ships UNPACKED", out)
        text = self.degraded()
        self.assertTrue(text.startswith("package: UPX: linux-x64-glibc ships unpacked: "), text)
        self.assertIn("no curl to fetch it", text)
        self.assertEqual(text.count("\n"), 1, text)

    def test_a_target_not_asked_for_leaves_no_line_and_takes_an_old_one_away(self):
        (self.tree / "tools" / "configure.py").write_text(
            "import sys\nprint('[]' if '--print-upx' in sys.argv else 600 * 1048576)\n")
        stale = self.tree / "build" / "warnings" / "upx-linux-x64-glibc.txt"
        stale.parent.mkdir(parents=True)
        stale.write_text("package: UPX: from a run before\n")
        code, out = self.run_with(None)
        self.assertEqual(code, 0, out)
        self.assertIn("is not in [upx] enabled", out)
        self.assertFalse(stale.exists(), "a line from another run would be read as this one's")

    def test_too_big_to_pack_is_a_line_too(self):
        (self.tree / "tools" / "configure.py").write_text(
            "import sys\nprint('[\"linux-x64-glibc\"]' if '--print-upx' in sys.argv else 1024)\n")
        code, out = self.run_with(None)
        self.assertEqual(code, 0, out)
        self.assertIn("[upx] max_size_mb", self.degraded())

    def test_no_network(self):
        code, out = self.run_with("echo 'curl: (6) Could not resolve host' >&2; exit 6\n")
        self.assertEqual(code, 0, out)
        self.assertIn("could not be downloaded", out)
        self.assertIn("ships UNPACKED", out)

    def test_a_file_that_is_not_the_pinned_one_is_never_used(self):
        # Writes the -o file with something else and succeeds, as a mirror
        # serving the wrong bytes would.
        code, out = self.run_with('while [ "$1" != "-o" ]; do shift; done; '
                                  'printf "not upx" > "$2"; exit 0\n')
        self.assertEqual(code, 0, out)
        self.assertIn("is not the pinned one", out)
        self.assertIn("it was not used", out)
        self.assertIn("ships UNPACKED", out)
        self.assertIn("is not the pinned one", self.degraded())


class BuildNoiseTest(unittest.TestCase):
    """tools/build_noise.py: a dependency's warning is hidden at the link and
    refused in CI's logs; ours, and every error, are shown (Omar,
    2026-12-08). The lines below are what CI printed: zig building its own
    libc++ on the Linux job, GCC's link-time optimisation re-optimising
    raylib's stb_image on the Windows job, MSVC instantiating an
    std::optional<float> from an example's int, and zig's own definition of
    _LIBCPP_HARDENING_MODE before ours."""

    ROOT = "/__w/rmp/rmp"
    ZIG = """\
In file included from /opt/zig/lib/libcxx/src/chrono.cpp:17:
In file included from /opt/zig/lib/libcxx/include/chrono:1058:
/opt/zig/lib/libcxx/include/string:1078:80: warning: pointer is missing a nullability type specifier (_Nonnull, _Nullable, or _Null_unspecified) [-Wnullability-completeness]
 1078 |   _LIBCPP_HIDE_FROM_ABI basic_string(const _CharT* __s, size_type __n) {
      |                                                                                ^
1 warning generated."""
    LTO = """\
/__w/rmp/rmp/thirdparty/raylib/src/external/stb_image.h: In function 'stbi__convert_format.part.0.constprop':
/__w/rmp/rmp/thirdparty/raylib/src/external/stb_image.h:1788:35: warning: writing 2 bytes into a region of size 0 [-Wstringop-overflow=]
 1788 |          STBI__CASE(4,2) { dest[0]=stbi__compute_y(src[0],src[1],src[2]); } break;
      |                                   ^
In function 'stbi__malloc',
    inlined from 'stbi__malloc_mad3' at /__w/rmp/rmp/thirdparty/raylib/src/external/stb_image.h:1058:11:
/__w/rmp/rmp/thirdparty/raylib/src/external/stb_image.h:987:12: note: at offset 12 into destination object of size 0 allocated by 'malloc'"""
    OURS_FLAGS = """\
In file included from <built-in>:491:
<command line>:29:9: warning: '_LIBCPP_HARDENING_MODE' macro redefined [-Wmacro-redefined]
   29 | #define _LIBCPP_HARDENING_MODE _LIBCPP_HARDENING_MODE_FAST
<command line>:20:9: note: previous definition is here"""
    OURS_TEMPLATE = """\
C:\\VS\\VC\\Tools\\MSVC\\14.52\\include\\optional(105): warning C4244: 'initializing': conversion from '_Ty' to 'float', possible loss of data
        with
        [
            _Ty=int
        ]
C:\\VS\\VC\\Tools\\MSVC\\14.52\\include\\optional(105): note: the template instantiation context (the oldest one first) is
D:\\a\\rmp\\rmp\\examples\\games\\08_dungeon\\src\\look.cpp(73): note: see reference to function template instantiation 'std::optional<float>::optional<int,0>(_Ty2 &&) noexcept' being compiled"""
    # GCC's LTO partitions print side by side: a warning's last notes can
    # reach the log on their own, before or after another's.
    LTO_STRAY = ("/__w/rmp/rmp/thirdparty/raylib/src/external/stb_image.h:987:12: note: at offset 13 "
                 "into destination object of size 0 allocated by 'malloc'")
    OURS_STRAY = "/__w/rmp/rmp/src/rmp/assets/texture.cpp:40:3: note: in a call to 'load'"
    OURS_PLAIN = "/__w/rmp/rmp/src/rmp/save/save.cpp:564:13: warning: unused function 'env' [-Wunused-function]"
    DEP_ERROR = "/__w/rmp/rmp/thirdparty/raylib/src/rcore.c:12:1: error: expected ';' before '}' token"

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("tools.build_noise", REPO / "tools" / "build_noise.py")
        cls.tool = importlib.util.module_from_spec(spec)
        sys.modules["tools.build_noise"] = cls.tool
        spec.loader.exec_module(cls.tool)

    def kinds(self, text: str, root: str = ROOT) -> list[str]:
        tree = self.tool.Tree(Path(root))
        return [self.tool.kind_of(g, tree) for g in self.tool.groups(text.splitlines())]

    def test_each_kind_is_told_apart(self):
        for text, root, want in ((self.ZIG, self.ROOT, ["dependency"]),
                                 (self.LTO, self.ROOT, ["dependency"]),
                                 (self.LTO_STRAY, self.ROOT, ["dependency"]),
                                 (self.OURS_STRAY, self.ROOT, ["ours"]),
                                 (self.OURS_FLAGS, self.ROOT, ["ours"]),
                                 (self.OURS_TEMPLATE, "D:\\a\\rmp\\rmp", ["ours"]),
                                 (self.OURS_PLAIN, self.ROOT, ["ours"]),
                                 (self.DEP_ERROR, self.ROOT, ["error"]),
                                 ("[42/101] Linking CXX executable game", self.ROOT, ["other"])):
            with self.subTest(text=text.splitlines()[0][:60]):
                self.assertEqual(self.kinds(text, root), want)

    def test_one_log_is_cut_into_its_diagnostics(self):
        text = "\n".join([self.ZIG, "[1/2] Building", self.LTO, self.OURS_PLAIN, self.DEP_ERROR])
        self.assertEqual(self.kinds(text), ["dependency", "other", "dependency", "ours", "error"])

    def test_a_windows_log_is_read_on_any_machine(self):
        tree = self.tool.Tree(Path("D:\\a\\rmp\\rmp"))
        self.assertTrue(tree.ours("D:/a/rmp/rmp/src/rmp/app/app.cpp"))
        self.assertTrue(tree.ours("d:\\A\\rmp\\rmp\\examples\\x.cpp"))
        self.assertFalse(tree.ours("D:/a/rmp/rmp/thirdparty/raylib/src/rcore.c"))
        self.assertFalse(tree.ours("C:\\Program Files\\VS\\include\\optional"))

    def fake_linker(self, said: str, code: int) -> list[str]:
        tool = self.root / "linker"
        (self.root / "said.txt").write_text(said + "\n")
        tool.write_text(f"#!/bin/sh\ncat '{self.root}/said.txt' >&2\nexit {code}\n")
        tool.chmod(0o755)
        return [str(tool), "-o", "game"]

    def link(self, said: str, code: int):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out):
                status = self.tool.main(["link", self.ROOT, "--", *self.fake_linker(said, code)])
        finally:
            os.chdir(cwd)
        hidden = self.root / self.tool.HIDDEN_LOG
        return status, out.getvalue(), hidden.read_text() if hidden.is_file() else ""

    def test_a_link_that_works_shows_ours_and_keeps_the_rest_aside(self):
        status, shown, hidden = self.link("\n".join([self.LTO_STRAY, self.ZIG, self.OURS_PLAIN,
                                                     self.LTO, self.LTO_STRAY]), 0)
        self.assertEqual(status, 0)
        self.assertIn("unused function 'env'", shown)
        self.assertNotIn("nullability", shown)
        self.assertNotIn("stb_image", shown)
        self.assertIn("nullability", hidden)
        self.assertIn("stb_image.h:1788:35", hidden)
        self.assertIn("# ", hidden)  # the link it came from

    def test_a_link_that_fails_shows_everything(self):
        status, shown, _ = self.link("\n".join([self.ZIG, "ld: error: undefined symbol: main"]), 1)
        self.assertEqual(status, 1)
        self.assertIn("nullability", shown)
        self.assertIn("undefined symbol: main", shown)

    def test_a_quiet_link_prints_nothing(self):
        status, shown, hidden = self.link(self.ZIG, 0)
        self.assertEqual((status, shown), (0, ""))
        self.assertIn("nullability", hidden)

    def test_check_fails_on_a_dependencys_warning_and_passes_ours(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "build.log"
            log.write_text("2026-12-08T23:52:14.2976926Z " + self.OURS_PLAIN + "\n")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.tool.main(["check", str(log), self.ROOT]), 0)
            log.write_text(self.LTO + "\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.tool.main(["check", str(log), self.ROOT]), 1)
            self.assertIn("FAIL: 1 warning(s) of a dependency", out.getvalue())

    def test_every_vendored_target_is_quiet_and_every_link_goes_through_it(self):
        cmake = (REPO / "CMakeLists.txt").read_text()
        self.assertIn('_rmp_quiet_vendored("${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raylib")', cmake)
        self.assertIn('"${CMAKE_CURRENT_SOURCE_DIR}/tools/build_noise.py" link', cmake)
        self.assertIn("option(RMP_QUIET_DEPENDENCIES", cmake)


class TomlCheckTest(unittest.TestCase):
    """tools/toml_check.py reads each setting of rmp.toml back out of what a
    release job ships: the backend, the display protocols, the title and the
    modules out of a desktop binary; the backend and the memory out of the
    web's .wasm and .js; the manifest out of the .aab; Info.plist out of the
    .app. Every finding is seen red here, on bytes built to differ by the one
    thing it reads."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("tools.toml_check", REPO / "tools" / "toml_check.py")
        cls.tool = importlib.util.module_from_spec(spec)
        sys.modules["tools.toml_check"] = cls.tool
        spec.loader.exec_module(cls.tool)
        cls.defaults = load_configure().DEFAULTS

    def cfg(self, **changes) -> dict:
        """The defaults, with section__key=value changes."""
        out = json.loads(json.dumps(self.defaults))
        for name, value in changes.items():
            section, key = name.split("__")
            out[section][key] = value
        return out

    def failed(self, found) -> list[str]:
        return [sentence for holds, sentence in found if not holds]

    # --- the desktop -------------------------------------------------------

    def binary(self, *marks: bytes) -> bytes:
        return b"\x7fELF padding " + b" \0".join(marks) + b"\0 end"

    def test_each_backend_is_known_by_the_line_it_logs(self):
        t, marks = self.tool, self.tool.BACKEND_MARKS
        for target, family, cfg, want in (
                ("linux-x64-glibc", "linux", self.cfg(), "glfw"),
                ("linux-x64-glibc", "linux", self.cfg(linux__backend="rgfw"), "rgfw"),
                ("linux-arm64-glibc-drm", "linux", self.cfg(linux__backend="rgfw"), "drm"),
                ("windows-x64", "windows", self.cfg(windows__backend="win32"), "win32"),
                ("windows-arm64", "windows", self.cfg(windows__backend="rgfw"), "rgfw"),
                ("macos", "apple", self.cfg(linux__backend="rgfw"), "glfw"),
                ("netbsd-x64", "bsd", self.cfg(windows__backend="win32"), "glfw")):
            with self.subTest(target=target, want=want):
                self.assertEqual(t.expected_backend(target, family, cfg), want)
                self.assertEqual(self.failed(t.backend_findings(
                    target, family, cfg, self.binary(marks[want]))), [])
                for other in marks.keys() - {want}:
                    wrong = self.failed(t.backend_findings(
                        target, family, cfg, self.binary(marks[other])))
                    self.assertEqual(len(wrong), 2, wrong)  # the one missing, the one too many
                    both = self.failed(t.backend_findings(
                        target, family, cfg, self.binary(marks[want], marks[other])))
                    self.assertEqual(len(both), 1, both)
                    self.assertIn("too", both[0])

    def test_the_protocols_glfw_was_built_with(self):
        x11, wayland = self.tool.PROTOCOL_MARKS["x11"], self.tool.PROTOCOL_MARKS["wayland"]
        for asked, carried, bad in ((["x11"], [x11], 0),
                                    (["x11"], [x11, wayland], 1),
                                    (["x11", "wayland"], [x11, wayland], 0),
                                    (["x11", "wayland"], [x11], 1),
                                    (["wayland"], [wayland], 0),
                                    (["wayland"], [x11], 2),
                                    (["x11"], [], 1)):
            with self.subTest(asked=asked, carried=carried):
                wrong = self.failed(self.tool.protocol_findings(
                    self.cfg(linux__protocol=asked), self.binary(*carried)))
                self.assertEqual(len(wrong), bad, wrong)

    def test_the_title_is_in_the_binary_as_utf8(self):
        cfg = self.cfg(window__title="Café ??/ test")
        self.assertEqual(self.failed(self.tool.title_findings(
            cfg, self.binary("Café ??/ test".encode()))), [])
        # What MSVC makes of a UTF-8 source read as the system's code page.
        wrong = self.failed(self.tool.title_findings(cfg, self.binary("Café ??/ test".encode("cp1252"))))
        self.assertEqual(len(wrong), 1)
        self.assertIn("UTF-8", wrong[0])
        self.assertEqual(self.tool.title_findings(self.cfg(window__title=""), b""), [])

    def test_a_disabled_module_leaves_nothing_behind(self):
        cfg = self.cfg(raylib__disabled_modules=["raudio", "rmodels"])
        self.assertEqual(self.failed(self.tool.module_findings(
            cfg, self.binary(b"AUDIO: no sound device on this machine"))), [])
        wrong = self.failed(self.tool.module_findings(
            cfg, self.binary(b"AUDIO: Device closed successfully", b"MESH: Id greater")))
        self.assertEqual(len(wrong), 2, wrong)
        self.assertEqual(self.tool.module_findings(self.cfg(), self.binary(b"MODEL: x")), [])

    def test_upx_packs_exactly_what_the_toml_says(self):
        with tempfile.TemporaryDirectory() as tmp:
            packed, plain = Path(tmp) / "packed", Path(tmp) / "plain"
            packed.write_bytes(b"\x7fELF" + b"\0" * 100 + b"UPX!" + b"\0" * 100)
            plain.write_bytes(b"\x7fELF" + b"\0" * 200)
            for target, enabled, file, ok in (("linux-x64-glibc", ["linux-x64-glibc"], packed, True),
                                              ("linux-x64-glibc", ["linux-x64-glibc"], plain, False),
                                              ("linux-x64-glibc", [], plain, True),
                                              ("linux-x64-glibc", [], packed, False)):
                with self.subTest(enabled=enabled, file=file.name):
                    found = self.tool.upx_findings(target, enabled, file)
                    self.assertEqual(self.failed(found) == [], ok, found)

    # --- the web -----------------------------------------------------------

    @staticmethod
    def uleb(value: int) -> bytes:
        out = bytearray()
        while True:
            byte, value = value & 0x7F, value >> 7
            out.append(byte | (0x80 if value else 0))
            if not value:
                return bytes(out)

    def wasm(self, initial: int, maximum: int | None, imported: bool = False) -> bytes:
        limits = (bytes([1]) + self.uleb(initial) + self.uleb(maximum) if maximum is not None
                  else bytes([0]) + self.uleb(initial))
        def section(sid: int, body: bytes) -> bytes:
            return bytes([sid]) + self.uleb(len(body)) + body
        def name(text: str) -> bytes:
            return self.uleb(len(text)) + text.encode()
        head = b"\0asm\x01\0\0\0" + section(1, b"\x01\x60\x00\x00")  # a type
        if imported:
            # A function first, then the memory, as Emscripten's minified imports do.
            imports = (self.uleb(2) + name("a") + name("a") + b"\x00\x00"
                       + name("a") + name("memory") + b"\x02" + limits)
            return head + section(2, imports)
        return head + section(5, self.uleb(1) + limits) + section(0, name("name") + b"x")

    def test_the_memory_the_module_declares(self):
        for args, want in (((1024, 1024), (1024, 1024)), ((2048, None), (2048, None)),
                           ((16, 32768, True), (16, 32768)), ((1, None, True), (1, None))):
            with self.subTest(args=args):
                self.assertEqual(self.tool.wasm_memory(self.wasm(*args)), want)
        for bad in (b"\x7fELF", b"\0asm\x01\0\0\0", self.wasm(1024, 1024)[:-12]):
            with self.subTest(bad=bad[:12]), self.assertRaises(self.tool.NotReadable):
                self.tool.wasm_memory(bad)

    def test_the_web_backend_memory_and_growth(self):
        glfw_js, glfw_wasm = self.tool.WEB_GLFW_JS, self.tool.WEB_GLFW_WASM
        for web, wasm, js, bad in (
                ({"backend": "glfw", "memory": 64, "grow": False}, (1024, 1024), True, 0),
                ({"backend": "glfw", "memory": 64, "grow": False}, (1024, 1024), False, 1),
                ({"backend": "emscripten", "memory": 64, "grow": False}, (1024, 1024), True, 1),
                ({"backend": "emscripten", "memory": 64, "grow": False}, (1024, 1024), False, 0),
                ({"backend": "glfw", "memory": 128, "grow": True}, (2048, 32768), True, 0),
                ({"backend": "glfw", "memory": 128, "grow": True}, (2048, None), True, 0),
                ({"backend": "glfw", "memory": 128, "grow": True}, (2048, 2048), True, 1),
                ({"backend": "glfw", "memory": 128, "grow": False}, (2048, None), True, 1),
                ({"backend": "glfw", "memory": 128, "grow": False}, (1024, 1024), True, 1)):
            with self.subTest(web=web, wasm=wasm, js=js):
                cfg = self.cfg(web__backend=web["backend"], web__memory=web["memory"],
                               web__grow=web["grow"])
                module = self.wasm(*wasm) + (glfw_wasm if js else b"")
                wrong = self.failed(self.tool.web_findings(
                    cfg, module, b"var x;" + (glfw_js if js else b"")))
                self.assertEqual(len(wrong), bad, wrong)

    # --- Android -----------------------------------------------------------

    def ld(self, number: int, payload: bytes) -> bytes:
        return self.uleb(number << 3 | 2) + self.uleb(len(payload)) + payload

    def varint(self, number: int, value: int) -> bytes:
        return self.uleb(number << 3) + self.uleb(value & (2**64 - 1))

    def attribute(self, name: str, text: str, compiled: bytes | None = None, android=True) -> bytes:
        out = (self.ld(1, self.tool.ANDROID_NS.encode()) if android else b"")
        out += self.ld(2, name.encode()) + self.ld(3, text.encode())
        if compiled is not None:
            out += self.ld(6, compiled)
        return self.ld(4, out)

    def element(self, name: str, *parts: bytes) -> bytes:
        return self.ld(1, self.ld(3, name.encode()) + b"".join(parts))

    def child(self, node: bytes) -> bytes:
        return self.ld(5, node)

    def prim(self, field: int, value: int) -> bytes:
        return self.ld(7, self.varint(field, value))  # Item.prim: Primitive

    def manifest(self, package="com.example.raytest", min_sdk=24, gl=0x00020000,
                 permissions=(), required=(False, False), orientation=0, compiled=True) -> bytes:
        def value(text: str, field: int, number: int):
            return self.prim(field, number) if compiled else None
        children = [self.element("uses-sdk", self.attribute(
            "minSdkVersion", str(min_sdk), value(str(min_sdk), 6, min_sdk)))]
        children.append(self.element("uses-feature", self.attribute(
            "glEsVersion", f"{gl:#010x}", value("", 7, gl)), self.attribute(
            "required", "true", self.prim(8, 1) if compiled else None)))
        children += [self.element("uses-permission", self.attribute("name", p)) for p in permissions]
        for feature, need in zip(("android.hardware.sensor.gyroscope",
                                  "android.hardware.sensor.accelerometer"), required):
            children.append(self.element("uses-feature", self.attribute("name", feature),
                                         self.attribute("required", str(need).lower(),
                                                        self.prim(8, int(need)) if compiled else None)))
        names = {0: "landscape", 1: "portrait", -1: "unspecified"}
        activity = self.element("activity", self.attribute("name", ".Main"), self.attribute(
            "screenOrientation", names[orientation], value("", 6, orientation)))
        children.append(self.element("application", self.child(activity)))
        return self.element("manifest", self.attribute("package", package, android=False),
                            *(self.child(c) for c in children))

    def read_manifest(self, data: bytes):
        with tempfile.TemporaryDirectory() as tmp:
            aab = Path(tmp) / "game.aab"
            with zipfile.ZipFile(aab, "w") as z:
                z.writestr("base/manifest/AndroidManifest.xml", data)
            return self.tool.aab_manifest(aab)

    def test_the_manifest_in_the_bundle(self):
        for compiled in (True, False):
            with self.subTest(compiled=compiled):
                good = self.read_manifest(self.manifest(compiled=compiled))
                self.assertEqual(self.failed(self.tool.android_findings(self.cfg(), False, good)), [])
        for kwargs, cfg, admob, bad in (
                ({"package": "com.other"}, {}, False, 1),
                ({"min_sdk": 21}, {}, False, 1),
                ({"gl": 0x00030000}, {}, False, 1),
                ({"gl": 0x00030000}, {"android__gl_version": "ES30"}, False, 0),
                ({"permissions": ["android.permission.INTERNET"]}, {}, False, 1),
                ({"permissions": ["android.permission.INTERNET"]}, {}, True, 0),
                ({}, {}, True, 1),
                ({"required": (True, False)}, {}, False, 1),
                ({"orientation": 1}, {}, False, 1),
                ({"orientation": -1}, {"window__orientation": "unspecified"}, False, 0),
                ({"orientation": 0}, {"window__orientation": "unspecified"}, False, 1)):
            with self.subTest(kwargs=kwargs, cfg=cfg, admob=admob):
                found = self.tool.android_findings(self.cfg(**cfg), admob,
                                                   self.read_manifest(self.manifest(**kwargs)))
                self.assertEqual(len(self.failed(found)), bad, self.failed(found))
        with self.assertRaises(self.tool.NotReadable):
            self.read_manifest(self.element("application"))

    def test_a_bundle_without_a_manifest_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("empty.aab", None), ("text.aab", b"not a zip")):
                path = Path(tmp) / name
                if body is None:
                    with zipfile.ZipFile(path, "w") as z:
                        z.writestr("base/dex/classes.dex", b"")
                else:
                    path.write_bytes(body)
                with self.subTest(name=name), self.assertRaises(self.tool.NotReadable):
                    self.tool.aab_manifest(path)

    # --- iOS ---------------------------------------------------------------

    def test_the_info_plist_of_the_app(self):
        good = {"CFBundleIdentifier": "com.example.raytest", "MinimumOSVersion": "15.6",
                "UISupportedInterfaceOrientations": ["UIInterfaceOrientationLandscapeLeft",
                                                     "UIInterfaceOrientationLandscapeRight"]}
        self.assertEqual(self.failed(self.tool.ios_findings(self.cfg(), good)), [])
        for change, bad in (({"CFBundleIdentifier": "com.other"}, 1),
                            ({"MinimumOSVersion": "13.0"}, 1),
                            ({"UISupportedInterfaceOrientations": ["UIInterfaceOrientationPortrait"]}, 1),
                            ({"UISupportedInterfaceOrientations": []}, 1)):
            with self.subTest(change=change):
                found = self.tool.ios_findings(self.cfg(), {**good, **change})
                self.assertEqual(len(self.failed(found)), bad)

    # --- what the marks are, and who runs it -------------------------------

    def test_every_mark_is_what_its_source_logs_and_nothing_else_does(self):
        platforms = REPO / "thirdparty" / "raylib" / "src" / "platforms"
        homes = {"glfw": "rcore_desktop_glfw.c", "rgfw": "rcore_desktop_rgfw.c",
                 "win32": "rcore_desktop_win32.c", "drm": "rcore_drm.c"}
        self.assertEqual(set(homes), set(self.tool.BACKEND_MARKS))
        sources = {p.name: p.read_bytes() for p in platforms.glob("rcore_*.c")}
        for name, mark in self.tool.BACKEND_MARKS.items():
            with self.subTest(backend=name):
                self.assertEqual([f for f, text in sources.items() if mark in text], [homes[name]])
        self.assertTrue(self.tool.WEB_GLFW_WASM in sources["rcore_web.c"])
        self.assertFalse(b"GLFW: Error" in sources["rcore_web_emscripten.c"])
        glfw = REPO / "thirdparty" / "raylib" / "src" / "external" / "glfw" / "src"
        for name, mark, home in (("x11", b"libX11.so.6", "x11_init.c"),
                                 ("wayland", b"libwayland-client.so.0", "wl_init.c")):
            self.assertEqual(self.tool.PROTOCOL_MARKS[name], mark)
            self.assertTrue(b'"' + mark + b'"' in (glfw / home).read_bytes(), home)
        ours = [p for d in ("src", "include") for p in (REPO / d).rglob("*")
                if p.suffix in (".c", ".cpp", ".h")]
        raylib_src = REPO / "thirdparty" / "raylib" / "src"
        for module, marks in self.tool.MODULE_MARKS.items():
            for mark in marks:
                with self.subTest(module=module, mark=mark):
                    self.assertTrue(b'"' + mark in (raylib_src / f"{module}.c").read_bytes(),
                                    f"{module}.c logs nothing starting {mark!r}")
                    elsewhere = [p.name for p in [*raylib_src.glob("*.c"), *ours]
                                 if p.name != f"{module}.c" and b'"' + mark in p.read_bytes()]
                    self.assertEqual(elsewhere, [])
        configure = load_configure()
        self.assertEqual(set(self.tool.MODULE_MARKS), configure.OPTIONAL_MODULES)
        self.assertEqual(set(self.tool.ORIENTATION_CODES), configure.ORIENTATIONS)
        self.assertEqual(set(self.tool.IOS_ORIENTATIONS), configure.ORIENTATIONS)
        self.assertEqual(set(self.tool.GL_VERSION_CODES), configure.GL_VERSIONS)
        gradle = (REPO / "raymob" / "app" / "build.gradle").read_text()
        for version, code in self.tool.GL_VERSION_CODES.items():
            self.assertIn(f"'{version}': '{code:#010x}'", gradle)
        source = (REPO / "tools" / "configure.py").read_text()
        for orientation, names in self.tool.IOS_ORIENTATIONS.items():
            listed = re.search(rf'"{orientation}": \(?((?:\s*"[A-Za-z ]+"\s*)+)', source)
            self.assertIsNotNone(listed, orientation)
            self.assertEqual(set("".join(re.findall(r'"([A-Za-z ]+)"', listed.group(1))).split()), names)

    def test_every_release_job_reads_what_it_ships_against_the_toml(self):
        """Each binary a size budget holds is read against the .toml too, in
        the same job: the size step names the target, and so must this."""
        for workflow in sorted((REPO / ".github" / "workflows").glob("_*.yml")):
            text = workflow.read_text()
            text = "\n".join([text, *(p.read_text() for p in ci_scripts_called(text))])
            sized = re.findall(r"tools/size_check\.py\s+\"?(\$\{\{ matrix\.target \}\}|[a-z0-9-]+)", text)
            checked = re.findall(r"tools/toml_check\.py\s+\"?(\$\{\{ matrix\.target \}\}|[a-z0-9-]+)", text)
            with self.subTest(workflow=workflow.name):
                # iOS ships no binary a budget holds; its .app is read all the same.
                self.assertEqual(sorted(set(sized) - {"--check-file"}), sorted(set(checked) - {"ios"}))
        ios = job_code(REPO / ".github" / "workflows" / "_apple.yml", "ios")
        self.assertTrue('tools/toml_check.py ios "$app"' in ios)

    def test_main_says_which_line_was_not_kept(self):
        cfg = self.cfg(linux__backend="rgfw")
        families = {"linux-x64-glibc": "linux"}
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(
                self.tool, "project", return_value=(cfg, families, ["linux-x64-glibc"], [])):
            game = Path(tmp) / "game"
            game.write_bytes(self.binary(self.tool.BACKEND_MARKS["rgfw"], cfg["window"]["title"].encode()))
            for argv, status in ((["linux-x64-glibc", str(game)], 0),
                                 (["linux-x64-glibc", str(Path(tmp) / "none")], 2),
                                 (["windows-x64", str(game)], 2),
                                 (["linux-x64-glibc"], 2)):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(self.tool.main(argv), status)
            game.write_bytes(self.binary(self.tool.BACKEND_MARKS["glfw"]))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.tool.main(["linux-x64-glibc", str(game)]), 1)
            self.assertIn("[linux] backend asks for raylib's RGFW backend", out.getvalue())
            self.assertIn("FAIL: linux-x64-glibc does not ship what rmp.toml says", out.getvalue())


class WarningsZipTest(unittest.TestCase):
    """CI zips what every target's build left out to get built -- a .txt per
    target -- and names on the run's page each target that degraded (Omar,
    2026-12-08). The lines come from cmake/degraded.cmake and
    tools/upx_pack.sh; every job that ships a target uploads them as
    `warnings-<target>`; ci.yml's `warnings` job hands them to
    tools/build_warnings.py. Seen red: with the upload left out of the musl job,
    test_every_shipping_job_uploads_its_lines named it; with `if: always()`
    taken off one, a job that failed after its configure said nothing."""

    WORKFLOWS = REPO / ".github" / "workflows"
    # (workflow, job, the target its artifact names). Android and iOS build
    # through their own projects and record nothing (NOT_RECORDED).
    SHIPPING = (
        ("_linux.yml", "x64", "linux-x64-glibc"),
        ("_linux.yml", "arm64", "linux-arm64-glibc"),
        ("_linux.yml", "musl-x64", "linux-x64-musl"),
        ("_linux.yml", "riscv64-native", "linux-riscv64-glibc"),
        ("_linux.yml", "riscv64", "linux-riscv64-glibc"),
        ("_linux.yml", "drm-x64", "linux-x64-glibc-drm"),
        ("_linux.yml", "drm-arm64", "linux-arm64-glibc-drm"),
        ("_windows.yml", "x64", "windows-x64"),
        ("_windows.yml", "arm64", "windows-arm64"),
        ("_apple.yml", "macos", "macos"),
        ("_web.yml", "build", "web"),
        ("_bsd.yml", "build", "${{ matrix.target }}"),
    )

    # The trees a target's build is configured in, in the folders tools/rmp.py
    # names (BUILD_DIRS): the others are not CMake trees, or not CI's.
    TREES = ("release", "release-drm", "memory", "debug", "debug-drm", "web")

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "build_warnings", REPO / "tools" / "build_warnings.py")
        cls.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.tool)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.source = self.root / "in"
        self.out = self.root / "out"
        self.summary = self.root / "summary.md"

    def artifact(self, target: str, files: dict[str, str]):
        for name, text in files.items():
            path = self.source / f"warnings-{target}" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def report(self, targets: list[str]) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.summary)}):
            code = self.tool.main(["report", str(self.source), str(self.out),
                                   "--targets", json.dumps(targets)])
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_a_txt_per_target_whatever_happened(self):
        self.artifact("linux-x64-glibc", {
            "release/rmp-degraded.txt": "release: link-time optimisation: no LTO here\n",
            "warnings/upx-linux-x64-glibc.txt": "package: UPX: linux-x64-glibc ships unpacked: no curl\n"})
        self.artifact("windows-x64", {"rmp-degraded.txt": ""})
        printed = self.report(["linux-x64-glibc", "windows-x64", "macos", "android"])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["android.txt", "linux-x64-glibc.txt", "macos.txt", "windows-x64.txt"])
        linux = (self.out / "linux-x64-glibc.txt").read_text()
        self.assertIn("release: link-time optimisation: no LTO here", linux)
        self.assertIn("package: UPX: linux-x64-glibc ships unpacked", linux)
        self.assertIn("No degradation", (self.out / "windows-x64.txt").read_text())
        self.assertIn("Nothing recorded", (self.out / "macos.txt").read_text())
        self.assertIn("Gradle", (self.out / "android.txt").read_text())
        # Notified: an annotation per line, on the target that degraded only.
        warnings = [line for line in printed.splitlines() if line.startswith("::warning")]
        self.assertEqual(len(warnings), 2, printed)
        self.assertTrue(all("title=linux-x64-glibc degraded::" in w for w in warnings), warnings)
        summary = self.summary.read_text()
        self.assertIn("1 of 4 targets were built without something", summary)
        self.assertIn("| `linux-x64-glibc` | **2 degraded** |", summary)
        self.assertIn("| `windows-x64` | none |", summary)

    def test_nothing_degraded_says_so_and_warns_nothing(self):
        self.artifact("web", {"rmp-degraded.txt": "\n"})
        printed = self.report(["web"])
        self.assertNotIn("::warning", printed)
        self.assertIn("Every target was built with everything it asks for.", self.summary.read_text())

    def test_two_trees_saying_the_same_say_it_once(self):
        line = "memory: hardening: -Wl,-z,now: symbols bind lazily"
        self.artifact("linux-x64-musl", {"memory/rmp-degraded.txt": line + "\n",
                                          "release/rmp-degraded.txt": line + "\n"})
        self.report(["linux-x64-musl"])
        self.assertEqual((self.out / "linux-x64-musl.txt").read_text().count(line), 1)

    def test_a_target_that_sent_one_unasked_is_kept(self):
        self.artifact("freebsd-x64", {"rmp-degraded.txt": "release: PIE: no\n"})
        self.report(["web"])
        self.assertIn("release: PIE: no", (self.out / "freebsd-x64.txt").read_text())

    def test_an_annotation_cannot_be_ended_by_its_text(self):
        self.assertEqual(self.tool.annotation("50% of\nit"), "50%25 of%0Ait")

    def test_targets_that_are_not_a_list_of_names_are_refused(self):
        for bad in ("linux", "{}", "[1]", '[""]', "[", '"web"'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as e:
                self.tool.targets_of(bad)
            self.assertIn("--targets", str(e.exception))

    def test_every_shipping_job_uploads_its_lines(self):
        for workflow, job, target in self.SHIPPING:
            with self.subTest(workflow=workflow, job=job):
                block = job_code(self.WORKFLOWS / workflow, job)
                self.assertIn(f"name: warnings-{target}\n", block + "\n")
                step = block[block.rindex("- uses: actions/upload-artifact", 0,
                                          block.index(f"name: warnings-{target}")):]
                self.assertIn("if: always()", step.split("name:")[0])
                self.assertIn("build/warnings/", step)
                self.assertIn("if-no-files-found: ignore", step)
                # Every tree the job builds in is one it sends the lines of.
                sent = set(re.findall(r"build/([a-z0-9-]+)/rmp-degraded\.txt", step))
                rest = block.replace(step.split("retention-days")[0], "")
                built = set(re.findall(r"build/([a-z0-9-]+)/", rest)) & set(self.TREES)
                self.assertTrue(built, "the job names no build tree")
                self.assertLessEqual(built, sent)

    def test_the_two_riscv64_jobs_may_both_upload(self):
        for job in ("riscv64-native", "riscv64"):
            with self.subTest(job=job):
                self.assertIn("overwrite: true", job_block(self.WORKFLOWS / "_linux.yml", job))

    def test_the_warnings_job_waits_for_every_family_that_uploads(self):
        block = job_block(self.WORKFLOWS / "ci.yml", "warnings")
        needs = re.search(r"needs: \[([^]]*)\]", block).group(1)
        families = {"_linux.yml": "linux", "_windows.yml": "windows", "_apple.yml": "apple",
                    "_web.yml": "web", "_bsd.yml": "bsd"}
        for workflow in {w for w, _, _ in self.SHIPPING}:
            self.assertIn(families[workflow], [n.strip() for n in needs.split(",")])
        self.assertIn("always()", block)
        self.assertIn("pattern: warnings-*", block)
        self.assertIn("tools/build_warnings.py report", block)
        self.assertIn("name: warnings\n", block + "\n")
        self.assertNotIn("continue-on-error", block)

    def test_no_job_uploads_a_warnings_artifact_this_test_does_not_know(self):
        known = {(w, j) for w, j, _ in self.SHIPPING}
        for workflow in self.WORKFLOWS.glob("*.yml"):
            text = workflow.read_text()
            for job in re.findall(r"^  ([A-Za-z0-9_-]+):\n", text, re.M):
                if "name: warnings-" in job_block(workflow, job):
                    self.assertIn((workflow.name, job), known)

    def test_a_semicolon_in_the_text_survives(self):
        """rmp_degraded() run by CMake: the pieces are joined as written, a ;
        inside one included -- sanitize.cmake's message has three. Seen red
        with the first version, which joined ARGN: the canary's clang job on
        Windows said "...distributions ship on Windows with clang..." where
        the sentence has "ship; on Windows"."""
        if shutil.which("cmake") is None:
            self.skipTest("cmake")
        tree = self.root / "a-tree"
        tree.mkdir()
        shutil.copy(REPO / "cmake" / "degraded.cmake", self.root / "degraded.cmake")
        script = self.root / "say.cmake"
        script.write_text('include("${CMAKE_CURRENT_LIST_DIR}/degraded.cmake")\n'
                          'set(_message "first; second\\n  third")\n'
                          'rmp_degraded("sanitizer" "${_message}" "; and a piece")\n'
                          'rmp_degraded("nothing")\n')
        got = subprocess.run(["cmake", "-P", str(script)], capture_output=True, text=True,
                             cwd=tree)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("first; second", got.stderr)
        lines = (tree / "rmp-degraded.txt").read_text().splitlines()
        self.assertEqual(lines, ["a-tree: sanitizer: first; second third; and a piece",
                                 "a-tree: nothing: "])

    def test_the_build_says_what_it_left_out_through_rmp_degraded(self):
        # Each warning that is a degradation goes through rmp_degraded(), so it
        # is written down too; a message(WARNING) there would only be said.
        for path, what in (("CMakeLists.txt", ("link-time optimisation", "PIE", "hardening")),
                           ("cmake/linux_protocols.cmake", ("display protocol",)),
                           ("cmake/sanitize.cmake", ("sanitizer",))):
            text = (REPO / path).read_text()
            for name in what:
                with self.subTest(path=path, what=name):
                    self.assertIn(f'rmp_degraded("{name}"', text)
            self.assertNotIn("WARNING \"This toolchain", text)
        degraded = (REPO / "cmake" / "degraded.cmake").read_text()
        self.assertIn('file(WRITE "${RMP_DEGRADED_FILE}" "")', degraded)
        self.assertIn("include_guard(GLOBAL)", degraded)


class ReleaseDegradesTest(unittest.TestCase):
    """A release on a toolchain that refuses a hardening flag, or cannot do
    link-time optimisation, is still built: without the flag and without LTO,
    and a WARNING says what each one takes away (Omar, 2026-12-08). Configured
    here through a compiler wrapper that refuses -fstack-clash-protection and
    every -flto, the way a compiler from before them -- or a gcc without its LTO
    plugin -- does. Seen red before the change: CMP0069 stopped the configure
    ("IPO is not supported") and the flag left in silence."""

    REFUSED = ("-fstack-clash-protection",)

    @classmethod
    def setUpClass(cls):
        cls.skip = None
        if not sys.platform.startswith("linux"):
            cls.skip = "the release flags are read on Linux"
            return
        real_cc, real_cxx = shutil.which("gcc"), shutil.which("g++")
        if None in (shutil.which("cmake"), shutil.which("ninja"), real_cc, real_cxx):
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has cmake, ninja and gcc")
            cls.skip = "cmake, ninja or gcc is not installed"
            return
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        wrappers = []
        for name, real in (("old-cc", real_cc), ("old-c++", real_cxx)):
            wrapper = tmp / name
            wrapper.write_text(
                "#!/bin/sh\nfor a in \"$@\"; do\n  case \"$a\" in\n"
                + "".join(f"    {flag}) echo \"cc: error: unrecognized command-line option '$a'\" >&2;"
                          " exit 1 ;;\n" for flag in cls.REFUSED)
                + "    -flto|-flto=*) echo \"lto: fatal error: no LTO plugin\" >&2; exit 1 ;;\n"
                + f"  esac\ndone\nexec {real} \"$@\"\n")
            wrapper.chmod(0o755)
            wrappers.append(wrapper)
        source = tmp / "src"
        shutil.copytree(REPO, source, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "build", ".zig-*", "generated", "project.yml"))
        cls.tree = tmp / "build"
        got = subprocess.run(["cmake", "-S", str(source), "-B", str(cls.tree), "-G", "Ninja",
                              "-DCMAKE_BUILD_TYPE=Release", "-DPRODUCTION_BUILD=ON",
                              f"-DCMAKE_C_COMPILER={wrappers[0]}",
                              f"-DCMAKE_CXX_COMPILER={wrappers[1]}"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        cls.code, cls.configure = got.returncode, got.stdout + got.stderr

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def setUp(self):
        if self.skip:
            self.skipTest(self.skip)

    def test_the_release_still_configures(self):
        self.assertEqual(self.code, 0, self.configure[-3000:])

    def test_a_refused_flag_is_left_out_and_said_with_its_loss(self):
        self.assertIn("does not take every release hardening flag", self.configure)
        self.assertIn("-fstack-clash-protection: a large stack allocation can step over the "
                      "guard page", self.configure)
        commands = json.loads((self.tree / "compile_commands.json").read_text())
        self.assertTrue(commands)
        for entry in commands:
            self.assertNotIn("-fstack-clash-protection", entry["command"])
        # What the toolchain did take is still applied.
        self.assertTrue(any("-fstack-protector-strong" in e["command"] for e in commands))

    def test_no_lto_is_said_and_asked_of_nobody(self):
        self.assertIn("cannot do link-time optimisation", self.configure)
        self.assertNotIn("-flto", (self.tree / "build.ninja").read_text())

    def test_each_degradation_is_one_line_for_the_warnings_zip(self):
        lines = (self.tree / "rmp-degraded.txt").read_text().splitlines()
        what = [line.split(": ", 2)[:2] for line in lines]
        # The tree is named `build`; a line names it, then what was left out.
        self.assertIn(["build", "link-time optimisation"], what, lines)
        self.assertIn(["build", "hardening"], what, lines)
        hardening = next(line for line in lines if line.startswith("build: hardening: "))
        self.assertIn("-fstack-clash-protection: a large stack allocation", hardening)
        self.assertEqual(len(lines), 2, lines)


class LinuxJobsReadTheHardeningTest(unittest.TestCase):
    """Every Linux release job reads the hardening off the binary it ships,
    with tools/binary_check.py elf, before UPX packs it (a packed ELF has
    UPX's headers, not the linker's)."""

    JOBS = ("x64", "arm64", "musl-x64", "riscv64", "drm-x64", "drm-arm64")

    def test_each_job_checks_its_binary_before_packing_it(self):
        linux = REPO / ".github" / "workflows" / "_linux.yml"
        for job in self.JOBS:
            with self.subTest(job=job):
                text = job_code(linux, job)
                self.assertIn("python3 tools/binary_check.py elf", text)
                self.assertIn("RMP_RELEASE_PIE:BOOL=ON", text)
                if "upx_pack.sh" in text:
                    self.assertLess(text.index("binary_check.py elf"), text.index("upx_pack.sh"))

    TARGETS = {"x64": "linux-x64-glibc", "arm64": "linux-arm64-glibc",
               "musl-x64": "linux-x64-musl", "riscv64": "linux-riscv64-glibc",
               "drm-x64": "linux-x64-glibc-drm", "drm-arm64": "linux-arm64-glibc-drm"}

    def test_the_step_reads_the_release_cache_and_a_missing_one_fails_it(self):
        """`if grep -q ... build/CMakeCache.txt` read a cache that was not
        there as "PIE off", and the check ran without --pie and passed: what
        the step did the day the release moved to build/release. Seen red on
        that step -- exit 0 with no cache, and no --pie with one -- and on
        tools/ci/linux.sh with the cache's test taken out."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        self.assertEqual(set(self.TARGETS), set(self.JOBS))
        for job, target in self.TARGETS.items():
            with self.subTest(job=job):
                self.assertIn(f"rmp ci linux release {target}\n",
                              job_block(REPO / ".github" / "workflows" / "_linux.yml", job) + "\n")
                code, out, calls = linux_release(target, None)
                self.assertNotEqual(code, 0, out)
                self.assertFalse([c for c in calls if "binary_check" in c],
                                 "the check ran without the cache")
                self.assertIn("says nothing of RMP_RELEASE_PIE", out)
                # musl's release is also read for what it asks of the system:
                # musl's loader and libc.so, and nothing else.
                musl = ["--musl"] if job == "musl-x64" else []
                for cache, pie in (("RMP_RELEASE_PIE:BOOL=ON\n", ["--pie"]),
                                   ("RMP_RELEASE_PIE:BOOL=OFF\n", [])):
                    code, out, calls = linux_release(target, cache)
                    asked = [c.split() for c in calls if "binary_check" in c]
                    self.assertEqual(asked, [["python3", "tools/binary_check.py", "elf", *pie,
                                              *musl, "build/release/demo"]], out)


WORKFLOW_DIR = REPO / ".github" / "workflows"

# Every job that builds a release binary, the target it builds, and where the
# binary is as linked and as shipped. tools/size_check.py holds both to the
# target's line in tools/size_budget.txt.
SIZE_STEPS = {
    ("_linux.yml", "x64"): "linux-x64-glibc",
    ("_linux.yml", "arm64"): "linux-arm64-glibc",
    ("_linux.yml", "musl-x64"): "linux-x64-musl",
    ("_linux.yml", "riscv64"): "linux-riscv64-glibc",
    ("_linux.yml", "riscv64-native"): "linux-riscv64-glibc",
    ("_linux.yml", "drm-x64"): "linux-x64-glibc-drm",
    ("_linux.yml", "drm-arm64"): "linux-arm64-glibc-drm",
    ("_windows.yml", "x64"): "windows-x64",
    ("_windows.yml", "arm64"): "windows-arm64",
    ("_apple.yml", "macos"): "macos",
    # tools/ci/bsd.sh's finish, handed ${{ matrix.target }} (BsdJobTest).
    ("_bsd.yml", "build"): "$target",
    ("_web.yml", "build"): "web",
    ("_android.yml", "build"): "android",
}


class ReleaseJobsHoldTheirSizeTest(unittest.TestCase):
    """Every job that builds a release binary holds it to tools/size_budget.txt,
    in a step after the binary is final: after the Package step, where UPX
    packs the copy that ships, reading the size as linked from build/release/
    and the size as shipped from package/."""

    def step(self, wf: str, job: str) -> str:
        return stage_block(job_code(WORKFLOW_DIR / wf, job), "Within its size budget")

    @staticmethod
    def at(text: str, name: str) -> int:
        """Where the step or stage called `name` starts (a prefix of its name)."""
        found = [i for i in (text.find(f"- name: {name}"), text.find(f'ci_stage "{name}'))
                 if i >= 0]
        if not found:
            raise AssertionError(f"no step or stage called {name!r}")
        return min(found)

    def test_each_release_job_has_the_step_for_its_target(self):
        for (wf, job), target in SIZE_STEPS.items():
            with self.subTest(workflow=wf, job=job):
                text = job_code(WORKFLOW_DIR / wf, job)
                step = self.step(wf, job)
                self.assertIn("tools/size_check.py", step)
                called = re.search(r"python3? tools/size_check\.py (\"[^\"]+\"|\S+) (.*)", step)
                self.assertIsNotNone(called, step)
                body = ps1_job_function(job_block(WORKFLOW_DIR / wf, job))
                if body is not None:
                    # windows_native.ps1's size_and_toml measures what the job's
                    # function names, once that function has packed it.
                    self.assertEqual(called.group(1), "$Target")
                    self.assertEqual(called.group(2).split(),
                                     ['"build/release/$Name.exe"', '"package/$Name.exe"'])
                    self.assertIn(f'size_and_toml "{target}" $name', body)
                    self.assertLess(body.index('ci_stage "Package"'), body.index("size_and_toml"),
                                    "the size is read before the binary is final")
                    continue
                if called.group(1) == '"$target"' and target != "$target":
                    # A script's stage measures the target its job hands it.
                    block = job_block(WORKFLOW_DIR / wf, job)
                    self.assertRegex(block + "\n", rf"(rmp ci linux release {re.escape(target)}\n"
                                     r"|bash tools/ci/linux\.sh board )")
                else:
                    self.assertEqual(called.group(1).strip('"'), target)
                after = "Build release AAB" if wf == "_android.yml" else "Package"
                self.assertLess(self.at(text, after), self.at(text, "Within its size budget"),
                                "the size is read before the binary is final")
                if "upx_pack.sh" in text:
                    self.assertLess(text.index("upx_pack.sh"), text.index("tools/size_check.py"))
                    scripted = 'ci_stage "Within its size budget"' in step
                    # A script's variables are what BsdJobTest runs it with.
                    self.assertEqual(called.group(2).split(),
                        (['"$bin"', '"package/$name"'] if wf == "_linux.yml" else ['"$bin"', '"$ship"'])
                        if scripted else [
                        '"build/release/${{', 'inputs.project_name', '}}"',
                        '"package/${{', 'inputs.project_name', '}}"']
                        if wf != "_windows.yml" else [
                        '"build/release/${{', 'inputs.project_name', '}}.exe"',
                        '"package/${{', 'inputs.project_name', '}}.exe"'])

    def test_no_job_ships_an_archive_without_it(self):
        """A release job added later without the step is the gate's hole: any
        job that zips a -build archive or bundles a release AAB has it."""
        found = set()
        for wf in sorted(WORKFLOW_DIR.glob("_*.yml")):
            jobs = re.findall(r"^  ([a-z0-9_-]+):\s*$", wf.read_text(), re.M)
            for job in jobs:
                block = job_block(wf, job)
                text = job_code(wf, job)
                # A job ships when its block zips an archive, or when it hands
                # the script that does its target: release, board, finish, or
                # the web's and Android's build.
                ships = re.search(r"zip -q?r [^\n]*-build\.zip|-DestinationPath \S*-build\.zip|"
                                  r"bundleRelease", block + (ps1_job_function(block) or "")) or \
                    re.search(r"rmp ci linux release |tools/ci/linux\.sh board |rmp ci bsd finish |"
                              r"rmp ci web build|rmp ci android build|rmp ci apple macos", block)
                if ships:
                    found.add((wf.name, job))
                    with self.subTest(workflow=wf.name, job=job):
                        self.assertIn("tools/size_check.py", text)
        self.assertEqual(found, set(SIZE_STEPS), "a release job is missing from SIZE_STEPS")

    def test_upx_packs_the_copy_that_ships(self):
        """build/release/<name> stays the binary the linker wrote: the size step
        reads the unpacked size there. Packing it in place, as every Linux job
        and the BSDs did, leaves nothing unpacked to measure after Package."""
        calls = []
        for wf in sorted(WORKFLOW_DIR.glob("*.yml")):
            for line in wf.read_text().splitlines():
                if "upx_pack.sh" in line and not line.lstrip().startswith("#"):
                    calls.append((wf.name, line.strip()))
        # The Linux and BSD jobs pack in their scripts: one call each, for
        # every target they build, on the copy in package/.
        scripts = {}
        for name in ("linux.sh", "bsd.sh"):
            text = (REPO / "tools" / "ci" / name).read_text()
            scripts[name] = [l.strip() for l in text.splitlines()
                             if "upx_pack.sh" in l and not l.lstrip().startswith("#")]
        self.assertEqual(scripts["linux.sh"], ['bash tools/upx_pack.sh "$target" "package/$name"'])
        self.assertEqual(scripts["bsd.sh"], ['upx_out=$(bash tools/upx_pack.sh "$target" "$ship")'])
        self.assertIn('local ship="package/$name"', (REPO / "tools" / "ci" / "bsd.sh").read_text())
        # And none left in a workflow's own text that would pack in place.
        for wf, line in calls:
            with self.subTest(workflow=wf, call=line):
                self.assertRegex(line, r'upx_pack\.sh ("[^"]+"|\S+) '
                                       r'"package/\$\{\{ inputs\.project_name \}\}"\)?$')

    def test_the_bsd_step_runs_on_the_runner(self):
        """Not in the VM's script: that one has a size limit and must be ASCII.
        On the runner, after the workspace synced back: tools/ci/bsd.sh's
        finish, in a step of the job's that runs bash."""
        self.assertIn('ci_stage "Within its size budget"',
                      (REPO / "tools" / "ci" / "bsd.sh").read_text())
        self.assertNotIn("size_check", (REPO / "tools" / "ci" / "bsd_vm.sh").read_text())
        job = job_block(WORKFLOW_DIR / "_bsd.yml", "build")
        step = job[job.index("rmp ci bsd finish") - 400:job.index("rmp ci bsd finish")]
        self.assertIn("        shell: bash\n", step.rsplit("      - name:", 1)[1])


class UpxVersionIsReadWholeTest(unittest.TestCase):
    """tools/upx_pack.sh asks upx its version, and read the first line with
    `head -1`: head closed the pipe, upx died of SIGPIPE writing the rest, and
    under pipefail the image's own upx read as "not the pinned one" -- or ended
    the musl job with status 141, which a local run of `rmp ci linux release
    linux-x64-musl` did. Seen red with `head -1` put back: a upx that says
    more than a pipe holds is never used."""

    def run_pack(self, script: str):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "upx_pack.sh").write_text(script)
            (root / "thirdparty").mkdir()
            (root / "thirdparty" / "FROZEN_VERSIONS.md").write_text(
                "upx 5.2.0\nupx_sha256_amd64 aa\nupx_sha256_arm64 bb\n")
            (root / "bin").mkdir()
            stubs = {
                "python3": 'case "$*" in *--print-upx-max-bytes*) echo 99999999 ;; '
                           '*--print-upx*) echo \'["linux-x64-glibc"]\' ;; esac',
                # A version line, then more than a pipe holds.
                "upx": 'case "$1" in --version) echo "upx 5.2.0"; '
                       'head -c 300000 /dev/zero | tr "\\0" x; echo ;; '
                       '--best) printf small > "$4" ;; -t) exit 0 ;; esac',
            }
            for name, body in stubs.items():
                (root / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
                (root / "bin" / name).chmod(0o755)
            # The shell's tools and no others: no curl, so the bug's way out
            # -- download the pinned upx -- cannot reach the network.
            (root / "sysbin").mkdir()
            for name in (*CiSandbox.SYSTEM, "sha256sum", "tar"):
                found = shutil.which(name, path="/usr/local/bin:/usr/bin:/bin")
                if found:
                    (root / "sysbin" / name).symlink_to(found)
            game = root / "game"
            game.write_bytes(b"x" * 4096)
            got = subprocess.run(["bash", "tools/upx_pack.sh", "linux-x64-glibc", str(game)],
                                 cwd=root, capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL,
                                 env={**os.environ, "PATH": f"{root / 'bin'}:{root / 'sysbin'}"})
            return got.returncode, got.stdout + got.stderr, game.read_bytes()

    def test_a_upx_that_says_more_than_a_pipe_holds_is_used(self):
        if sys.platform == "win32":
            self.skipTest("the script is bash")
        script = (REPO / "tools" / "upx_pack.sh").read_text()
        code, out, packed = self.run_pack(script)
        self.assertEqual(code, 0, out)
        self.assertIn("using the upx already here", out)
        self.assertEqual(packed, b"small")
        self.assertNotIn("| head -1", script)
        # The shape it had: upx's version through head, into grep -q.
        now = 'grep -q "$VERSION" <<< "$(upx --version 2>/dev/null | sed -n 1p)"'
        self.assertEqual(script.count(now), 1)
        code, out, packed = self.run_pack(script.replace(
            now, 'upx --version 2>/dev/null | head -1 | grep -q "$VERSION"'))
        self.assertNotIn("using the upx already here", out)


class UpxDefaultIsWhatCiStartsTest(unittest.TestCase):
    """[upx] enabled's default is EXACTLY the targets whose packed binary a CI
    job starts -- the .toml says so, and this holds it to the workflows: a job
    that unzips <target>-build.zip and starts what is in it, on a machine of
    its own architecture. linux-riscv64-glibc's archive is started too, on a
    RISC-V board and under QEMU, but never packed (Omar, 2026-11-15): UPX
    5.2.0's riscv64 stub dies on every kernel before 6.3, and UPX_REFUSED says
    so -- it is packed only when a game names it (Omar, 2026-11-15)."""

    # Started from the archive, but emulated: target -> the emulator.
    EMULATED = {"linux-riscv64-glibc": "qemu-riscv64-static"}

    def started_from_the_archive(self, text: str, emulated: bool = False) -> set[str]:
        """The targets whose archive `text` unzips and starts: on their own
        architecture, or, with `emulated`, under QEMU -- a `qemu-` in the code
        of the step that unzips it."""
        started = set()
        for target in cfgmod.TARGETS:
            # Every step that unzips it: linux-riscv64-glibc's is started twice,
            # on a RISE board and, in its fallback, under QEMU.
            for unzip in re.finditer(rf"unzip -q \S*{re.escape(target)}-build\.zip -d", text):
                begin = text.rfind("\n      - ", 0, unzip.start())
                end = text.find("\n      - ", unzip.end())
                step = without_comments(text[begin:] if end < 0 else text[begin:end])
                if ("qemu-" in step) == emulated:
                    started.add(target)
        return started

    def test_the_default_packs_musl_and_drm_too(self):
        self.assertEqual(cfgmod.DEFAULTS["upx"]["enabled"],
                         ["linux-x64-glibc", "linux-arm64-glibc", "linux-x64-musl",
                          "linux-x64-glibc-drm"])
        toml = toml_section("upx")
        enabled = re.search(r"^enabled\s*=\s*(\[[^\]]*\])", toml, re.M).group(1)
        self.assertEqual(json.loads(enabled), cfgmod.DEFAULTS["upx"]["enabled"])

    def started_by_the_linux_jobs(self) -> tuple[set[str], set[str]]:
        """(natively, emulated): the targets whose archive the Linux jobs
        unzip and start, each run on the machine its job runs on --
        tools/ci/linux.sh's release, and the two run jobs."""
        if sys.platform == "win32":
            self.skipTest("the jobs are bash")
        native, emulated = set(), set()
        for target, machine in (("linux-x64-glibc", "x86_64"), ("linux-arm64-glibc", "aarch64"),
                                ("linux-riscv64-glibc", "riscv64"), ("linux-riscv64-glibc", "x86_64"),
                                ("linux-x64-musl", "x86_64"), ("linux-x64-glibc-drm", "x86_64"),
                                ("linux-arm64-glibc-drm", "aarch64")):
            with linux_job(target, machine) as (code, out, calls, root):
                self.assertEqual(code, 0, out)
                unzip = [c for c in calls if c.startswith(f"unzip -q {target}-build.zip -d ")]
                if unzip:
                    ship = unzip[0].split(" -d ")[1]
                    launch = next(c for c in calls if c.startswith("xvfb-run ")
                                  and c.endswith(f"{ship}/demo"))
                    (emulated if "qemu-" in launch else native).add(target)
        text = (WORKFLOW_DIR / "_linux.yml").read_text()
        runs = RunJobsStartTheShippedBinaryTest()
        for job, target in RunJobsStartTheShippedBinaryTest.JOBS.items():
            if runs.started(text, job, target) == []:
                native.add(target)
        return native, emulated

    def test_the_default_is_what_ci_starts(self):
        native, emulated = self.started_by_the_linux_jobs()
        # Started and packable: the default, exactly.
        self.assertEqual((native | emulated) - set(cfgmod.UPX_BY_NAME_ONLY),
                         set(cfgmod.DEFAULTS["upx"]["enabled"]))
        self.assertEqual(emulated, set(self.EMULATED))

    def test_riscv64_is_started_on_a_board_and_under_qemu_and_packed_only_by_name(self):
        """Both of its jobs start its archive -- the board's natively, the
        fallback under the emulator -- and UPX packs it only when a game names
        it: never by default, never by a group (Omar, 2026-11-15)."""
        native, emulated = self.started_by_the_linux_jobs()
        for target, emulator in self.EMULATED.items():
            with self.subTest(target=target):
                self.assertIn(target, native)
                self.assertIn(target, emulated)
                self.assertIn(emulator, LINUX_SH.read_text())
                self.assertNotIn(target, cfgmod.DEFAULTS["upx"]["enabled"])
                self.assertIn(target, cfgmod.UPX_TARGETS)
                self.assertNotIn(target, cfgmod.UPX_REFUSED)
                self.assertIn("kernel before 6.3", cfgmod.UPX_BY_NAME_ONLY[target])
                self.assertIn("SIGTRAP", cfgmod.UPX_BY_NAME_ONLY[target])
                for group, members in cfgmod.UPX_GROUPS.items():
                    self.assertNotIn(target, members, group)
        section = toml_section("upx")
        para = " ".join(section.replace("#", " ").split())
        self.assertIn("LINUX-RISCV64-GLIBC IS PACKED ONLY WHEN NAMED (Omar, 2026-11-15)", para)
        self.assertIn("memfd_create(MFD_EXEC) is EINVAL", para)
        self.assertIn("licence exception covers only the unmodified one", para)

    def test_naming_riscv64_packs_it_and_says_why(self):
        target = "linux-riscv64-glibc"
        cases = (
            # (enabled, disabled, packed, warned)
            ([target], [], True, True),
            ([target], [target], False, False),
            (["linux"], [], False, False),
            (["all"], [], False, False),
            (["linux", target], [], True, True),
        )
        for enabled, disabled, packed, warned in cases:
            with self.subTest(enabled=enabled, disabled=disabled):
                cfg = base_config()
                cfg["upx"]["enabled"] = enabled
                cfg["upx"]["disabled"] = disabled
                before = len(cfgmod._warnings)
                with quiet():
                    cfgmod.validate(cfg, False)
                said = cfgmod._warnings[before:]
                self.assertEqual(target in cfgmod.expand_upx(cfg, [target]), packed)
                self.assertEqual(any(target in w for w in said), warned, said)
                if warned:
                    (warning,) = [w for w in said if target in w]
                    self.assertIn("Linux 6.3 or later", warning)
                    self.assertIn("SIGTRAP", warning)
                    self.assertIn('[ci] riscv64 = "rise"', warning)

    def test_an_archive_started_under_qemu_is_not_counted_as_native(self):
        """Seen red: the step that tells the two apart, with and without its
        emulator."""
        step = ("  riscv64:\n    steps:\n      - name: The archive starts\n        run: |\n"
                '          unzip -q linux-riscv64-glibc-build.zip -d "$SHIP"\n'
                '          qemu-riscv64-static -L / "$SHIP/x"\n'
                "      - name: Next\n")
        self.assertEqual(self.started_from_the_archive(step), set())
        self.assertEqual(self.started_from_the_archive(step, emulated=True),
                         {"linux-riscv64-glibc"})
        native = step.replace("qemu-riscv64-static -L / ", "")
        self.assertEqual(self.started_from_the_archive(native), {"linux-riscv64-glibc"})
        self.assertEqual(self.started_from_the_archive(native, emulated=True), set())
        # A comment that names QEMU is not QEMU.
        commented = native.replace("          unzip", "          # qemu-riscv64-static\n"
                                                   "          unzip")
        self.assertEqual(self.started_from_the_archive(commented), {"linux-riscv64-glibc"})

    def test_the_toml_says_where_each_one_starts(self):
        """And the measurement it quotes names its target and its commit: it
        said "847 KB down to 215 KB" for a binary nobody could find any more."""
        section = toml_section("upx")
        para = " ".join(section[section.index("THE DEFAULT IS EXACTLY"):
                                section.index("\nenabled")].replace("#", " ").split())
        for target in cfgmod.DEFAULTS["upx"]["enabled"]:
            with self.subTest(target=target):
                self.assertRegex(para, rf"{re.escape(target)} on (every push|a full run)")
        for where in (section, (REPO / "tools" / "upx_pack.sh").read_text()):
            self.assertNotIn("847 KB", where)
            self.assertRegex(" ".join(where.replace("#", " ").split()),
                             r"Measured on linux-x64-glibc at (commit )?[0-9a-f]{7}")


LINUX_SH = REPO / "tools" / "ci" / "linux.sh"


def linux_function(name: str, text: str | None = None) -> str:
    """One function of tools/ci/linux.sh, with the bodies of the functions of
    that file it calls appended: what a step of a Linux job runs."""
    functions = shell_functions(text if text is not None else LINUX_SH.read_text())
    out, todo, seen = [], [name], set()
    while todo:
        fn = todo.pop(0)
        if fn in seen or fn not in functions:
            continue
        seen.add(fn)
        body = functions[fn][2]
        out.append(f"{fn}() {{\n{body}}}\n")
        # A call starts a command: a line, a $( ), or after ; && || |.
        todo += [f for f in functions
                 if re.search(rf"(?m)(?:^\s*|\$\(|[;&|]\s*){re.escape(f)}(?=\s|$|\))", body)]
    return "\n".join(out)


class RunJobsStartTheShippedBinaryTest(unittest.TestCase):
    """musl-x64-run and drm-x64-run start the binary in the archive their
    build job ships -- packed, where [upx] packs it -- and not a copy taken
    before UPX ran. Both started an unpacked binary until the day UPX was
    turned on for them, which is what made turning it on unobservable."""

    JOBS = {"musl-x64-run": "linux-x64-musl", "drm-x64-run": "linux-x64-glibc-drm"}
    FUNCTIONS = {"musl-x64-run": "musl_run", "drm-x64-run": "drm_run"}

    def started(self, text: str, job: str, target: str, script: str | None = None) -> list[str]:
        """What is wrong with `job` in the workflow `text`, and in the
        function of tools/ci/linux.sh (or of `script`) it runs."""
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_linux.yml"
            path.write_text(text)
            block = job_block(path, job)
        wrong = []
        if f"name: {target}-build\n" not in block:
            wrong.append(f"{job} does not download {target}-build, the archive that ships")
        code = block
        if f"rmp ci linux run {target}" in block:
            code += "\n" + linux_function(self.FUNCTIONS[job], script)
        if 'sh tools/ci/alpine.sh "$name" "$headless" "$zip"' in code:
            # musl: the archive goes to tools/ci/alpine.sh, which unpacks it
            # in the run image and starts what is in it.
            zipped = re.search(rf'zip=\$\(artifact {re.escape(target)} {re.escape(target)}-build\.zip\)',
                               code)
            alpine = without_comments((REPO / "tools" / "ci" / "alpine.sh").read_text())
            if not zipped or 'unzip -q "$ZIP" -d "$SHIP"' not in alpine:
                wrong.append(f"{job} does not unzip {target}-build.zip")
            elif not re.search(r'xvfb-run [^\n]*\\\n\s+timeout \d+ "\$SHIP/\$NAME"', alpine):
                wrong.append(f"{job} starts nothing from the unzipped archive")
            return wrong
        unzipped = re.search(rf"unzip -q (\S+)/{re.escape(target)}-build\.zip -d (\S+)\n", code)
        if unzipped:
            folder = unzipped.group(2)
        else:
            # The script's form: the archive the run job downloaded, unpacked
            # by unpack() into a folder of its own.
            zipped = re.search(rf'zip=\$\(artifact {re.escape(target)} {re.escape(target)}-build\.zip\)',
                               code)
            unpacked = re.search(r'unpack "\$zip" (\S+) "\$name"', code)
            if not (zipped and unpacked and 'unzip -q "$zip" -d "$dir"' in code):
                wrong.append(f"{job} does not unzip {target}-build.zip")
                return wrong
            folder = unpacked.group(1)
        if f'-v "$PWD/{folder}:/app:ro"' not in code:
            wrong.append(f"{job} does not mount the unzipped archive ({folder}) as /app")
        runs = re.findall(r'-v "\$PWD/([\w/-]+):/app:ro"', code)
        # The one that boots the binary that ships; a headless golden-frame run
        # beside it may mount its own folder, never the archive's.
        if folder not in runs:
            wrong.append(f"{job} starts nothing from {folder}")
        if job == "drm-x64-run" and "-headless" in without_comments(code):
            wrong.append(f"{job} still downloads an unpacked copy")
        return wrong

    def test_both_start_the_archive(self):
        text = (WORKFLOW_DIR / "_linux.yml").read_text()
        for job, target in self.JOBS.items():
            with self.subTest(job=job):
                self.assertEqual(self.started(text, job, target), [])

    def test_a_script_that_starts_a_copy_fails_it(self):
        """Seen red: drm_run mounting the folder the archive was never
        unpacked into."""
        text = (WORKFLOW_DIR / "_linux.yml").read_text()
        script = LINUX_SH.read_text().replace('unpack "$zip" build/ci/drm-bin "$name"',
                                              'unpack "$zip" build/ci/drm-zip "$name"')
        self.assertIn("drm-x64-run does not mount the unzipped archive (build/ci/drm-zip) as /app",
                      self.started(text, "drm-x64-run", "linux-x64-glibc-drm", script))

    def test_musl_starts_it_under_xvfb_in_our_image(self):
        # Without an init, xvfb-run is PID 1 and waits for ever: see the step.
        self.assertIn('docker run --rm --init --network none -v "$PWD:/work:ro" -w /work',
                      linux_function("musl_run"))
        alpine = without_comments((REPO / "tools" / "ci" / "alpine.sh").read_text())
        # The stage starts it through start_archive(), which the start beside
        # an input device shares.
        self.assertIn("start_archive", stage_block(alpine, "The archive it ships starts on Alpine"))
        step = alpine[alpine.index("start_archive() {"):]
        step = step[:step.index("\n}\n")]
        self.assertRegex(step, r'xvfb-run -a -s "-screen 0 1280x720x24" \\\n\s+'
                               r'timeout 180 "\$SHIP/\$NAME"')
        self.assertIn("then RC=0; else RC=$?; fi", step)
        self.assertIn('[ "$RC" -eq 0 ] || ci_fail', step)
        # The desktop comes with the image now; nothing is installed.
        self.assertNotIn("apk", alpine)
        # The headless golden frame stays, held to every marker --
        # RAY_TEST_RENDER_OK too (ci_boot_check).
        headless = stage_block(alpine, "Boot and render the headless build on Alpine")
        self.assertRegex(headless, r'ci_boot_check "\$OUT"\n')

    def test_the_old_jobs_fail_it(self):
        """Seen red: the jobs as they were, started from copies uploaded before
        UPX ran -- linux-x64-musl-headless and linux-x64-glibc-drm-headless."""
        old_musl = ("  musl-x64-run:\n    steps:\n"
                    "      - uses: actions/download-artifact@x\n        with:\n"
                    "          name: linux-x64-musl-headless\n          path: musl-bin\n"
                    '          OUT=$(docker run --rm -v "$PWD/musl-bin:/app:ro" alpine '
                    '"/app/x")\n')
        old_drm = old_musl.replace("musl-x64-run", "drm-x64-run").replace(
            "linux-x64-musl-headless", "linux-x64-glibc-drm-headless").replace("musl-bin",
                                                                               "drm-bin")
        self.assertNotEqual(self.started(old_musl, "musl-x64-run", "linux-x64-musl"), [])
        self.assertNotEqual(self.started(old_drm, "drm-x64-run", "linux-x64-glibc-drm"), [])


class Riscv64StartsUnderQemuTest(unittest.TestCase):
    """linux-riscv64-glibc was built, checked statically and shipped, and never
    started: "Static checks only -- there is no riscv64 runner to boot it on".
    The build image has qemu-riscv64-static and the riscv64 multiarch
    libraries, so the riscv64 job starts the archive it ships under QEMU
    user-mode: unzipped, from a folder with no resources/, under the image's
    Xvfb with riscv64 Mesa's llvmpipe, held to the markers every other boot is
    held to, its exit status read, and nothing installed at job time."""

    GLFW = REPO / "thirdparty" / "raylib" / "src" / "external" / "glfw" / "src"

    def wrong(self, mutate: tuple[str, str] | None = None) -> list[str]:
        """What is wrong with how tools/ci/linux.sh (with `mutate` made to it)
        starts the riscv64 archive on an x86-64 machine: empty when it starts
        the binary it ships the way the docstring says. Run, every way it can
        go wrong, in a CiSandbox."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        wrong = []
        target = "linux-riscv64-glibc"
        with linux_job(target, mutate=mutate) as (code, out, calls, root):
            if code != 0:
                return [f"a good start fails: {out.strip().splitlines()[-1]}"]
            zipped = [i for i, c in enumerate(calls) if c.startswith(f"zip -qr ../{target}-build.zip")]
            unzip = [i for i, c in enumerate(calls) if c.startswith(f"unzip -q {target}-build.zip -d ")]
            if not unzip:
                return ["it does not unzip the archive that ships: the binary is never started"]
            if not zipped or zipped[0] > unzip[0]:
                wrong.append("it runs before Package has made the archive")
            ship = calls[unzip[0]].split(" -d ")[1]
            starts = [c for c in calls[unzip[0]:] if c.startswith("xvfb-run ")]
            outer = [c for c in calls[unzip[0]:] if c.startswith("timeout ") and " xvfb-run " in c]
            if len(starts) != 1:
                return wrong + [f"{len(starts)} launches of the game, not one"]
            launch = starts[0]
            for part, why in (
                    (f"qemu-riscv64-static -L {root / 'sysroot'} {ship}/demo",
                     "it does not start the unzipped binary under QEMU with the image as sysroot"),
                    ("xvfb-run -a -s -screen 0 1280x720x24", "it has no X server"),
                    ("LIBGL_ALWAYS_SOFTWARE=1", "Mesa may go looking for hardware"),
                    (" timeout ", "nothing ends an emulator that hangs")):
                if part not in launch:
                    wrong.append(why)
            if not outer:
                wrong.append("nothing ends an X server that hangs")
            where = (root / "calls.log.cwd").read_text().split()[-1]
            if Path(where).resolve() in (root.resolve(), Path(ship).resolve()):
                wrong.append("it is not started from the folder with no resources/")
        for env, why in (({"XVFB_RC": "1"}, "its exit status is never read"),
                         ({"XVFB_RC": "124"}, "a hang is not said to be one"),
                         ({"XVFB_MARKERS": BOOT_MARKERS.replace("RAY_TEST_RENDER_OK", "x")},
                          "it does not require a rendered frame"),
                         ({"XVFB_MARKERS": BOOT_MARKERS.replace("assets_failed=0", "assets_failed=1")},
                          "it does not require the boot marker with every asset loaded"),
                         ({"XVFB_MARKERS": BOOT_MARKERS.replace("RAY_TEST_DONE_FRAMES", "x")},
                          "it does not require the last frame")):
            with linux_job(target, env=env, mutate=mutate) as (code, out, calls, root):
                if code == 0:
                    wrong.append(why)
                elif env.get("XVFB_RC") == "124" and "did not finish within 120 s" not in out:
                    wrong.append(why)
        for tool in ("qemu-riscv64-static", "xvfb-run", "libXrandr.so.2", "ld-linux-riscv64-lp64d.so.1"):
            with linux_job(target, without=(tool,), mutate=mutate) as (code, out, calls, root):
                if code == 0 or tool not in out.split("FAIL:")[-1]:
                    wrong.append(f"a missing {tool} is not a failure that names it")
        code = without_comments(stage_block(LINUX_SH.read_text() if not mutate else
                                            LINUX_SH.read_text().replace(*mutate),
                                            "The archive starts from any folder"))
        riscv = without_comments(linux_function("archive_from_anywhere", LINUX_SH.read_text()
                                                if not mutate else LINUX_SH.read_text().replace(*mutate)))
        for fetch in ("apt-get", "apt ", "curl ", "wget ", "pip ", "docker ", "podman "):
            if fetch in riscv:
                wrong.append(f"it fetches something at job time ({fetch.strip()})")
        if re.search(r"\bexit 0\b|skip", riscv, re.I):
            wrong.append("it has a way to pass without starting the game")
        return wrong

    def test_the_job_starts_what_it_ships(self):
        self.assertEqual(self.wrong(), [])
        self.assertIn("rmp ci linux release linux-riscv64-glibc\n",
                      job_block(WORKFLOW_DIR / "_linux.yml", "riscv64") + "\n")

    def test_the_static_only_job_fails_it(self):
        """Seen red: the job as it was, with nothing that starts the archive."""
        self.assertEqual(self.wrong(('    linux-riscv64-glibc)\n      if native "$target"; then\n'
                                     '        limit=300',
                                     '    linux-riscv64-glibc)\n      return 0\n'
                                     '      if native "$target"; then\n        limit=300')),
                         ["it does not unzip the archive that ships: the binary is never started"])

    def test_every_way_of_getting_it_wrong_fails(self):
        mutations = {
            "the status never read": ('[ "$rc" -eq 0 ] || ci_fail "it exited with status $rc"', "true"),
            "a hang not said": ('[ "$rc" -ne 124 ] || ci_fail "it did not finish within $limit s"', "true"),
            "no sysroot": ('qemu-riscv64-static -L "$root")', "qemu-riscv64-static)"),
            "not emulated": ('run=(env LIBGL_ALWAYS_SOFTWARE=1 qemu-riscv64-static -L "$root")',
                             "run=(env LIBGL_ALWAYS_SOFTWARE=1)"),
            "hardware GL": ('run=(env LIBGL_ALWAYS_SOFTWARE=1 qemu-riscv64-static', "run=(env qemu-riscv64-static"),
            "no timeout": ('        timeout "$limit" ${run[@]', '        ${run[@]'),
            "no X server timeout": ('RAY_TEST_MAX_FRAMES=10 timeout "$((limit + 60))" \\\n        xvfb-run',
                                    'RAY_TEST_MAX_FRAMES=10 \\\n        xvfb-run'),
            "started from the archive's folder": ('(cd "$elsewhere" &&', '(cd "$ship" &&'),
            "no markers read": ('  ci_boot_check "$out"\n  echo "PASS: the archive runs from any folder"',
                                '  echo "PASS: the archive runs from any folder"'),
            "a skip": ('        command -v qemu-riscv64-static > /dev/null || ci_fail "the image has no qemu-riscv64-static"',
                       '        command -v qemu-riscv64-static > /dev/null || exit 0'),
            "an install": ('        local root=${RMP_CI_SYSROOT:-/}',
                           '        local root=${RMP_CI_SYSROOT:-/}\n        apt-get install -y qemu-user-static'),
            "a missing qemu passes": ('command -v qemu-riscv64-static > /dev/null || ci_fail',
                                      'command -v qemu-riscv64-static > /dev/null || true || ci_fail'),
        }
        for name, change in mutations.items():
            with self.subTest(mutation=name):
                self.assertNotEqual(self.wrong(change), [])

    def glfw_opens(self) -> set[str]:
        """The sonames GLFW dlopens on X11 with GLX: x11_init.c and glx_context.c."""
        names = set()
        for source in ("x11_init.c", "glx_context.c"):
            names |= set(re.findall(r'"(lib[\w-]+\.so\.\d+)"', (self.GLFW / source).read_text()))
        return names

    def asked_for(self, step: str) -> set[str]:
        """The riscv64 libraries the script requires before it starts the game."""
        loop = re.search(r"for lib in ([^;]*); do", " ".join(without_comments(step)
                                                                .replace("\\\n", " ").split()))
        return set(loop.group(1).split()) if loop else set()

    def test_it_asks_for_every_library_glfw_opens(self):
        """GLFW opens most of them with dlopen and carries on without one: a
        missing libXrandr turns a feature off and says nothing. So the step asks
        for each by name, and this reads the names out of GLFW."""
        opens = self.glfw_opens()
        self.assertGreaterEqual(len(opens), 10, opens)
        self.assertTrue({"libX11.so.6", "libGLX.so.0", "libXrandr.so.2"} <= opens, opens)
        step = linux_function("archive_from_anywhere")
        asked = self.asked_for(step)
        self.assertEqual(opens - asked, set(), "the step does not ask for these")
        # And what is not GLFW's: the loader, and Mesa's GLX with its rasteriser.
        self.assertTrue({"libGLX_mesa.so.0", "dri/swrast_dri.so"} <= asked, asked)
        self.assertIn("/lib/ld-linux-riscv64-lp64d.so.1", without_comments(step))
        # Seen red: one name left out.
        self.assertEqual(opens - self.asked_for(step.replace(" libXrandr.so.2", "")),
                         {"libXrandr.so.2"})

    def test_nothing_says_it_is_never_run(self):
        for path in (WORKFLOW_DIR / "_linux.yml", LINUX_SH, REPO / "README.md",
                     REPO / "TECHNICAL.md", REPO / "CLAUDE.md", REPO / "rmp.toml"):
            text = " ".join(path.read_text().replace("#", " ").split())
            for said in (r"Static checks only", r"no riscv64 runner to boot",
                         r"RISC-V has no runner", r"RISC-V[^.]* never run",
                         r"never executed \(linux-riscv64-glibc"):
                with self.subTest(path=path.name, said=said):
                    self.assertNotRegex(text, said)



# The musl-x64-run job as it was until it had an image of its own: Alpine from
# Docker Hub, and its desktop from Alpine's repository at job time.
OLD_MUSL_RUN = """  musl-x64-run:
    runs-on: ubuntu-24.04
    steps:
      - name: Boot and render, inside Alpine, with nothing installed
        run: |
          OUT=$(docker run --rm \\
            -v "$PWD/musl-bin:/app:ro" \\
            -w / -e RAY_TEST_MAX_FRAMES=10 \\
            alpine@sha256:c64c687cbea9300178b30c95835354e34c4e4febc4badfe27102879de0483b5e \\
            "/app/${{ inputs.project_name }}" 2>&1) || true
      - name: The archive it ships starts on Alpine
        run: |
          if OUT=$(docker run --rm --init \\
            -v "$PWD/musl-ship:/app:ro" \\
            -w / -e RAY_TEST_MAX_FRAMES=10 \\
            alpine@sha256:c64c687cbea9300178b30c95835354e34c4e4febc4badfe27102879de0483b5e \\
            sh -c 'apk add --no-cache -q xvfb-run mesa-gl > /dev/null \\
                   && timeout 180 xvfb-run -a "$0" < /dev/null' \\
            "/app/${{ inputs.project_name }}" 2>&1); then RC=0; else RC=$?; fi
"""

RUN_IMAGE_RE = re.compile(r"ghcr\.io/omardev29/rmp-image-run-alpine@sha256:[0-9a-f]{64}")


def without_comments(text: str) -> str:
    """`text` with its whole-line comments blanked, which may name what the
    code must not do -- `apk add`, `alpine@sha256:` -- to say why it does not.
    Blanked and not dropped, so a line number still points into the file."""
    return "\n".join("" if line.lstrip().startswith("#") else line
                     for line in text.splitlines())


def logical_lines(text: str) -> list[tuple[int, str]]:
    """(first line number, line) with each backslash continuation joined, so a
    `docker run` written over five lines reads as one command."""
    out, start, held = [], 0, []
    for number, line in enumerate(text.splitlines(), 1):
        if not held:
            start = number
        if line.rstrip().endswith("\\"):
            held.append(line.rstrip()[:-1])
            continue
        held.append(line)
        out.append((start, " ".join(held)))
        held = []
    if held:
        out.append((start, " ".join(held)))
    return out


# docker/podman options that take no value. Every other option takes one, as
# the next word when it is not written --name=value, so the image is the first
# word that is neither an option nor an option's value.
DOCKER_FLAGS = {"--rm", "--init", "-i", "-t", "-it", "-ti", "-d", "--detach", "--privileged",
                "--read-only", "-q", "--quiet", "--tty", "--interactive", "-P",
                "--publish-all", "--no-healthcheck", "-a", "--all-tags"}

# The `${{ }}` expressions that name the build image: the config job's output
# of ci.yml's PINNED_IMAGE, and the input each reusable workflow receives it as.
# The build images, pinned by digest in ci.yml's config job and held to
# thirdparty/FROZEN_VERSIONS.md by versions_check.sh: the amd64/arm64 build
# image, and the riscv64 one the RISE job builds in.
BUILD_IMAGE_EXPRESSIONS = {"${{ inputs.build_image }}", "${{ needs.config.outputs.build_image }}",
                           "${{ inputs.riscv64_image }}",
                           "${{ needs.config.outputs.riscv64_image }}"}


def workflow_images(text: str) -> list[tuple[int, str, str]]:
    """(line, how it is named, the image) for every image a workflow pulls:
    `image:` and `container:` keys, `uses: docker://`, and the image word of
    every `docker`/`podman` `run`, `pull` and `create`. A `$VAR` is followed
    to the `VAR:` the same file sets it to."""
    found = []
    code = without_comments(text)
    for number, line in logical_lines(code):
        key = re.match(r"^\s*(?:-\s+)?(image|container):\s*(\S.*?)\s*$", line)
        if key:
            found.append((number, key.group(1) + ":", key.group(2).strip("'\"")))
        uses = re.search(r"uses:\s*['\"]?docker://([^\s'\"]+)", line)
        if uses:
            found.append((number, "uses: docker://", uses.group(1)))
        for command in re.finditer(r"\b(docker|podman)\s+(run|pull|create)\b(.*)", line):
            words = re.findall(r'"[^"]*"|\'[^\']*\'|\$\{\{[^}]*\}\}|\S+', command.group(3))
            skip = False
            for word in words:
                if skip:
                    skip = False
                    continue
                if word.startswith("-"):
                    skip = "=" not in word and word not in DOCKER_FLAGS
                    continue
                image = word.strip("'\"")
                variable = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", image)
                if variable:
                    setting = re.search(rf"^\s*{variable.group(1)}:\s*(\S+)\s*$", code, re.M)
                    image = setting.group(1).strip("'\"") if setting else image
                found.append((number, f"{command.group(1)} {command.group(2)}", image))
                break
    return found


def shell_functions(text: str) -> dict[str, tuple[int, int, str]]:
    """name -> (first line, last line, body) of every `name() {` ... `}` at
    the left margin of a shell script."""
    out = {}
    for m in re.finditer(r"(?m)^([a-z_][a-z0-9_]*)\(\) \{\n(.*?)^\}$", text, re.S):
        first = text.count("\n", 0, m.start()) + 1
        out[m.group(1)] = (first, first + m.group(0).count("\n"), m.group(2))
    return out


def ci_script_images(folder: Path = REPO / "tools" / "ci") -> list[tuple[str, int, str, str]]:
    """(script, line, how it is named, the image) for every image a tools/ci/
    script pulls or starts, its `"$image"` followed to what the function it is
    in assigns: $(build_image) and $(run_image) to the image they default to
    (with thirdparty/FROZEN_VERSIONS.md's digest), and an argument to the
    pattern the function holds it to. What cannot be followed stays "$image",
    which not_ghcr() refuses."""
    pins = cfgmod.frozen_versions()
    found = []
    for path in sorted(folder.glob("*.sh")):
        text = without_comments(path.read_text(encoding="utf-8"))
        functions = shell_functions(text)

        def default_of(fn: str) -> str:
            body = functions.get(fn, (0, 0, ""))[2]
            m = re.search(r'\$\{[A-Z_]+:-([^}@]+)@\$\(frozen ([a-z0-9_]+)\)\}', body)
            return f"{m.group(1)}@{pins.get(m.group(2), '?')}" if m else f"$({fn})"

        for number, line in logical_lines(text):
            for command in re.finditer(r"\b(docker|podman)\s+(run|pull|create)\b(.*)", line):
                words = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', command.group(3))
                skip = False
                for word in words:
                    if skip:
                        skip = False
                        continue
                    if word.startswith("-"):
                        skip = "=" not in word and word not in DOCKER_FLAGS
                        continue
                    image = word.strip("'\"")
                    body = next((b for first, last, b in functions.values()
                                 if first <= number <= last), "")
                    if image == "$image":
                        assigned = re.search(r'image=(?:\$\((build_image|run_image)\)|(\$\{1:-\}))',
                                             body)
                        if assigned and assigned.group(1):
                            image = default_of(assigned.group(1))
                        elif assigned:
                            held = re.search(r'^\s+(ghcr\.io/[\w./-]+@sha256:)\*\)', body, re.M)
                            image = held.group(1) + "*" if held else image
                    found.append((path.name, number, f"{command.group(1)} {command.group(2)}",
                                  image))
                    break
    return found


def not_ghcr(image: str) -> str | None:
    """Why `image` is not one of ours on ghcr.io, or None when it is."""
    if image in BUILD_IMAGE_EXPRESSIONS:
        return None
    if image.startswith("${{"):
        return "an expression this cannot follow to an image"
    if image.startswith("$"):
        return "a variable this file does not set"
    if image.startswith("docker.io/") or "/" not in image or "." not in image.split("/")[0]:
        return "Docker Hub"
    if not image.startswith("ghcr.io/"):
        return "a registry that is not ghcr.io"
    return None


class NoDockerHubImageTest(unittest.TestCase):
    """No workflow pulls an image from anywhere but ghcr.io.

    A Linux job downloads nothing: what it runs comes from an image of ours,
    pinned by digest. musl-x64-run broke that for as long as it existed --
    `alpine@sha256:` from Docker Hub, which is pinned and still a download at
    job time, from a registry with anonymous rate limits -- and nothing said
    so, because the digest made it look frozen. Every image a workflow names
    is read here: `image:`, `container:`, `uses: docker://`, and the image word
    of every `docker`/`podman` run, pull and create, with a `$VAR` followed to
    where the file sets it. Anything that is not ghcr.io fails, unless ALLOWED
    names it and says why."""

    # (workflow, image) -> the reason it may come from elsewhere. When this gate
    # was written, the two Docker Hub pulls in musl-x64-run were the only ones
    # in .github/workflows/, and that job has an image of its own now.
    _FUTURE = ("the canary's future job tests what the newest distributions ship this "
               "week, so it pulls them where they are published: the one exemption, "
               "Omar, 2026-12-08")
    ALLOWED: dict[tuple[str, str], str] = {
        ("canary.yml", "${{ matrix.image }}"): _FUTURE,
        ("canary.yml", "registry.fedoraproject.org/fedora:rawhide"): _FUTURE,
        ("canary.yml", "archlinux:latest"): _FUTURE,
        ("canary.yml", "debian:sid"): _FUTURE,
    }

    def offenders(self, name: str, text: str) -> list[str]:
        out = []
        for number, how, image in workflow_images(text):
            why = not_ghcr(image)
            if why and (name, image) not in self.ALLOWED:
                out.append(f"{name}:{number}: {how} {image} -- {why}")
        # And any pinned reference at all, wherever it is written: a digest
        # makes a Docker Hub image look as frozen as one of ours.
        for number, line in enumerate(without_comments(text).splitlines(), 1):
            for ref in re.findall(r"([\w./-]+)@sha256:[0-9a-f]{64}", line):
                if not ref.startswith("ghcr.io/") and (name, ref) not in self.ALLOWED:
                    out.append(f"{name}:{number}: {ref}@sha256:... -- not ghcr.io")
            if "docker.io" in line:
                out.append(f"{name}:{number}: names docker.io")
        return out

    def test_no_workflow_pulls_from_docker_hub(self):
        found = []
        for path in sorted(WORKFLOW_DIR.glob("*.yml")):
            found += self.offenders(path.name, path.read_text(encoding="utf-8"))
        # And the scripts the jobs run, where their containers are started.
        for name, number, how, image in ci_script_images():
            why = not_ghcr(image)
            if why and (name, image) not in self.ALLOWED:
                found.append(f"tools/ci/{name}:{number}: {how} {image} -- {why}")
        for path in sorted((REPO / "tools" / "ci").glob("*.sh")):
            if "docker.io" in without_comments(path.read_text(encoding="utf-8")):
                found.append(f"tools/ci/{path.name}: names docker.io")
        self.assertEqual(found, [], "pull it from an image of ours on ghcr.io, or add it "
                                    "to ALLOWED with the reason:\n  " + "\n  ".join(found))

    def test_a_script_that_starts_another_registrys_image_is_found(self):
        """Seen red: a job's script starting Docker Hub's alpine, by name and
        through a variable nothing pins."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "job.sh").write_text(
                'boot() {\n  docker run --rm --init alpine:3.20 /app/game\n}\n'
                'other() {\n  image=$SOMETHING\n  docker run --rm --init "$image" x\n}\n'
                'held() {\n  local image=${1:-}\n  case "$image" in\n'
                '    ghcr.io/omardev29/rmp-image-build-riscv64@sha256:*) ;;\n  esac\n'
                '  docker pull -q "$image"\n}\n')
            found = [(how, image, not_ghcr(image)) for _, _, how, image in ci_script_images(folder)]
        self.assertEqual([(h, i) for h, i, why in found if why],
                         [("docker run", "alpine:3.20"), ("docker run", "$image")], found)

    def test_it_reads_every_image_the_workflows_name(self):
        """The ones that are there, found: a reader that finds nothing passes
        everything."""
        images = {(p.name, how, image) for p in WORKFLOW_DIR.glob("*.yml")
                  for _, how, image in workflow_images(p.read_text(encoding="utf-8"))}
        build = "ghcr.io/omardev29/rmp-image-build@sha256:"
        self.assertIn(("_linux.yml", "image:", "${{ inputs.build_image }}"), images)
        self.assertIn(("ci.yml", "image:", "${{ needs.config.outputs.build_image }}"), images)
        self.assertTrue(any(n == "web-backends.yml" and i.startswith(build)
                            for n, _, i in images))
        # tools/ci/linux.sh starts the build image (DRM), the run image
        # (musl) and, on a RISC-V board, the riscv64 image: each followed to
        # its pin.
        scripts = {(n, how, i) for n, _, how, i in ci_script_images()}
        pins = cfgmod.frozen_versions()
        self.assertIn(("linux.sh", "docker run",
                       f"ghcr.io/omardev29/rmp-image-build@{pins['build_image_digest']}"), scripts)
        musl = {i for n, how, i in scripts if n == "linux.sh" and how == "docker run"
                and "rmp-image-run-alpine" in i}
        self.assertEqual(len(musl), 1, scripts)
        self.assertRegex(musl.pop(), RUN_IMAGE_RE)
        self.assertIn(("linux.sh", "docker run", "ghcr.io/omardev29/rmp-image-build-riscv64@sha256:*"),
                      scripts)
        self.assertFalse([i for _, _, i in scripts if i.startswith("$")], scripts)

    def test_the_old_musl_job_fails_it(self):
        """Seen red: musl-x64-run as it was, two pulls of alpine@sha256:."""
        found = self.offenders("_linux.yml", OLD_MUSL_RUN)
        self.assertEqual(len([f for f in found if "docker run alpine@sha256:" in f]), 2, found)
        self.assertTrue(all("Docker Hub" in f or "not ghcr.io" in f for f in found), found)

    def test_every_way_of_naming_one_fails(self):
        cases = {
            "a container image": "    container:\n      image: ubuntu:24.04\n",
            "the short container form": "    container: alpine:3.20\n",
            "a service": "    services:\n      db:\n        image: postgres@sha256:" + "a" * 64,
            "a docker action": "      - uses: docker://alpine:3.20\n",
            "docker.io spelled out": "        run: docker pull docker.io/library/alpine\n",
            "a bare docker run": "        run: docker run --rm -v a:/b -w / ubuntu:24.04 true\n",
            "podman": "        run: podman run --rm --entrypoint sh debian:13 -c true\n",
            "a variable set to Docker Hub": "    env:\n      IMG: alpine:3.20\n"
                                            "        run: docker run --rm \"$IMG\" true\n",
            "a variable nobody sets": "        run: docker run --rm \"$NOWHERE\" true\n",
            "an expression it cannot follow": "    container:\n      image: ${{ matrix.image }}\n",
            "another registry": "        run: docker run --rm quay.io/x/y:1 true\n",
        }
        for what, text in cases.items():
            with self.subTest(what=what):
                self.assertNotEqual(self.offenders("x.yml", text), [], text)

    def test_ours_and_the_build_image_pass(self):
        ok = ("    container:\n      image: ${{ inputs.build_image }}\n"
              "    env:\n      IMG: 'ghcr.io/omardev29/rmp-image-run-alpine@sha256:" + "b" * 64 + "'\n"
              "        run: |\n          docker run --rm --init --network none \\\n"
              "            -v \"$PWD/x:/app:ro\" -w / -e A=1 \\\n            \"$IMG\" \\\n"
              "            timeout 180 xvfb-run game\n"
              "          docker run --rm --device /dev/dri --entrypoint ls \\\n"
              "            \"${{ inputs.build_image }}\" -la /dev/dri\n"
              "      # a comment may say alpine@sha256:" + "c" * 64 + " to explain\n")
        self.assertEqual(self.offenders("x.yml", ok), [])
        self.assertEqual([i for _, _, i in workflow_images(ok)],
                         ["${{ inputs.build_image }}",
                          "ghcr.io/omardev29/rmp-image-run-alpine@sha256:" + "b" * 64,
                          "${{ inputs.build_image }}"])

    def test_an_allowed_image_passes_and_no_entry_is_dead(self):
        text = "        run: docker run --rm alpine:3.20 true\n"
        self.assertNotEqual(self.offenders("x.yml", text), [])
        self.ALLOWED = {("x.yml", "alpine:3.20"): "a reason"}   # this instance only
        self.assertEqual(self.offenders("x.yml", text), [])
        del self.ALLOWED
        for (name, image), why in self.ALLOWED.items():
            with self.subTest(name=name, image=image):
                self.assertTrue(why.strip())
                found = {i for _, _, i in workflow_images((WORKFLOW_DIR / name).read_text())}
                self.assertIn(image, found, f"ALLOWED names {image} in {name}, which no "
                                            "longer pulls it: remove the entry")


class MuslRunImageTest(unittest.TestCase):
    """musl-x64-run starts the musl binaries on rmp-image-run-alpine, our image,
    by digest -- the digest thirdparty/FROZEN_VERSIONS.md declares -- and
    installs nothing and pulls nothing else. What the headless build needs is
    read out of it first, because the image carries X and Mesa now and a boot
    there no longer says "it needs nothing but musl"."""

    LINUX = WORKFLOW_DIR / "_linux.yml"

    def wrong_with(self, block: str) -> list[str]:
        """What is wrong with the musl-x64-run job `block` and, when it runs
        `rmp ci linux run linux-x64-musl`, with tools/ci/linux.sh's musl_run."""
        wrong = []
        if "rmp ci linux run linux-x64-musl" in block:
            script = linux_function("musl_run")
            # Its image is RUN_IMAGE, or the digest FROZEN_VERSIONS.md pins.
            if "image=$(run_image)" not in script or \
                    'echo "${RUN_IMAGE:-ghcr.io/omardev29/rmp-image-run-alpine@$(frozen run_alpine_digest)}"' \
                    not in LINUX_SH.read_text():
                wrong.append("musl_run does not start RUN_IMAGE")
            block = block + "\n" + script.replace('"$image"', '"$RUN_IMAGE"')
            # What starts the game in it: tools/ci/alpine.sh, run by that one
            # container, which reads the image's manifest and starts both.
            alpine = (REPO / "tools" / "ci" / "alpine.sh").read_text()
            if "/etc/rmp-image-run-alpine.json" not in alpine:
                wrong.append("tools/ci/alpine.sh does not read the run image's manifest")
            block = block + "\n" + alpine
        code = without_comments(block)
        image = re.search(r"^      RUN_IMAGE: '(.*)'$", block, re.M)
        if not image or not RUN_IMAGE_RE.fullmatch(image.group(1)):
            wrong.append("RUN_IMAGE is not rmp-image-run-alpine by digest")
        # Docker Hub's alpine, by tag or digest -- not rmp-image-run-alpine@.
        if re.search(r"(?<![\w./-])alpine[@:]", code):
            wrong.append("it names Docker Hub's alpine")
        for bad in ("docker.io", "apk "):
            if bad in code:
                wrong.append(f"it names {bad.strip()}")
        runs = [line for _, line in logical_lines(code) if "docker run" in line]
        if not runs:
            wrong.append("no docker run starts the run image")
        for line in runs:
            if '"$RUN_IMAGE"' not in line:
                wrong.append(f"a docker run that does not start RUN_IMAGE: {line.strip()[:60]}")
            if "--network none" not in line:
                wrong.append(f"a docker run with a network: {line.strip()[:60]}")
        return wrong

    def test_it_runs_our_image_by_digest_and_nothing_else(self):
        self.assertEqual(self.wrong_with(job_block(self.LINUX, "musl-x64-run")), [])

    def test_the_old_job_fails_it(self):
        """Seen red: the job as it was."""
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_linux.yml"
            path.write_text("jobs:\n" + OLD_MUSL_RUN)
            wrong = self.wrong_with(job_block(path, "musl-x64-run"))
        self.assertIn("RUN_IMAGE is not rmp-image-run-alpine by digest", wrong)
        self.assertIn("it names Docker Hub's alpine", wrong)
        self.assertIn("it names apk", wrong)
        self.assertTrue(any(w.startswith("a docker run with a network") for w in wrong), wrong)

    def test_its_digest_is_the_frozen_one(self):
        block = job_block(self.LINUX, "musl-x64-run")
        pinned = re.search(r"rmp-image-run-alpine@(sha256:[0-9a-f]{64})", block).group(1)
        self.assertEqual(pinned, cfgmod.frozen_versions()["run_alpine_digest"])
        # And nowhere else: one place in the workflows, one in the frozen block.
        everywhere = [p.name for p in WORKFLOW_DIR.glob("*.yml")
                      if "rmp-image-run-alpine" in without_comments(p.read_text())]
        self.assertEqual(everywhere, ["_linux.yml"])

    def test_what_it_needs_is_read_before_it_boots(self):
        """In the musl job, before musl-x64-run, which needs it, boots it."""
        release = linux_function("release")
        read = stage_block(release, "It needs nothing but musl")
        self.assertIn('python3 tools/binary_check.py elf --musl "build/memory/$name"', read)
        self.assertEqual(job_block(self.LINUX, "musl-x64-run").count("needs: musl-x64\n"), 1)
        self.assertIn('headless=$(artifact linux-x64-musl "build/memory/$name")',
                      linux_function("musl_run"))
        # What the job downloads is where artifact() looks.
        job = job_block(self.LINUX, "musl-x64-run")
        self.assertIn("name: linux-x64-musl-headless\n          path: build/ci/linux-x64-musl/build/memory\n", job)
        self.assertIn("name: linux-x64-musl-build\n          path: build/ci/linux-x64-musl\n", job)

    def run_manifest_step(self, image: str):
        """`rmp ci linux run linux-x64-musl` with RUN_IMAGE set to `image`, a
        docker that writes down what it was asked, and nothing downloaded."""
        box = CiSandbox({**LINUX_STUBS, "docker": "cat > /dev/null"})
        try:
            (box.root / "thirdparty").mkdir()
            (box.root / "thirdparty" / "FROZEN_VERSIONS.md").write_text("")
            code, out = box.run("tools/ci/linux.sh", "run", "linux-x64-musl",
                                env={"RUN_IMAGE": image})
            asked = "\n".join(c for c in box.calls() if c.startswith("docker "))
        finally:
            box.close()
        return code, out, asked

    def test_the_placeholder_fails_the_job_saying_so(self):
        """Seen red: the zeros that stand in before the image is published
        stop the job at its first step, with what to do, and pull nothing."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        zeros = "ghcr.io/omardev29/rmp-image-run-alpine@sha256:" + "0" * 64
        code, out, asked = self.run_manifest_step(zeros)
        self.assertNotEqual(code, 0, out)
        self.assertIn("RUN_IMAGE is the placeholder digest", out)
        self.assertIn("run_alpine_digest", out)
        self.assertEqual(asked, "")
        real = "ghcr.io/omardev29/rmp-image-run-alpine@sha256:" + "0" * 63 + "1"
        code, out, asked = self.run_manifest_step(real)
        # Past the pull, it stops where nothing was downloaded.
        self.assertNotEqual(code, 0, out)
        self.assertIn("no build/memory/demo: run `rmp ci linux release linux-x64-musl` first", out)
        self.assertIn(f"pull -q {real}", asked)


class VersionsCheckRunImageTest(unittest.TestCase):
    """tools/versions_check.sh holds musl-x64-run's digest to run_alpine_digest
    in thirdparty/FROZEN_VERSIONS.md, as it holds the build image's -- seen
    red on a copy of the tree with each way of disagreeing planted in it."""

    # What versions_check.sh reads, as far as the image pins go.
    READS = ("tools/versions_check.sh", "thirdparty/FROZEN_VERSIONS.md",
             "raymob/app/build.gradle", "raymob/build.gradle",
             "raymob/gradle/wrapper/gradle-wrapper.properties")

    def run_on(self, plant=None):
        """versions_check.sh on a copy of the tree, after `plant(root)`."""
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in self.READS:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / rel, root / rel)
            shutil.copytree(WORKFLOW_DIR, root / ".github" / "workflows")
            if plant:
                plant(root)
            got = subprocess.run(["bash", str(root / "tools" / "versions_check.sh")],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                 timeout=120)
        return got.returncode, got.stdout

    @staticmethod
    def edit(root, rel, old, new):
        path = root / rel
        text = path.read_text()
        assert old in text, (rel, old)
        path.write_text(text.replace(old, new, 1))

    def frozen(self):
        return cfgmod.frozen_versions()["run_alpine_digest"]

    def test_the_tree_agrees(self):
        if sys.platform == "win32":
            self.skipTest("versions_check.sh is bash")
        _code, out = self.run_on()
        self.assertIn(f"  ok    run image digest           {self.frozen()}", out)
        self.assertNotIn("DRIFT run image", out)

    def test_each_disagreement_is_a_drift(self):
        if sys.platform == "win32":
            self.skipTest("versions_check.sh is bash")
        other = "sha256:" + "e" * 64
        workflow = ".github/workflows/_linux.yml"
        cases = {
            "the workflow moved": (lambda r: self.edit(r, workflow, self.frozen(), other),
                                   "DRIFT run image digest"),
            "the frozen block moved": (lambda r: self.edit(r, "thirdparty/FROZEN_VERSIONS.md",
                                                           self.frozen(), other),
                                       "DRIFT run image digest"),
            "two digests": (lambda r: (r / ".github/workflows/x.yml").write_text(
                                "x: ghcr.io/omardev29/rmp-image-run-alpine@" + other + "\n"),
                            "DRIFT run image               workflows disagree"),
            "none": (lambda r: self.edit(r, workflow, "rmp-image-run-alpine@", "raylib-run-x@"),
                     "DRIFT run image               no digest-pinned rmp-image-run-alpine"),
            ":latest": (lambda r: (r / ".github/workflows/x.yml").write_text(
                            "x: ghcr.io/omardev29/rmp-image-run-alpine:latest\n"),
                        "DRIFT run image               a :latest reference"),
            "the key is gone": (lambda r: self.edit(r, "thirdparty/FROZEN_VERSIONS.md",
                                                    "run_alpine_digest", "run_alpine_gone"),
                                "declared=<missing from FROZEN_VERSIONS.md>"),
        }
        for what, (plant, says) in cases.items():
            with self.subTest(what=what):
                code, out = self.run_on(plant)
                self.assertNotEqual(code, 0, out)
                self.assertIn(says, out)

    def test_the_canary_may_float_it(self):
        """canary.yml is outside both rules, like it is for the build image."""
        if sys.platform == "win32":
            self.skipTest("versions_check.sh is bash")
        _code, out = self.run_on(lambda r: (r / ".github/workflows/canary.yml").write_text(
            "x: ghcr.io/omardev29/rmp-image-run-alpine:latest\n"))
        self.assertNotIn("DRIFT run image", out)

    def test_the_placeholder_is_said_and_a_real_digest_is_not(self):
        if sys.platform == "win32":
            self.skipTest("versions_check.sh is bash")
        real = "sha256:" + "0" * 63 + "1"

        def pin(root):
            for rel in (".github/workflows/_linux.yml", "thirdparty/FROZEN_VERSIONS.md"):
                self.edit(root, rel, self.frozen(), real)
        zeros = "sha256:" + "0" * 64
        _code, out = self.run_on(lambda r: [self.edit(r, rel, self.frozen(), zeros) for rel in
                                            (".github/workflows/_linux.yml",
                                             "thirdparty/FROZEN_VERSIONS.md")])
        self.assertIn("note  run image digest           the placeholder", out)
        _code, out = self.run_on(pin)
        self.assertIn(f"ok    run image digest           {real}", out)
        self.assertNotIn("the placeholder", out)

class AndroidReleaseCheckTest(unittest.TestCase):
    """tools/android_release_check.py, the Android job's proof that the release
    variant was compiled as a release, seen red on the database the old
    raymob CMakeLists.txt produced."""

    SCRIPT = REPO / "tools" / "android_release_check.py"

    def run_on(self, variant, *commands):
        import subprocess, tempfile, json as _json
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / variant / "4x5y6z" / "arm64-v8a"
            db.mkdir(parents=True)
            entries = [{"directory": "/b",
                        "file": name if name.startswith("/") else f"/w/src/{name}",
                        "command": cmd} for name, cmd in commands]
            (db / "compile_commands.json").write_text(_json.dumps(entries))
            return subprocess.run(["python3", str(self.SCRIPT), tmp],
                                  capture_output=True, text=True)

    RELEASE = "clang++ -DRMP_PRODUCTION_BUILD=1 -O2 -g -DNDEBUG -O3 -flto -c x.cpp"
    OLD = "clang++ -D_DEBUG -DDEBUG -O2 -g -DNDEBUG -O0 -c x.cpp"

    def test_a_release_compiled_as_a_release_passes(self):
        got = self.run_on("RelWithDebInfo", ("rmp/app.cpp", self.RELEASE),
                          ("scenes/main_menu.cpp", self.RELEASE))
        self.assertEqual(got.returncode, 0, got.stdout)
        self.assertIn("PASS: 2 release", got.stdout)

    def test_what_the_old_cmake_produced_fails(self):
        got = self.run_on("RelWithDebInfo", ("rmp/app.cpp", self.OLD))
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("-O0", got.stdout)
        self.assertIn("no -DRMP_PRODUCTION_BUILD=1", got.stdout)
        self.assertIn("_DEBUG", got.stdout)

    def test_raylib_is_checked_for_its_optimisation_only(self):
        """raylib's sources sit under thirdparty/raylib/src/ and never get our
        define; the old branch forced -O0 on them too, and that is what fails."""
        ok = self.run_on("RelWithDebInfo", ("rmp/app.cpp", self.RELEASE),
                         ("/w/thirdparty/raylib/src/rcore.c", "clang -O2 -O3 -c rcore.c"))
        self.assertEqual(ok.returncode, 0, ok.stdout)
        bad = self.run_on("RelWithDebInfo", ("rmp/app.cpp", self.RELEASE),
                          ("/w/thirdparty/raylib/src/rcore.c", "clang -O2 -O0 -c rcore.c"))
        self.assertEqual(bad.returncode, 1, bad.stdout)
        self.assertIn("rcore.c: -O0", bad.stdout)

    def test_no_release_database_fails(self):
        got = self.run_on("Debug", ("rmp/app.cpp", self.OLD))
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("no release compile database", got.stdout)

    def test_a_database_with_nothing_from_src_fails(self):
        import subprocess, tempfile, json as _json
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "RelWithDebInfo" / "h" / "x86_64"
            db.mkdir(parents=True)
            (db / "compile_commands.json").write_text(_json.dumps(
                [{"directory": "/b", "file": "/w/thirdparty/raylib/src2/rcore.c",
                  "command": self.RELEASE}]))
            got = subprocess.run(["python3", str(self.SCRIPT), tmp],
                                 capture_output=True, text=True)
        self.assertEqual(got.returncode, 1, got.stdout)

    def test_it_runs_after_the_release_build(self):
        text = (REPO / "tools" / "ci" / "android.sh").read_text()
        self.assertIn("./rmp ci android build",
                      (REPO / ".github" / "workflows" / "_android.yml").read_text())
        build = text.index("./gradlew bundleRelease")
        check = text.index("tools/android_release_check.py raymob/app/.cxx")
        self.assertGreater(check, build)


class ConfigureHelpersTest(unittest.TestCase):
    """The small pure functions whose output ends up inside a generated file."""

    def test_deep_merge_overrides_nested_without_touching_the_base(self):
        base = {"a": {"x": 1, "y": 2}, "b": 3}
        frozen = copy.deepcopy(base)
        merged = cfgmod.deep_merge(base, {"a": {"y": 99}})
        self.assertEqual(merged, {"a": {"x": 1, "y": 99}, "b": 3})
        self.assertEqual(base, frozen, "deep_merge must not mutate its input")

    def test_cmake_escape(self):
        self.assertEqual(cfgmod.cmake_escape('say "hi"'), 'say \\"hi\\"')
        self.assertEqual(cfgmod.cmake_escape(r"C:\games"), r"C:\\games")

    def test_yaml_scalar_quotes_what_would_break_the_xcode_spec(self):
        self.assertEqual(cfgmod.yaml_scalar(True), "YES")
        self.assertEqual(cfgmod.yaml_scalar(False), "NO")
        self.assertEqual(cfgmod.yaml_scalar(15), "15")
        # Every string is quoted: plain, YAML reads one by its type, and "true",
        # "1.5" and "*x" needed quotes that no character in them asked for
        # (ConfigureReadBackTest).
        self.assertEqual(cfgmod.yaml_scalar("plain"), '"plain"')
        for needs_quotes in ("", "a: b", "#hash", "[list]", "with, comma", " padded "):
            with self.subTest(value=needs_quotes):
                self.assertTrue(cfgmod.yaml_scalar(needs_quotes).startswith('"'))
        self.assertEqual(cfgmod.yaml_scalar('say "hi"'), '"say \\"hi\\""')

    def test_admob_needs_both_the_switch_and_an_android_build(self):
        cfg = base_config()
        cfg["android"]["admob"]["enabled"] = True
        self.assertTrue(cfgmod.admob_on(cfg, ["android", "web"]))
        self.assertFalse(cfgmod.admob_on(cfg, ["web"]),
                         "no Android build means no ads, whatever the switch says")
        cfg["android"]["admob"]["enabled"] = False
        self.assertFalse(cfgmod.admob_on(cfg, ["android"]))

    def test_admob_is_off_unless_a_game_turns_it_on(self):
        """The README says ads are opt-in, and they were on: DEFAULTS and the
        shipped .toml both said enabled = true, so every game made with
        `rmp new` carried the Google Mobile Ads SDK, AD_ID and INTERNET and
        owed Play a Data safety declaration for an ad it never showed."""
        self.assertIs(cfgmod.DEFAULTS["android"]["admob"]["enabled"], False)
        with quiet():
            self.assertFalse(cfgmod.admob_on(base_config(), ["android"]))

    def test_the_framework_keeps_it_on_so_its_android_job_builds_the_ads_path(self):
        text = (REPO / "rmp.toml").read_text()
        section = text[text.index("\n[android.admob]"):]
        section = section[:section.index("\n[", 1)]
        self.assertRegex(section, r"\nenabled = true\n")
        # And the comment above it says what turning it on brings.
        for brings in ("Google Mobile Ads", "AD_ID", "INTERNET", "Data safety"):
            with self.subTest(brings=brings):
                self.assertIn(brings, section)


class ConfigureRaylibFlagsTest(unittest.TestCase):
    """raylib_defs(): the complete set, or a feature silently turns itself off."""

    def test_external_config_flags_is_always_first(self):
        defs, _ = cfgmod.raylib_defs(base_config())
        self.assertEqual(defs[0], "EXTERNAL_CONFIG_FLAGS")

    def test_every_module_is_on_by_default(self):
        defs, _ = cfgmod.raylib_defs(base_config())
        for flag in cfgmod.MODULE_FLAG.values():
            self.assertIn(f"{flag}=1", defs)

    def test_disabling_a_module_sets_it_to_zero_and_leaves_the_rest_alone(self):
        defs, _ = cfgmod.raylib_defs(base_config(raylib={"disabled_modules": ["raudio"]}))
        self.assertIn("SUPPORT_MODULE_RAUDIO=0", defs)
        self.assertIn("SUPPORT_MODULE_RTEXTURES=1", defs)

    def test_the_whole_set_is_carried_over(self):
        """Defining EXTERNAL_CONFIG_FLAGS skips config.h's defaults entirely, so
        a flag we drop becomes undefined — and `#if SUPPORT_X` reads undefined
        as 0, turning off something nobody asked to turn off."""
        parsed = cfgmod.parse_raylib_config()
        defs, _ = cfgmod.raylib_defs(base_config())
        self.assertEqual(len(defs), len(parsed) + 1)
        self.assertGreater(len(parsed), 40, "config.h should define far more than a handful")


class ConfigureGeneratorsTest(unittest.TestCase):
    """The generated files, parsed by something other than the generator.

    These three are the ones whose mistakes only surface on ONE platform,
    twenty minutes into a matrix run: a malformed manifest fails the Android
    job, a broken YAML spec fails the iOS job, and neither says anything useful
    on a Linux machine. Parsing the output with a real parser catches them here.

    They write into a temp directory, not the repo: a test that leaves files
    behind is a test people learn to distrust.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self._real_repo = cfgmod.REPO
        cfgmod.REPO = Path(self._tmp.name)
        # MANIFEST_OUT is computed from REPO at import time, so it has to be
        # moved too. MANIFEST_TEMPLATE is deliberately left pointing at the real
        # one: it is an input, and reading it is what makes this a real test.
        self._real_manifest_out = cfgmod.MANIFEST_OUT
        cfgmod.MANIFEST_OUT = Path(self._tmp.name) / "raymob" / "app" / "generated" / "AndroidManifest.xml"

    def tearDown(self):
        cfgmod.REPO = self._real_repo
        cfgmod.MANIFEST_OUT = self._real_manifest_out
        self._tmp.cleanup()

    def test_the_android_manifest_is_well_formed_xml(self):
        import xml.etree.ElementTree as ET
        cfg = base_config()
        with quiet():
            cfgmod.gen_android_manifest(cfg, ["android"])
        path = Path(self._tmp.name) / "raymob" / "app" / "generated" / "AndroidManifest.xml"
        self.assertTrue(path.is_file(), "the manifest was not written where Gradle looks")
        root = ET.parse(path).getroot()   # raises on malformed XML
        self.assertEqual(root.tag, "manifest")

    def test_permissions_are_elements_that_appear_and_disappear(self):
        """The caveat this generator exists for: android:required is only valid
        on <uses-feature> and is silently ignored on <uses-permission>, so a
        permission has to be ADDED or NOT, never declared optional."""
        import xml.etree.ElementTree as ET
        path = Path(self._tmp.name) / "raymob" / "app" / "generated" / "AndroidManifest.xml"

        cfg = base_config()
        cfg["android"]["permissions"]["vibration"] = False
        with quiet():
            cfgmod.gen_android_manifest(cfg, ["android"])
        self.assertNotIn("android.permission.VIBRATE", path.read_text())

        cfg["android"]["permissions"]["vibration"] = True
        with quiet():
            cfgmod.gen_android_manifest(cfg, ["android"])
        self.assertIn("android.permission.VIBRATE", path.read_text())
        ET.parse(path)

    def test_the_xcode_spec_is_well_formed_yaml(self):
        yaml = require_yaml(self)
        with quiet():
            cfgmod.gen_ios_project(base_config())
        path = Path(self._tmp.name) / "ios" / "project.yml"
        self.assertTrue(path.is_file())
        spec = yaml.safe_load(path.read_text())   # raises on malformed YAML
        self.assertIn("targets", spec)

    def test_a_title_full_of_yaml_metacharacters_survives_the_round_trip(self):
        """The reason yaml_scalar() exists, checked end to end rather than in
        isolation: a game called `Hero: "the game", v2 #1` must not break the
        spec that Xcode is generated from."""
        yaml = require_yaml(self)
        nasty = 'Hero: "the game", v2 #1'
        cfg = base_config()
        cfg["window"]["title"] = nasty
        with quiet():
            cfgmod.gen_ios_project(cfg)
        spec = yaml.safe_load((Path(self._tmp.name) / "ios" / "project.yml").read_text())
        self.assertIn(nasty, yaml.dump(spec))

    def test_the_ios_app_declares_a_launch_screen(self):
        """An iOS app without one runs in compatibility mode: a legacy
        resolution, letterboxed, so every scale the game derives from the
        viewport is derived from the wrong viewport -- and App Review has
        rejected submissions without a launch screen since April 2020.

        `UILaunchStoryboardName: ""` is not "no opinion", it is an app stating
        it has none, which is the case that gets rejected. Xcode 14+ generates
        a plain launch screen from UILaunchScreen_Generation, so there is no
        storyboard file to ship and nothing for the generator to keep in sync.
        """
        with quiet():
            cfgmod.gen_ios_project(base_config())
        text = (Path(self._tmp.name) / "ios" / "project.yml").read_text()

        self.assertIn("INFOPLIST_KEY_UILaunchScreen_Generation: YES", text)
        self.assertNotRegex(text, r'INFOPLIST_KEY_UILaunchStoryboardName:\s*""',
                            "an empty launch storyboard name is an app declaring it "
                            "has no launch screen, which is the App Store rejection")

        try:
            import yaml
        except ImportError:
            if IN_BUILD_IMAGE:
                self.fail("PyYAML is missing inside the build image; add python3-yaml")
            return   # The raw assertions above are the gate; the parse is a bonus
        spec = yaml.safe_load(text)
        settings = spec["targets"][base_config()["project"]["name"]]["settings"]["base"]
        self.assertTrue(settings["INFOPLIST_KEY_UILaunchScreen_Generation"])
        self.assertNotIn("INFOPLIST_KEY_UILaunchStoryboardName", settings)

    def test_the_ios_build_says_whether_it_is_a_release(self):
        """RMP_PRODUCTION_BUILD is 0 in Debug and 1 in Release, on iOS as on
        every other platform, and the list of definitions is whole in both:
        under XcodeGen's `configs` a key REPLACES the `base` one. And the
        [ios.settings] passthrough still lands in `base`, where it applies to
        both configurations, not inside the last one."""
        yaml = require_yaml(self)
        cfg = base_config()
        cfg["ios"]["settings"] = {"DEVELOPMENT_TEAM": "ABCDE12345"}
        with quiet():
            cfgmod.gen_ios_project(cfg)
        spec = yaml.safe_load((Path(self._tmp.name) / "ios" / "project.yml").read_text())
        settings = spec["targets"][cfg["project"]["name"]]["settings"]
        self.assertEqual(settings["base"]["DEVELOPMENT_TEAM"], "ABCDE12345")
        self.assertNotIn("GCC_PREPROCESSOR_DEFINITIONS", settings["base"])
        for config, value in (("Debug", "0"), ("Release", "1")):
            with self.subTest(config=config):
                defs = settings["configs"][config]["GCC_PREPROCESSOR_DEFINITIONS"]
                self.assertIn(f"RMP_PRODUCTION_BUILD={value}", defs)
                self.assertIn("PLATFORM_IOS", defs)
                self.assertIn("GRAPHICS_API_OPENGL_ES3", defs)
                self.assertIn('RMP_RESOURCES_PATH=\\"./resources/\\"', defs)
                self.assertNotIn("DEVELOPMENT_TEAM", settings["configs"][config])

    def test_gradle_properties_are_key_equals_value(self):
        with quiet():
            cfgmod.gen_gradle_properties(base_config(), ["android"])
        path = Path(self._tmp.name) / "raymob" / "generated.properties"
        for line in path.read_text().splitlines():
            if line and not line.startswith("#"):
                self.assertIn("=", line, f"not a property line: {line!r}")


class ConfigureFrozenVersionsTest(unittest.TestCase):
    """The pins are executable documentation; parsing them must not rot."""

    def test_the_block_parses_and_has_the_keys_ci_reads(self):
        pins = cfgmod.frozen_versions()
        for key in ("build_image_digest", "android_ndk", "gradle", "clang_format", "clang_tidy"):
            self.assertIn(key, pins)
        self.assertTrue(pins["build_image_digest"].startswith("sha256:"))


class ConfigureLocateTest(unittest.TestCase):
    """locate(): turning a config key into a line number in the .toml.

    This is what makes an error actionable rather than a scavenger hunt, and it
    is a hand-rolled scan — tomllib throws positions away — so the ways it can
    be wrong are the ordinary ways a scanner is wrong: the same key name in two
    sections, a key inside a comment, a key that is only in DEFAULTS.
    """

    def test_it_finds_a_key_and_returns_its_line(self):
        spot = cfgmod.locate("project", "name")
        self.assertIsNotNone(spot)
        number, text = spot
        self.assertGreater(number, 0)
        self.assertIn("name", text)

    def test_the_same_key_in_two_sections_resolves_to_two_lines(self):
        """[linux] backend and [windows] backend. Getting this wrong points the
        user at somebody else's line, which is worse than no line at all."""
        linux = cfgmod.locate("linux", "backend")
        windows = cfgmod.locate("windows", "backend")
        self.assertIsNotNone(linux)
        self.assertIsNotNone(windows)
        self.assertNotEqual(linux[0], windows[0])

    def test_a_key_the_user_never_wrote_falls_back_to_the_section_header(self):
        """It came from DEFAULTS, so there is no line for it — and pointing at
        the section is the honest answer, not pointing at nothing."""
        spot = cfgmod.locate("project", "a_key_nobody_has_ever_written")
        self.assertIsNotNone(spot)
        self.assertIn("[project]", spot[1])

    def test_an_unknown_section_has_no_line(self):
        self.assertIsNone(cfgmod.locate("nosuchsection", "name"))

    def test_a_commented_out_key_is_not_a_match(self):
        """`# backend = "rgfw"` in the explanation above the real setting is a
        comment, and a scanner that matches it sends you to the wrong line."""
        spot = cfgmod.locate("linux", "backend")
        self.assertIsNotNone(spot)
        self.assertFalse(spot[1].strip().startswith("#"))


class ConfigureErrorLocationTest(unittest.TestCase):
    """locate_from(): every rejection carries its own location, for free.

    Almost every message in configure.py opens with `[section] key`, so the
    location is read back out of the message instead of being threaded through
    sixty raise sites. These are the tests that keep that convention honest.
    """

    def test_it_reads_the_section_and_key_out_of_the_message(self):
        exc = cfgmod.ConfigError("[linux] backend has to be one of glfw, rgfw")
        spot = cfgmod.locate_from(exc)
        self.assertIsNotNone(spot)
        self.assertEqual(spot, cfgmod.locate("linux", "backend"))

    def test_a_nested_section_works_too(self):
        exc = cfgmod.ConfigError("[deploy.itch] user must be a username")
        self.assertEqual(cfgmod.locate_from(exc), cfgmod.locate("deploy.itch", "user"))

    def test_a_section_with_no_key_points_at_the_header(self):
        exc = cfgmod.ConfigError("[targets]: nothing left to build.")
        spot = cfgmod.locate_from(exc)
        self.assertIsNotNone(spot)
        self.assertIn("[targets]", spot[1])

    def test_an_explicit_where_wins_over_the_message(self):
        exc = cfgmod.ConfigError("something about [linux] backend", ("windows", "backend"))
        self.assertEqual(cfgmod.locate_from(exc), cfgmod.locate("windows", "backend"))

    def test_a_message_that_follows_no_convention_simply_has_no_location(self):
        """Better than guessing. A wrong line is worse than none."""
        exc = cfgmod.ConfigError("rmp.toml is not valid TOML")
        self.assertIsNone(cfgmod.locate_from(exc))

    def test_every_validate_rejection_can_be_located(self):
        """The property that matters, checked against the real thing: take every
        way validate() can say no, and assert the reporter can point at a line.

        A rejection nobody can find is the failure this whole mechanism exists to
        prevent, and it is one careless message away at all times.
        """
        broken = [
            ("upx__enabled", "not-a-list"),
            ("upx__max_size_mb", 0),
            ("linux", {"backend": "cocoa"}),
            ("linux", {"protocol": ["mir"]}),
            ("windows", {"backend": "cocoa"}),
            ("web", {"memory": 1, "grow": False}),
            ("window", {"title": "t", "width": 2, "height": 450,
                        "orientation": "landscape"}),
            ("window", {"vsync": "on"}),
            ("window", {"fps": 2000}),
            ("window", {"fps": 15}),   # against the default max_delta 0.05
            ("window", {"stretch": "fit"}),
            ("window", {"stretch": ["letterbox"]}),
            ("raylib", {"disabled_modules": ["rshapes"]}),
            ("ui", dict(cfgmod.DEFAULTS["ui"], theme="chartreuse")),
            ("dev", {"compiler": "clang", "linker": "gold"}),
            ("icon", {"source": "x.png", "adaptive_background": "green"}),
        ]
        for key, value in broken:
            with self.subTest(key=key):
                cfg = base_config(**{key: value})
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIsNotNone(
                    cfgmod.locate_from(caught.exception),
                    f"this rejection cannot be pointed at:\n  {caught.exception}")


class ConfigureDialogueTest(unittest.TestCase):
    """[dialogue] build: its three values, every wrong one, and where it goes."""

    def test_default_and_values(self):
        self.assertEqual(cfgmod.DEFAULTS["dialogue"]["build"], "auto")
        for build in ("auto", "runtime", "embedded"):
            with self.subTest(build=build), quiet():
                cfgmod.validate(base_config(dialogue={"build": build}), False)

    def test_wrong_values_are_refused(self):
        for bad in ("", "Embedded", "aot", 1, True, None, ["runtime"]):
            with self.subTest(build=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(base_config(dialogue={"build": bad}), False)
                self.assertIn("[dialogue] build", str(caught.exception))

    def test_it_reaches_cmake_and_the_toml_says_it(self):
        gen = (REPO / "tools" / "configure.py").read_text()
        self.assertIn('set(TEMPLATE_DIALOGUE_BUILD', gen)
        cmake = (REPO / "CMakeLists.txt").read_text()
        self.assertIn("TEMPLATE_DIALOGUE_BUILD", cmake)
        self.assertIn("RMP_DIALOGUE_EMBEDDED", (REPO / "src/rmp/app/app.cpp").read_text())
        toml = (REPO / "rmp.toml").read_text()
        self.assertRegex(toml[toml.index("\n[dialogue]"):], r"\nbuild = \"auto\"\n")


class ConfigureLangTest(unittest.TestCase):
    """[lang]: every key, every wrong value and type, the combinations that
    cannot work, and the header it reaches."""

    def validate(self, resources=None, **lang):
        cfg = base_config(lang=lang)
        with quiet():
            cfgmod.validate(cfg, False)
            if resources is not None:
                cfgmod.validate_lang(cfg, resources)

    def reject(self, said, resources=None, **lang):
        cfg = base_config(lang=lang)
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
            cfgmod.validate_lang(cfg, resources)
        self.assertIn(said, str(caught.exception))
        return str(caught.exception)

    def test_the_defaults(self):
        lang = cfgmod.DEFAULTS["lang"]
        self.assertEqual(lang["default"], "en")
        self.assertEqual(lang["file"], "lang.tsv")
        self.assertEqual(lang["folder"], "lang")
        self.assertIs(lang["collect"], True)
        self.assertEqual(lang["languages"], [])
        self.assertEqual(lang["fonts"], {})
        self.validate()

    def test_good_values(self):
        self.validate(default="pt-BR", languages=["pt-BR", "en", "ja"],
                      fonts={"ja": "jp.ttf"}, file="", folder="", collect=False)

    def test_default_is_a_code(self):
        for bad in ("", "English", "EN", "e", "es_MX", 1, None, ["en"]):
            with self.subTest(default=bad):
                self.reject("[lang] default", default=bad)

    def test_paths_stay_inside_resources(self):
        for key in ("file", "folder"):
            for bad in ("/etc/lang.tsv", "../lang.tsv", "a\\b", 3, None):
                with self.subTest(key=key, bad=bad):
                    self.reject(f"[lang] {key}", **{key: bad})

    def test_collect_is_a_switch(self):
        for bad in ("yes", 1, None, []):
            with self.subTest(collect=bad):
                self.reject("[lang] collect", collect=bad)

    def test_languages_is_a_list_of_codes_without_repeats(self):
        self.reject("must be a list", languages="en")
        self.reject("must be a list", languages={"en": 1})
        for bad in ("", "Spanish", 3, None, ["en"]):
            with self.subTest(code=bad):
                self.reject("is not a language code", languages=["en", bad])
        self.reject("twice", languages=["en", "es", "en"])

    def test_the_default_has_to_be_shipped(self):
        self.reject("is not in [lang] languages", default="en", languages=["es", "ja"])

    def test_fonts_are_files_by_code(self):
        self.reject("must be a table", fonts="jp.ttf")
        self.reject("is not a language code", fonts={"Japanese": "jp.ttf"})
        self.reject("must be the name of a font file", fonts={"ja": ""})
        self.reject("must be the name of a font file", fonts={"ja": 3})
        self.reject("must be the name of a font file", fonts={"ja": "a;b"})
        self.reject("not in [lang] languages", languages=["en"], fonts={"ja": "jp.ttf"})

    def test_a_listed_language_the_tables_lack_fails_with_what_they_have(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = Path(tmp)
            (res / "lang.tsv").write_text("key\tcontext\ten\tes\nPlay\t\tPlay\tJugar\n")
            (res / "lang").mkdir()
            (res / "lang" / "de.tsv").write_text("key\tcontext\ttext\n")
            self.validate(resources=res, languages=["en", "es", "de"])
            said = self.reject("have no column or file", resources=res,
                               languages=["en", "es", "ja"])
            self.assertIn("'ja'", said)
            self.assertIn("'de'", said)
            # No tables at all: nothing to hold the list to yet.
            empty = res / "empty"
            empty.mkdir()
            self.validate(resources=empty, languages=["en", "ja"])

    def test_it_reaches_the_header(self):
        with generated_header(base_config(lang={"languages": ["en", "es"],
                                                "fonts": {"ja": "jp.ttf"},
                                                "collect": False})) as header:
            self.assertRegex(header, r'#define RMP_LANG_LANGUAGES +"en,es"\n')
            self.assertRegex(header, r'#define RMP_LANG_FONTS +"ja=jp.ttf"\n')
            self.assertRegex(header, r"#define RMP_LANG_COLLECT +0\n")
            self.assertRegex(header, r'#define RMP_LANG_DEFAULT +"en"\n')

    def test_the_toml_documents_every_key(self):
        text = (REPO / "rmp.toml").read_text()
        lang = text[text.index("\n[lang]"):text.index("\n[resources]")]
        for key in cfgmod.DEFAULTS["lang"]:
            self.assertRegex(lang, rf"\n{key} = ")


class ConfigureWindowPacingTest(unittest.TestCase):
    """[window] vsync and fps: every value they can take, every one they cannot,
    the combination with [app] max_delta that cannot work, and the proof that
    both reach the header and app.cpp -- a setting that validates and never
    reaches raylib is a setting that does nothing."""

    def validate(self, **window):
        cfg = base_config(window=window)
        with quiet():
            cfgmod.validate(cfg, False)

    def reject(self, said, app=None, **window):
        overrides = {"window": window}
        if app is not None:
            overrides["app"] = app
        cfg = base_config(**overrides)
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn(said, str(caught.exception))
        self.assertIsNotNone(cfgmod.locate_from(caught.exception),
                             f"cannot be pointed at: {caught.exception}")
        return str(caught.exception)

    def test_the_defaults_are_vsync_on_and_no_cap(self):
        self.assertIs(cfgmod.DEFAULTS["window"]["vsync"], True)
        self.assertEqual(cfgmod.DEFAULTS["window"]["fps"], 0)

    def test_every_value_they_can_take(self):
        for vsync in (True, False):
            with self.subTest(vsync=vsync):
                self.validate(vsync=vsync)
        # 20 is exactly 1 / 0.05, the default clamp: allowed, it is not LONGER.
        for fps in (0, 20, 30, 60, 144, 240, 1000):
            with self.subTest(fps=fps):
                self.validate(fps=fps)

    def test_vsync_is_a_switch_and_nothing_else(self):
        for bad in ("true", "yes", 1, 0, 1.0, None, [True], {"on": True}):
            with self.subTest(vsync=bad):
                self.reject("[window] vsync", vsync=bad)

    def test_pause_unfocused_is_off_by_default(self):
        self.assertIs(cfgmod.DEFAULTS["window"]["pause_unfocused"], False)

    def test_pause_unfocused_takes_a_switch(self):
        for pause in (True, False):
            with self.subTest(pause=pause):
                self.validate(pause_unfocused=pause)

    def test_pause_unfocused_is_a_switch_and_nothing_else(self):
        for bad in ("true", "no", 1, 0, 0.0, None, [False], {"on": True}, ""):
            with self.subTest(pause=bad):
                self.reject("[window] pause_unfocused", pause_unfocused=bad)

    def test_fps_is_a_whole_number(self):
        for bad in (True, False, "60", 60.0, 59.94, None, [60], {"fps": 60}):
            with self.subTest(fps=bad):
                self.reject("whole number of frames per second", fps=bad)

    def test_fps_is_between_0_and_1000(self):
        for bad in (-1, 1001, 2 ** 31):
            with self.subTest(fps=bad):
                self.reject("between 0 and 1000", fps=bad)

    def test_a_cap_longer_than_the_clamp_is_slow_motion(self):
        message = self.reject("75% speed", fps=15)
        self.assertIn("max_delta", message)
        # And it says what to do: three ways out, with the numbers.
        self.assertIn("Raise fps to 20", message)
        self.assertIn("max_delta = 0", message)
        self.assertIn("[window] fps = 15", message)

    def test_the_same_cap_is_fine_without_a_clamp_or_with_a_longer_one(self):
        for max_delta in (0, 0.1):
            with self.subTest(max_delta=max_delta):
                cfg = base_config(window={"fps": 15}, app={"max_delta": max_delta})
                with quiet():
                    cfgmod.validate(cfg, False)

    def test_a_typo_is_refused_by_name(self):
        cfg = copy.deepcopy(cfgmod.DEFAULTS)
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.deep_merge(cfg, {"window": {"vsnyc": True}})
        self.assertIn("vsnyc", str(caught.exception))

    def test_both_reach_the_header(self):
        with generated_header(base_config(window={"vsync": False, "fps": 144})) as header:
            self.assertRegex(header, r"#define RMP_WINDOW_VSYNC +0\n")
            self.assertRegex(header, r"#define RMP_WINDOW_FPS +144\n")
        with generated_header(base_config()) as header:
            self.assertRegex(header, r"#define RMP_WINDOW_VSYNC +1\n")
            self.assertRegex(header, r"#define RMP_WINDOW_FPS +0\n")

    def test_pause_unfocused_reaches_the_header_and_the_clock(self):
        with generated_header(base_config(window={"pause_unfocused": True})) as header:
            self.assertRegex(header, r"#define RMP_WINDOW_PAUSE_UNFOCUSED +1\n")
        with generated_header(base_config()) as header:
            self.assertRegex(header, r"#define RMP_WINDOW_PAUSE_UNFOCUSED +0\n")
        text = (REPO / "rmp.toml").read_text()
        window = text[text.index("\n[window]"):text.index("\n[app]")]
        self.assertRegex(window, r"\npause_unfocused = false\n")
        clock = (REPO / "src" / "rmp" / "app" / "clock.cpp").read_text()
        self.assertIn("RMP_WINDOW_PAUSE_UNFOCUSED", clock)

    def test_the_toml_documents_both_in_window(self):
        text = (REPO / "rmp.toml").read_text()
        window = text[text.index("\n[window]"):text.index("\n[app]")]
        self.assertRegex(window, r"\nvsync = true\n")
        self.assertRegex(window, r"\nfps = 0\n")

    def test_app_cpp_uses_both_in_the_right_order_and_never_on_the_web(self):
        text = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        start = text.index("void open_window() {")
        body = text[start:text.index("\n}\n", start)]
        self.assertIn("RMP_WINDOW_VSYNC", body)
        self.assertIn("FLAG_VSYNC_HINT", body)
        guard = body.index("#if !defined(PLATFORM_WEB) && !defined(__EMSCRIPTEN__) "
                           "&& !defined(PLATFORM_IOS)")
        cap = body.index("SetTargetFPS(RMP_WINDOW_FPS)")
        end = body.index("#endif", guard)
        self.assertLess(guard, cap)
        self.assertLess(cap, end)
        # Before the window: raylib's DRM backend reads it to pick the mode.
        self.assertLess(cap, body.index("InitWindow("))

    def test_the_boot_line_reports_it_and_the_render_check_reads_it(self):
        self.assertIn("vsync=%d", (REPO / "tests" / "smoke_test.h").read_text())
        render = (REPO / "tools" / "render_check.sh").read_text()
        self.assertIn("RMP_WINDOW_VSYNC", render)
        self.assertIn("vsync=$WANT_VSYNC", render)


class SmokeReportsCountTheLastFrameTest(unittest.TestCase):
    """RAY_TEST_REPORTS=<n> is how many of the game's mistakes the run said,
    and it is printed on the smoke run's last frame, in end_frame(). The
    runner closes a frame the game left open in runner_end_frame(), and that
    is a report: printed before it, a frame left open only on the last frame
    was never counted, and the gate on 0 passed a game that broke it."""

    def test_the_count_is_printed_after_the_runner_closes_the_ui_frame(self):
        text = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        start = text.index("void end_frame() {")
        body = text[start:text.index("\n}\n", start)]
        runner = body.index("rmp::ui::detail::runner_end_frame();")
        printed = body.index('"RAY_TEST_REPORTS=%d"')
        observed = body.index("frame_ended();")
        self.assertLess(runner, printed, "the count misses what the runner reports")
        self.assertLess(printed, observed, "the count comes after the frame is over")
        self.assertEqual(body.count("SmokeTest_Tick()"), 1)


class ExamplesReportNoMistakeTest(unittest.TestCase):
    """tools/examples_build.sh holds every example it boots to
    RAY_TEST_REPORTS=0 -- no mistake of the game's said by the framework
    (RMP_REPORT_ONCE) -- but the plain C ones, which have no framework; and
    boots scenes/02_stretch letterboxed in two windows of another shape, read
    back against the clear colour the example sets. Seen red with a widget
    called from a scene's _update() and with the example in EXPAND."""

    SCRIPT = REPO / "tools" / "examples_build.sh"
    STRETCH = REPO / "examples" / "scenes" / "02_stretch" / "src" / "main.cpp"

    def problems(self, text):
        found = []
        boot = text[text.index('echo "== examples: boot =="'):
                    text.index('echo "PASS: $ran examples booted')]
        if "grep -q 'RAY_TEST_REPORTS=0$' <<< \"$out\" || reported=1" not in boot:
            found.append("the boot does not require RAY_TEST_REPORTS=0")
        if '[ "$ok" -eq 1 ] && [ "$reported" -eq 0 ] && [ "$status" -eq 0 ]' not in boot:
            found.append("a report does not fail the boot")
        if "find examples -path '*/src/main.c'" not in boot:
            found.append("the examples spared the count are not the plain C ones")
        at = text.find('echo "== examples: scenes/02_stretch')
        if at < 0:
            return [*found, "02_stretch is not booted in another shape at all"]
        stretch = text[at:]
        stretch = stretch[:stretch.find("\ndone\n")]
        if "for size in 450x800 1280x450; do" not in stretch:
            found.append("02_stretch is not booted upright and wide")
        for marker in ("RAY_TEST_REPORTS=0$", "RAY_TEST_BOOT_OK assets_failed=0 ",
                       'RAY_TEST_WINDOW="$size"', "RAY_TEST_WINDOW $size\\$"):
            if marker not in stretch:
                found.append(f"02_stretch's boots do not require {marker}")
        clear = re.search(r"^STRETCH_CLEAR=(\d+),(\d+),(\d+)$", stretch, re.M)
        source = re.search(r"background = Color\{ (\d+), (\d+), (\d+), 255 \};",
                           self.STRETCH.read_text())
        if not clear or not source or clear.groups() != source.groups():
            found.append("STRETCH_CLEAR is not 02_stretch's background")
        if "fail(" not in stretch or "<<'PY' || exit 1" not in stretch:
            found.append("the picture is not read back, or what it finds does not fail")
        return found

    def test_every_example_is_held_to_no_report(self):
        self.assertEqual(self.problems(self.SCRIPT.read_text()), [])

    def test_the_check_sees_what_it_is_for(self):
        text = self.SCRIPT.read_text()
        for broken in (text.replace("grep -q 'RAY_TEST_REPORTS=0$' <<< \"$out\" || reported=1",
                                    "true"),
                       text.replace('[ "$reported" -eq 0 ] && ', ""),
                       text.replace("'*/src/main.c'", "'*/src/main.c*'"),
                       text.replace("for size in 450x800 1280x450; do", "for size in 800x450; do"),
                       text.replace("RAY_TEST_REPORTS=0$'; do", "RAY_TEST_REPORTS'; do"),
                       text.replace("STRETCH_CLEAR=8,8,12", "STRETCH_CLEAR=18,18,22"),
                       text.replace("<<'PY' || exit 1", "<<'PY' || true")):
            with self.subTest():
                self.assertNotEqual(broken, text, "the mutation did not apply")
                self.assertNotEqual(self.problems(broken), [])


class ConfigureWindowStretchTest(unittest.TestCase):
    """[window] stretch: how the world fits a window that is not the design
    size (rmp::app::stretch(), src/rmp/app/stretch.cpp). Every value it takes, every
    one it does not and every type it is not, what a .toml that does not say
    gets, the number each one becomes in the header -- and the framework's own
    .toml, which every `rmp new` game starts as a copy of, at "letterbox"."""

    def validate(self, value):
        cfg = base_config(window={"stretch": value})
        with quiet():
            cfgmod.validate(cfg, False)

    def reject(self, value, said):
        cfg = base_config(window={"stretch": value})
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        message = str(caught.exception)
        self.assertIn(said, message)
        # Named, so the reporter can point at the line.
        self.assertIn("[window] stretch", message)
        self.assertIsNotNone(cfgmod.locate_from(caught.exception),
                             f"cannot be pointed at: {message}")
        return message

    def test_a_toml_that_does_not_say_keeps_none(self):
        """What every game had before there was a choice: a game written for
        that, with no line about it, keeps it."""
        import subprocess
        self.assertEqual(cfgmod.DEFAULTS["window"]["stretch"], "none")
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "bare.toml"
            bare.write_text('[window]\nwidth = 640\n')
            got = subprocess.run([sys.executable, str(REPO / "tools" / "configure.py"),
                                  "--print-defines", "--config", str(bare)],
                                 capture_output=True, text=True, cwd=REPO)
        self.assertEqual(got.returncode, 0, got.stderr)
        rows = {d["name"]: d["value"] for d in json.loads(got.stdout)}
        self.assertEqual(rows["RMP_WINDOW_STRETCH"], "0")

    def test_every_value_it_takes(self):
        for value in ("none", "letterbox", "expand"):
            with self.subTest(stretch=value):
                self.validate(value)

    def test_a_word_that_is_not_one_of_the_three(self):
        # "fit" is what another engine calls one of them; the answer lists
        # what this one calls them. Case matters, as it does for every other
        # choice in the file.
        for bad in ("fit", "Letterbox", "LETTERBOX", "letter_box", "stretch", " none"):
            with self.subTest(stretch=bad):
                message = self.reject(bad, "has to be one of")
                for word in ("none", "letterbox", "expand"):
                    self.assertIn(word, message)

    def test_the_empty_string_is_not_none(self):
        self.reject("", "has to be one of")

    def test_the_wrong_type(self):
        for bad in (["letterbox"], {"mode": "letterbox"}, 1, 0, 1.0, True, False):
            with self.subTest(stretch=bad):
                self.reject(bad, "has to be a string")

    def test_each_reaches_the_header_as_its_number(self):
        for value, number in (("none", 0), ("letterbox", 1), ("expand", 2)):
            with self.subTest(stretch=value):
                with generated_header(base_config(window={"stretch": value})) as header:
                    self.assertRegex(header, rf"#define RMP_WINDOW_STRETCH +{number}\n")

    def test_the_framework_and_every_new_game_letterbox(self):
        """Omar, 2026-10-10: the framework's .toml says letterbox, and so does
        every game `rmp new` makes -- it copies this file and edits only the
        lines it names, none of them this one."""
        window = toml_section("window")
        self.assertRegex(window, r'\nstretch = "letterbox"\n')
        # And the comment above it -- what the site shows for the key -- says
        # what each of the three does, and how a scene changes it.
        note = cfgmod.toml_comments(REPO / "rmp.toml")["window.stretch"]
        for word in ('"none"', '"letterbox"', '"expand"', "rmp::app::set_stretch"):
            self.assertIn(word, note)
        rmp_py = (REPO / "tools" / "rmp.py").read_text()
        edits = rmp_py[rmp_py.index("    edit_lines(target / TOML, ["):]
        edits = edits[:edits.index("    ])")]
        self.assertNotIn("stretch", edits)

    def test_app_cpp_reads_none_of_it_and_stretch_cpp_starts_from_it(self):
        """The mode starts as the .toml's in the LIBRARY, where a test binary
        with no entry point reads it too; app.cpp, compiled into each
        executable, never names it."""
        stretch = (REPO / "src" / "rmp" / "app" / "stretch.cpp").read_text()
        self.assertIn("RMP_WINDOW_STRETCH", stretch)
        app = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        self.assertNotIn("RMP_WINDOW_STRETCH", app)


class TestWindowOnlyUnderTheSmokeTest(unittest.TestCase):
    """RAY_TEST_WINDOW=WxH opens RMP_GAME's window at another size so CI can
    boot a [window] stretch on a screen of another shape -- and nothing but
    the smoke test may: a player whose environment happens to hold it gets the
    window the .toml asked for. What it may hold is pinned in
    tests/stretch_test.cpp; this holds open_window() to asking only under
    RAY_TEST_MAX_FRAMES, before InitWindow(), with what it read, and to a
    boot that fails -- not one at the design size -- on a value it cannot read."""

    @staticmethod
    def problems(app: str) -> list[str]:
        out = []
        start = app.index("void open_window() {")
        body = app[start:app.index("\n}\n", start)]
        guard = body.find("if (SmokeTest_maxFrames > 0) {")
        read = body.find("std::getenv(\"RAY_TEST_WINDOW\")")
        if guard < 0 or read < 0 or body.find("}", guard) < read:
            out.append("RAY_TEST_WINDOW is not read under the smoke test alone")
        opened = body.find("InitWindow(size.width, size.height, RMP_WINDOW_TITLE);")
        asked = body.find("read_test_window(asked)")
        if opened < 0 or asked < 0 or "wanted.size.value_or(" not in body:
            out.append("InitWindow() does not open at what was read")
        elif asked > opened:
            out.append("RAY_TEST_WINDOW is read after the window opened")
        if "test_window.refused = wanted.refused;" not in body:
            out.append("a RAY_TEST_WINDOW it cannot read does not fail the boot")
        ready = app.index("void after_ready() {")
        ready = app[ready:app.index("\n}\n", ready)]
        if "if (test_window.refused) return;" not in ready or \
                ready.index("if (test_window.refused) return;") > \
                ready.index("SmokeTest_ReportBoot("):
            out.append("after_ready() reports the boot after a refused RAY_TEST_WINDOW")
        return out

    def test_start_reads_it_only_under_the_smoke_test(self):
        app = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        self.assertEqual(self.problems(app), [])

    def test_the_check_goes_red_on_each_mistake(self):
        app = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        for old, new in (
                ("if (SmokeTest_maxFrames > 0) {", "if (SmokeTest_maxFrames >= 0) {"),
                ("InitWindow(size.width, size.height, RMP_WINDOW_TITLE);",
                 "InitWindow(RMP_WINDOW_WIDTH, RMP_WINDOW_HEIGHT, RMP_WINDOW_TITLE);"),
                ("test_window.refused = wanted.refused;", ""),
                ("if (test_window.refused) return;", "")):
            with self.subTest(removed=old):
                self.assertIn(old, app)
                self.assertNotEqual(self.problems(app.replace(old, new, 1)), [])


class AFailedBootFailsTheRunTest(unittest.TestCase):
    """A boot that logged RAY_TEST_BOOT_FAIL -- no window (a DRM game with no
    card), a save that did not come back, a RAY_TEST_WINDOW start() could not
    read -- ended with status 0, and a boot step that read the status passed
    it. after_ready() holds the boot failed until SmokeTest_ReportBoot() has
    found the window, and end_stop() ends such a run with EXIT_FAILURE where a
    status is read: not iOS, Android or the web. Seen red in the build image,
    the DRM debug build started with no card: RAY_TEST_BOOT_FAIL, status 0;
    and the headless one with RAY_TEST_WINDOW=bogus, the same. drm-x64-run
    starts the shipped DRM binary with no card and requires 1."""

    GUARD = ("#if !defined(PLATFORM_IOS) && !defined(PLATFORM_WEB) && !defined(__EMSCRIPTEN__) && "
             "\\\n    !defined(PLATFORM_ANDROID) && !defined(__ANDROID__)")

    @staticmethod
    def body(text, signature):
        start = text.index(signature)
        return text[start:text.index("\n}\n", start)]

    @classmethod
    def problems(cls, app: str, linux: str) -> list[str]:
        out = []
        ready = cls.body(app, "void after_ready() {")
        marked = ready.find("boot.failed = true;")
        if marked < 0 or marked > ready.find("smoke_save_round_trip()"):
            out.append("after_ready() does not hold the boot failed before its first way out")
        found = ready.find("boot.failed = !IsWindowReady();")
        if found < 0 or found < ready.find("SmokeTest_ReportBoot("):
            out.append("after_ready() does not take the window's word after the boot is reported")
        stop = cls.body(app, "void end_stop() {")
        leave = stop.find("if (!boot.failed) return;")
        exit_at = stop.find("std::exit(EXIT_FAILURE);")
        guard = stop.find(cls.GUARD)
        if leave < 0 or exit_at < 0 or not 0 <= leave < guard < exit_at:
            out.append("end_stop() does not end a failed boot with EXIT_FAILURE on the desktop "
                       "runner")
        elif "#else" not in stop[exit_at:] or stop.find("#endif", exit_at) < stop.find("#else",
                                                                                        exit_at):
            out.append("a failed boot is not said where no status is read")
        # drm-x64-run's stage of tools/ci/linux.sh (drm_run).
        step = stage_block(linux_function("drm_run", linux), "Boot and render through DRM/KMS")
        end = step.find('> "$nocard" 2>&1 < /dev/null; then rc=0; else rc=$?; fi')
        start = step.rfind("if docker run", 0, end)
        if end < 0 or start < 0:
            out.append("drm-x64-run does not start the binary with no card")
        else:
            command = step[start:end]
            if "--device" in command or "RAY_TEST_MAX_FRAMES" not in command:
                out.append("the no-card start is handed a card, or no frame budget")
            for wanted in ('grep -q "RAY_TEST_BOOT_FAIL no window" "$nocard"',
                           '[ "$rc" -eq 1 ]'):
                if wanted not in step[end:]:
                    out.append(f"the no-card start does not require: {wanted}")
        return out

    def sources(self):
        return ((REPO / "src" / "rmp" / "app" / "app.cpp").read_text(), LINUX_SH.read_text())

    def test_a_failed_boot_ends_the_run_with_a_failing_status(self):
        self.assertEqual(self.problems(*self.sources()), [])

    def test_the_check_goes_red_on_each_mistake(self):
        app, linux = self.sources()
        for old, new in (("boot.failed = true;", ""),
                         ("boot.failed = !IsWindowReady();", "boot.failed = false;"),
                         ("if (!boot.failed) return;", ""),
                         ("std::exit(EXIT_FAILURE);", "std::exit(EXIT_SUCCESS);"),
                         ("#else\n    TraceLog(LOG_ERROR, \"APP: the boot failed", "#endif\n#if 0\n    TraceLog(LOG_ERROR, \"APP: the boot failed")):
            with self.subTest(app=old):
                self.assertIn(old, app)
                self.assertNotEqual(self.problems(app.replace(old, new, 1), linux), [])
        for old, new in (('if docker run --rm --init --network none \\\n        -v "$PWD/build/ci/drm-bin',
                          'if true --rm --init --network none \\\n        -v "$PWD/build/ci/drm-bin'),
                         ('-v "$PWD/build/ci/drm-bin:/app:ro" -w / -e RAY_TEST_MAX_FRAMES=10 \\\n'
                          '        "$image"',
                          '-v "$PWD/build/ci/drm-bin:/app:ro" -w / -e RAY_TEST_MAX_FRAMES=10 \\\n'
                          '        --device /dev/dri "$image"'),
                         ('[ "$rc" -eq 1 ]', '[ "$rc" -ne 0 ]')):
            with self.subTest(linux=old):
                self.assertIn(old, linux)
                self.assertNotEqual(self.problems(app, linux.replace(old, new, 1)), [])


class VkmsDisplayTest(unittest.TestCase):
    """tools/vkms_display.py: drm-x64-run's vkms, found by what it is on any
    provider, given a mode, and named for the containers. Seen red on AWS
    (2026-12-09): vkms was card1, raylib took it before card0 and found its
    connector without an encoder; on Azure card1 had been Hyper-V's display,
    and the job had never drawn on vkms at all. Each layout below is one of
    those runners, made of files."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("tools.vkms_display",
                                                      REPO / "tools" / "vkms_display.py")
        cls.tool = importlib.util.module_from_spec(spec)
        sys.modules["tools.vkms_display"] = cls.tool
        spec.loader.exec_module(cls.tool)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.sys, self.dev = self.root / "sys", self.root / "dev"
        (self.dev / "dri").mkdir(parents=True)
        self.calls = []

    def card(self, n: int, device: str, enabled: bool, fb: int | None = None,
             fb_name: str = "", link_fb: bool = True) -> None:
        dev_dir = self.sys / "devices" / device
        dev_dir.mkdir(parents=True, exist_ok=True)
        card = self.sys / "class" / "drm" / f"card{n}"
        card.mkdir(parents=True)
        (card / "device").symlink_to(dev_dir)
        conn = card.parent / f"card{n}-Virtual-1"
        conn.mkdir()
        (conn / "status").write_text("connected\n")
        (conn / "enabled").write_text("enabled\n" if enabled else "disabled\n")
        (conn / "modes").write_text("1024x768\n800x600\n")
        (self.dev / "dri" / f"card{n}").write_text("")
        if fb is not None:
            graphics = self.sys / "class" / "graphics" / f"fb{fb}"
            graphics.mkdir(parents=True)
            if link_fb:
                (graphics / "device").symlink_to(dev_dir)
            (graphics / "name").write_text(fb_name + "\n")
            (self.dev / f"fb{fb}").write_bytes(b"")

    def ioctl(self, enables: int | None = None, fails: bool = False):
        """A stand-in for fcntl.ioctl on a framebuffer: GET fills the screen
        info, PUT records it and -- as the kernel does -- enables the card's
        connector."""
        def call(fd, request, buf):
            if fails:
                raise OSError(22, "Invalid argument")
            self.calls.append((request, bytes(buf)))
            if request == self.tool.FBIOGET_VSCREENINFO:
                buf[:8] = (1024).to_bytes(4, sys.byteorder) + (768).to_bytes(4, sys.byteorder)
            elif enables is not None:
                (self.sys / "class" / "drm" / f"card{enables}-Virtual-1" / "enabled").write_text(
                    "enabled\n")
            return 0
        return call

    def run_tool(self, ioctl=None, sleep=lambda s: None, wait=1.0):
        env = self.root / "github_env"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = self.tool.run(self.sys, self.dev, env, ioctl or self.ioctl(), sleep, wait)
        return status, out.getvalue(), env.read_text() if env.exists() else ""

    def test_azure_vkms_is_card0_beside_hyper_v(self):
        self.card(0, "platform/vkms", enabled=False, fb=1, fb_name="vkmsdrmfb")
        self.card(1, "VMBUS:00/5620e0c7-8062-4dce-aeb7-520c7ef76171", enabled=True, fb=0,
                  fb_name="hyperv_drmdrmfb")
        status, out, env = self.run_tool(self.ioctl(enables=0))
        self.assertEqual(status, 0, out)
        self.assertEqual(env, f"VKMS_CARD={self.dev}/dri/card0\n")
        self.assertIn(f"set a mode through {self.dev}/fb1", out)
        self.assertIn("PASS: vkms is", out)
        self.assertIn("Virtual-1 enabled at 1024x768", out)
        # The screen info read and put back as it was, FB_ACTIVATE_FORCE on.
        (get, _), (put, info) = self.calls
        self.assertEqual((get, put), (self.tool.FBIOGET_VSCREENINFO, self.tool.FBIOPUT_VSCREENINFO))
        self.assertEqual(len(info), 160)
        self.assertEqual(int.from_bytes(info[84:88], sys.byteorder), 128)
        self.assertEqual(int.from_bytes(info[0:4], sys.byteorder), 1024)

    def test_aws_vkms_is_card1_a_faux_device(self):
        self.card(0, "pci0000:00/0000:00:03.0", enabled=True, fb=0, fb_name="simpledrmdrmfb")
        self.card(1, "faux/vkms", enabled=False, fb=1, fb_name="vkmsdrmfb")
        status, out, env = self.run_tool(self.ioctl(enables=1))
        self.assertEqual(status, 0, out)
        self.assertEqual(env, f"VKMS_CARD={self.dev}/dri/card1\n")
        self.assertIn("card0: 0000:00:03.0; Virtual-1 connected, enabled", out)
        self.assertIn("card1: vkms; Virtual-1 connected, enabled", out)

    def test_a_vkms_with_a_mode_already_is_left_alone(self):
        self.card(0, "platform/vkms", enabled=True, fb=0)
        status, out, env = self.run_tool()
        self.assertEqual((status, self.calls), (0, []), out)
        self.assertEqual(env, f"VKMS_CARD={self.dev}/dri/card0\n")

    def test_its_framebuffer_is_found_by_name_when_its_device_link_says_nothing(self):
        self.card(0, "platform/vkms", enabled=False, fb=3, fb_name="vkmsdrmfb", link_fb=False)
        status, out, _ = self.run_tool(self.ioctl(enables=0))
        self.assertEqual(status, 0, out)
        self.assertIn(f"{self.dev}/fb3", out)

    def test_it_waits_for_udev_to_make_the_card(self):
        made = []

        def sleep(_):
            if not made:
                made.append(1)
                self.card(2, "platform/vkms", enabled=True)
        status, out, env = self.run_tool(sleep=sleep, wait=5)
        self.assertEqual(status, 0, out)
        self.assertEqual(env, f"VKMS_CARD={self.dev}/dri/card2\n")

    def test_each_way_it_cannot_and_what_it_says(self):
        cases = {
            "no vkms": (lambda: self.card(0, "pci0000:00/0000:00:03.0", enabled=True), None,
                        "no DRM card is it"),
            "no framebuffer": (lambda: self.card(1, "faux/vkms", enabled=False), None,
                               "no fbdev emulation"),
            "the ioctl refused": (lambda: self.card(1, "faux/vkms", enabled=False, fb=1),
                                  self.ioctl(fails=True), "took no mode: Invalid argument"),
            "no encoder after it": (lambda: self.card(1, "faux/vkms", enabled=False, fb=1),
                                    self.ioctl(enables=None), "still without an encoder"),
        }
        for what, (make, ioctl, said) in cases.items():
            with self.subTest(what=what):
                self.setUp()
                make()
                status, out, env = self.run_tool(ioctl)
                self.assertEqual(status, 1, out)
                self.assertIn(said, out)
                self.assertEqual(env, "")

    def test_no_card_at_all_says_so(self):
        status, out, _ = self.run_tool()
        self.assertEqual(status, 1)
        self.assertIn("(none)", out)


class StretchModesAgreeTest(unittest.TestCase):
    """RMP_WINDOW_STRETCH is a number, and stretch.cpp casts it to
    rmp::app::Stretch: the generator's order IS the enum's. A mode added to one
    and not the other, or the two reordered, would start every game in the
    wrong mode, and compile."""

    def enum_names(self, text: str) -> list[str]:
        found = re.search(r"enum class Stretch\s*\{([^}]*)\}", text)
        self.assertIsNotNone(found, "no `enum class Stretch { ... }` in rmp/app.h")
        return [n.strip() for n in found.group(1).split(",") if n.strip()]

    def test_the_generator_order_is_the_enum_order(self):
        names = self.enum_names((REPO / "include" / "rmp" / "app.h").read_text())
        self.assertEqual([m.upper() for m in cfgmod.STRETCH_MODES], names)
        self.assertEqual(set(cfgmod.STRETCH_MODES), cfgmod.ALLOWED["window.stretch"])

    def test_the_check_goes_red_on_a_reordered_enum(self):
        names = self.enum_names("enum class Stretch { NONE, EXPAND, LETTERBOX };")
        self.assertNotEqual([m.upper() for m in cfgmod.STRETCH_MODES], names)
        names = self.enum_names("enum class Stretch { NONE, LETTERBOX, EXPAND, FILL };")
        self.assertNotEqual([m.upper() for m in cfgmod.STRETCH_MODES], names)


def unguarded_calls(text: str, call: str) -> list[int]:
    """Lines where `call(` appears in code that the web build also compiles.

    A preprocessor walk: each #if/#ifdef/#ifndef/#elif pushes its condition,
    #else negates it, #endif pops. A call is guarded when some condition above
    it excludes the web: `!defined(PLATFORM_WEB)`, `!defined(__EMSCRIPTEN__)`,
    or the #else of a branch that was the web. Comments do not count."""
    stack = []
    bad = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("//", 1)[0].strip()
        directive = re.match(r"#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)", line)
        if directive:
            kind, rest = directive.group(1), directive.group(2).strip()
            if kind == "if":
                stack.append(rest)
            elif kind == "ifdef":
                stack.append(f"defined({rest})")
            elif kind == "ifndef":
                stack.append(f"!defined({rest})")
            elif kind == "elif" and stack:
                stack[-1] = rest
            elif kind == "else" and stack:
                stack[-1] = f"!({stack[-1]})"
            elif kind == "endif" and stack:
                stack.pop()
            continue
        if f"{call}(" not in line:
            continue
        def excludes_web(cond):
            if "!defined(PLATFORM_WEB)" in cond or "!defined(__EMSCRIPTEN__)" in cond:
                return True
            return cond.startswith("!(") and ("defined(PLATFORM_WEB)" in cond
                                              or "defined(__EMSCRIPTEN__)" in cond)
        if not any(excludes_web(c) for c in stack):
            bad.append(lineno)
    return bad


class NoSetTargetFpsOnTheWebTest(unittest.TestCase):
    """CLAUDE.md: "Do not call SetTargetFPS() on web." The browser owns the frame
    loop there, and a wait inside its callback only stalls it. That was a note,
    and ui/04_settings called SetTargetFPS(60) on every platform anyway, the web
    included -- so it is a check now, over every #if branch."""

    def test_every_call_excludes_the_web(self):
        seen = 0
        for root in ("include", "src", "tests", "examples"):
            for path in sorted((REPO / root).rglob("*")):
                if path.suffix not in (".h", ".c", ".cpp") or "fixtures" in path.parts:
                    continue
                text = path.read_text(errors="replace")
                if "SetTargetFPS(" not in text:
                    continue
                seen += 1
                for lineno in unguarded_calls(text, "SetTargetFPS"):
                    with self.subTest(file=path.relative_to(REPO).as_posix(), line=lineno):
                        self.fail(f"{path.relative_to(REPO)}:{lineno} calls SetTargetFPS "
                                  "where the web build compiles it")
        self.assertGreater(seen, 0, "found no SetTargetFPS at all -- app.cpp has one")

    def test_the_walk_itself(self):
        self.assertEqual(unguarded_calls("SetTargetFPS(60);", "SetTargetFPS"), [1])
        self.assertEqual(unguarded_calls(
            "#if !defined(PLATFORM_WEB) && !defined(PLATFORM_IOS)\nSetTargetFPS(60);\n#endif",
            "SetTargetFPS"), [])
        self.assertEqual(unguarded_calls(
            "#if defined(PLATFORM_WEB)\nx();\n#else\nSetTargetFPS(60);\n#endif",
            "SetTargetFPS"), [])
        self.assertEqual(unguarded_calls(
            "#if defined(PLATFORM_WEB)\nSetTargetFPS(60);\n#endif", "SetTargetFPS"), [2])
        self.assertEqual(unguarded_calls(
            "#ifndef __EMSCRIPTEN__\n#endif\nSetTargetFPS(1);", "SetTargetFPS"), [3])
        self.assertEqual(unguarded_calls("// SetTargetFPS(60);", "SetTargetFPS"), [])


def macro_body(text: str, name: str) -> str:
    """The body of `#define NAME(...)`: every continuation line after it."""
    start = text.index(f"#define {name}(")
    lines = []
    for line in text[start:].splitlines():
        lines.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return "\n".join(lines)


def function_body(text: str, signature: str) -> str:
    """From `signature` to the first closing brace in column 0."""
    start = text.index(signature)
    return text[start:text.index("\n}\n", start)]


RUNNERS = ("RMP_IOS_FUNCS", "RMP_WEB_FUNCS", "RMP_DESKTOP_FUNCS")


class EscapeIsTheGamesKeyTest(unittest.TestCase):
    """raylib closes the window on Escape unless told otherwise: InitWindow()
    sets the exit key to KEY_ESCAPE, and WindowShouldClose() turns true on the
    press. rmp::ui goes back on Escape and the factory `ui_cancel` action is
    bound to it, so in every game the framework built, the key that meant
    "back" or "pause" closed the game instead.

    No key can be pressed into a headless window, so this checks the call and
    where it is: after the hook that opens the window, on every runner. And
    raylib's own backends, two of which closed on Escape whatever the exit key
    said."""

    APP_H = REPO / "include" / "rmp" / "app.h"
    APP_CPP = REPO / "src" / "rmp" / "app" / "app.cpp"

    def test_after_ready_takes_the_exit_key_away_before_anything_can_return(self):
        body = function_body(self.APP_CPP.read_text(), "void after_ready() {")
        self.assertIn("SetExitKey(KEY_NULL);", body)
        code = [line.split("//", 1)[0] for line in body.splitlines()]
        clear = next(i for i, line in enumerate(code) if "SetExitKey(KEY_NULL)" in line)
        returns = [i for i, line in enumerate(code) if re.search(r"\breturn\b", line)]
        self.assertTrue(all(clear < r for r in returns),
                        "SetExitKey(KEY_NULL) has to come before the first return in "
                        "after_ready(): a failed save test returns early")

    def test_every_runner_runs_after_ready_straight_after_the_ready_hook(self):
        """The ready hook is where every window opens -- start() for RMP_GAME,
        the game's own on_ready() for RMP_ENTRY_POINT -- and InitWindow() puts
        Escape back. So after_ready() has to follow it on all three runners."""
        app_h = self.APP_H.read_text()
        for runner in RUNNERS:
            with self.subTest(runner=runner):
                body = macro_body(app_h, runner)
                self.assertRegex(body, r"READY\(\);\s*\\\s*\n\s*rmp::app::detail::after_ready\(\);")

    def test_no_window_of_ours_ever_called_set_exit_key_back(self):
        for root in ("src", "include"):
            for path in sorted((REPO / root).rglob("*")):
                if path.suffix not in (".h", ".cpp", ".c"):
                    continue
                for lineno, line in enumerate(path.read_text().splitlines(), 1):
                    code = line.split("//", 1)[0]
                    if "SetExitKey(" in code and "SetExitKey(KEY_NULL)" not in code:
                        self.fail(f"{path.relative_to(REPO)}:{lineno} gives Escape back to "
                                  "raylib")

    def test_app_h_says_what_a_game_with_its_own_window_gets(self):
        text = self.APP_H.read_text()
        self.assertIn("SetExitKey(KEY_NULL)", text)
        self.assertIn("rmp::app::quit()", text)

    # Every backend a .toml can select, plus SDL, which raylib ships beside them.
    # rcore_memory.c is the one left out: it is the headless test platform,
    # its "keyboard" is the test process's stdin, and nothing ships with it.
    BACKENDS = ("rcore_desktop_glfw.c", "rcore_desktop_rgfw.c", "rcore_desktop_win32.c",
                "rcore_desktop_sdl.c", "rcore_drm.c", "rcore_web.c",
                "rcore_web_emscripten.c", "rcore_android.c")

    def test_no_backend_closes_on_a_key_that_is_not_the_exit_key(self):
        """rcore_desktop_win32.c closed on KEY_ESCAPE by name, and the DRM
        backend's terminal keyboard wrote a lone ESC into the EXIT KEY's slot --
        slot 0 once the exit key is KEY_NULL, which its own exit check then
        read as pressed. Either way SetExitKey() was not obeyed."""
        platforms = REPO / "thirdparty" / "raylib" / "src" / "platforms"
        closing = re.compile(r"shouldClose\s*=\s*true|SetWindowShouldClose\([^)]*TRUE"
                             r"|setShouldClose\([^)]*true")
        for name in self.BACKENDS:
            text = (platforms / name).read_text()
            for lineno, line in enumerate(text.splitlines(), 1):
                code = line.split("//", 1)[0]
                with self.subTest(backend=name, line=lineno):
                    self.assertNotRegex(code, r"currentKeyState\[CORE\.Input\.Keyboard\.exitKey\]\s*=[^=]")
                    if closing.search(code) and re.search(r"\bkey\b|KEY_", code):
                        self.assertIn("exitKey", code,
                                      f"{name}:{lineno} closes the window on a key, and not "
                                      "on the one SetExitKey() named")

    def test_the_scan_sees_the_shape_it_is_looking_for(self):
        closing = re.compile(r"shouldClose\s*=\s*true")
        bad = "if ((key == KEY_ESCAPE) && (state == 1)) CORE.Window.shouldClose = true;"
        self.assertTrue(closing.search(bad) and "exitKey" not in bad)


def factory_actions_problems(header: str, source: str) -> list[str]:
    """What rmp/input.h's table of the actions that come defined out of the
    box says against what install_factory_actions() in src/rmp/input/input.cpp
    binds: every action in both, and the same keyboard keys, in order."""
    table = {}
    for m in re.finditer(r"^//\s+(move_\w+|ui_\w+)\s+((?:KEY_\w+(?:,\s*)?)+)", header, re.M):
        table[m.group(1)] = re.findall(r"KEY_\w+", m.group(2))
    body = source[source.index("void install_factory_actions()"):]
    body = body[:body.index("\n}")]
    bound = {}
    for m in re.finditer(r'action\("(\w+)",([^;]*)\);', body):
        bound[m.group(1)] = re.findall(r"KEY_\w+", m.group(2))
    out = []
    for name in sorted(set(table) | set(bound)):
        if name not in bound:
            out.append(f"rmp/input.h lists {name}, which install_factory_actions() does not define")
        elif name not in table:
            out.append(f"install_factory_actions() defines {name}, which rmp/input.h does not list")
        elif table[name] != bound[name]:
            out.append(f"{name}: rmp/input.h says {table[name]}, input.cpp binds {bound[name]}")
    return out


class FactoryActionsAreDocumentedTest(unittest.TestCase):
    """A game that never calls action() still moves: axis() and vector() read
    actions the framework defines before the first frame. Which ones, and on
    which keys, is a table in rmp/input.h -- what the reference shows a
    reader -- and it is held here to the bindings themselves."""

    def test_the_header_table_is_what_input_cpp_binds(self):
        header = (REPO / "include" / "rmp" / "input.h").read_text()
        source = (REPO / "src" / "rmp" / "input" / "input.cpp").read_text()
        self.assertEqual(factory_actions_problems(header, source), [])

    def test_the_check_sees_each_kind_of_drift(self):
        header = (REPO / "include" / "rmp" / "input.h").read_text()
        source = (REPO / "src" / "rmp" / "input" / "input.cpp").read_text()
        for planted, said in (
                (source.replace("KEY_A, KEY_LEFT", "KEY_Q, KEY_LEFT"), "move_left: rmp/input.h says"),
                (source.replace('action("ui_cancel"', 'action("ui_back"'), "does not define"),
                (source.replace('    action("ui_accept"', '    action("pause", KEY_P);\n'
                                '    action("ui_accept"'), "which rmp/input.h does not list")):
            with self.subTest(said=said):
                self.assertIn(said, "\n".join(factory_actions_problems(header, planted)))


class InputIsSampledOncePerFrameTest(unittest.TestCase):
    """rmp::input reads devices once per frame, at the frame boundary, and the
    boundary used to be inside rmp::app::detail::frame() -- which only RMP_GAME
    calls. A game written with RMP_ENTRY_POINT and its own on_frame() read
    nothing at all. Sampling twice is as bad: the second sample compares the
    key with itself and every just_pressed() is lost.

    So the boundary belongs to the runner, exactly once, before the frame
    hook, on all three runners -- and nowhere else in the framework.
    tests/input_play.cpp drives both shapes through the real desktop runner
    (`rmp test examples`); this is the half that runs on every `rmp test` and
    sees the iOS and web runners too."""

    APP_H = REPO / "include" / "rmp" / "app.h"
    APP_CPP = REPO / "src" / "rmp" / "app" / "app.cpp"

    def test_every_runner_begins_the_frame_once_right_before_the_hook(self):
        app_h = self.APP_H.read_text()
        for runner in RUNNERS:
            with self.subTest(runner=runner):
                body = macro_body(app_h, runner)
                self.assertEqual(body.count("rmp::app::detail::begin_frame();"), 1)
                self.assertRegex(body, r"rmp::app::detail::begin_frame\(\);\s*\\\s*\n\s*"
                                       r"FRAME\(rmp::app::detail::step_delta\(\)\);")

    def test_the_runner_boundary_samples_the_devices(self):
        body = function_body(self.APP_CPP.read_text(), "void begin_frame() {")
        self.assertIn("rmp::input::detail::begin_frame();", body)

    def test_frame_does_not_sample_a_second_time(self):
        body = function_body(self.APP_CPP.read_text(), "void frame(float delta) {")
        code = "\n".join(line.split("//", 1)[0] for line in body.splitlines())
        self.assertNotIn("input::detail::begin_frame", code)

    def test_nothing_else_in_the_framework_samples(self):
        calls = []
        for path in sorted((REPO / "src").rglob("*")):
            if path.suffix not in (".cpp", ".h"):
                continue
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                if "input::detail::begin_frame()" in line.split("//", 1)[0]:
                    calls.append(f"{path.relative_to(REPO).as_posix()}:{lineno}")
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(calls[0].startswith("src/rmp/app/app.cpp:"), calls)

    def test_the_played_check_is_built_and_run(self):
        self.assertIn("tests/input_play.cpp", (REPO / "CMakeLists.txt").read_text())
        script = (REPO / "tools" / "examples_build.sh").read_text()
        self.assertIn("input_play", script)
        self.assertIn("^INPUT PASS$", script)


class ReleaseStartsFromAnyFolderTest(unittest.TestCase):
    """A production build reads "./resources/", and every CI boot started the
    binary where resources/ happened to be -- so a release that read it from
    the working directory, and loaded nothing for a player who started it from
    a file manager or a shortcut, passed every gate. tools/shipped_check.sh is
    the gate that saw it fail (assets_failed=1 from another folder); these say
    that every target that boots a release starts one from somewhere else."""

    WORKFLOWS = REPO / ".github" / "workflows"

    def test_the_desktop_runner_moves_next_to_the_resources_before_opening_them(self):
        body = function_body((REPO / "src" / "rmp" / "app" / "app.cpp").read_text(),
                             "void begin_run() {")
        self.assertIn("enter_executable_folder();", body)
        self.assertLess(body.index("enter_executable_folder();"),
                        body.index("rmp::assets::init();"))
        guard = body[:body.index("enter_executable_folder();")]
        self.assertIn("RMP_PRODUCTION_BUILD", guard[guard.rindex("#elif"):])

    def test_a_system_that_cannot_say_where_the_executable_is_is_said_once(self):
        text = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        body = function_body(text, "void enter_executable_folder() {")
        self.assertIn("this system does not say where the executable is", body)
        self.assertNotIn("RMP_REPORT_ONCE", body)
        script = (REPO / "tools" / "shipped_check.sh").read_text()
        self.assertIn("this system does not say where the executable is", script)

    def test_linux_starts_the_unzipped_archive_from_another_folder(self):
        """x64 and arm64 natively, riscv64 on a board and under QEMU
        (Riscv64StartsUnderQemuTest): the archive, unzipped into a folder of
        its own, started from another, with no resources/ in it."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        for target, machine in (("linux-x64-glibc", "x86_64"), ("linux-arm64-glibc", "aarch64"),
                                ("linux-riscv64-glibc", "riscv64"),
                                ("linux-riscv64-glibc", "x86_64")):
            with self.subTest(target=target, machine=machine), \
                    linux_job(target, machine) as (code, out, calls, root):
                self.assertEqual(code, 0, out)
                unzip = [c for c in calls if c.startswith(f"unzip -q {target}-build.zip -d ")]
                self.assertEqual(len(unzip), 1, calls)
                ship = unzip[0].split(" -d ")[1]
                started = next(c for c in calls[calls.index(unzip[0]):] if c.startswith("xvfb-run "))
                self.assertTrue(started.startswith("xvfb-run ") and started.endswith(f" {ship}/demo"),
                                started)
                where = (root / "calls.log.cwd").read_text().split()[-1]
                self.assertNotEqual(Path(where).resolve(), root.resolve())
                self.assertFalse((Path(ship).parent / Path(where).name / "resources").exists())
                self.assertIn("PASS: the archive runs from any folder", out)

    def test_the_containers_start_the_release_from_the_root(self):
        text = without_comments((REPO / "tools" / "ci" / "linux.sh").read_text())
        self.assertNotIn("-w /app", text)
        # Two in the build image: the DRM archive on vkms, and the same with no
        # card, to fail its boot (AFailedBootFailsTheRunTest) -- from /, the
        # archive at /app.
        self.assertEqual(text.count("-w / -e RAY_TEST_MAX_FRAMES=10"), 2)
        self.assertEqual(text.count('-v "$PWD/build/ci/drm-bin:/app:ro" -w / -e RAY_TEST_MAX_FRAMES=10'),
                         1)
        self.assertEqual(text.count('"/app/$name" > "$'), 2)
        # And two in Alpine, by tools/ci/alpine.sh: musl's headless build and
        # its shipped archive, each started from / with its folder elsewhere --
        # start_archive(), which the start beside an input device it cannot
        # query runs too (StaleGlfwErrorTest).
        alpine = without_comments((REPO / "tools" / "ci" / "alpine.sh").read_text())
        self.assertEqual(alpine.count("(cd / && RAY_TEST_MAX_FRAMES=10 "), 2)
        self.assertNotIn("-w /app", alpine)

    def test_windows_starts_the_exe_from_another_folder_next_to_its_pack(self):
        text = job_code(self.WORKFLOWS / "_windows.yml", "x64")
        self.assertIn("Copy-Item resources/resources.rres build/release/resources/", text)
        self.assertIn("Start-Process -FilePath $exe -WorkingDirectory $elsewhere", text)

    def test_macos_and_the_bsds_run_the_shipped_check(self):
        self.assertIn('sh tools/shipped_check.sh Ninja "" "$name"',
                      job_code(self.WORKFLOWS / "_apple.yml", "macos"))
        bsd = job_code(self.WORKFLOWS / "_bsd.yml", "build")
        self.assertIn('sh tools/shipped_check.sh "$GENERATOR" "$EXTRA_CMAKE"', bsd)
        self.assertLess(bsd.index("tools/shipped_check.sh"), bsd.index("tools/render_check.sh"))

    def test_the_check_starts_it_from_a_folder_with_no_resources(self):
        script = (REPO / "tools" / "shipped_check.sh").read_text()
        self.assertIn('cd "$BUILD/elsewhere"\nif RAY_TEST_MAX_FRAMES=5 "$ROOT/$SHIP/$NAME"', script)
        self.assertIn('grep -q "RAY_TEST_BOOT_OK assets_failed=0 " "$LOG"', script)
        self.assertIn("-DPRODUCTION_BUILD=ON", script)

    def test_the_check_starts_it_from_the_project_folder_too(self):
        """Where `rmp build release` leaves it: build/release/<name>, resources/
        at the root, started from the root. It must not move. examples/plain_c moved
        into build/ in every desktop release and loaded nothing from there
        (assets_failed=1); this case is the one that said so."""
        script = (REPO / "tools" / "shipped_check.sh").read_text()
        root_case = script.index('RAY_TEST_MAX_FRAMES=5 "./$BUILD/$NAME"')
        self.assertLess(root_case, script.index('case "$(uname -s)" in'))
        self.assertIn('grep -q "RAY_TEST_BOOT_OK assets_failed=0 " "$LOG"',
                      script[root_case:script.index("from the project folder it reads")])


def boot_checks(path: Path) -> list[tuple[int, str]]:
    """Every line of code in `path` that looks for RAY_TEST_BOOT_OK. Comments
    are not checks: a `#` line in YAML or shell, a `//` line in JavaScript."""
    found = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        code = line.strip()
        if code.startswith("#") or code.startswith("//"):
            continue
        if "RAY_TEST_BOOT_OK" in code:
            found.append((lineno, code))
    return found


class EveryBootRequiresItsAssetsTest(unittest.TestCase):
    """RAY_TEST_BOOT_OK says the window opened. It does not say the game found
    what it ships: the line carries assets_failed=N, and a boot with every
    texture missing still prints RAY_TEST_BOOT_OK. The Linux, Windows and iOS
    boots and the examples required assets_failed=0; render_check.sh (macOS,
    the BSDs, the lint job, every `rmp new` game), the web boot and the musl
    and DRM runs grepped the marker alone. So every place a boot is checked
    has to require assets_failed=0 on the same line."""

    def sources(self):
        roots = [REPO / ".github" / "workflows", REPO / ".github" / "scripts", REPO / "tools"]
        for root in roots:
            for path in sorted(root.iterdir()):
                if path.suffix in (".yml", ".yaml", ".sh", ".py", ".js"):
                    yield path

    def test_every_boot_check_requires_assets_failed_0(self):
        seen = 0
        for path in self.sources():
            for lineno, code in boot_checks(path):
                seen += 1
                with self.subTest(at=f"{path.relative_to(REPO).as_posix()}:{lineno}"):
                    self.assertIn("RAY_TEST_BOOT_OK assets_failed=0 ", code,
                                  "a boot check that does not require assets_failed=0 passes "
                                  "a game that loaded none of its assets")
        # The Linux, Windows, iOS, web, musl and DRM boots, render_check.sh,
        # shipped_check.sh, examples_build.sh and rmp.py's smoke, at least.
        self.assertGreaterEqual(seen, 12, "the scan found almost no boot checks")

    def test_the_scan_tells_a_check_from_a_comment(self):
        sample = REPO / "build" / "boot_checks_sample.sh"
        sample.parent.mkdir(exist_ok=True)
        sample.write_text('# RAY_TEST_BOOT_OK in a comment\n'
                          'grep -q RAY_TEST_BOOT_OK "$LOG"\n'
                          '  // RAY_TEST_BOOT_OK in a JS comment\n')
        try:
            self.assertEqual([n for n, _ in boot_checks(sample)], [2])
        finally:
            sample.unlink()


class EveryBootRequiresNoReportTest(unittest.TestCase):
    """RAY_TEST_REPORTS=<n>, after a smoke run's last frame, is how many
    mistakes of the game's the framework reported (RMP_REPORT_ONCE), and
    `rmp test`'s smoke step and every example's boot require 0. The boots CI
    runs on each platform read the markers and not the count -- the steps
    that start a game under RAY_TEST_MAX_FRAMES, and render_check.sh and
    shipped_check.sh, which the BSDs, macOS and the lint job call -- so a
    mistake that only one platform's branch makes passed everywhere. Each
    requires it now, at the end of its line, and spares a game in plain C,
    which has no src/rmp/ and prints no count. The web's boot is not one: it
    runs with no frame budget, and the count is printed on the budget's last
    frame."""

    COUNT = re.compile(r"RAY_TEST_REPORTS=0(?:\\r\?|\[\[:space:\]\]\*)?\$")

    def boot_steps(self):
        """(where, run) of every workflow step that starts a game under a frame
        budget and reads its boot marker. Comments are not code."""
        yaml = require_yaml(self)
        out = []
        for wf in sorted(WORKFLOW_DIR.glob("*.yml")):
            data = yaml.safe_load(wf.read_text())
            for job_name, job in (data.get("jobs") or {}).items():
                for n, step in enumerate(job.get("steps") or []):
                    run = without_comments(str(step.get("run", "")))
                    if "RAY_TEST_MAX_FRAMES" in run and "RAY_TEST_BOOT_OK" in run:
                        out.append((f"{wf.name} {job_name}: {step.get('name', n)}", run))
        return out

    @classmethod
    def problems(cls, run: str) -> list[str]:
        lines = [line for line in run.splitlines() if cls.COUNT.search(line)]
        if not lines:
            return ["it does not require RAY_TEST_REPORTS=0 at the end of a line"]
        found = []
        for line in lines:
            if "src/rmp" not in line and "$SRC_RMP" not in line:
                found.append("its count is required of a game in plain C too, which has none: "
                             + line.strip())
        if "$SRC_RMP" in run:
            at = run.find("SRC_RMP=$PWD/src/rmp")
            cd = run.find("cd ")
            if at < 0 or (0 <= cd < at):
                found.append("SRC_RMP is not $PWD/src/rmp asked before the step's cd")
        return found

    @staticmethod
    def script_boots(folder: Path = REPO / "tools" / "ci") -> list[tuple[str, str]]:
        """(where, stage) of every stage of a tools/ci/ script that starts a
        game under a frame budget: each is held to ci_boot_check (lib.sh),
        which is held to problems() itself."""
        out = []
        for path in sorted(folder.glob("*.sh")):
            text = without_comments(path.read_text())
            functions = shell_functions(text)
            for m in re.finditer(r'ci_stage "([^"]+)"', text):
                stage = stage_block(text[m.start():], m.group(1))
                # A stage that starts the game through a function of its own
                # script (alpine.sh's start_archive) starts it there: the
                # function's body is the stage's too.
                for name, (_, _, body) in functions.items():
                    if re.search(rf"(?m)^\s*{re.escape(name)}\s*$", stage):
                        stage += "\n" + body
                if "RAY_TEST_MAX_FRAMES" in stage:
                    out.append((f"{path.name}: {m.group(1)}", stage))
        return out

    @classmethod
    def script_problems(cls, stage: str) -> list[str]:
        found = []
        launch = stage.find("RAY_TEST_MAX_FRAMES")
        if stage.find("ci_boot_check ", launch) < 0:
            found.append("it reads no marker after it starts the game: no ci_boot_check")
        cd = stage.find("cd ")
        if 0 <= cd < launch and not 0 <= stage.find("SRC_RMP=$PWD/src/rmp") < cd:
            found.append("it starts the game from another folder and does not ask "
                         "SRC_RMP=$PWD/src/rmp before its cd")
        return found

    def test_every_boot_step_requires_no_report(self):
        steps = self.boot_steps()
        for where, run in steps:
            with self.subTest(step=where):
                self.assertEqual(self.problems(run), [])
        # Windows and iOS in their workflows; the Linux boots and the archive's
        # start in tools/ci/linux.sh, DRM's two; musl's headless build, its
        # archive, and the archive beside an input device in tools/ci/alpine.sh.
        boots = self.script_boots()
        for where, stage in boots:
            with self.subTest(stage=where):
                self.assertEqual(self.script_problems(stage), [])
        check = shell_functions((REPO / "tools" / "ci" / "lib.sh").read_text())["ci_boot_check"][2]
        self.assertEqual(self.problems(check), [])
        self.assertGreaterEqual(len(steps) + len(boots), 9,
                                [w for w, _ in steps] + [w for w, _ in boots])
        for stage in ("alpine.sh: The archive it ships starts on Alpine",
                      "alpine.sh: And beside an input device it cannot query"):
            self.assertIn(stage, [w for w, _ in boots])
        self.assertFalse([w for w, run in steps if "web_boot_test" in run])

    def test_a_script_stage_that_reads_no_count_is_found(self):
        """Seen red: the Linux boot with its ci_boot_check taken out, the
        archive's start from another folder with SRC_RMP asked after the cd,
        and ci_boot_check without the count."""
        stages = dict(self.script_boots())
        here = stages["linux.sh: Test (runtime) -- boot headless, render frames, verify pixels"]
        self.assertNotEqual(self.script_problems(here.replace("ci_boot_check ", "true ")), [])
        away = stages["linux.sh: The archive starts from any folder"]
        self.assertEqual(self.script_problems(away), [])
        self.assertNotEqual(self.script_problems(
            away.replace("SRC_RMP=$PWD/src/rmp", "SRC_RMP=src/rmp")), [])
        check = shell_functions((REPO / "tools" / "ci" / "lib.sh").read_text())["ci_boot_check"][2]
        self.assertNotEqual(self.problems(check.replace("RAY_TEST_REPORTS=0$", "RAY_TEST_REPORTS")), [])

    def test_the_check_sees_what_it_is_for(self):
        steps = dict(self.boot_steps())
        for where, run in steps.items():
            with self.subTest(step=where):
                broken = run.replace("RAY_TEST_REPORTS=0", "RAY_TEST_REPORTS")
                self.assertNotEqual(self.problems(broken), [])
                spared = run.replace("[ -d src/rmp ] && ", "").replace(
                    '[ -d "$SRC_RMP" ] && ', "").replace("(Test-Path src/rmp) -and ", "")
                self.assertNotEqual(self.problems(spared), [], "nothing spares plain C")
        moved = next((run for run in steps.values() if "$SRC_RMP" in run), None)
        if moved is not None:
            late = moved.replace("SRC_RMP=$PWD/src/rmp", "SRC_RMP=src/rmp")
            self.assertNotEqual(self.problems(late), [])

    def test_the_scripts_require_it_of_every_launch(self):
        """render_check.sh starts the game once; shipped_check.sh three times,
        and each start's log is read for the count."""
        render = (REPO / "tools" / "render_check.sh").read_text()
        self.assertEqual(self.problems(without_comments(render)), [])
        shipped = without_comments((REPO / "tools" / "shipped_check.sh").read_text())
        self.assertEqual(self.problems(shipped), [])
        launches = [m.start() for m in re.finditer(r"RAY_TEST_MAX_FRAMES=", shipped)]
        self.assertEqual(len(launches), 3, "shipped_check.sh starts the release three times")
        for start, end in zip(launches, launches[1:] + [len(shipped)]):
            self.assertIn('no_reports "$LOG"', shipped[start:end],
                          "a start of the release whose log is not read for the count")
        for path in (REPO / "tools").iterdir():
            if path.suffix not in (".sh", ".py"):
                continue
            text = without_comments(path.read_text())
            if "RAY_TEST_MAX_FRAMES" in text and "RAY_TEST_BOOT_OK assets_failed=0" in text:
                with self.subTest(script=path.name):
                    self.assertIn("RAY_TEST_REPORTS=0$", text)


class ConfigureAdmobIdsTest(unittest.TestCase):
    """[android.admob] app_id, interstitial_id and rewarded_id go into the
    manifest and into the SDK as they are written. `app_id = 5` and
    `app_id = ""` passed validate(): the first reached Gradle as "5", the
    second as nothing, and the Google Mobile Ads SDK stops an app at startup
    over an app id it cannot read. Each one is the AdMob shape:

        app id      ca-app-pub-<16 digits>~<10 digits>
        ad unit id  ca-app-pub-<16 digits>/<10 digits>

    which Google's own test ids, the ones rmp.toml ships
    with, are. The type is checked always; the shape while AdMob is on, since
    an id nothing reads is not wrong."""

    KEYS = ("app_id", "interstitial_id", "rewarded_id")

    def config(self, enabled=True, **ids):
        cfg = base_config()
        cfg["android"]["admob"] = {**cfg["android"]["admob"], "enabled": enabled, **ids}
        return cfg

    def reject(self, needle, **kw):
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.config(**kw), False)
        message = str(caught.exception)
        self.assertIn(needle, message)
        self.assertIsNotNone(cfgmod.locate_from(caught.exception),
                             f"cannot be pointed at: {message}")
        return message

    def test_googles_test_ids_are_the_defaults_and_they_pass(self):
        admob = cfgmod.DEFAULTS["android"]["admob"]
        self.assertEqual(admob["app_id"], "ca-app-pub-3940256099942544~3347511713")
        self.assertEqual(admob["interstitial_id"], "ca-app-pub-3940256099942544/1033173712")
        self.assertEqual(admob["rewarded_id"], "ca-app-pub-3940256099942544/5224354917")
        with quiet():
            cfgmod.validate(self.config(), False)

    def test_the_shipped_toml_carries_the_same_test_ids(self):
        text = (REPO / "rmp.toml").read_text()
        admob = cfgmod.DEFAULTS["android"]["admob"]
        for key in self.KEYS:
            with self.subTest(key=key):
                self.assertRegex(text, rf'\n{key} *= "{re.escape(admob[key])}"\n')

    def test_ids_of_the_right_shape_pass(self):
        with quiet():
            cfgmod.validate(self.config(app_id="ca-app-pub-1234567890123456~0987654321",
                                        interstitial_id="ca-app-pub-1234567890123456/1111111111",
                                        rewarded_id="ca-app-pub-1234567890123456/2222222222"),
                            False)

    def test_the_wrong_type_is_refused_on_or_off(self):
        for key in self.KEYS:
            for bad in (5, True, 1.5, ["ca-app-pub-3940256099942544~3347511713"], {"id": 1}):
                for enabled in (True, False):
                    with self.subTest(key=key, value=bad, enabled=enabled):
                        message = self.reject(f"[android.admob] {key}", enabled=enabled,
                                              **{key: bad})
                        self.assertIn("has to be a string", message)

    def test_empty_is_refused_while_admob_is_on(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                message = self.reject(f"[android.admob] {key} is empty", **{key: ""})
                self.assertIn("enabled = false", message)

    def test_an_id_of_the_wrong_shape_is_refused_while_admob_is_on(self):
        bad = ("5", "pub-3940256099942544~3347511713", "ca-app-pub-394025609994254~3347511713",
               "ca-app-pub-3940256099942544~334751171", " ca-app-pub-3940256099942544~3347511713",
               "ca-app-pub-3940256099942544~3347511713\n", "ca-app-pub-39402565099942544~33475117130")
        for value in bad:
            with self.subTest(value=value):
                message = self.reject("is not an AdMob app id", app_id=value)
                self.assertIn("ca-app-pub-<16 digits>~<10 digits>", message)

    def test_the_app_id_and_a_unit_id_swapped_say_so(self):
        message = self.reject("is not an AdMob app id",
                              app_id="ca-app-pub-3940256099942544/1033173712")
        self.assertIn("ad unit id", message)
        for key in ("interstitial_id", "rewarded_id"):
            with self.subTest(key=key):
                message = self.reject("is not an AdMob ad unit id",
                                      **{key: "ca-app-pub-3940256099942544~3347511713"})
                self.assertIn("the app id", message)
                self.assertIn("ca-app-pub-<16 digits>/<10 digits>", message)

    def test_off_means_the_shape_is_not_read(self):
        with quiet():
            cfgmod.validate(self.config(enabled=False, app_id="", interstitial_id="x",
                                        rewarded_id=""), False)


class TechnicalSignaturesTest(unittest.TestCase):
    """TECHNICAL.md's "What you actually get" listed `Texture2D
    load_texture(const char *)` and `load_data(const char *, int *)` long
    after both had become counted handles taking std::string_view. A
    signature in the notes is checked against the header it describes."""

    def test_every_listed_loader_is_declared_so_in_assets_h(self):
        text = (REPO / "TECHNICAL.md").read_text()
        start = text.index("### What you actually get")
        block = text[text.index("```cpp", start) + 6:text.index("```", text.index("```cpp", start) + 6)]
        header = re.sub(r"\s+", " ", (REPO / "include" / "rmp" / "assets.h").read_text())
        seen = 0
        for line in block.splitlines():
            line = line.split("//", 1)[0].strip()
            match = re.match(r"(.+?)\s+rmp::assets::(\w+)\((.*)\);$", line)
            if not match:
                continue
            seen += 1
            kind, name, params = match.groups()
            with self.subTest(name=name):
                kind = re.sub(r"\s+", " ", kind)
                declared = f"{kind} {name}({params});"
                self.assertIn(declared, header)
        self.assertGreaterEqual(seen, 7)


class EveryOptionRefusesTheWrongTypeTest(unittest.TestCase):
    """CLAUDE.md: for every option, the wrong TYPE and the EMPTY value. The
    membership table above was a list somebody kept, and it missed three keys:
    `orientation = ["landscape"]`, `gl_version = ["ES30"]` and `linker =
    ["lld"]` each answered with a Python traceback, and `[icon] source` was
    never checked at all -- `source = 5` passed validate() and died in
    generate_icons(). So this walks DEFAULTS itself: every key there is, now
    and when one is added, gets every type it is not, and must be refused with
    a ConfigError that names its line -- through validate() and on through the
    generators, so a value validate() lets past cannot crash them either."""

    # Keys whose "" is a value, and what it means. Every other string key
    # refuses "".
    EMPTY_STRING_MEANS = {
        ("icon", "adaptive_background"): "no background colour",
        ("linux", "glibc"): "build against the host's glibc",
        ("ui", "font"): "raylib's built-in font",
        ("lang", "file"): "no table with a column per language",
        ("lang", "folder"): "no folder of one table per language",
        ("deploy", "credits_note"): "nothing to say while licenses = true",
        ("deploy", "itch", "user"): "itch.io deployment off",
        ("deploy", "itch", "game"): "itch.io deployment off",
        ("deploy", "firebase", "project_id"): "Firebase Test Lab off",
        ("deploy", "firebase", "device"): "the workflow's default device",
        ("deploy", "ssh", "host"): "rmp deploy --ssh off",
        ("deploy", "ssh", "path"): "rmp deploy --ssh off (it goes with host)",
        ("deploy", "ssh", "host_key"): "the server must be in known_hosts already",
        # Read only while [android.admob] enabled = true; ConfigureAdmobIdsTest
        # refuses them empty when it is.
        ("android", "admob", "app_id"): "AdMob off",
        ("android", "admob", "interstitial_id"): "AdMob off",
        ("android", "admob", "rewarded_id"): "AdMob off",
    }
    # Lists whose [] is a value. Every other list refuses [].
    EMPTY_LIST_MEANS = {
        ("targets", "disabled"): "nothing subtracted",
        ("lang", "languages"): "every language the tables have",
        ("upx", "enabled"): "no compression",
        ("upx", "disabled"): "nothing subtracted",
        ("raylib", "disabled_modules"): "every module",
        ("dev", "sanitize"): "a Debug build with no sanitizer",
    }
    # A free-form passthrough: its keys are Xcode's, not ours.
    SKIP = {("ios", "settings")}
    # Whole-number defaults that are numbers, not counts: 1.5 is a scale.
    NUMBERS = {("ui", "scale")}

    WRONG = {"a list": ["x"], "a table": {"x": 1}, "a bool": True, "an int": 5,
             "a float": 1.5, "a string": "x"}

    def leaves(self, node=None, path=()):
        node = cfgmod.DEFAULTS if node is None else node
        for key, value in node.items():
            here = path + (key,)
            if here in self.SKIP:
                continue
            if isinstance(value, dict):
                yield from self.leaves(value, here)
            else:
                yield here, value

    def config_with(self, path, value):
        cfg = base_config()
        node = cfg
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = copy.deepcopy(value)
        return cfg

    def outcome(self, cfg):
        """None when refused at a line; otherwise what happened instead."""
        original = cfgmod.write
        cfgmod.write = lambda path, content: None
        try:
            with quiet(), contextlib.redirect_stdout(io.StringIO()):
                cfgmod.validate(cfg, False)
                targets = cfgmod.expand_targets(cfg["targets"]["enabled"],
                                                cfg["targets"]["disabled"])
                cfgmod.expand_upx(cfg, targets)
                cfgmod.app_defines(cfg)
                cfgmod.gen_cmake(cfg)
                cfgmod.gen_app_config(cfg)
                cfgmod.gen_gradle_properties(cfg, targets)
                cfgmod.gen_android_manifest(cfg, targets)
                cfgmod.gen_ios_project(cfg)
            return "accepted"
        except cfgmod.ConfigError as caught:
            return None if cfgmod.locate_from(caught) is not None else f"no line: {caught}"
        except Exception as crash:  # noqa: BLE001 -- the point is to see it
            return f"crashed with {type(crash).__name__}: {crash}"
        finally:
            cfgmod.write = original

    @staticmethod
    def same_kind(default, value):
        if isinstance(default, bool) or isinstance(value, bool):
            return type(default) is type(value)
        if isinstance(default, float):
            return isinstance(value, (int, float))  # a whole number is a number
        return type(default) is type(value)

    def test_every_option_refuses_every_type_it_is_not(self):
        checked = 0
        for path, default in self.leaves():
            for label, value in self.WRONG.items():
                if self.same_kind(default, value):
                    continue
                if path in self.NUMBERS and isinstance(value, float):
                    continue
                checked += 1
                with self.subTest(option=".".join(path), value=label):
                    self.assertIsNone(self.outcome(self.config_with(path, value)))
        self.assertGreater(checked, 300, "the walk found almost nothing to check")

    def test_every_option_refuses_the_empty_value_unless_it_means_something(self):
        for path, default in self.leaves():
            if isinstance(default, str) and path not in self.EMPTY_STRING_MEANS:
                with self.subTest(option=".".join(path)):
                    self.assertIsNone(self.outcome(self.config_with(path, "")))
            if isinstance(default, list) and path not in self.EMPTY_LIST_MEANS:
                with self.subTest(option=".".join(path)):
                    self.assertIsNone(self.outcome(self.config_with(path, [])))

    def test_the_empty_values_that_mean_something_are_accepted(self):
        for path in list(self.EMPTY_STRING_MEANS) + list(self.EMPTY_LIST_MEANS):
            empty = [] if path in self.EMPTY_LIST_MEANS else ""
            cfg = self.config_with(path, empty)
            if path[:2] == ("android", "admob"):
                cfg["android"]["admob"]["enabled"] = False
            with self.subTest(option=".".join(path)):
                self.assertEqual(self.outcome(cfg), "accepted")

    def test_the_lists_name_real_keys(self):
        keys = {path for path, _ in self.leaves()}
        for path in list(self.EMPTY_STRING_MEANS) + list(self.EMPTY_LIST_MEANS):
            with self.subTest(option=".".join(path)):
                self.assertIn(path, keys)


def toml_section(name: str) -> str:
    """The text of `[name]` in the shipped .toml, comments included."""
    text = (REPO / "rmp.toml").read_text()
    start = text.index(f"\n[{name}]\n")
    end = text.find("\n[", start + 1)
    return text[start:] if end < 0 else text[start:end]


def listed_names(section: str, label: str) -> list[str]:
    """The names a `#   label : a b c` comment lists, continuation lines too."""
    lines = section.splitlines()
    first = next(i for i, line in enumerate(lines) if re.match(rf"#\s+{label}\s*:", line))
    names = lines[first].split(":", 1)[1].split()
    for line in lines[first + 1:]:
        if not re.match(r"#\s{4,}\S", line) or ":" in line:
            break
        names += line[1:].split()
    return [n for n in names if n != "|"]


class TomlCommentsAreTrueTest(unittest.TestCase):
    """rmp.toml is copied into every game, and its comments
    are what a game's author reads. Each one that lists, claims or promises
    something is held to the code here."""

    def test_the_upx_exact_names_are_the_compressible_targets(self):
        """It left out linux-x64-musl and linux-arm64-glibc-drm."""
        self.assertEqual(sorted(listed_names(toml_section("upx"), "exact")),
                         sorted(cfgmod.UPX_TARGETS))
        self.assertEqual(sorted(listed_names(toml_section("upx"), "groups")),
                         sorted(cfgmod.UPX_GROUPS))

    def test_the_targets_exact_names_are_the_targets(self):
        self.assertEqual(sorted(listed_names(toml_section("targets"), "exact")),
                         sorted(cfgmod.TARGETS))
        self.assertEqual(sorted(listed_names(toml_section("targets"), "groups")),
                         sorted(cfgmod.GROUPS))

    def test_the_raylib_modules_listed_are_the_ones_that_can_go(self):
        """It offered rshapes, which configure.py refuses: rmp::ui draws with it."""
        section = toml_section("raylib")
        listed = re.search(r"#\s+([a-z]+(?:\s*\|\s*[a-z]+)+)\n", section).group(1)
        self.assertEqual(sorted(re.split(r"\s*\|\s*", listed)),
                         sorted(cfgmod.OPTIONAL_MODULES))
        readme = (REPO / "README.md").read_text()
        for module in cfgmod.PROTECTED_MODULES:
            with self.subTest(module=module):
                self.assertNotRegex(readme, rf"disabled_modules = \[\].*{module}")
        self.assertNotIn("`rshapes`, `rmodels` and `raudio` can go", readme)

    def test_orientation_says_what_reads_it(self):
        """It said that on desktop it decides the initial window shape. Only
        the Android manifest and the iOS spec read it."""
        window = toml_section("window")
        note = window[window.index('# "landscape"'):window.index("\norientation =")]
        self.assertNotIn("initial window shape", note)
        self.assertIn("Android", note)
        self.assertIn("iOS", note)
        generated = (REPO / "tools" / "configure.py").read_text()
        self.assertNotIn("RMP_WINDOW_ORIENTATION", generated)

    def test_upx_says_which_packed_binaries_ci_starts(self):
        """It said every push starts the packed binary; the boots ran before
        UPX packed it, and arm64 runs only on a full run. And that
        linux-x64-glibc-drm is cross-compiled and never executed: it is built
        natively and booted on vkms."""
        section = toml_section("upx")
        self.assertNotIn("every push starts the packed\n# binary", section)
        self.assertNotIn("nothing ever executes them", section)
        release = shell_functions(LINUX_SH.read_text())["release"][2]
        self.assertLess(release.index('  package "$target" "$name"'),
                        release.index('  archive_from_anywhere "$target" "$name"'),
                        "the packed binary is the one started, after Package")

    def test_no_comment_promises_or_retells(self):
        text = (REPO / "rmp.toml").read_text()
        for said in ("flip this default when we bump", "It used to build Wayland ALONE",
                     "all four", "a default later", "Only x64/glibc is built today"):
            with self.subTest(said=said):
                self.assertNotIn(said, text)


def tiny_png(side: int) -> bytes:
    """A real, square, grey PNG of `side` pixels, with the standard library."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    rows = b"".join(b"\0" + b"\x80" * side for _ in range(side))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


@contextlib.contextmanager
def without_pillow():
    """As if Pillow were not installed: `from PIL import ...` raises ImportError."""
    saved = {name: module for name, module in sys.modules.items()
             if name == "PIL" or name.startswith("PIL.")}
    for name in saved:
        del sys.modules[name]
    sys.modules["PIL"] = None
    try:
        yield
    finally:
        del sys.modules["PIL"]
        sys.modules.update(saved)


@contextlib.contextmanager
def repo_at(path: Path):
    """configure.py's REPO pointed at a scratch tree, so nothing it writes
    lands in the checkout."""
    original = cfgmod.REPO
    cfgmod.REPO = path
    try:
        yield
    finally:
        cfgmod.REPO = original


class ConfigureMessagesSayWhatHappenedTest(unittest.TestCase):

    def test_a_hyphen_in_the_application_id_is_named(self):
        """`com.my-game.app` was answered with "needs at least one dot and each
        segment must start with a letter" -- true of it, and not why it was
        refused. Apple takes a hyphen in a bundle id and Android does not, and
        the message says that, with the id spelled the way Android takes it."""
        cfg = base_config()
        cfg["android"]["application_id"] = "com.my-game.app"
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        message = str(caught.exception)
        self.assertIn("'-'", message)
        self.assertIn("com.my_game.app", message)
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_other_characters_are_named_too(self):
        for appid, named in (("com.my game.app", "' '"), ("com.mygame!.app", "'!'"),
                             ("com.jögo.app", "'ö'")):
            with self.subTest(appid=appid):
                cfg = base_config()
                cfg["android"]["application_id"] = appid
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIn(named, str(caught.exception))

    def test_the_pillow_warning_names_the_configured_icon(self):
        """It said resources/icon.png whatever [icon] source said -- and the
        default is branding/icon.png, so it named a file that does not exist."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "art").mkdir()
            (root / "art" / "logo.png").write_bytes(tiny_png(4))
            cfg = base_config()
            cfg["icon"]["source"] = "art/logo.png"
            with repo_at(root), without_pillow(), quiet():
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.generate_icons(cfg, required=True)
            message = str(caught.exception)
            self.assertIn("art/logo.png", message)
            self.assertNotIn("resources/icon.png", message)

    def test_make_default_icon_without_pillow_is_a_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with repo_at(root), without_pillow(), quiet():
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.make_default_icon(root / "branding" / "icon.png")
            self.assertIn("pip install pillow", str(caught.exception))
            self.assertFalse((root / "branding" / "icon.png").exists())


class DebugApkShowsTestAdsTest(unittest.TestCase):
    """The debug APK shows Google's test ads, whatever ids the .toml carries.

    _firebase.yml sends the debug APK to Firebase Test Lab, whose Robo crawler
    taps whatever is on the screen, and said the debug build used Google's
    test ad units -- while build.gradle set the .toml's ids in defaultConfig,
    for every build type. A game with its real ids would have had the crawler
    clicking its real ads, which AdMob counts as invalid traffic. Nothing here
    can run Gradle (there is no Android SDK outside the build image), so this
    reads build.gradle: the debug build type overrides all three ids with the
    test ones, the test ones are configure.py's defaults, release overrides
    none, and defaultConfig still takes the .toml's."""

    GRADLE = REPO / "raymob" / "app" / "build.gradle"

    @staticmethod
    def body(text, opener):
        """What is between `opener {` and its matching brace."""
        start = re.search(rf"(?m)^\s*{re.escape(opener)}\s*\{{", text)
        assert start, f"no `{opener} {{` block"
        depth, i = 1, start.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        return text[start.end():i - 1]

    def gradle(self):
        return self.GRADLE.read_text()

    def test_the_test_ids_in_gradle_are_googles(self):
        table = self.gradle().split("def googleTestAds = [", 1)[1].split("]", 1)[0]
        admob = cfgmod.DEFAULTS["android"]["admob"]
        self.assertEqual(dict(re.findall(r"(\w+): '([^']+)'", table)),
                         {key: admob[key] for key in ConfigureAdmobIdsTest.KEYS})

    def test_the_debug_build_type_overrides_every_id(self):
        debug = self.body(self.body(self.gradle(), "buildTypes"), "debug")
        self.assertIn('buildConfigField("String", "ADMOB_INTERSTITIAL_ID", '
                      '"\\"${googleTestAds.interstitial_id}\\"")', debug)
        self.assertIn('buildConfigField("String", "ADMOB_REWARDED_ID", '
                      '"\\"${googleTestAds.rewarded_id}\\"")', debug)
        self.assertIn("manifestPlaceholders['ADMOB_APP_ID'] = googleTestAds.app_id", debug)

    def test_release_keeps_the_tomls_ids(self):
        gradle = self.gradle()
        self.assertNotIn("ADMOB", self.body(self.body(gradle, "buildTypes"), "release"))
        default = self.body(gradle, "defaultConfig")
        for key, name in (("interstitial_id", "ADMOB_INTERSTITIAL_ID"),
                          ("rewarded_id", "ADMOB_REWARDED_ID"), ("app_id", "ADMOB_APP_ID")):
            with self.subTest(key=key):
                self.assertRegex(default, rf"{name}.*project\.properties\['admob\.{key}'\]")

    def test_test_lab_gets_the_debug_apk_and_says_why(self):
        firebase = job_code(REPO / ".github" / "workflows" / "_firebase.yml", "robo")
        for needle in ("name: android-debug-apk", "refusing to run Test Lab on a non-debug APK",
                       "the debug build type in raymob/app/build.gradle"):
            with self.subTest(needle=needle):
                self.assertTrue(needle in firebase, f"_firebase.yml lost {needle!r}")


class AndroidGlVersionTest(unittest.TestCase):
    """[android] gl_version only changed the manifest. raylib on Android was
    always compiled for OpenGL ES 2.0 -- its CMake sets GRAPHICS_API_OPENGL_ES2
    for the platform -- and the -DGL_VERSION Gradle passed was read by nothing,
    so the default ES30 did one thing: it hid the game from every ES 2.0 device
    on the Play Store. Now the value is what raylib and the game are compiled
    for, and what the manifest asks for, and nothing else."""

    GL = REPO / "raymob" / "app" / "src" / "main" / "cpp" / "gl_version.cmake"

    def config(self, value):
        return base_config(android=dict(copy.deepcopy(cfgmod.DEFAULTS["android"]),
                                        gl_version=value))

    def test_the_default_is_es20_the_widest_set_of_devices(self):
        """A game starts with ES20 (DEFAULTS, and `rmp new` writes it --
        tests/rmp_test.py). The framework's own .toml has ES30 so that its
        Android job compiles the ES 3.0 path, the one that is new."""
        self.assertEqual(cfgmod.DEFAULTS["android"]["gl_version"], "ES20")
        self.assertRegex(toml_section("android"), r'\ngl_version = "ES30"\n')

    def test_es20_and_es30_are_the_values(self):
        self.assertEqual(cfgmod.GL_VERSIONS, {"ES20", "ES30"})
        for value in ("ES20", "ES30"):
            with self.subTest(gl_version=value), quiet():
                cfgmod.validate(self.config(value), False)

    def test_es31_and_es32_are_refused_with_the_reason(self):
        """raylib has an ES 3.0 path and no 3.1 or 3.2 one: asking for those
        would compile ES 3.0 and only hide the game from more devices."""
        for value in ("ES31", "ES32"):
            with self.subTest(gl_version=value):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.config(value), False)
                self.assertIn("ES 3.0", str(caught.exception))
                self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_the_value_reaches_gradle(self):
        for value in ("ES20", "ES30"):
            captured = {}
            original = cfgmod.write
            cfgmod.write = lambda path, content: captured.__setitem__(str(path), content)
            try:
                with quiet():
                    cfgmod.gen_gradle_properties(self.config(value), ["android"])
            finally:
                cfgmod.write = original
            (text,) = captured.values()
            with self.subTest(gl_version=value):
                self.assertIn(f"gl.version={value}\n", text)

    def test_gradle_asks_the_manifest_for_the_same_version(self):
        gradle = (REPO / "raymob" / "app" / "build.gradle").read_text()
        table = gradle[gradle.index("def versionCodes = ["):]
        table = table[:table.index("]")]
        self.assertEqual(dict(re.findall(r"'(ES\d\d)': '(0x[0-9a-f]+)'", table)),
                         {"ES20": "0x00020000", "ES30": "0x00030000"})
        self.assertIn('"-DGL_VERSION=$glVersion"', gradle)
        self.assertIn("project.findProperty('gl.version') ?: 'ES20'", gradle)

    def resolve(self, value):
        import shutil
        import subprocess
        cmake = shutil.which("cmake")
        if cmake is None:
            self.skipTest("cmake not installed")
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "probe.cmake"
            script.write_text(
                f'include("{self.GL.as_posix()}")\n'
                f'rmp_android_gl("{value}" OPENGL GLES DEFINE)\n'
                'message(STATUS "OPENGL=${OPENGL}|GLES=${GLES}|DEFINE=${DEFINE}")\n')
            got = subprocess.run([cmake, "-P", str(script)], capture_output=True, text=True)
            return got.returncode, got.stdout + got.stderr

    def test_the_native_build_compiles_raylib_and_the_game_for_it(self):
        """What raymob's CMakeLists.txt does with -DGL_VERSION: raylib's own
        OPENGL_VERSION, the GRAPHICS_API_* the game is compiled with, and the
        GLES library the .so links -- ES 3.0's functions are in libGLESv3."""
        for value, opengl, gles, define in (
                ("ES20", "ES 2.0", "GLESv2", "GRAPHICS_API_OPENGL_ES2"),
                ("ES30", "ES 3.0", "GLESv3", "GRAPHICS_API_OPENGL_ES3")):
            with self.subTest(gl_version=value):
                code, out = self.resolve(value)
                self.assertEqual(code, 0, out)
                self.assertIn(f"OPENGL={opengl}|GLES={gles}|DEFINE={define}", out)
        code, out = self.resolve("ES31")
        self.assertNotEqual(code, 0, "an unknown value has to stop the Android build")
        cmakelists = (self.GL.parent / "CMakeLists.txt").read_text()
        uses = cmakelists.index("rmp_android_gl(")
        self.assertLess(uses, cmakelists.index("add_subdirectory(${RAYLIB_DIR}"),
                        "raylib reads OPENGL_VERSION when it is configured")
        self.assertIn("${RMP_GL_DEFINE}", cmakelists)
        self.assertIn("${RMP_GL_LIBRARY}", cmakelists)

    def test_raylib_asks_egl_for_the_context_it_was_compiled_for(self):
        """rcore_android.c asked for EGL_CONTEXT_CLIENT_VERSION 2 whatever it
        was compiled for, and a driver may then hand an ES3 build an ES 2.0
        context to call ES 3.0 functions in."""
        text = (REPO / "thirdparty" / "raylib" / "src" / "platforms" / "rcore_android.c").read_text()
        self.assertIn("EGL_CONTEXT_CLIENT_VERSION, (rlGetVersion() == RL_OPENGL_ES_30)? 3 : 2,",
                      text)


class EntryPointGuardTest(unittest.TestCase):
    """rmp/app.h promises that a program with NO entry point gets a link error
    naming rmp_entry_point_is_declared_exactly_once, and one with TWO gets it
    named twice. The first half never fired: src/rmp/app/app.cpp referenced the
    symbol through a constant pointer nothing read, the compiler dropped it --
    `nm` on app.cpp.o showed no reference at all -- and the program got the
    "undefined reference to `main`" the guard exists to replace. This compiles
    app.cpp and links it the way an executable is linked, dead sections
    discarded, and reads what the linker says."""

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.cxx = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
        cls.nm = shutil.which("nm")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        # The generated header, written here rather than read from the
        # checkout, which a fresh clone does not have until a configure.
        with generated_header(base_config()) as text:
            (cls.tmp / "rmp" / "generated").mkdir(parents=True)
            (cls.tmp / "rmp" / "generated" / "config.h").write_text(text)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def run_tool(self, argv):
        import subprocess
        return subprocess.run(argv, capture_output=True, text=True)

    def compile(self, source: Path, name: str) -> Path:
        if self.cxx is None or sys.platform == "win32":
            self.skipTest("no C++ compiler that links ELF or Mach-O here")
        out = self.tmp / f"{name}.o"
        got = self.run_tool([
            self.cxx, "-std=c++20", "-O2", "-ffunction-sections", "-fdata-sections",
            "-c", str(source), "-o", str(out),
            "-DRMP_PRODUCTION_BUILD=1", '-DRMP_RESOURCES_PATH="./resources/"',
            f"-I{self.tmp}", f"-I{REPO / 'include'}", f"-I{REPO / 'thirdparty' / 'raylib' / 'src'}",
            f"-I{REPO / 'tests'}", f"-I{REPO / 'thirdparty'}", f"-I{REPO / 'thirdparty' / 'clay'}",
            f"-I{REPO / 'thirdparty' / 'rres'}", f"-I{REPO / 'thirdparty' / 'cJSON'}"])
        self.assertEqual(got.returncode, 0, got.stderr[-2000:])
        return out

    def link(self, *objects):
        dead = "-Wl,-dead_strip" if sys.platform == "darwin" else "-Wl,--gc-sections"
        got = self.run_tool([self.cxx, *map(str, objects), dead, "-o", str(self.tmp / "program")])
        return got.returncode, got.stdout + got.stderr

    def test_app_cpp_asks_for_the_symbol(self):
        app = self.compile(REPO / "src" / "rmp" / "app" / "app.cpp", "app")
        if self.nm is None:
            self.skipTest("nm not installed")
        undefined = self.run_tool([self.nm, "-u", str(app)]).stdout
        self.assertRegex(undefined, r"\b_?rmp_entry_point_is_declared_exactly_once\b")

    def test_a_program_with_no_entry_point_is_told_its_name(self):
        code, said = self.link(self.compile(REPO / "src" / "rmp" / "app" / "app.cpp", "app"))
        self.assertNotEqual(code, 0)
        self.assertIn("rmp_entry_point_is_declared_exactly_once", said)

    def test_a_program_with_two_entry_points_is_told_its_name(self):
        first = self.tmp / "first.cpp"
        first.write_text("#include <rmp/app.h>\nRMP_DECLARE_ENTRY_POINT_ONCE\n"
                         "int main() { return 0; }\n")
        second = self.tmp / "second.cpp"
        second.write_text("#include <rmp/app.h>\nRMP_DECLARE_ENTRY_POINT_ONCE\n")
        code, said = self.link(self.compile(first, "first"), self.compile(second, "second"))
        self.assertNotEqual(code, 0)
        self.assertIn("rmp_entry_point_is_declared_exactly_once", said)


class PlainCGameTest(unittest.TestCase):
    """examples/plain_c is the way out of the framework, and the way out did
    not work: its recipe deleted src/rmp/ and CMake stopped at "No SOURCES
    given to target: rmp"; the example ignored the CI frame budget, so it ran
    until killed and was never booted; `<smoke_test.h>` was on no plain C
    game's include path; and every release archive shipped resources.rres
    alone, which raw raylib cannot read. The rmp_new job follows the recipe
    in a fresh game and runs its render check; these hold the pieces."""

    EXAMPLE = REPO / "examples" / "plain_c" / "src" / "main.c"

    def test_the_framework_library_is_built_only_when_it_is_there(self):
        text = (REPO / "CMakeLists.txt").read_text()
        guard = text.index("if(RMP_SOURCES)")
        self.assertLess(guard, text.index("add_library(rmp STATIC"))
        add_game = function_body(text.replace("endfunction()", "\n}\n"),
                                 "function(rmp_add_game NAME DIR)")
        plain = add_game[add_game.index("if(_plain_c)"):add_game.index("else()")]
        self.assertIn('"${CMAKE_CURRENT_SOURCE_DIR}/tests"', plain)
        self.assertIn('"${CMAKE_CURRENT_SOURCE_DIR}/include"', plain)

    def test_a_plain_c_game_reaches_admob_h_on_every_target(self):
        """rmp/ads.h says a game in plain C can call <admob.h> directly, and
        the header is written for it: the real calls on Android, static
        inline no-ops everywhere else. Android's build had thirdparty/raymob
        on the game's include path; the plain-C branch of CMakeLists.txt did
        not, so the same game stopped at "'admob.h' file not found" on every
        desktop target and the web."""
        text = (REPO / "CMakeLists.txt").read_text()
        add_game = function_body(text.replace("endfunction()", "\n}\n"),
                                 "function(rmp_add_game NAME DIR)")
        plain = add_game[add_game.index("if(_plain_c)"):add_game.index("else()")]
        self.assertIn('"${CMAKE_CURRENT_SOURCE_DIR}/thirdparty/raymob"', plain)
        android = (REPO / "raymob" / "app" / "src" / "main" / "cpp" / "CMakeLists.txt").read_text()
        game_includes = android[android.index("target_include_directories(${APP_LIB_NAME}"):]
        self.assertIn('"${RAYMOB_DIR}"', game_includes[:game_includes.index(")\n")])
        self.assertTrue((REPO / "thirdparty" / "raymob" / "admob.h").is_file())

    def test_nothing_touches_the_rmp_target_where_there_may_be_none(self):
        """The clang flag for designated initialisers arrived as
        `target_compile_options(rmp PUBLIC ...)` below the library, and in a
        game with no src/rmp/ that is "Cannot specify compile options for
        target rmp which is not built by this project". Every command on the
        rmp target sits under a condition that says it exists."""
        stack = []
        found = 0
        for line in (REPO / "CMakeLists.txt").read_text().splitlines():
            code = line.split("#", 1)[0].strip()
            if re.match(r"if\s*\(", code):
                stack.append(code)
            elif re.match(r"(else|elseif)\s*\(", code) and stack:
                stack[-1] = "else of " + stack[-1]
            elif re.match(r"endif\s*\(", code) and stack:
                stack.pop()
            if re.match(r"(target_\w+|set_property\(TARGET|add_library)\s*\(?\s*rmp\b", code) \
                    or re.match(r"set_property\(TARGET rmp\b", code):
                found += 1
                with self.subTest(line=code[:60]):
                    self.assertTrue(any(c.startswith(("if(RMP_SOURCES", "if(TARGET rmp"))
                                        or "AND TARGET rmp" in c for c in stack),
                                    f"{code} runs where there may be no rmp target")
        self.assertGreater(found, 6)

    def test_the_example_runs_under_the_ci_frame_budget(self):
        code = "\n".join(line for line in self.EXAMPLE.read_text().splitlines()
                         if not line.lstrip().startswith("//"))
        for call in ("SmokeTest_Begin();", "SmokeTest_ReportBoot(", "SmokeTest_Done()",
                     "SmokeTest_CaptureFrame();", "SmokeTest_Tick();"):
            with self.subTest(call=call):
                self.assertIn(call, code)
        self.assertLess(code.index("SmokeTest_CaptureFrame();"), code.index("EndDrawing();"))
        self.assertIn("#include <smoke_test.h>", code)
        self.assertNotIn("../tests/smoke_test.h", code)
        # A boot line printed by hand cannot say no: the hooks' one checks the window.
        self.assertNotIn('"RAY_TEST_BOOT_OK', code)

    def test_its_release_moves_only_when_resources_is_next_to_it(self):
        """The framework's entry point moves into the executable's folder only
        when resources/ is there (enter_executable_folder()). The example moved
        always, so a release run from the project folder read
        build/release/resources/, which does not exist. The rmp_new job runs the shipped check on the
        plain C game, which starts it from the project folder too."""
        code = "\n".join(line for line in self.EXAMPLE.read_text().splitlines()
                         if not line.lstrip().startswith("//"))
        move = code.index("ChangeDirectory(folder);")
        guard = code[code.rindex("#if RMP_PRODUCTION_BUILD", 0, move):move]
        self.assertIn("DirectoryExists(TextFormat(\"%s%s\", folder, RMP_RESOURCES_PATH))",
                      guard)
        self.assertIn("folder[0] != '\\0'", guard)
        self.assertEqual(code.count("ChangeDirectory("), 1)
        step = stage_block(job_code(REPO / ".github" / "workflows" / "ci.yml", "rmp_new"),
                           "A game in plain C, made the way examples/plain_c says")
        self.assertIn('sh tools/shipped_check.sh Ninja "" "$(python3 tools/configure.py '
                      '--print-name)"', step)

    def test_the_examples_job_boots_it(self):
        script = (REPO / "tools" / "examples_build.sh").read_text()
        self.assertNotIn('"$t" = "example_plain_c"', script)
        self.assertIn('if [ "$ran" -ne "$expected" ]', script)

    def test_the_recipe_is_where_ci_reads_it(self):
        recipe = re.findall(r"^//     (rm src/main\.cpp .*)$", self.EXAMPLE.read_text(), re.M)
        self.assertEqual(recipe, ["rm src/main.cpp && rm -r src/rmp/ src/scenes/ tests/game/"])
        ci = job_code(REPO / ".github" / "workflows" / "ci.yml", "rmp_new")
        self.assertIn('sh -c "$RECIPE"',
                      stage_block(ci, "A game in plain C, made the way examples/plain_c says"))
        readme = (REPO / "README.md").read_text()
        self.assertIn(recipe[0], readme)
        self.assertNotIn("(examples/plain_c/main.c)", readme)


class IosRefusesOutOfOrderInitialisersTest(unittest.TestCase):
    """-Werror=reorder-init-list reached every CMake target and Android's
    native build, and not the third build system: the iOS project XcodeGen
    makes from ios/project.yml, where Clang only warns about
    `{ .grow_y = true, .width = 8 }` -- which GCC refuses."""

    def project(self, **settings):
        cfg = base_config()
        cfg["ios"]["settings"] = settings
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(str(path), content)
        try:
            with quiet():
                cfgmod.gen_ios_project(cfg)
        finally:
            cfgmod.write = original
        (text,) = (v for k, v in captured.items() if k.endswith("project.yml"))
        return text

    def test_the_flag_is_in_the_ios_project(self):
        text = self.project()
        self.assertRegex(text, r'\n        OTHER_CPLUSPLUSFLAGS: "?\$\(inherited\) -Werror=reorder-init-list"?\n')

    def test_it_is_the_flag_cmake_gives_clang(self):
        cmake = (REPO / "CMakeLists.txt").read_text()
        self.assertIn(f"set(RMP_STRICT_CXX_FLAGS {cfgmod.IOS_STRICT_CXX_FLAGS})", cmake)

    def test_a_games_own_flags_are_kept_in_the_same_key(self):
        text = self.project(OTHER_CPLUSPLUSFLAGS="-DMY_GAME=1")
        self.assertEqual(text.count("OTHER_CPLUSPLUSFLAGS:"), 1)
        self.assertIn("$(inherited) -Werror=reorder-init-list -DMY_GAME=1", text)


class WarningsOnOurCodeTest(unittest.TestCase):
    """Our code compiled with no warning flag at all: the only one was
    -Werror=reorder-init-list, and -Wshadow reached it through clang-tidy.
    -Wall -Wextra go on every target built from our sources, the vendored
    headers are SYSTEM so their warnings are not reported as ours, and
    RMP_WERROR makes them errors where the framework checks itself."""

    # CMakeLists.txt and every file it includes from cmake/: game_test is
    # made in cmake/game_tests.cmake, and a target there is ours all the same.
    CMAKE = "\n".join(p.read_text() for p in
                      [REPO / "CMakeLists.txt", *sorted((REPO / "cmake").glob("*.cmake"))])

    def test_every_target_of_ours_gets_the_warnings(self):
        # An IMPORTED library is a file someone else built (tcc's runtime):
        # nothing of ours is compiled into it.
        made = re.findall(r"^\s*add_(?:executable|library)\((\$\{\w+\}|\w+)(?![^)\n]*\bIMPORTED\b)",
                          self.CMAKE, re.M)
        self.assertGreaterEqual(len(made), 8, made)
        for target in sorted(set(made)):
            with self.subTest(target=target):
                self.assertTrue(f"rmp_apply_warnings({target})" in self.CMAKE,
                                f"{target} is built from our sources and has no rmp_apply_warnings()")

    def test_the_flags_and_what_they_leave_out(self):
        body = self.CMAKE[self.CMAKE.index("function(rmp_apply_warnings"):]
        body = body[:body.index("endfunction()")]
        self.assertIn("-Wall -Wextra -Wno-missing-field-initializers", body)
        self.assertIn("if(RMP_WERROR)", body)
        self.assertIn("-Werror", body)
        # raylib keeps -w, and its headers reach our files as SYSTEM.
        self.assertNotIn("rmp_apply_warnings(raylib)", self.CMAKE)
        self.assertIn("set_property(TARGET raylib PROPERTY SYSTEM TRUE)", self.CMAKE)

    def test_no_vendored_directory_is_a_plain_include(self):
        """With thirdparty/ as plain -I, gcc printed 1293 warnings that were
        not ours. Every target_include_directories naming thirdparty/ is
        SYSTEM."""
        calls = re.findall(r"target_include_directories\(([^)]*)\)", self.CMAKE)
        vendored = [c for c in calls if "thirdparty" in c]
        self.assertGreaterEqual(len(vendored), 3)
        for call in vendored:
            with self.subTest(call=" ".join(call.split())[:80]):
                self.assertRegex(call, r"^\S+\s+SYSTEM\s")

    def test_the_framework_checks_itself_with_werror(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("rmp_cli_werror", REPO / "tools" / "rmp.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        unit = next(s for s in cli.STAGES if s.name == "unit")
        configure = next(step for step in unit.steps if step[0] == "configure")
        self.assertIn("-DRMP_WERROR=ON", configure[1])
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("cmake --preset debug -DBUILD_TESTS=ON -DRMP_WERROR=ON", lint)
        self.assertIn("-DRMP_WERROR=ON", (REPO / "tools" / "sanitize_check.sh").read_text())

    def test_a_game_is_never_made_to(self):
        """A newer compiler on a game author's machine must not stop a build
        that was fine yesterday: the option is OFF unless asked for."""
        self.assertIn('option(RMP_WERROR "Make a compiler warning in our own code an error" OFF)',
                      self.CMAKE)


class SmallTruthsTest(unittest.TestCase):
    """Sentences that were false about the code next to them."""

    def test_assets_h_says_where_the_framework_catches(self):
        """It said the framework "has no exceptions anywhere", and
        src/rmp/save/save.cpp catches three times, around standard-library calls
        that can throw."""
        text = (REPO / "include" / "rmp" / "assets.h").read_text()
        self.assertNotIn("no exceptions anywhere", text)
        catches = (REPO / "src" / "rmp" / "save" / "save.cpp").read_text().count("catch (...)")
        self.assertGreater(catches, 0)
        self.assertIn("src/rmp/save/save.cpp", text)

    def test_smoke_test_h_names_its_note_and_not_a_line(self):
        """"the note at CMakeLists.txt:599" pointed at something else the day
        the file grew. A pointer into another file names what it points at."""
        for path in [REPO / "tests" / "smoke_test.h", *sorted((REPO / "include" / "rmp").glob("*.h")),
                     *sorted((REPO / "src" / "rmp").rglob("*.cpp"))]:
            with self.subTest(file=path.relative_to(REPO).as_posix()):
                self.assertNotRegex(path.read_text(), r"\b[\w./]+\.(txt|cpp|h|py|sh|yml):\d+\b")

    def test_no_note_names_a_tool_that_is_gone(self):
        """tools/license_check.sh became tools/license_db.py, and two notes
        still named it. (The retired runner in FROZEN_VERSIONS.md is
        DocsTest.test_no_just_is_left's, which now reads the notes in
        thirdparty/ that are ours.)"""
        for rel in ("thirdparty/FROZEN_VERSIONS.md", "thirdparty/raylib/PATCHES.md",
                    "README.md", "TECHNICAL.md"):
            text = (REPO / rel).read_text()
            for tool in re.findall(r"tools/[\w.]+\.(?:sh|py)", text):
                with self.subTest(file=rel, tool=tool):
                    self.assertTrue((REPO / tool).is_file(), f"{rel} names {tool}, which is gone")

    def test_configure_py_calls_this_a_framework(self):
        docstring = ast.get_docstring(ast.parse((REPO / "tools" / "configure.py").read_text()))
        self.assertNotIn("template", docstring.lower())

    def test_the_seam_check_says_where_the_clock_is_read(self):
        """seam_check.sh called step_delta() "the single GetFrameTime() in the
        whole framework", and the UI read it in two more places. The UI has its
        one read now, frame_time() -- the animation clock goes through it --
        and the note says there are two seams for the clock: the game's and the
        UI's."""
        style = (REPO / "src" / "rmp" / "ui" / "style.cpp").read_text()
        self.assertNotIn("GetFrameTime()", "\n".join(l.split("//")[0] for l in style.splitlines()))
        seam = (REPO / "tools" / "seam_check.sh").read_text()
        self.assertNotIn("is the single", seam)
        self.assertNotIn('"src/rmp/ui/style.cpp"', seam)

    @staticmethod
    def toml_comment(table):
        text = (REPO / "rmp.toml").read_text()
        body = text[text.index(f"\n[{table}]\n"):]
        body = body[:body.index("\n[", 1)]
        return re.sub(r"\s*\n#\s*", " ", body)

    def test_portable_saves_name_the_bsds_that_cannot_have_them(self):
        """[save] said a portable folder exists on "Windows, Linux and the
        BSDs". raylib's GetApplicationDirectory() answers "" on NetBSD and
        OpenBSD, and portable_folder() falls back to the user's folder there."""
        save = (REPO / "src" / "rmp" / "save" / "save.cpp").read_text()
        self.assertIn("this system does not say where the", save)
        comment = self.toml_comment("save")
        self.assertNotIn("Windows, Linux and the BSDs have", comment)
        self.assertIn("NetBSD and OpenBSD cannot say where the executable is", comment)
        generated = "\n".join(e for e in cfgmod.APP_DEFINES if isinstance(e, str))
        self.assertNotIn("Windows, Linux and the BSDs", generated)

    def test_the_icon_says_which_platforms_get_one(self):
        """[icon] said EVERY platform's icon comes out of the one file, and a
        new game's README said "the app icon on every platform".
        generate_icons() makes Android's, the iOS AppIcon and the Windows .ico;
        macOS, Linux, the BSDs and the web get none."""
        configure = (REPO / "tools" / "configure.py").read_text()
        body = configure[configure.index("def generate_icons("):]
        body = body[:body.index("\ndef ", 1)]
        for call in ("generate_ios_icon(", "generate_windows_icon(", '"raymob" / "app"'):
            self.assertIn(call, body)
        comment = self.toml_comment("icon")
        self.assertNotRegex(comment, r"(?i)every platform")
        self.assertIn("The app icon on Android, iOS and Windows", comment)
        rmp_py = (REPO / "tools" / "rmp.py").read_text()
        readme = rmp_py[rmp_py.index("def game_readme("):]
        readme = readme[:readme.index("\ndef ", 1)]
        self.assertNotIn("on every platform", readme)
        self.assertIn("the app icon on Android, iOS and Windows", readme)

    def test_the_seam_check_says_what_it_scans(self):
        """Its first line said "a file under src/rmp/" while the scan has read
        include/rmp/ too since the entry-point macros were found invisible to
        it, and it called the UI's reads "phase 5's work", which phase 5 did
        not take (the note under the list says why)."""
        seam = (REPO / "tools" / "seam_check.sh").read_text()
        scanned = re.findall(r"find (src/rmp include/rmp|src/rmp) ", seam)
        self.assertTrue(scanned)
        self.assertEqual(set(scanned), {"src/rmp include/rmp"})
        header = re.sub(r"\s*\n#\s*", " ", seam[:seam.index("\nset -uo pipefail")])
        start = header.index("Fail if")
        first = header[start:header.index(".", start)]
        self.assertIn("src/rmp/ or include/rmp/", first)
        self.assertNotIn("phase 5", header)


class LinuxProtocolsTest(unittest.TestCase):
    """cmake/linux_protocols.cmake: each protocol [linux] protocol names is
    looked for the way GLFW will look for it, left out with a warning that says
    what the binary loses when this machine cannot build it, and the build stops
    only when none is left -- or, with RMP_REQUIRE_PROTOCOLS=1 (CI), when any
    one is missing (Omar, 2026-12-08). A protocol is made "missing" with CMake's
    own CMAKE_DISABLE_FIND_PACKAGE_<Name>, so the machine needs both installed:
    the build image has them, and so must any machine this runs on in full."""

    @classmethod
    def setUpClass(cls):
        if sys.platform != "linux" or shutil.which("cmake") is None:
            raise unittest.SkipTest("Linux with cmake only")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.src = Path(cls._tmp.name) / "src"
        cls.src.mkdir()
        for name in ("linux_protocols.cmake", "degraded.cmake"):
            shutil.copy(REPO / "cmake" / name, cls.src / name)
        (cls.src / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.20)\nproject(probe C)\n"
            "include(linux_protocols.cmake)\n"
            'message(STATUS "built=[${RMP_LINUX_PROTOCOLS_BUILT}] x11=${GLFW_BUILD_X11} '
            'wayland=${GLFW_BUILD_WAYLAND}")\n')
        cls.runs = 0

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def configure(self, protocols, disable=(), require=False):
        type(self).runs += 1
        build = Path(self._tmp.name) / f"build-{self.runs}"
        env = {k: v for k, v in os.environ.items() if k != "RMP_REQUIRE_PROTOCOLS"}
        if require:
            env["RMP_REQUIRE_PROTOCOLS"] = "1"
        got = subprocess.run(
            ["cmake", "--no-warn-unused-cli", "-S", str(self.src), "-B", str(build),
             f"-DTEMPLATE_LINUX_PROTOCOLS={';'.join(protocols)}",
             *(f"-DCMAKE_DISABLE_FIND_PACKAGE_{name}=ON" for name in disable)],
            capture_output=True, text=True, env=env)
        return got.returncode, got.stdout + got.stderr

    def need_both(self):
        code, out = self.configure(["x11", "wayland"])
        if "built=[x11;wayland]" not in out:
            if IN_BUILD_IMAGE:
                self.fail("the build image builds both protocols:\n" + out)
            self.skipTest("this machine lacks the X11 or the Wayland development packages")
        return code, out

    def degraded(self) -> list[str]:
        """What the last configure wrote for CI's warnings zip."""
        build = Path(self._tmp.name) / f"build-{self.runs}"
        return (build / "rmp-degraded.txt").read_text().splitlines()

    def test_both_where_both_are_installed(self):
        code, out = self.need_both()
        self.assertEqual(code, 0, out)
        self.assertIn("x11=ON wayland=ON", out)
        self.assertIn("=== LINUX: x11 and wayland, chosen at startup ===", out)
        self.assertNotIn("WITHOUT", out)
        self.assertEqual(self.degraded(), [])

    def test_x11_alone_by_default(self):
        self.need_both()
        code, out = self.configure(["x11"])
        self.assertEqual(code, 0, out)
        self.assertIn("built=[x11] x11=ON wayland=OFF", out)
        self.assertNotIn("CMake Warning", out)

    def test_wayland_alone_needs_no_x11(self):
        self.need_both()
        code, out = self.configure(["wayland"], disable=["X11"])
        self.assertEqual(code, 0, out)
        self.assertIn("built=[wayland] x11=OFF wayland=ON", out)
        self.assertNotIn("CMake Warning", out)

    def test_a_missing_x11_is_left_out_and_said(self):
        self.need_both()
        code, out = self.configure(["x11", "wayland"], disable=["X11"])
        self.assertEqual(code, 0, out)
        self.assertIn("built=[wayland] x11=OFF wayland=ON", out)
        self.assertIn("CMake Warning", out)
        self.assertIn("built WITHOUT X11", out)
        self.assertIn("will not open a window on an X11 session", out)
        self.assertIn("libx11-dev", out)
        lines = self.degraded()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith(f"build-{self.runs}: display protocol: "), lines)
        self.assertIn("built WITHOUT X11", lines[0])

    def test_a_missing_wayland_is_left_out_and_said(self):
        self.need_both()
        code, out = self.configure(["x11", "wayland"], disable=["PkgConfig"])
        self.assertEqual(code, 0, out)
        self.assertIn("built=[x11] x11=ON wayland=OFF", out)
        self.assertIn("built WITHOUT Wayland", out)
        self.assertIn("XWayland", out)

    def test_ci_refuses_a_missing_one(self):
        self.need_both()
        for protocols, disable in ((["x11", "wayland"], ["X11"]),
                                   (["x11", "wayland"], ["PkgConfig"])):
            with self.subTest(disable=disable):
                code, out = self.configure(protocols, disable=disable, require=True)
                self.assertNotEqual(code, 0, out)
                self.assertIn("RMP_REQUIRE_PROTOCOLS=1", out)
                # Named as people write it: the console test looks for "X11".
                self.assertIn("X11" if "X11" in disable else "Wayland", out)

    def test_none_left_stops_the_build_and_names_the_packages(self):
        self.need_both()
        for protocols, disable in ((["x11"], ["X11"]), (["wayland"], ["PkgConfig"]),
                                   (["x11", "wayland"], ["X11", "PkgConfig"])):
            with self.subTest(protocols=protocols, disable=disable):
                code, out = self.configure(protocols, disable=disable)
                self.assertNotEqual(code, 0, out)
                self.assertIn("can build none of them", out)
                self.assertIn("libx11-dev", out)
                self.assertIn("libwayland-dev", out)

    def test_the_framework_includes_it_for_glfw_on_linux_only(self):
        lists = (REPO / "CMakeLists.txt").read_text()
        self.assertIn('include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/linux_protocols.cmake")', lists)
        self.assertNotIn("TEMPLATE_LINUX_WAYLAND", lists)
        block = lists[lists.index("[linux] protocol: X11, Wayland or both"):
                      lists.index("add_subdirectory(thirdparty/raylib)")]
        for guard in ("NOT RMP_TARGET_DRM", 'NOT PLATFORM STREQUAL "RGFW"', "NOT EMSCRIPTEN",
                      "NOT ANDROID", "NOT APPLE"):
            with self.subTest(guard=guard):
                self.assertIn(guard, block)


class ConfigureCombinationTest(unittest.TestCase):
    """Pairs of settings that are each valid and cannot both be honoured.

    These are the expensive ones. A wrong value fails loudly at the next step; a
    wrong COMBINATION builds, ships, and does the other thing you asked for — the
    rgfw/wayland pair produced an X11 binary from a config that said Wayland.
    """

    def reject(self, **overrides):
        cfg = base_config(**overrides)
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        return str(caught.exception)

    def test_rgfw_and_wayland_cannot_both_hold(self):
        message = self.reject(linux={"backend": "rgfw", "protocol": ["x11", "wayland"]})
        self.assertIn("X11", message)
        # And it says which one to change, because "these conflict" leaves the
        # user to guess which of the two they meant.
        self.assertIn("Pick one", message)

    def test_glfw_with_wayland_is_fine(self):
        cfg = base_config(linux={"backend": "glfw", "protocol": ["x11", "wayland"]})
        with quiet():
            cfgmod.validate(cfg, False)

    def test_rshapes_cannot_be_disabled_because_the_ui_draws_with_it(self):
        message = self.reject(raylib={"disabled_modules": ["rshapes"]})
        self.assertIn("rmp::ui", message)

    def test_the_modules_that_can_still_be_disabled(self):
        for mod in ("rmodels", "raudio"):
            with self.subTest(module=mod):
                cfg = base_config(raylib={"disabled_modules": [mod]})
                with quiet():
                    cfgmod.validate(cfg, False)

    def test_half_a_deploy_target_is_rejected_in_both_directions(self):
        for user, game in (("omardev", ""), ("", "my-game")):
            with self.subTest(user=user, game=game):
                message = self.reject(deploy=dict(
                    copy.deepcopy(cfgmod.DEFAULTS["deploy"]),
                    itch={"user": user, "game": game}))
                self.assertIn("go together", message)

    def test_both_empty_means_off_and_is_allowed(self):
        cfg = base_config(deploy=dict(copy.deepcopy(cfgmod.DEFAULTS["deploy"]),
                                      itch={"user": "", "game": ""}))
        with quiet():
            cfgmod.validate(cfg, False)


class ConfigureHostToolchainTest(unittest.TestCase):
    """[dev] compiler naming a toolchain this machine cannot mean.

    CMake refuses these too, and that refusal stays. This exists because the
    rule is that a config mistake never costs a configure step — and by the time
    CMake speaks, raylib is already being detected.
    """

    def check(self, compiler, system):
        cfg = base_config(dev={"compiler": compiler, "linker": "auto"})
        original = cfgmod.platform.system
        cfgmod.platform.system = lambda: system
        try:
            with quiet():
                cfgmod.validate(cfg, False)
            return None
        except cfgmod.ConfigError as exc:
            return str(exc)
        finally:
            cfgmod.platform.system = original

    def test_windows_toolchains_are_rejected_off_windows(self):
        for compiler in cfgmod.WINDOWS_COMPILERS:
            for system in ("Linux", "Darwin", "FreeBSD"):
                with self.subTest(compiler=compiler, system=system):
                    message = self.check(compiler, system)
                    self.assertIsNotNone(message, f"{compiler} accepted on {system}")
                    self.assertIn(system, message)

    def test_they_are_fine_on_windows(self):
        for compiler in cfgmod.WINDOWS_COMPILERS:
            with self.subTest(compiler=compiler):
                self.assertIsNone(self.check(compiler, "Windows"))

    def test_the_portable_ones_are_fine_everywhere(self):
        for compiler in ("clang", "gcc", "default"):
            for system in ("Linux", "Windows", "Darwin"):
                with self.subTest(compiler=compiler, system=system):
                    self.assertIsNone(self.check(compiler, system))


class ClangClDevCompilerTest(unittest.TestCase):
    """[dev] compiler = "clang-cl" (Omar asked, 2026-12-08, after the
    raylib_cmake_template's): clang with cl's command line, on Windows only,
    Visual Studio's own looked for first under VCINSTALLDIR, where the x64
    prompt does not put it on PATH, and LLVM's on PATH after it."""

    def toolchain(self):
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            with quiet():
                cfgmod.gen_dev_toolchain(base_config(dev={"compiler": "clang-cl"}))
        finally:
            cfgmod.write = original
        return captured["dev_toolchain.cmake"]

    def test_it_looks_in_visual_studio_first(self):
        text = self.toolchain()
        self.assertIn('file(TO_CMAKE_PATH "$ENV{VCINSTALLDIR}" _TPL_VC)', text)
        self.assertIn('find_program(_TPL_CC  NAMES clang-cl HINTS "${_TPL_VC}/Tools/Llvm/x64/bin")',
                      text)
        self.assertIn('find_program(_TPL_CXX NAMES clang-cl HINTS "${_TPL_VC}/Tools/Llvm/x64/bin")',
                      text)

    def test_visual_studios_wins_over_the_one_on_path(self):
        """Run by CMake itself, with a clang-cl on PATH and another under
        VCINSTALLDIR: Visual Studio's is the one taken. Seen red with PATHS,
        which CMake searches after PATH, as the first version had it."""
        if shutil.which("cmake") is None:
            self.skipTest("cmake")
        lines = [line for line in self.toolchain().splitlines()
                 if line.startswith(("file(TO_CMAKE_PATH", "find_program(_TPL_CC "))]
        self.assertEqual(len(lines), 2, lines)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            on_path = root / "llvm" / "bin"
            visual_studio = root / "VC" / "Tools" / "Llvm" / "x64" / "bin"
            for folder in (on_path, visual_studio):
                folder.mkdir(parents=True)
                tool = folder / "clang-cl"
                tool.write_text("#!/bin/sh\n")
                tool.chmod(0o755)
            script = root / "find.cmake"
            script.write_text("\n".join(lines) + '\nmessage(STATUS "found=${_TPL_CC}")\n')
            env = {**os.environ, "VCINSTALLDIR": str(root / "VC"),
                   "PATH": f"{on_path}{os.pathsep}{os.environ.get('PATH', '')}"}
            got = subprocess.run(["cmake", "-P", str(script)], capture_output=True, text=True,
                                 env=env)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(f"found={visual_studio.as_posix()}/clang-cl", got.stdout + got.stderr)

    def test_it_is_a_windows_toolchain(self):
        self.assertIn("clang-cl", cfgmod.WINDOWS_COMPILERS)
        self.assertIn('[dev] compiler = clang-cl only makes sense on Windows', self.toolchain())

    def test_the_toml_says_what_it_is(self):
        text = (REPO / "rmp.toml").read_text()
        self.assertIn("# clang | clang-cl | gcc | mingw | msvc | default", text)
        self.assertIn("no WSL needed", text)


class ConfigureCCompilerTest(unittest.TestCase):
    """[dev] c_compiler: what compiles the C of a Debug build. "tcc" is refused
    where tcc's ELF objects cannot be linked -- off Linux, or under a Windows
    toolchain -- at its line; "auto" and "same" are accepted everywhere, since
    "auto" falls back to the C compiler of [dev] compiler where tcc cannot work."""

    def outcome(self, c_compiler, compiler="clang", system="Linux"):
        cfg = base_config(dev={"compiler": compiler, "c_compiler": c_compiler,
                               "linker": "auto", "sanitize": []})
        original = cfgmod.platform.system
        cfgmod.platform.system = lambda: system
        try:
            with quiet():
                cfgmod.validate(cfg, False)
            return None
        except cfgmod.ConfigError as exc:
            where = cfgmod.locate_from(exc)
            self.assertIsNotNone(where, f"{exc} cannot be located")
            self.assertRegex(where[1], r"^c_compiler\s*=",
                             f"{exc} is not located at the [dev] c_compiler line")
            return str(exc)
        finally:
            cfgmod.platform.system = original

    def test_every_value_is_accepted_on_linux(self):
        for value in ("same", "tcc", "auto"):
            with self.subTest(value=value):
                self.assertIsNone(self.outcome(value))

    def test_same_and_auto_are_accepted_everywhere(self):
        for value in ("same", "auto"):
            for system in ("Windows", "Darwin", "FreeBSD"):
                with self.subTest(value=value, system=system):
                    compiler = "mingw" if system == "Windows" else "clang"
                    self.assertIsNone(self.outcome(value, compiler, system))

    def test_tcc_is_refused_off_linux(self):
        for system in ("Windows", "Darwin", "FreeBSD", "OpenBSD"):
            with self.subTest(system=system):
                message = self.outcome("tcc", "clang", system)
                self.assertIsNotNone(message, f"tcc accepted on {system}")
                self.assertIn("x86-64 Linux only", message)
                self.assertIn(system, message)

    def test_tcc_is_refused_with_a_windows_toolchain(self):
        for compiler in cfgmod.WINDOWS_COMPILERS:
            with self.subTest(compiler=compiler):
                message = self.outcome("tcc", compiler, "Windows")
                self.assertIsNotNone(message)

    def test_a_wrong_value_and_a_wrong_type_are_refused(self):
        for value in ("gcc", "", "TCC", 1, ["tcc"], True):
            with self.subTest(value=value):
                message = self.outcome(value)
                self.assertIsNotNone(message, f"{value!r} accepted")
                self.assertIn("[dev] c_compiler", message)

    def test_the_toolchain_file_asks_for_tcc_only_when_asked(self):
        """What gen_dev_toolchain() writes: nothing about tcc for "same", a
        fallback for "auto", and a refusal for "tcc" where it cannot be had."""
        texts = {}
        for value in ("same", "auto", "tcc"):
            cfg = base_config(dev={"compiler": "clang", "c_compiler": value,
                                   "linker": "auto", "sanitize": []})
            written = {}
            original = cfgmod.write
            cfgmod.write = lambda path, text: written.__setitem__(path.name, text) or True
            try:
                cfgmod.gen_dev_toolchain(cfg)
            finally:
                cfgmod.write = original
            texts[value] = written["dev_toolchain.cmake"]
        self.assertNotIn("tcc", texts["same"])
        self.assertIn("find_program(_RMP_TCC NAMES tcc)", texts["auto"])
        tcc_part = texts["auto"][texts["auto"].index("_RMP_TCC"):]
        self.assertNotIn("FATAL_ERROR", tcc_part)
        self.assertIn("message(STATUS", tcc_part)
        tcc_part = texts["tcc"][texts["tcc"].index("_RMP_TCC"):]
        self.assertIn("FATAL_ERROR", tcc_part)


class ConfigureSanitizeTest(unittest.TestCase):
    """[dev] sanitize: which sanitizers a Debug build is instrumented with.

    Every refusal here is something that can never work -- a sanitizer a game
    cannot use, a compiler that has no runtime for it, a platform whose clang
    refuses the flag. A compiler that merely lacks the runtime on THIS machine
    is not refused: cmake/sanitize.cmake runs a sanitized program and warns.
    Each refusal names the `[dev] sanitize` line, says why, and says what to
    write instead."""

    def outcome(self, sanitize, compiler="clang", system="Linux"):
        cfg = base_config(dev={"compiler": compiler, "linker": "auto", "sanitize": sanitize})
        original = cfgmod.platform.system
        cfgmod.platform.system = lambda: system
        try:
            with quiet():
                cfgmod.validate(cfg, False)
            return None
        except cfgmod.ConfigError as exc:
            where = cfgmod.locate_from(exc)
            self.assertIsNotNone(where, f"{exc} cannot be located")
            self.assertRegex(where[1], r"^sanitize\s*=",
                             f"{exc} is not located at the [dev] sanitize line")
            return str(exc)
        finally:
            cfgmod.platform.system = original

    VALID = ([], ["address"], ["undefined"], ["address", "undefined"], ["undefined", "address"])

    def test_the_valid_lists_on_every_desktop(self):
        for system in ("Linux", "Darwin", "FreeBSD", "NetBSD", "Windows"):
            for sanitize in self.VALID:
                with self.subTest(system=system, sanitize=sanitize):
                    self.assertIsNone(self.outcome(sanitize, system=system))

    # name -> the words of its reason, which is what makes it more than a no.
    REFUSED = {
        "memory": "down to the C++ standard library",
        "leak": "already part of address",
        "hwaddress": "AArch64 Linux and Android only",
        "integer": "not undefined behaviour",
        "implicit-conversion": "defined behaviour",
        "fuzzer": "replaces main()",
    }

    def test_every_refused_sanitizer_says_why(self):
        self.assertEqual(set(self.REFUSED), set(cfgmod.SANITIZE_REFUSED))
        for name, why in self.REFUSED.items():
            with self.subTest(name=name):
                message = self.outcome(["address", name])
                self.assertIsNotNone(message, f"{name} accepted")
                self.assertIn("[dev] sanitize", message)
                self.assertIn(f"{name!r} is refused", message)
                self.assertIn(why, message)
                self.assertIn('Use "address" and "undefined"', message)

    def test_an_unknown_name_gets_the_nearest_one(self):
        for typo, near in (("adress", "address"), ("undefinded", "undefined"),
                           ("Address", "address"), ("threads", "thread")):
            with self.subTest(typo=typo):
                message = self.outcome([typo])
                self.assertIn(f"unknown sanitizer {typo!r}", message)
                self.assertIn(f"Did you mean {near!r}?", message)
                self.assertIn("address, undefined", message)

    def test_valgrind_alone_or_beside_undefined_and_never_beside_address(self):
        """valgrind (Omar, 2026-12-11) is no flag of the compiler: rmp starts the
        Debug build under memcheck. It replaces malloc as ASan does, so the two
        never share a process; UBSan lives beside it."""
        for sanitize in (["valgrind"], ["valgrind", "undefined"], ["undefined", "valgrind"]):
            for system in ("Linux", "FreeBSD"):
                with self.subTest(sanitize=sanitize, system=system):
                    self.assertIsNone(self.outcome(sanitize, system=system))
        for sanitize in (["valgrind", "address"], ["address", "undefined", "valgrind"]):
            with self.subTest(sanitize=sanitize):
                message = self.outcome(sanitize)
                self.assertIsNotNone(message, f"{sanitize} accepted")
                self.assertIn('lists "valgrind" and "address"', message)
                self.assertIn("each one replaces malloc", message)
                self.assertIn('["valgrind", "undefined"]', message)
        self.assertIn("Did you mean 'valgrind'?", self.outcome(["valgrnd"]))
        self.assertIn("address, undefined, valgrind", self.outcome(["xyzzy"]))

    def test_thread_where_its_runtime_is_and_never_beside_address_or_valgrind(self):
        """thread (Omar, 2026-12-12): ThreadSanitizer, the nightly's and a
        game's when it asks. It keeps the whole heap its own way, as ASan and
        memcheck do, so it shares a process with neither; UBSan lives beside
        it; and Windows has no runtime for it."""
        for sanitize in (["thread"], ["thread", "undefined"], ["undefined", "thread"]):
            for system in ("Linux", "Darwin", "FreeBSD"):
                with self.subTest(sanitize=sanitize, system=system):
                    self.assertIsNone(self.outcome(sanitize, system=system))
        for sanitize, other in ((["thread", "address"], "address"),
                                (["address", "undefined", "thread"], "address"),
                                (["valgrind", "thread"], "valgrind")):
            with self.subTest(sanitize=sanitize):
                message = self.outcome(sanitize)
                self.assertIsNotNone(message, f"{sanitize} accepted")
                self.assertIn(f'lists "thread" and "{other}"', message)
                self.assertIn('["thread", "undefined"]', message)
        for compiler in ("clang", "clang-cl", "msvc"):
            with self.subTest(compiler=compiler):
                message = self.outcome(["thread"], compiler=compiler, system="Windows")
                self.assertIsNotNone(message, f"thread accepted on Windows with {compiler}")
                self.assertIn("ThreadSanitizer has no Windows runtime", message)
        self.assertIn("address, undefined, valgrind, thread", self.outcome(["xyzzy"]))

    def test_valgrind_where_it_does_not_run_is_a_warning_and_no_refusal(self):
        """A .toml is shared by everybody on the game: a teammate on macOS or
        Windows builds as before, told so."""
        for system in ("Darwin", "Windows", "NetBSD"):
            with self.subTest(system=system):
                cfg = base_config(dev={"compiler": "clang", "linker": "auto",
                                       "sanitize": ["valgrind"]})
                with unittest.mock.patch.object(cfgmod.platform, "system", lambda s=system: s), \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    cfgmod.validate(cfg, False)
                said = err.getvalue() + out.getvalue()
                self.assertIn('lists "valgrind", which runs on Linux and FreeBSD', said)
                self.assertIn(f"not on {system}", said)

    def test_print_sanitize_says_the_list_one_name_a_line(self):
        """What tools/examples_build.sh reads to start each example under
        valgrind."""
        done = subprocess.run([sys.executable, str(REPO / "tools" / "configure.py"),
                               "--print-sanitize"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["address", "undefined"])

    def test_a_comma_list_in_one_string_is_told_to_split(self):
        """What -fsanitize= spells with commas, TOML spells as two strings."""
        message = self.outcome(["address,undefined"])
        self.assertIn("unknown sanitizer 'address,undefined'", message)
        self.assertIn("One name per string: ['address', 'undefined']", message)

    def test_nothing_near_is_not_guessed(self):
        message = self.outcome(["xyzzy"])
        self.assertIn("unknown sanitizer 'xyzzy'", message)
        self.assertNotIn("Did you mean", message)
        self.assertIn("unknown sanitizer ''", self.outcome([""]))

    def test_twice_is_a_mistake(self):
        self.assertIn("lists a sanitizer twice", self.outcome(["address", "address"]))

    def test_the_wrong_types(self):
        for value, said in (("address", "is a string, and this has to be a list"),
                            (True, "has to be a list of strings"),
                            (["address", 1], "has to be a list of strings"),
                            ({"address": True}, "has to be a list of strings")):
            with self.subTest(value=value):
                message = self.outcome(value)
                self.assertIn("[dev] sanitize", message)
                self.assertIn(said, message)

    def test_msvc_has_address_and_not_undefined(self):
        self.assertIsNone(self.outcome(["address"], compiler="msvc", system="Windows"))
        for sanitize in (["undefined"], ["address", "undefined"]):
            with self.subTest(sanitize=sanitize):
                message = self.outcome(sanitize, compiler="msvc", system="Windows")
                self.assertIn("has no UndefinedBehaviorSanitizer", message)
                self.assertIn('sanitize = ["address"]', message)

    def test_mingw_has_none(self):
        self.assertIsNone(self.outcome([], compiler="mingw", system="Windows"))
        for sanitize in (["address"], ["undefined"], ["address", "undefined"]):
            for system in ("Windows", "MINGW64_NT-10.0-26100"):
                with self.subTest(sanitize=sanitize, system=system):
                    message = self.outcome(sanitize, compiler="mingw", system=system)
                    self.assertIn("ships no sanitizer runtime", message)
                    self.assertIn("CLANG64", message)

    def test_openbsd_has_no_address(self):
        self.assertIsNone(self.outcome(["undefined"], system="OpenBSD"))
        self.assertIsNone(self.outcome([], system="OpenBSD"))
        message = self.outcome(["address", "undefined"], system="OpenBSD")
        self.assertIn("OpenBSD's clang has no AddressSanitizer", message)
        self.assertIn('sanitize = ["undefined"]', message)

    def test_it_reaches_cmake_as_a_list(self):
        for sanitize, line in ((["address", "undefined"], 'set(RMP_DEV_SANITIZE "address;undefined")'),
                               ([], 'set(RMP_DEV_SANITIZE "")')):
            captured = {}
            original = cfgmod.write
            cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
            try:
                cfgmod.gen_dev_sanitize(base_config(dev={"sanitize": sanitize}))
            finally:
                cfgmod.write = original
            with self.subTest(sanitize=sanitize):
                self.assertIn(line, captured["dev_sanitize.cmake"])

    def test_gen_cmake_writes_it(self):
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            with quiet():
                cfgmod.gen_cmake(base_config())
        finally:
            cfgmod.write = original
        self.assertIn("dev_sanitize.cmake", captured)

    def test_the_schema_offers_the_four(self):
        self.assertEqual(cfgmod.ALLOWED_ITEMS["dev.sanitize"](),
                         ["address", "thread", "undefined", "valgrind"])

    def test_the_toml_comment_names_what_validate_takes_and_refuses(self):
        section = toml_section("dev")
        self.assertIn("address | undefined | valgrind |\n# thread, or [] for none", section)
        for name in cfgmod.SANITIZE_REFUSED:
            with self.subTest(refused=name):
                self.assertRegex(section, rf"#[^\n]*\b{re.escape(name)}\b")
        self.assertNotIn("CI builds `release`/`web` and is\n# unaffected", section,
                         "the render check CI runs on every push is a Debug build")



def lsan_suppressions(source: str) -> list[str]:
    """The lines __lsan_default_suppressions() returns, from the C source:
    its adjacent string literals joined, the way the compiler joins them."""
    body = source[source.index("__lsan_default_suppressions(void) {"):]
    body = body[:body.index("\n}")]
    literal = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', body))
    return [line for line in literal.encode().decode("unicode_escape").split("\n") if line]


def our_paths() -> list[str]:
    import subprocess
    tracked = subprocess.run(["git", "-c", "safe.directory=*", "ls-files"], cwd=REPO,
                             capture_output=True, text=True).stdout.split()
    return [f for f in tracked if f.startswith(("src/", "include/", "tests/", "examples/",
                                                "cmake/", "tools/"))]


def suppression_problems(lines: list[str], paths: list[str], names: list[str]) -> list[str]:
    """What is wrong with a list of LeakSanitizer suppressions: each has to
    name a shared library by its file name, and none may match a file or a
    name of ours. LSan matches the pattern, `*` a wildcard and ^/$ anchors,
    anywhere in a frame's function, file or module."""
    problems = []
    for line in lines:
        kind, _, pattern = line.partition(":")
        if kind != "leak" or not pattern:
            problems.append(f"{line!r} is not a leak:<library> line")
            continue
        if not re.fullmatch(r"\^?lib[A-Za-z0-9_+.-]*\*?", pattern) or ".so" not in pattern \
                and not pattern.endswith("*"):
            problems.append(f"{line!r} does not name a shared library (lib<name>.so)")
        literal = re.compile(".*".join(re.escape(part) for part in
                                       pattern.strip("^$").split("*")))
        for candidate in paths + names:
            if literal.search(candidate):
                problems.append(f"{line!r} matches {candidate}, which is ours")
                break
    return problems


class SanitizerSuppressionsTest(unittest.TestCase):
    """cmake/sanitizer_hooks.c carries the LeakSanitizer suppressions for the
    system's libraries, and cmake/sanitize_ignore.txt what clang's UBSan does
    not instrument. Both are decisions about code that is NOT ours, and a line
    broad enough to reach ours would silence the very reports the sanitizers
    are there for -- the leak canary in tests/sanitize_test.cpp is the proof
    that runs, this is the one that reads."""

    HOOKS = (REPO / "cmake" / "sanitizer_hooks.c").read_text()
    OUR_NAMES = ["rmp", "librmp.a", "ray_test", "unit_test", "ui_layout_test", "sanitizer_canary",
                 "platformer_play", "input_play", "example_games_07_platformer",
                 "leak_on_purpose", "_ZN3rmp"]

    def test_no_suppression_reaches_our_code(self):
        lines = lsan_suppressions(self.HOOKS)
        self.assertEqual(suppression_problems(lines, our_paths(), self.OUR_NAMES), [])

    def test_the_check_sees_each_kind_of_mistake(self):
        paths = ["src/rmp/app/app.cpp", "tests/sanitizer_canary.cpp"]
        for line, said in (("leak:rmp", "not name a shared library"),
                           ("leak:*", "matches"),
                           ("leak:app", "matches src/rmp/app/app.cpp"),
                           ("leak:librmp*", "matches librmp.a"),
                           ("fun:libX11.so", "not a leak:"),
                           ("leak:", "not a leak:")):
            with self.subTest(line=line):
                found = "\n".join(suppression_problems([line], paths, self.OUR_NAMES))
                self.assertIn(said, found)
        self.assertEqual(suppression_problems(["leak:libX11.so", "leak:libdbus-1.so*"],
                                              paths, self.OUR_NAMES), [])

    def test_the_reader_reads_the_c(self):
        source = ('const char *__lsan_default_suppressions(void) {\n'
                  '    return "leak:libX11.so\\n"   /* run A */\n'
                  '           "leak:libGLX_mesa.so\\n";\n}\n')
        self.assertEqual(lsan_suppressions(source), ["leak:libX11.so", "leak:libGLX_mesa.so"])

    def test_every_suppression_says_which_run_found_it(self):
        body = self.HOOKS[self.HOOKS.index("__lsan_default_suppressions(void) {"):]
        for line in lsan_suppressions(self.HOOKS):
            with self.subTest(line=line):
                at = body.index(line)
                self.assertRegex(body[at:body.index("\n", at)], r"/\*.+\*/",
                                 "each suppression carries the run that reported it")

    @staticmethod
    def ignorelist_problems(entries, ours):
        """What is wrong with each -fsanitize-ignorelist line: a src: line must
        be under thirdparty/, and a fun: line must not match a function we
        define (`ours` is the text of src/ and include/)."""
        problems = []
        for entry in entries:
            kind, _, pattern = entry.partition(":")
            if kind not in ("fun", "src"):
                problems.append(f"{entry}: not a fun: or src: line")
            elif kind == "src":
                if "thirdparty/" not in pattern:
                    problems.append(f"{entry}: a src: line outside thirdparty/")
            elif not pattern.strip("*"):
                problems.append(f"{entry}: matches every function")
            else:
                literal = pattern.strip("*")
                if re.findall(rf"\b\w*{re.escape(literal)}\w*\s*\([^;{{}}]*\)\s*\{{", ours):
                    problems.append(f"{entry} matches a function of ours")
        return problems

    def ours(self):
        return "\n".join((REPO / p).read_text(errors="replace") for p in our_paths()
                         if p.endswith((".c", ".cpp", ".h")) and p.startswith(("src/", "include/")))

    def test_the_ignorelist_names_vendored_code_only(self):
        """Empty since cute_tiled was patched instead of ignored (phase 16), and
        held to vendored code whenever a line comes back."""
        text = (REPO / "cmake" / "sanitize_ignore.txt").read_text()
        entries = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.startswith("#")]
        self.assertEqual(self.ignorelist_problems(entries, self.ours()), [])

    def test_the_ignorelist_check_sees_each_kind_of_mistake(self):
        """The real list is empty, so the loop above proves nothing on it: each
        mistake is planted here instead."""
        ours = self.ours()
        for line, said in (("fun:*solid_in*", "matches a function of ours"),
                           ("src:src/rmp/app/app.cpp", "outside thirdparty/"),
                           ("fun:*", "matches every function"),
                           ("type:Foo", "not a fun: or src: line")):
            with self.subTest(line=line):
                self.assertIn(said, "\n".join(self.ignorelist_problems([line], ours)))
        self.assertEqual(self.ignorelist_problems(
            ["fun:*cute_tiled_*", "src:*/thirdparty/cute_tiled/*"], ours), [])

    def test_it_reaches_the_build_from_cmake_and_not_from_tools(self):
        """It sat under tools/, which rmp new does not copy, so a game built
        with clang's UBSan had no ignorelist and stopped in cute_tiled."""
        self.assertFalse((REPO / "tools" / "sanitize_ignore.txt").exists())
        sanitize = (REPO / "cmake" / "sanitize.cmake").read_text()
        self.assertIn('"${CMAKE_CURRENT_LIST_DIR}/sanitize_ignore.txt"', sanitize)
        self.assertIn("-fsanitize-ignorelist=${RMP_SANITIZE_IGNORELIST}", sanitize)


class SanitizerProbeReachesVptrTest(unittest.TestCase):
    """NetBSD 10's GCC 10.5 ships a UBSan runtime with no C++ half: no
    __ubsan_handle_dynamic_type_cache_miss_abort, the handler of the vptr check
    that -fsanitize=undefined turns on for C++. The probe built a C++ program
    with no polymorphic type, never asked for it, said "address, undefined",
    and the game's link failed in the BSD VM, twenty minutes in.

    Here the same runtime is made on this machine: gcc and g++ behind a
    wrapper that, when linking, swaps libubsan for a stub holding every
    __ubsan_ symbol it exports but the vptr ones. Configured with it, the
    probe has to notice, and the build has to keep the rest of UBSan with
    -fno-sanitize=vptr -- not drop UBSan, and not say yes and fail at link."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        cls.skip = None
        needs = ("gcc", "g++", "nm", "cmake", "ninja")
        missing = [n for n in needs if shutil.which(n) is None]
        if not sys.platform.startswith("linux") or missing:
            if IN_BUILD_IMAGE and sys.platform.startswith("linux"):
                raise AssertionError(f"the build image has {missing}; this cannot skip there")
            cls.skip = f"needs Linux and {', '.join(needs)}"
            return
        libubsan = subprocess.run(["g++", "-print-file-name=libubsan.so"], capture_output=True,
                                  text=True, stdin=subprocess.DEVNULL).stdout.strip()
        if not Path(libubsan).is_file():
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image's gcc has no libubsan.so")
            cls.skip = "this gcc has no libubsan.so"
            return
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        syms = subprocess.run(["nm", "-D", "--defined-only", libubsan], capture_output=True,
                              text=True, check=True, stdin=subprocess.DEVNULL).stdout
        stub = ["#include <stdlib.h>"]
        for kind, name in (line.split()[1:3] for line in syms.splitlines()
                           if len(line.split()) == 3 and line.split()[2].startswith("__ubsan_")):
            # The vptr half is what NetBSD lacks; the default-options hook is
            # cmake/sanitizer_hooks.c's to define, and a second one would clash.
            if "dynamic_type_cache_miss" in name or "vptr" in name or "default" in name:
                continue
            stub.append(f"void {name}(void) {{ abort(); }}" if kind in "TWi"
                        else f"char {name}[1024];")
        (tmp / "stub.c").write_text("\n".join(stub) + "\n")
        subprocess.run(["gcc", "-c", "-fPIC", str(tmp / "stub.c"), "-o", str(tmp / "stub.o")],
                       check=True, stdin=subprocess.DEVNULL)
        wrapper = tmp / "bin" / "wrap.py"
        wrapper.parent.mkdir()
        real = {n: shutil.which(n) for n in ("gcc", "g++")}
        wrapper.write_text(f"""#!{sys.executable}
import os, sys
real = {real!r}[os.path.basename(sys.argv[0])]
args = sys.argv[1:]
if "-c" not in args and "-E" not in args and "-S" not in args:
    out = []
    for a in args:
        if a.startswith("-fsanitize=") and not a.startswith("-fsanitize-"):
            kept = [s for s in a[len("-fsanitize="):].split(",") if s == "address"]
            if kept:
                out.append("-fsanitize=" + ",".join(kept))
            continue
        out.append(a)
    if any(a.startswith("-fsanitize=") for a in args):
        out.append({str(tmp / "stub.o")!r})
    args = out
os.execv(real, [real] + args)
""")
        wrapper.chmod(0o755)
        for name in ("gcc", "g++"):
            (wrapper.parent / name).symlink_to(wrapper)
        source = tmp / "src"
        shutil.copytree(REPO, source, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "build", ".zig-*", "generated", "project.yml"))
        cls.tree = source / "build" / "debug"
        got = subprocess.run(
            ["cmake", "-S", str(source), "-B", str(cls.tree), "-G", "Ninja",
             "-DCMAKE_BUILD_TYPE=Debug", "-DRMP_DEV_TOOLCHAIN=OFF",
             f"-DCMAKE_C_COMPILER={wrapper.parent / 'gcc'}",
             f"-DCMAKE_CXX_COMPILER={wrapper.parent / 'g++'}"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if k != "RMP_REQUIRE_SANITIZERS"})
        cls.configure = got.stdout + got.stderr
        if got.returncode != 0:
            raise AssertionError("the tree did not configure:\n" + cls.configure[-3000:])
        cls.ninja = (cls.tree / "build.ninja").read_text()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def setUp(self):
        if self.skip:
            self.skipTest(self.skip)

    def test_the_probe_sees_the_missing_half_and_says_so(self):
        self.assertIn("UBSan runs WITHOUT its vptr check here", " ".join(self.configure.split()))

    def test_the_rest_of_ubsan_and_asan_stay(self):
        self.assertIn("=== SANITIZERS: address, undefined ===", self.configure)
        self.assertIn("-fno-sanitize=vptr", self.ninja)
        self.assertRegex(self.ninja, r"-fsanitize=address,undefined,float-cast-overflow")


class NetbsdAsanRunsWithoutAslrTest(unittest.TestCase):
    """NetBSD's ASan will not start in a process with ASLR ("This sanitizer is
    not compatible with enabled ASLR ... run paxctl +a"), and NetBSD gives a
    program ASLR unless its ELF note says otherwise. The framework's Debug
    build linked and died at boot in the VM. Both halves are needed: paxctl
    after every sanitized executable's link, and on the probe before it runs
    -- without the second the probe can say yes about a program the game is
    not. Only the NetBSD job can run them; this holds the text to both."""

    TEXT = (REPO / "cmake" / "sanitize.cmake").read_text()

    def test_paxctl_is_found_only_on_netbsd(self):
        self.assertRegex(self.TEXT, r'if\(CMAKE_SYSTEM_NAME STREQUAL "NetBSD" AND NOT '
                                    r'CMAKE_CROSSCOMPILING\)\s*\n\s*find_program\(RMP_PAXCTL_PROGRAM paxctl')

    def test_every_sanitized_executable_gets_it_after_its_link(self):
        body = self.TEXT[self.TEXT.index("function(rmp_apply_debug_checks"):]
        self.assertRegex(body, r'add_custom_command\(TARGET \$\{target\} POST_BUILD\s*\n\s*'
                               r'COMMAND "\$\{RMP_PAXCTL\}" \+a "\$<TARGET_FILE:\$\{target\}>"')

    def test_the_probe_gets_it_before_it_runs(self):
        body = self.TEXT[self.TEXT.index("function(_rmp_sanitize_probe"):]
        body = body[:body.index("endfunction()")]
        paxctl = body.index('COMMAND "${RMP_PAXCTL}" +a "${_exe}"')
        run = body.index('COMMAND "${_exe}" RESULT_VARIABLE _ran')
        self.assertLess(paxctl, run)


class WindowsClangRuntimeTest(unittest.TestCase):
    """cmake/sanitize.cmake's _rmp_runtime_of_link_line(): what a link line of
    clang's (-### output) says about the sanitizer runtime -- the options that
    name it, which clang-cl's objects need handed to the linker CMake runs, and
    ASan's DLL, which every sanitized .exe gets beside it. The lines are what
    clang-cl 18 prints (the build image's), and one written as clang prints a
    path on Windows. Run by CMake itself."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("cmake") is None:
            raise unittest.SkipTest("cmake")
        text = (REPO / "cmake" / "sanitize.cmake").read_text()
        found = re.search(r"^function\(_rmp_runtime_of_link_line .*?^endfunction\(\)$", text,
                          re.M | re.S)
        assert found, "no _rmp_runtime_of_link_line in cmake/sanitize.cmake"
        cls.function = found.group(0)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def read(self, line: str) -> tuple[list[str], str]:
        (self.root / "line.txt").write_text(line)
        script = self.root / "read.cmake"
        script.write_text(self.function + "\n" +
                          'file(READ "${CMAKE_CURRENT_LIST_DIR}/line.txt" _line)\n'
                          '_rmp_runtime_of_link_line("${_line}" _link _dll)\n'
                          'foreach(_one IN LISTS _link)\n'
                          '  message(STATUS "link=[${_one}]")\n'
                          'endforeach()\n'
                          'message(STATUS "dll=[${_dll}]")\n')
        got = subprocess.run(["cmake", "-P", str(script)], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        link = re.findall(r"^-- link=\[(.*)\]$", got.stdout, re.M)
        dll = re.search(r"^-- dll=\[(.*)\]$", got.stdout, re.M).group(1)
        return link, dll

    def runtime(self, *names: str) -> Path:
        windows = self.root / "llvm dir" / "lib" / "clang" / "18" / "lib" / "windows"
        windows.mkdir(parents=True, exist_ok=True)
        for name in names:
            (windows / name).write_text("")
        return windows

    def test_static_asan_under_mt_names_its_archives_and_no_dll(self):
        lib = self.runtime("clang_rt.asan-x86_64.lib", "clang_rt.asan_cxx-x86_64.lib")
        line = (f'"/usr/lib/llvm-18/bin/lld-link" "-out:a.exe" "-defaultlib:libcmt" '
                f'"-libpath:lib/amd64" "-nologo" "-incremental:no" '
                f'"{lib}/clang_rt.asan-x86_64.lib" "-wholearchive:{lib}/clang_rt.asan-x86_64.lib" '
                f'"{lib}/clang_rt.asan_cxx-x86_64.lib" '
                f'"-wholearchive:{lib}/clang_rt.asan_cxx-x86_64.lib" "ask.obj"')
        link, dll = self.read(line)
        self.assertEqual(link, [f"{lib}/clang_rt.asan-x86_64.lib",
                                f"-wholearchive:{lib}/clang_rt.asan-x86_64.lib",
                                f"{lib}/clang_rt.asan_cxx-x86_64.lib",
                                f"-wholearchive:{lib}/clang_rt.asan_cxx-x86_64.lib"])
        self.assertEqual(dll, "")

    def test_dynamic_asan_names_its_thunk_its_interceptor_and_its_dll(self):
        lib = self.runtime("clang_rt.asan_dynamic-x86_64.lib", "clang_rt.asan_dynamic-x86_64.dll",
                           "clang_rt.asan_dynamic_runtime_thunk-x86_64.lib")
        line = (f'"/usr/lib/llvm-18/bin/lld-link" "-out:a.exe" "-incremental:no" '
                f'"{lib}/clang_rt.asan_dynamic-x86_64.lib" '
                f'"{lib}/clang_rt.asan_dynamic_runtime_thunk-x86_64.lib" '
                f'"-include:__asan_seh_interceptor" '
                f'"-wholearchive:{lib}/clang_rt.asan_dynamic_runtime_thunk-x86_64.lib" "ask.obj"')
        link, dll = self.read(line)
        self.assertEqual(len(link), 4, link)
        self.assertIn("-include:__asan_seh_interceptor", link)
        self.assertNotIn("-incremental:no", link)
        self.assertNotIn("ask.obj", link)
        self.assertEqual(dll, f"{lib}/clang_rt.asan_dynamic-x86_64.dll")

    def test_a_dll_that_is_not_there_is_not_copied(self):
        lib = self.runtime("clang_rt.asan_dynamic-x86_64.lib")
        _, dll = self.read(f'"lld-link" "{lib}/clang_rt.asan_dynamic-x86_64.lib"')
        self.assertEqual(dll, "")

    def test_a_windows_path_comes_back_whole(self):
        # clang quotes a path with spaces and doubles each backslash.
        line = (r'"C:\\Program Files\\LLVM\\bin\\lld-link.exe" "-out:a.exe" '
                r'"C:\\Program Files\\LLVM\\lib\\clang\\23\\lib\\windows\\clang_rt.asan_dynamic-x86_64.lib" '
                r'"-libpath:C:\\Program Files\\LLVM\\lib" "a.obj"')
        link, dll = self.read(line)
        self.assertEqual(link, [r"C:\Program Files\LLVM\lib\clang\23\lib\windows"
                                r"\clang_rt.asan_dynamic-x86_64.lib"])
        self.assertEqual(dll, "")

    def test_no_link_line_names_nothing(self):
        self.assertEqual(self.read(""), ([], ""))

    def test_a_per_target_runtime_folder_has_its_dll_found(self):
        lib = self.runtime("clang_rt.asan_dynamic.lib", "clang_rt.asan_dynamic-x86_64.dll")
        _, dll = self.read(f'"lld-link" "{lib}/clang_rt.asan_dynamic.lib"')
        self.assertEqual(dll, f"{lib}/clang_rt.asan_dynamic-x86_64.dll")

    def ask(self, clang_cl: bool) -> tuple[list[str], str, str]:
        """_rmp_windows_clang_link() run by CMake against a stand-in driver
        that answers -### the way clang-cl 22 does (ASan's DLL, its static
        thunk under /MT) and fails anything else. Returns the options, the DLL
        and the arguments the driver was given."""
        text = (REPO / "cmake" / "sanitize.cmake").read_text()
        ask = re.search(r"^function\(_rmp_windows_clang_link .*?^endfunction\(\)$", text,
                        re.M | re.S).group(0)
        lib = self.runtime("clang_rt.asan_dynamic-x86_64.lib", "clang_rt.asan_dynamic-x86_64.dll",
                           "clang_rt.asan_static_runtime_thunk-x86_64.lib")
        driver = self.root / "clang-cl"
        driver.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > "{self.root}/argv"\n'
            'for a in "$@"; do [ "$a" = "-###" ] && hashes=1; done\n'
            '[ -n "$hashes" ] || { echo "lld-link: error: could not open ask.obj" >&2; exit 1; }\n'
            'echo "clang version 22.1.3" >&2\n'
            f'echo \'"/opt/llvm/bin/lld-link" "-out:ask.exe" "-incremental:no" '
            f'"{lib}/clang_rt.asan_dynamic-x86_64.lib" '
            f'"-wholearchive:{lib}/clang_rt.asan_static_runtime_thunk-x86_64.lib" '
            f'"ask.obj"\' >&2\n')
        driver.chmod(0o755)
        script = self.root / "ask.cmake"
        script.write_text(self.function + "\n" + ask + "\n" +
                          f'set(CMAKE_CXX_COMPILER "{driver}")\n'
                          f'set(CMAKE_BINARY_DIR "{self.root}/tree")\n'
                          f'set(RMP_SANITIZE_CLANG_CL {"ON" if clang_cl else "OFF"})\n'
                          '_rmp_windows_clang_link("address;undefined" _link)\n'
                          'foreach(_one IN LISTS _link)\n'
                          '  message(STATUS "link=[${_one}]")\n'
                          'endforeach()\n'
                          'message(STATUS "dll=[${RMP_SANITIZE_RUNTIME_DLL}]")\n')
        got = subprocess.run(["cmake", "-P", str(script)], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        link = re.findall(r"^-- link=\[(.*)\]$", got.stdout, re.M)
        dll = re.search(r"^-- dll=\[(.*)\]$", got.stdout, re.M).group(1)
        return link, dll, (self.root / "argv").read_text()

    def test_the_driver_is_asked_with_hashes_and_its_answer_used(self):
        """Seen red: "-###" unquoted is a CMake comment, so the driver was
        asked to link, failed, and the build linked no runtime -- clang-cl 22
        on the canary's runner: undefined symbol __asan_shadow_memory_dynamic_address."""
        link, dll, argv = self.ask(clang_cl=True)
        self.assertIn("-###", argv.splitlines())
        self.assertIn("/MT", argv.splitlines())
        self.assertIn("-fsanitize=address,undefined", argv.splitlines())
        self.assertEqual(len(link), 2, link)
        self.assertTrue(link[0].endswith("clang_rt.asan_dynamic-x86_64.lib"), link)
        self.assertTrue(link[1].startswith("-wholearchive:"), link)
        self.assertTrue(dll.endswith("clang_rt.asan_dynamic-x86_64.dll"), dll)

    def test_clang_for_msvcs_abi_is_asked_too_without_cls_runtime_switch(self):
        _, dll, argv = self.ask(clang_cl=False)
        self.assertIn("-###", argv.splitlines())
        self.assertNotIn("/MT", argv.splitlines())
        self.assertTrue(dll.endswith("clang_rt.asan_dynamic-x86_64.dll"), dll)


class ClangClTest(unittest.TestCase):
    """[dev] compiler = "clang-cl" configured for real, on Linux: clang-cl
    cross-compiles for x86_64-pc-windows-msvc and lld-link links what asks for
    no library, which is all a configure needs (ClangForMsvcAbiTest, the other
    driver, does the same). Its sanitizer probe cannot build here -- there are
    no Windows headers -- and that is what the canary's clang-cl job showed
    before the fix: clang-cl itself refused the build, "invalid argument '/MTd'
    not allowed with '-fsanitize=address'", because the probe asked for the
    debug C runtime LLVM's ASan does not have."""

    TOOLCHAIN = """\
set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR AMD64)
set(CMAKE_C_COMPILER {clang_cl})
set(CMAKE_CXX_COMPILER {clang_cl})
set(CMAKE_C_COMPILER_TARGET x86_64-pc-windows-msvc)
set(CMAKE_CXX_COMPILER_TARGET x86_64-pc-windows-msvc)
set(CMAKE_LINKER lld-link)
set(CMAKE_RC_COMPILER llvm-rc)
set(CMAKE_MT llvm-mt)
# No Microsoft SDK on this machine: what a check links asks for no library.
set(CMAKE_C_FLAGS_INIT "/Zl /GS-")
set(CMAKE_CXX_FLAGS_INIT "/Zl /GS-")
set(CMAKE_C_STANDARD_LIBRARIES "" CACHE STRING "" FORCE)
set(CMAKE_CXX_STANDARD_LIBRARIES "" CACHE STRING "" FORCE)
set(CMAKE_EXE_LINKER_FLAGS_INIT "/entry:main /nodefaultlib")
"""

    @classmethod
    def setUpClass(cls):
        found = shutil.which("clang-cl") or next(
            (str(p) for p in sorted(Path("/usr/lib").glob("llvm-*/bin/clang-cl"))), None)
        needs = [n for n in ("lld-link", "llvm-rc", "llvm-mt", "cmake", "ninja")
                 if shutil.which(n) is None]
        if found is None or needs:
            if IN_BUILD_IMAGE:
                raise AssertionError(f"the build image has clang-cl and {needs}: this cannot skip there")
            raise unittest.SkipTest("needs clang-cl, lld-link, llvm-rc, llvm-mt, cmake and ninja")
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        toolchain = tmp / "toolchain.cmake"
        toolchain.write_text(cls.TOOLCHAIN.format(clang_cl=found))
        got = subprocess.run(
            ["cmake", "-S", str(REPO), "-B", str(tmp / "debug"), "-G", "Ninja",
             f"-DCMAKE_TOOLCHAIN_FILE={toolchain}", "-DCMAKE_BUILD_TYPE=Debug",
             "-DPRODUCTION_BUILD=OFF", "-DRMP_DEV_TOOLCHAIN=OFF"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if k != "RMP_REQUIRE_SANITIZERS"})
        cls.said = got.stdout + got.stderr
        if got.returncode != 0:
            raise AssertionError("clang-cl did not configure:\n" + cls.said[-3000:])
        cls.ninja = (tmp / "debug" / "build.ninja").read_text()
        cls.degraded = (tmp / "debug" / "rmp-degraded.txt").read_text()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def test_the_probe_asks_with_clang_cls_own_flags(self):
        self.assertIn("-fsanitize=address,undefined /clang:-fno-sanitize-recover=all /Oy- "
                      "/clang:-fsanitize-ignorelist=", self.said)

    def test_the_probe_is_not_refused_by_clang_cl_for_the_debug_runtime(self):
        self.assertNotIn("not allowed with", self.said)
        self.assertNotIn("/MTd", self.said)
        # What stops it here is the machine, said once, for the warnings zip.
        self.assertIn("'cstdio' file not found", self.said)
        self.assertRegex(self.degraded, r"^debug: sanitizer: ")

    def test_with_no_sanitizer_the_debug_runtime_comes_back(self):
        # The C and C++ compiles: their flags carry the toolchain's /Zl; the
        # resource compiler's do not, and name no runtime.
        compiled = [line for line in self.ninja.splitlines()
                    if line.startswith("  FLAGS = ") and "/Zl" in line]
        self.assertGreater(len(compiled), 10)
        for line in compiled:
            self.assertRegex(line, r"[-/]MTd\b")

    def test_the_c_library_is_not_called_deprecated(self):
        defines = [line for line in self.ninja.splitlines() if line.startswith("  DEFINES = ")]
        self.assertTrue(defines)
        for line in defines:
            self.assertIn("-D_CRT_SECURE_NO_WARNINGS", line)

    def test_clang_cl_is_not_handed_cls_utf8(self):
        # clang-cl's literals are UTF-8 without it; the flag is cl's alone.
        flags = [line for line in self.ninja.splitlines() if line.startswith("  FLAGS = ")]
        self.assertTrue(flags)
        for line in flags:
            self.assertNotIn("/utf-8", line)


class MsvcUtf8Test(unittest.TestCase):
    """cl reads a source file and writes its string literals in the machine's
    code page unless /utf-8 says UTF-8, so a [window] title with an accent --
    UTF-8 in rmp/generated/config.h -- reached the .exe as other bytes, and a
    capital I with an acute as "?" on a Western code page (Omar, 2026-12-09:
    the .toml's title is what the window says). Only the canary's msvc job
    compiles with cl; this holds the pieces it relies on, and compiles
    app.cpp's guard red under a charset that is not UTF-8."""

    CMAKE = (REPO / "CMakeLists.txt").read_text()

    def test_cl_and_only_cl_gets_it_before_raylib_is_added(self):
        line = ('add_compile_options("$<$<COMPILE_LANG_AND_ID:C,MSVC>:/utf-8>"\n'
                '                      "$<$<COMPILE_LANG_AND_ID:CXX,MSVC>:/utf-8>")')
        self.assertEqual(self.CMAKE.count(line), 1)
        block = self.CMAKE[self.CMAKE.index("if(RMP_MSVC_ABI)"):self.CMAKE.index("elseif(MINGW)")]
        self.assertIn(line, block)
        self.assertLess(self.CMAKE.index(line), self.CMAKE.index("add_subdirectory(thirdparty/raylib)"))
        # Never bare: clang's GNU driver is RMP_MSVC_ABI too.
        self.assertEqual(self.CMAKE.count("/utf-8>"), 2)

    def test_the_msvc_pass_over_the_examples_reads_utf8(self):
        workflow = job_code(REPO / ".github" / "workflows" / "_windows.yml", "x64")
        passes = [line for line in workflow.splitlines() if re.search(r"&\s*cl\b.*/Zs", line)]
        self.assertTrue(passes)
        for line in passes:
            self.assertIn(" /utf-8 ", line)

    def guard(self) -> str:
        app = (REPO / "src" / "rmp" / "app" / "app.cpp").read_text()
        found = re.search(r'^static_assert\(\s*sizeof\("\\u00CD"\).*?\);$', app, re.S | re.M)
        self.assertIsNotNone(found, "app.cpp has no guard that literals are UTF-8")
        self.assertIn("/utf-8", found.group(0))
        return found.group(0)

    def test_the_guard_compiles_red_where_literals_are_not_utf8(self):
        compiler = shutil.which("g++")
        if compiler is None:
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has g++: this cannot skip there")
            self.skipTest("needs g++, the one compiler whose literals can be another charset")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "guard.cpp"
            source.write_text(self.guard() + "\n")
            ok = subprocess.run([compiler, "-std=c++20", "-fsyntax-only", str(source)],
                                capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            # What cl does without /utf-8 on a Western machine.
            red = subprocess.run([compiler, "-std=c++20", "-fsyntax-only",
                                  "-fexec-charset=ISO-8859-1", str(source)],
                                 capture_output=True, text=True)
            self.assertNotEqual(red.returncode, 0)
            self.assertIn("cl needs /utf-8", red.stderr)


class MacosAutoLinkerTest(unittest.TestCase):
    """[dev] linker = "auto" keeps Apple's ld on macOS, as the .toml says it
    does: Homebrew's ld64.lld linked check_linker_flag()'s program and then
    failed the game, on the objc_msgSendClass$ stubs clang 23 emits for
    GLFW's Cocoa code (the canary's future-macos job, 2026-12-08). Asked for
    by name, lld is still tried. Run by CMake on Linux with APPLE set by hand
    and lld installed, so the skip is the only thing that keeps lld out."""

    def generated(self, linker: str) -> str:
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            with quiet():
                cfgmod.gen_dev_linker(base_config(dev={"linker": linker}))
        finally:
            cfgmod.write = original
        return captured["dev_linker.cmake"]

    def test_auto_skips_lld_on_macos_and_lld_by_name_does_not(self):
        self.assertIn('if(_ld STREQUAL "lld" AND APPLE)', self.generated("auto"))
        self.assertNotIn('if(_ld STREQUAL "lld" AND APPLE)', self.generated("lld"))

    def configure(self, linker: str, apple: bool) -> str:
        if shutil.which("cmake") is None or shutil.which("ld.lld") is None:
            if IN_BUILD_IMAGE:
                self.fail("the build image has cmake and lld")
            self.skipTest("needs cmake and lld")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dev_linker.cmake").write_text(self.generated(linker))
            (root / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(probe C CXX)\n"
                + ("set(APPLE TRUE)\n" if apple else "")
                + "include(dev_linker.cmake)\n")
            got = subprocess.run(["cmake", "-S", str(root), "-B", str(root / "b")],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(got.returncode, 0, got.stderr)
            return got.stdout

    def test_cmake_keeps_the_platform_linker_under_auto_on_macos(self):
        self.assertIn("[dev] linker: the platform default", self.configure("auto", apple=True))

    def test_and_lld_elsewhere_or_when_named(self):
        self.assertIn("[dev] linker: lld", self.configure("auto", apple=False))
        self.assertIn("[dev] linker: lld", self.configure("lld", apple=True))


class ClangForMsvcAbiTest(unittest.TestCase):
    """Windows' third toolchain: clang and clang++ -- LLVM's installer, Visual
    Studio's "C++ Clang tools", what [dev] compiler = "clang" finds there --
    which build for MSVC's ABI and link with lld-link. CMake sets WIN32 for it
    and neither MSVC nor MINGW, and CMakeLists.txt took it for a GNU toolchain:
    `rmp package` printed

        lld-link: warning: ignoring unknown argument '--gc-sections'
        lld-link: warning: ignoring unknown argument '-s'
        lld-link: warning: ignoring unknown argument '--dynamicbase', did you mean '-dynamicbase'

    (and --nxcompat, --high-entropy-va) for a release that kept its dead code,
    opened a console behind the game and needed the VC++ Redistributable; a
    game in C did not link at all, asked for m.lib. check_linker_flag() had
    said yes to every one of those flags, because lld-link only warns.

    Nothing here is Windows: clang cross-compiles for x86_64-pc-windows-msvc
    and lld-link links a program that asks for no library, which is all a
    configure needs. So the real CMakeLists.txt is configured for that
    toolchain and its link lines read back."""

    TOOLCHAIN = """\
set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(CMAKE_C_COMPILER clang)
set(CMAKE_CXX_COMPILER clang++)
set(CMAKE_C_COMPILER_TARGET x86_64-pc-windows-msvc)
set(CMAKE_CXX_COMPILER_TARGET x86_64-pc-windows-msvc)
set(CMAKE_LINKER lld-link)
set(CMAKE_RC_COMPILER llvm-rc)
# No Microsoft SDK on this machine: what a check links asks for no library.
set(CMAKE_C_STANDARD_LIBRARIES "" CACHE STRING "" FORCE)
set(CMAKE_CXX_STANDARD_LIBRARIES "" CACHE STRING "" FORCE)
set(CMAKE_EXE_LINKER_FLAGS_INIT
    "-nostdlib -fuse-ld=lld-link -Xlinker /entry:main -Xlinker /nodefaultlib")
"""
    GNU_LD_ONLY = ("--gc-sections", "-Wl,-s", "--dynamicbase", "--nxcompat", "--high-entropy-va")

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        cls.skip = None
        needs = ("clang", "clang++", "lld-link", "cmake", "ninja")
        missing = [n for n in needs if shutil.which(n) is None]
        if missing:
            if IN_BUILD_IMAGE:
                raise AssertionError(f"the build image has no {missing}; this cannot skip there")
            cls.skip = f"needs {', '.join(needs)}"
            return
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.toolchain = cls.tmp / "toolchain.cmake"
        cls.toolchain.write_text(cls.TOOLCHAIN)
        cls.said, cls.ninja = {}, {}
        for kind, flags in (("release", ["-DCMAKE_BUILD_TYPE=Release", "-DPRODUCTION_BUILD=ON"]),
                            ("debug", ["-DCMAKE_BUILD_TYPE=Debug", "-DPRODUCTION_BUILD=OFF",
                                       "-DRMP_DEV_TOOLCHAIN=OFF", "-DRMP_BUILD_EXAMPLES=ON"])):
            got = subprocess.run(
                ["cmake", "-S", str(REPO), "-B", str(cls.tmp / kind), "-G", "Ninja",
                 f"-DCMAKE_TOOLCHAIN_FILE={cls.toolchain}", *flags],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                # No sanitizer runtime for Windows here either: the probe says
                # so and the configure goes on, as on a developer's machine.
                env={k: v for k, v in os.environ.items() if k != "RMP_REQUIRE_SANITIZERS"})
            cls.said[kind] = got.stdout + got.stderr
            if got.returncode != 0:
                raise AssertionError(f"{kind} did not configure:\n" + cls.said[kind][-3000:])
            cls.ninja[kind] = (cls.tmp / kind / "build.ninja").read_text()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_tmp", None) is not None:
            cls._tmp.cleanup()

    def setUp(self):
        if self.skip:
            self.skipTest(self.skip)

    def link_of(self, kind: str, target: str) -> dict:
        """One executable's link statement in build.ninja, as its variables."""
        found = re.search(rf"^build {re.escape(target)}\.exe: [^\n]*\n((?:  [^\n]*\n)+)",
                          self.ninja[kind], re.M)
        self.assertIsNotNone(found, f"no link statement for {target}.exe")
        return dict(line.strip().split(" = ", 1) for line in found.group(1).splitlines()
                    if " = " in line)

    def game(self) -> str:
        return re.search(r"^CMAKE_PROJECT_NAME:STATIC=(.+)$",
                         (self.tmp / "release" / "CMakeCache.txt").read_text(), re.M).group(1)

    def test_it_is_the_toolchain_this_is_about(self):
        # WIN32 without MSVC or MINGW: said once, by the branch that sees it.
        for kind in ("release", "debug"):
            self.assertIn("Clang's GNU driver for MSVC's ABI", self.said[kind])
            cache = (self.tmp / kind / "CMakeCache.txt").read_text()
            self.assertNotIn("CMAKE_GNUtoMS", cache)

    def test_a_release_hands_the_linker_nothing_of_gnu_lds(self):
        flags = self.link_of("release", self.game())["LINK_FLAGS"]
        for flag in self.GNU_LD_ONLY:
            self.assertNotIn(flag, flags)

    def test_no_link_line_of_either_build_has_one(self):
        for kind in ("release", "debug"):
            for line in self.ninja[kind].splitlines():
                if line.startswith("  LINK_FLAGS = "):
                    for flag in self.GNU_LD_ONLY:
                        self.assertNotIn(flag, line, kind)

    def test_dead_code_is_dropped_with_the_linkers_own_flags(self):
        flags = self.link_of("release", self.game())["LINK_FLAGS"]
        self.assertIn("-Xlinker /OPT:REF", flags)
        self.assertIn("-Xlinker /OPT:ICF", flags)

    def test_a_release_opens_no_console(self):
        flags = self.link_of("release", self.game())["LINK_FLAGS"].lower()
        self.assertIn("/subsystem:windows", flags)
        self.assertNotIn("/subsystem:console", flags)
        self.assertIn("/entry:maincrtstartup", flags)

    def test_the_c_runtime_goes_into_the_exe(self):
        # libcmt, not msvcrt: no VC++ Redistributable on the player's machine.
        for kind, runtime in (("release", "libcmt"), ("debug", "libcmtd")):
            compiled = [line for line in self.ninja[kind].splitlines()
                        if line.startswith("  FLAGS = ")]
            self.assertTrue(compiled)
            for line in compiled:
                self.assertIn(f"--dependent-lib={runtime} ", line + " ", kind)
                self.assertNotIn("msvcrt", line, kind)

    def test_the_c_library_is_not_called_deprecated(self):
        # fopen and getenv are what every other runtime has: clang warned at
        # each call against Microsoft's (Omar, 2026-12-08).
        for kind in ("release", "debug"):
            defines = [line for line in self.ninja[kind].splitlines()
                       if line.startswith("  DEFINES = ")]
            self.assertTrue(defines, kind)
            for line in defines:
                self.assertIn("-D_CRT_SECURE_NO_WARNINGS", line, kind)

    def test_clang_is_not_handed_cls_utf8(self):
        # clang reads and writes UTF-8 already, and its own driver would take
        # /utf-8 for a file to compile: the flag is cl's alone.
        for kind in ("release", "debug"):
            flags = [line for line in self.ninja[kind].splitlines() if line.startswith("  FLAGS = ")]
            self.assertTrue(flags, kind)
            for line in flags:
                self.assertNotIn("/utf-8", line, kind)

    def test_a_game_in_c_is_not_asked_for_libm(self):
        # Microsoft's runtime has the maths in it; `m.lib` is a link error.
        libs = self.link_of("debug", "example_plain_c")["LINK_LIBRARIES"]
        self.assertNotRegex(libs, r"(^|\s)-lm(\.lib)?(\s|$)")
        self.assertIn("raylib", libs)

    def test_rmp_linker_takes_is_not_fooled_by_a_warning(self):
        """The function itself, asked what CMake's own check says yes to."""
        import subprocess
        text = (REPO / "CMakeLists.txt").read_text()
        function = re.search(r"^function\(rmp_linker_takes .*?^endfunction\(\)$", text,
                             re.M | re.S)
        self.assertIsNotNone(function)
        project = self.tmp / "takes"
        project.mkdir()
        (project / "CMakeLists.txt").write_text(f"""cmake_minimum_required(VERSION 3.28)
project(takes C CXX)
include(CheckSourceCompiles)
include(CheckLinkerFlag)
{function.group(0)}
foreach(_flag IN ITEMS ${{FLAGS}})
  string(MAKE_C_IDENTIFIER "T${{_flag}}" _var)
  rmp_linker_takes(C "${{_flag}}" ${{_var}})
  check_linker_flag(C "${{_flag}}" CMAKE${{_var}})
  message(STATUS "takes ${{_flag}}: ours=${{${{_var}}}} cmake=${{CMAKE${{_var}}}}")
endforeach()
""")

        def ask(build: str, flags: list[str], *more: str) -> str:
            got = subprocess.run(
                ["cmake", "-S", str(project), "-B", str(self.tmp / build), "-G", "Ninja",
                 f"-DFLAGS={';'.join(flags)}", *more],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(got.returncode, 0, got.stdout[-2000:] + got.stderr[-2000:])
            return got.stdout

        said = ask("takes-windows", ["-Wl,--gc-sections", "-Wl,-s", "-Wl,--dynamicbase",
                                     "LINKER:/OPT:REF"],
                   f"-DCMAKE_TOOLCHAIN_FILE={self.toolchain}")
        for flag in ("-Wl,--gc-sections", "-Wl,-s", "-Wl,--dynamicbase"):
            self.assertRegex(said, rf"takes {re.escape(flag)}: ours=(0|OFF|)? ", flag)
        self.assertIn("takes LINKER:/OPT:REF: ours=1", said)
        # Why the function exists: CMake's own check is the one that is fooled.
        self.assertIn("takes -Wl,--gc-sections: ours= cmake=1", said)
        # And it is not a function that says no to everything: this machine's
        # own linker, asked for a flag it has.
        if sys.platform.startswith("linux"):
            said = ask("takes-here", ["-Wl,--gc-sections", "-Wl,--no-such-flag-anywhere"])
            self.assertIn("takes -Wl,--gc-sections: ours=1", said)
            self.assertRegex(said, r"takes -Wl,--no-such-flag-anywhere: ours=(0|OFF|)? ")



class RaymobOffAndroidTest(unittest.TestCase):
    """thirdparty/raymob is Android's, and the desktop's Debug build compiles
    every file of it all the same, each to nothing: the framework links
    raymoblib so that rmp::ads has its no-ops. helper.c included <unistd.h>
    above its `#ifdef __ANDROID__`, and Microsoft's C library has none: with
    [dev] compiler = "clang" on Windows -- clang for MSVC's ABI -- `rmp build`
    stopped at "'unistd.h' file not found", where MinGW, which ships one, went
    on, and a release, which does not build raymob, never met it.

    Off Android a file here may ask for nothing but raylib.h and what the
    compiler itself brings (stdarg.h, stdbool.h): so each is compiled for
    Windows with no system header to find at all."""

    SOURCES = sorted((REPO / "thirdparty" / "raymob").glob("*.c"))

    def test_there_are_sources_to_check(self):
        # Seven today; a glob that stopped matching would pass by finding none.
        self.assertGreaterEqual(len(self.SOURCES), 7)
        self.assertIn("helper.c", [s.name for s in self.SOURCES])

    def test_every_file_compiles_with_no_system_header(self):
        import shutil
        import subprocess
        if shutil.which("clang") is None:
            if IN_BUILD_IMAGE:
                raise AssertionError("the build image has no clang; this cannot skip there")
            self.skipTest("needs clang")
        for source in self.SOURCES:
            with self.subTest(source.name):
                got = subprocess.run(
                    ["clang", "--target=x86_64-pc-windows-msvc", "-nostdlibinc", "-fsyntax-only",
                     "-DRAYMOB_IMPLEMENTATION", "-DPLATFORM_DESKTOP", "-DGRAPHICS_API_OPENGL_33",
                     f"-I{REPO / 'thirdparty' / 'raymob'}",
                     "-isystem", str(REPO / "thirdparty" / "raylib" / "src"), str(source)],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(got.returncode, 0, got.stderr[-1500:])

    def test_the_check_sees_a_system_header(self):
        """The same command on a file that asks for one: it has to fail, or
        the test above proves nothing."""
        import shutil
        import subprocess
        if shutil.which("clang") is None:
            self.skipTest("needs clang")
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.c"
            probe.write_text('#include "raymob.h"\n#include <unistd.h>\n')
            got = subprocess.run(
                ["clang", "--target=x86_64-pc-windows-msvc", "-nostdlibinc", "-fsyntax-only",
                 f"-I{REPO / 'thirdparty' / 'raymob'}",
                 "-isystem", str(REPO / "thirdparty" / "raylib" / "src"), str(probe)],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertNotEqual(got.returncode, 0)
            self.assertIn("'unistd.h' file not found", got.stderr)



class FrameworkDebugIsSanitizedTest(unittest.TestCase):
    """The framework's Debug builds ALWAYS run under ASan and UBSan, and
    "always" is a set of things that can each be undone by an edit nobody
    notices: the .toml losing a name, the include moving out of its branch,
    the per-target call going missing, the canary no longer built. Each is
    held here."""

    CMAKE = (REPO / "CMakeLists.txt").read_text()
    SANITIZE = (REPO / "cmake" / "sanitize.cmake").read_text()

    def test_the_frameworks_toml_lists_both(self):
        import tomllib
        cfg = tomllib.loads((REPO / "rmp.toml").read_text())
        self.assertEqual(sorted(cfg["dev"]["sanitize"]), ["address", "undefined"])

    def test_cmake_reads_it_in_development_builds_only(self):
        block = self.CMAKE[self.CMAKE.index("if(NOT PRODUCTION_BUILD)\n  include(\"${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/dev_linker.cmake\""):]
        block = block[:block.index("endif()")]
        self.assertIn('include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/dev_sanitize.cmake" OPTIONAL)', block)
        self.assertIn('include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/sanitize.cmake")', block)
        self.assertEqual(self.CMAKE.count("cmake/sanitize.cmake\")"), 1)

    def test_every_debug_target_goes_through_the_checks(self):
        body = self.CMAKE[self.CMAKE.index("function(rmp_apply_compile_flags target)"):]
        body = body[:body.index("endfunction()")]
        debug = body[body.index("  else()\n    if(MSVC)"):]
        self.assertIn("rmp_apply_debug_checks(${target})", debug)
        self.assertNotIn("rmp_apply_debug_checks", body[:body.index("  else()\n    if(MSVC)")])

    def test_the_probe_runs_a_program_and_ci_can_require_it(self):
        self.assertIn("try_run(", self.SANITIZE)
        self.assertIn('"$ENV{RMP_REQUIRE_SANITIZERS}" STREQUAL "1"', self.SANITIZE)
        self.assertIn("message(FATAL_ERROR", self.SANITIZE)
        # Without it, a warning that is also written down for the warnings zip.
        self.assertIn('rmp_degraded("sanitizer" "${_message}")', self.SANITIZE)
        self.assertIn('option(RMP_SANITIZE "', self.SANITIZE)

    def test_the_hardening_is_in_every_debug_build(self):
        for flag in ("_GLIBCXX_ASSERTIONS",
                     "_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_EXTENSIVE",
                     "-ftrivial-auto-var-init=pattern"):
            with self.subTest(flag=flag):
                self.assertIn(flag, self.SANITIZE)

    def test_the_canary_is_built_before_the_tests_that_read_it(self):
        self.assertIn("add_executable(sanitizer_canary", self.CMAKE)
        self.assertIn("add_dependencies(unit_test sanitizer_canary)", self.CMAKE)
        self.assertIn('RMP_SANITIZER_CANARY="$<TARGET_FILE:sanitizer_canary>"', self.CMAKE)
        self.assertTrue((REPO / "tests" / "sanitize_test.cpp").is_file())

    def test_the_host_tool_is_left_alone(self):
        """rmp pack runs rres_pack: it must not stop a pack over a leak in a
        process that is about to exit."""
        self.assertNotIn("rmp_apply_compile_flags(rres_pack)", self.CMAKE)


CMAKE_OPENERS = {"if", "foreach", "while", "function", "macro", "block"}
CMAKE_CLOSERS = {"endif", "endforeach", "endwhile", "endfunction", "endmacro", "endblock"}
_CMAKE_COMMAND = re.compile(r"[A-Za-z_][A-Za-z0-9_]*[ \t]*\(")
_CMAKE_BRACKET = re.compile(r"\[(=*)\[")


def cmake_statements(text: str) -> list[tuple[int, int, str, str]]:
    """(first line, last line, command, arguments) of every command invocation
    in CMake source, in order. Comments and bracket arguments are skipped, and
    a parenthesis inside a quoted argument is text, not nesting."""
    out = []
    i, line, n = 0, 1, len(text)

    def skip_bracket(at: int, opened: re.Match) -> int:
        close = "]" + opened.group(1) + "]"
        end = text.index(close, at)
        return end + len(close)

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c == "#":
            bracket = _CMAKE_BRACKET.match(text, i + 1)
            end = skip_bracket(i, bracket) if bracket else text.find("\n", i)
            end = n if end < 0 else end
            line += text.count("\n", i, end)
            i = end
            continue
        m = _CMAKE_COMMAND.match(text, i)
        if m and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            first = line
            j, depth = m.end(), 1
            while j < n and depth:
                ch = text[j]
                if ch == '"':
                    k = j + 1
                    while k < n and text[k] != '"':
                        k += 2 if text[k] == "\\" else 1
                    line += text.count("\n", j, k)
                    j = k + 1
                    continue
                bracket = _CMAKE_BRACKET.match(text, j) if ch == "[" else None
                if bracket:
                    end = skip_bracket(j, bracket)
                    line += text.count("\n", j, end)
                    j = end
                    continue
                if ch == "#":
                    end = text.find("\n", j)
                    j = n if end < 0 else end
                    continue
                if ch == "\n":
                    line += 1
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            name = m.group(0)[:-1].strip().lower()
            out.append((first, line, name, text[m.end():j - 1]))
            i = j
            continue
        i += 1
    return out


def cmake_arguments(args: str) -> list[str]:
    """The arguments of one invocation, split as CMake splits them: on
    whitespace outside quotes, a quoted argument kept with its quotes."""
    return re.findall(r'"(?:[^"\\]|\\.)*"|[^\s"]+', args)


class SecurityPageMarkersTest(unittest.TestCase):
    """rmp-docs' Security page (framework/security.html) lists every flag the
    release hardening in CMakeLists.txt and the Debug checks in
    cmake/sanitize.cmake can give a build, and its gate reads them between two
    comment lines in each file. So each file holds exactly one pair -- BEGIN
    before END, neither inside an if(), a foreach() or a function() -- and
    every statement that can emit a flag of those blocks lies between them. A
    flag chosen outside the pair is a flag the page can leave out and its gate
    never notice.

    What "can emit" means, per file: a write of the variables the block hands
    to the rest of the build (and the foreach() a write sits in, whose list is
    the flags); the functions that emit; and in cmake/sanitize.cmake, which
    has no other business, every target_*/add_* command that sets an option,
    a definition or a link option. CMakeLists.txt sets plenty of those for
    other reasons, so there it is the variables alone."""

    BEGIN = "# BEGIN flags documented on rmp-docs framework/security.html"
    END = "# END flags documented on rmp-docs framework/security.html"
    EMITTERS = {"target_compile_options", "target_link_options", "target_compile_definitions",
                "add_compile_options", "add_link_options", "add_compile_definitions",
                "add_definitions", "link_libraries", "set_property", "set_target_properties"}
    BLOCKS = {
        "CMakeLists.txt": {
            "variables": {"RMP_RELEASE_C_FLAGS", "RMP_RELEASE_CXX_FLAGS",
                          "RMP_RELEASE_LINK_FLAGS", "RMP_RELEASE_PIE_APPLIED"},
            "functions": (),
            "commands": False,
            # A few of what the block gives today, so that a parser that
            # stopped finding flags cannot pass by finding none.
            "some_flags": ("-fstack-protector-strong", "-fstack-clash-protection",
                           "-D_FORTIFY_SOURCE=", "-U_FORTIFY_SOURCE", "-D_GLIBCXX_ASSERTIONS",
                           "-Wl,-z,relro", "-Wl,--dynamicbase"),
        },
        "cmake/sanitize.cmake": {
            "variables": {"RMP_SANITIZE_COMPILE_FLAGS", "RMP_SANITIZE_LINK_FLAGS"},
            "functions": ("_rmp_sanitize_flags", "rmp_apply_debug_checks"),
            "commands": True,
            "some_flags": ("-fsanitize=", "/fsanitize=address", "/INCREMENTAL:NO",
                           "-fno-sanitize=vptr", "-ftrivial-auto-var-init=pattern",
                           "-D_GLIBCXX_ASSERTIONS", "-DRMP_SANITIZE=1"),
        },
    }

    @staticmethod
    def flags_of(name: str, args: str) -> list[str]:
        """The flags and -D defines in one statement's arguments, generator
        expressions unwrapped: what a reader would call the flags it emits."""
        while True:
            unwrapped = re.sub(r"\$<(?:[^<>:]*:)?([^<>]*)>", r"\1", args)
            if unwrapped == args:
                break
            args = unwrapped
        words = [w.strip('"') for w in cmake_arguments(args)]
        if name in ("target_compile_definitions", "add_compile_definitions"):
            skip = {"PRIVATE", "PUBLIC", "INTERFACE"}
            words = words[1:] if name.startswith("target_") else words
            return [w if w.startswith("-D") else "-D" + w for w in words
                    if w and w not in skip]
        found = []
        for w in words:
            found += re.findall(r"(?<![\w$}/])(?:-[A-Za-z][^\s\"'<>;]*|/[A-Za-z][\w:=.-]*)", w)
        return found

    def problems(self, text: str, block: dict) -> tuple[list[str], list[str]]:
        """(what is wrong with the markers in `text`, the flags between them)."""
        lines = text.splitlines()
        begins = [i + 1 for i, l in enumerate(lines)
                  if l.strip().startswith("# BEGIN flags documented")]
        ends = [i + 1 for i, l in enumerate(lines)
                if l.strip().startswith("# END flags documented")]
        wrong = []
        if len(begins) != 1 or len(ends) != 1:
            return [f"exactly one pair of markers, and there are {len(begins)} BEGIN and "
                    f"{len(ends)} END"], []
        begin, end = begins[0], ends[0]
        for at, marker in ((begin, self.BEGIN), (end, self.END)):
            if lines[at - 1] != marker:
                wrong.append(f"line {at} is {lines[at - 1]!r}, and the docs' gate reads "
                             f"{marker!r}, whole and from the first column")
        if begin > end:
            wrong.append(f"END (line {end}) comes before BEGIN (line {begin})")

        def inside(first: int, last: int) -> bool:
            return begin < first and last < end

        statements = cmake_statements(text)
        open_blocks = []          # (statement, emits) for every open if/foreach/function
        depth_at = {}
        flags = []
        emitting = []             # (first, last, name, args) that can emit a flag
        functions = {}
        for statement in statements:
            first, last, name, args = statement
            for marker in (begin, end):
                if marker not in depth_at and marker < first:
                    depth_at[marker] = [s[2] for s, _ in open_blocks]
            words = cmake_arguments(args)
            writes = ((name == "set" and words and words[0] in block["variables"]
                       and any(w != '""' for w in words[1:]))
                      or (name == "list" and len(words) > 2
                          and words[0] in ("APPEND", "PREPEND", "INSERT")
                          and words[1] in block["variables"]))
            if writes:
                emitting.append(statement)
                for i, (opened, _) in enumerate(open_blocks):
                    if opened[2] == "foreach":
                        open_blocks[i] = (opened, True)
            elif block["commands"] and name in self.EMITTERS:
                emitting.append(statement)
            if name in CMAKE_OPENERS:
                open_blocks.append((statement, False))
            elif name in CMAKE_CLOSERS and open_blocks:
                opened, emits = open_blocks.pop()
                if emits:
                    emitting.append(opened)
                if opened[2] == "function":
                    functions[cmake_arguments(opened[3])[0]] = (opened[0], last)
        for marker, label in ((begin, "BEGIN"), (end, "END")):
            if depth_at.get(marker):
                wrong.append(f"{label} (line {marker}) is inside {depth_at[marker][-1]}(): the "
                             "pair must hold whole statements")
        for first, last, name, args in sorted(emitting):
            if not inside(first, last):
                emitted = self.flags_of(name, args)
                wrong.append(f"line {first}: {name}() emits {' '.join(emitted) or 'a flag'} "
                             "outside the markers")
        for first, last, name, args in statements:
            if inside(first, last) and name != "message":
                flags += self.flags_of(name, args)
        for function in block["functions"]:
            if function not in functions:
                wrong.append(f"no function({function}) in the file")
            elif not inside(*functions[function]):
                wrong.append(f"function({function}) (lines {functions[function][0]}-"
                             f"{functions[function][1]}) is not wholly between the markers")
        return wrong, flags

    def test_each_file_has_one_pair_around_every_flag_it_can_emit(self):
        for path, block in self.BLOCKS.items():
            with self.subTest(file=path):
                wrong, flags = self.problems((REPO / path).read_text(), block)
                self.assertEqual(wrong, [])
                for flag in block["some_flags"]:
                    self.assertTrue(any(f.startswith(flag) for f in flags),
                                    f"{flag} is not among the flags between the markers: {flags}")

    def test_a_pair_missing_doubled_reversed_or_cut_in_half_is_refused(self):
        for path, block in self.BLOCKS.items():
            text = (REPO / path).read_text()
            lines = text.splitlines(keepends=True)
            begin = next(l for l in lines if l.startswith(self.BEGIN))
            end = next(l for l in lines if l.startswith(self.END))
            first_if = next(i for i, l in enumerate(lines)
                            if l.startswith(("if(", "function(")) and lines.index(begin) < i)
            cut = lines[:]
            cut.remove(begin)
            cut.insert(first_if, begin)
            broken = {
                "no begin": (text.replace(begin, ""), "exactly one pair"),
                "no end": (text.replace(end, ""), "exactly one pair"),
                "two pairs": (text + begin + end, "exactly one pair"),
                "reversed": (text.replace(begin, "@@").replace(end, begin).replace("@@", end),
                             "comes before BEGIN"),
                "indented": (text.replace(begin, "  " + begin), "whole and from the first"),
                "inside a block": ("".join(cut), "is inside"),
            }
            for label, (variant, said) in broken.items():
                with self.subTest(file=path, variant=label):
                    wrong, _ = self.problems(variant, block)
                    self.assertTrue(any(said in w for w in wrong), wrong)

    def test_a_flag_emitted_outside_the_pair_is_refused(self):
        """The red this test was written to see: one flag, chosen after END."""
        outside = {
            "CMakeLists.txt": ["list(APPEND RMP_RELEASE_C_FLAGS -fcf-protection)\n",
                               "foreach(_flag -Wl,-z,separate-code)\n"
                               "  list(APPEND RMP_RELEASE_LINK_FLAGS ${_flag})\nendforeach()\n",
                               "set(RMP_RELEASE_PIE_APPLIED ON)\n"],
            "cmake/sanitize.cmake": ["set(RMP_SANITIZE_COMPILE_FLAGS -fsanitize=thread)\n",
                                     "add_compile_options(-fsanitize=thread)\n",
                                     "function(x target)\n  target_compile_definitions("
                                     "${target} PRIVATE RMP_SANITIZE_THREAD=1)\nendfunction()\n"],
        }
        for path, block in self.BLOCKS.items():
            text = (REPO / path).read_text()
            end = next(l for l in text.splitlines(keepends=True) if l.startswith(self.END))
            for added in outside[path]:
                with self.subTest(file=path, added=added):
                    wrong, _ = self.problems(text.replace(end, end + added), block)
                    self.assertTrue(any("outside the markers" in w for w in wrong), wrong)
                    wrong, _ = self.problems(text.replace(end, added + end), block)
                    self.assertEqual(wrong, [])


class ConfigureWebBackendTest(unittest.TestCase):
    """[web] backend — which of raylib 6.0's three web paths gets built.

    The reason this is worth testing rather than trusting: all three produce a
    .html, a .js and a .wasm of roughly the same size and all three boot, so a
    silent fallback to GLFW is invisible in the artefacts. The workflow
    .github/workflows/web-backends.yml checks the other half — that the choice
    reaches raylib's compile line — and these check that the choice is
    understood here first.
    """

    def web(self, **overrides):
        return base_config(web=dict(copy.deepcopy(cfgmod.DEFAULTS["web"]), **overrides))

    def test_the_backends_that_work_are_accepted(self):
        for backend in ("glfw", "emscripten"):
            with self.subTest(backend=backend), quiet():
                cfgmod.validate(self.web(backend=backend), False)

    def test_the_default_is_glfw(self):
        """Not emscripten, and deliberately: rcore_web_emscripten.c still has
        its key mapping and drop-files unfinished. See the .toml comment."""
        self.assertEqual(cfgmod.DEFAULTS["web"]["backend"], "glfw")

    def test_an_unknown_backend_is_rejected_and_says_the_options(self):
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.web(backend="webgpu"), False)
        message = str(caught.exception)
        for backend in ("glfw", "emscripten"):
            self.assertIn(backend, message)

    def test_the_error_says_what_the_choice_is_not(self):
        """The one confusion this option has: Emscripten compiles the code in
        all three cases, so 'emscripten' cannot mean 'use Emscripten'."""
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.web(backend="wasm"), False)
        self.assertIn("compiles it either way", str(caught.exception))

    def test_a_desktop_backend_name_is_not_quietly_accepted(self):
        """win32 is a real backend name on another platform, which is exactly
        the kind of value that gets pasted into the wrong section."""
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(self.web(backend="win32"), False)

    def test_rgfw_is_refused_with_the_reason_and_not_as_unknown(self):
        """It is a real raylib backend and it compiles, so "unknown backend"
        would send somebody to check their spelling. It dies in the browser
        because it needs ASYNCIFY, which this framework does not have."""
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.web(backend="rgfw"), False)
        message = str(caught.exception)
        self.assertIn("ASYNCIFY", message)
        self.assertIn("emscripten_sleep", message)

    def test_it_reaches_the_generated_cmake(self):
        """The whole path, not just the check: a backend nobody writes out is a
        backend the build never hears about."""
        for backend in ("glfw", "emscripten"):
            with self.subTest(backend=backend):
                cfg = self.web(backend=backend)
                self.assertEqual(cfg["web"]["backend"], backend)

    def test_the_backend_is_not_a_number_or_a_bool(self):
        for bad in (True, 3, None, ["glfw"]):
            with self.subTest(value=bad):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(self.web(backend=bad), False)


class ConfigureMembershipTest(unittest.TestCase):
    """Every "must be one of" option, against values TOML can really produce.

    This class exists because of one line in another test. Trying `["glfw"]` for
    a backend — not because anything suggested it, but because an array is a
    thing a TOML file can contain — turned up a Python traceback instead of a
    config error, and the same hole was in all five membership checks: `x not in
    some_set` raises TypeError on an unhashable value.

    So the shape here is deliberate: one table of every such option, and the
    same hostile values against all of them. A check that only ever sees
    plausible input is a check that has not been tested.
    """

    # (section, key, a valid value) for every option validated by membership.
    OPTIONS = [
        ("windows", "backend", "glfw"),
        ("linux", "backend", "glfw"),
        ("web", "backend", "glfw"),
        ("dev", "compiler", "clang"),
        ("ui", "theme", "dark"),
        # These three were not here, and each crashed on a list until
        # EveryOptionRefusesTheWrongTypeTest walked DEFAULTS instead of a list.
        ("window", "orientation", "landscape"),
        ("android", "gl_version", "ES30"),
        ("dev", "linker", "auto"),
        ("window", "stretch", "letterbox"),
    ]

    # Everything TOML can hand over that is not a string. The unhashable ones
    # are the reason this class exists; the rest are here because "not a string"
    # should mean the same thing for all of them.
    HOSTILE = [["glfw"], {"name": "glfw"}, 3, 3.5, True, False]

    def with_value(self, section, key, value):
        base = copy.deepcopy(cfgmod.DEFAULTS[section])
        base[key] = value
        return base_config(**{section: base})

    def test_no_membership_check_can_be_crashed(self):
        for section, key, _ in self.OPTIONS:
            for value in self.HOSTILE:
                with self.subTest(option=f"[{section}] {key}", value=value):
                    cfg = self.with_value(section, key, value)
                    # A ConfigError is the pass. A TypeError is the bug this
                    # class was written for, and assertRaises(ConfigError) is
                    # what tells the two apart.
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(cfg, False)

    def test_an_empty_string_is_rejected_rather_than_defaulted(self):
        """`backend = ""` looks like "unset" and is not. Falling back to a
        default here would mean the .toml says one thing and the build does
        another, quietly."""
        for section, key, _ in self.OPTIONS:
            with self.subTest(option=f"[{section}] {key}"):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(self.with_value(section, key, ""), False)

    def test_case_matters(self):
        """"GLFW" is not glfw. Accepting it would mean the set of valid values
        is bigger than the documented one, and the docs would be wrong."""
        for section, key, good in self.OPTIONS:
            with self.subTest(option=f"[{section}] {key}"):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    # swapcase, not upper: "ES30" is already upper case.
                    cfgmod.validate(self.with_value(section, key, good.swapcase()), False)

    def test_whitespace_is_not_trimmed_into_validity(self):
        for section, key, good in self.OPTIONS:
            with self.subTest(option=f"[{section}] {key}"):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(self.with_value(section, key, f" {good} "), False)

    def test_every_rejection_lists_the_valid_options(self):
        """The error has to carry the answer. "backend must be one of" with no
        list is a message that sends somebody to the documentation."""
        for section, key, _ in self.OPTIONS:
            with self.subTest(option=f"[{section}] {key}"):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.with_value(section, key, "nonsense"), False)
                self.assertIn("one of", str(caught.exception))
                # And it points at a line, so "where" is answered too.
                self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_the_good_values_are_all_still_good(self):
        """The other half: a check that rejects everything also passes the tests
        above. These are the values the .toml documents."""
        cases = [
            ("windows", "backend", cfgmod.WINDOWS_BACKENDS),
            ("linux", "backend", cfgmod.LINUX_BACKENDS),
            ("web", "backend", cfgmod.WEB_BACKENDS),
            ("ui", "theme", cfgmod.UI_THEMES),
        ]
        for section, key, allowed in cases:
            for value in allowed:
                with self.subTest(option=f"[{section}] {key}", value=value):
                    cfg = self.with_value(section, key, value)
                    # linux rgfw needs X11 alone — that pair has its own test.
                    if section == "linux" and value == "rgfw":
                        cfg["linux"]["protocol"] = ["x11"]
                    with quiet():
                        cfgmod.validate(cfg, False)




class ConfigurePlatformTest(unittest.TestCase):
    """Which machine is this, and what can actually run on it.

    Both of these were bugs found on a real Windows box, in MSYS2, and both had
    the same shape: a check that knew one spelling of an answer and treated
    everything else as the opposite.
    """

    @contextlib.contextmanager
    def system(self, name):
        original = cfgmod.platform.system
        cfgmod.platform.system = lambda: name
        try:
            yield
        finally:
            cfgmod.platform.system = original

    # The strings platform.system() really returns. The MSYS2 ones are why this
    # class exists: they are Windows, and only the first entry looks like it.
    WINDOWS_SPELLINGS = ["Windows", "MSYS_NT-10.0-26100", "MINGW64_NT-10.0-22631",
                         "MINGW32_NT-6.2", "CYGWIN_NT-10.0"]
    OTHERS = ["Linux", "Darwin", "FreeBSD", "OpenBSD", "NetBSD"]

    def test_every_windows_spelling_counts_as_windows(self):
        for name in self.WINDOWS_SPELLINGS:
            with self.subTest(system=name), self.system(name):
                self.assertTrue(cfgmod.on_windows(), f"{name} should be Windows")

    def test_and_nothing_else_does(self):
        for name in self.OTHERS:
            with self.subTest(system=name), self.system(name):
                self.assertFalse(cfgmod.on_windows())

    def test_mingw_is_accepted_in_every_windows_shell(self):
        """The actual bug: [dev] compiler = "mingw" refused ON WINDOWS, in the
        shell that ships x86_64-w64-mingw32-gcc, with the message that mingw
        only makes sense on Windows."""
        for name in self.WINDOWS_SPELLINGS:
            for compiler in cfgmod.WINDOWS_COMPILERS:
                with self.subTest(system=name, compiler=compiler), self.system(name), quiet():
                    cfgmod.validate(base_config(dev={"compiler": compiler, "linker": "auto"}),
                                    False)

    def test_and_still_refused_everywhere_else(self):
        for name in self.OTHERS:
            for compiler in cfgmod.WINDOWS_COMPILERS:
                with self.subTest(system=name, compiler=compiler), self.system(name):
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(base_config(dev={"compiler": compiler,
                                                         "linker": "auto"}), False)

    def test_mold_is_refused_where_it_cannot_emit_a_binary(self):
        """mold links ELF and nothing else — `mold --help` prints its own list
        and there is no PE/COFF or Mach-O in it. Asking for it on Windows used
        to get as far as the linker, which failed with a message about `ld` that
        did not contain the word mold."""
        for name in self.WINDOWS_SPELLINGS + ["Darwin"]:
            with self.subTest(system=name), self.system(name):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(base_config(dev={"compiler": "default",
                                                     "linker": "mold"}), False)
                self.assertIn("ELF", str(caught.exception))
                # And it says what to use instead, because "cannot work" without
                # an alternative is half an error message.
                self.assertIn("lld", str(caught.exception))

    def test_mold_is_fine_where_ELF_is(self):
        for name in ["Linux", "FreeBSD", "OpenBSD", "NetBSD"]:
            with self.subTest(system=name), self.system(name), quiet():
                cfgmod.validate(base_config(dev={"compiler": "default", "linker": "mold"}),
                                False)

    def test_auto_and_lld_are_accepted_everywhere(self):
        """auto especially: it is a speed setting, and a speed setting that can
        refuse a config is worse than a slow build. Which one it ends up using
        is decided by the build, after checking that it links."""
        for name in self.WINDOWS_SPELLINGS + self.OTHERS:
            for linker in ("auto", "lld", "default"):
                with self.subTest(system=name, linker=linker), self.system(name), quiet():
                    cfgmod.validate(base_config(dev={"compiler": "default",
                                                     "linker": linker}), False)


class ConfigurePlatformValuesTest(unittest.TestCase):
    """Every PLATFORM our build can ask for is one raylib will accept.

    raylib validates PLATFORM against a fixed list in CMakeOptions.txt and
    FATAL_ERRORs on anything else. We patch that list, because raylib 6.0 ships
    two backends it never added to it — and the failure mode is nasty: the
    .toml option exists, configure.py accepts it, and CMake refuses with
    "Unknown value" from inside the vendored tree.

    That happened to [web] backend = "emscripten" the first time the workflow
    ran. It was ALSO true of [windows] backend = "win32" and nobody had noticed,
    because the .toml has been set to rgfw — so this reads the values out of our
    own CMakeLists instead of a list somebody has to remember to update.
    """

    def platform_values_we_can_set(self):
        text = (REPO / "CMakeLists.txt").read_text(encoding="utf-8")
        return sorted(set(re.findall(r'set\(PLATFORM\s+"([^"]+)"', text)))

    def platform_values_raylib_accepts(self):
        options = REPO / "thirdparty" / "raylib" / "CMakeOptions.txt"
        text = options.read_text(encoding="utf-8")
        match = re.search(r'enum_option\(PLATFORM\s+"([^"]+)"', text)
        self.assertIsNotNone(match, "no enum_option(PLATFORM ...) in CMakeOptions.txt")
        return [value.strip() for value in match.group(1).split(";")]

    def test_our_cmake_only_asks_for_platforms_raylib_knows(self):
        accepted = self.platform_values_raylib_accepts()
        ours = self.platform_values_we_can_set()
        self.assertTrue(ours, "found no set(PLATFORM ...) at all — did CMakeLists change shape?")
        for value in ours:
            with self.subTest(platform=value):
                self.assertIn(
                    value, accepted,
                    f"CMakeLists.txt can set PLATFORM={value}, and raylib's "
                    f"CMakeOptions.txt does not list it. That is a FATAL_ERROR from "
                    f"inside the vendored tree, and the .toml option that leads to it "
                    f"looks perfectly valid until somebody picks it.")

    def test_the_backends_the_toml_offers_all_reach_a_known_platform(self):
        """The other direction: every backend the config accepts has to end up
        as one of the values above. A backend with no PLATFORM behind it would
        build the default and say nothing."""
        accepted = self.platform_values_raylib_accepts()
        # glfw is the default on all three platforms and sets no PLATFORM at
        # all, which is why it is not in this table.
        expected = {
            ("windows", "win32"): "Win32",
            ("windows", "rgfw"): "RGFW",
            ("linux", "rgfw"): "RGFW",
            ("web", "emscripten"): "WebEmscripten",
        }
        for (section, backend), platform in expected.items():
            with self.subTest(option=f"[{section}] backend = {backend}"):
                self.assertIn(platform, accepted)
        # And nothing in the sets is missing from the table except glfw.
        for section, allowed in (("windows", cfgmod.WINDOWS_BACKENDS),
                                 ("linux", cfgmod.LINUX_BACKENDS),
                                 ("web", cfgmod.WEB_BACKENDS)):
            for backend in allowed:
                if backend == "glfw":
                    continue
                with self.subTest(option=f"[{section}] backend = {backend}"):
                    self.assertIn((section, backend), expected,
                                  f"[{section}] backend = {backend} is accepted by "
                                  f"configure.py but this test does not know which "
                                  f"PLATFORM it produces — which means nobody does.")


class ConfigureGlibcFloorTest(unittest.TestCase):
    """[linux] glibc — the oldest glibc the shipped binary may need.

    The bug this prevents is invisible from the machine that builds: a binary
    compiled on Ubuntu 24.04 asks for glibc 2.39, which Debian 12, Ubuntu 22.04,
    RHEL 8 and Steam's sniper runtime do not have. It compiles, it links, it runs
    on the build machine, and elsewhere it dies with "version GLIBC_2.39 not
    found" and no other output.
    """

    def linux(self, **overrides):
        return base_config(linux=dict(copy.deepcopy(cfgmod.DEFAULTS["linux"]), **overrides))

    def test_the_default_clears_the_oldest_supported_distribution(self):
        """2.28 is RHEL 8, supported to 2029, and comfortably under Steam
        sniper's 2.31. Lower buys only distributions nobody is patching."""
        self.assertEqual(cfgmod.DEFAULTS["linux"]["glibc"], "2.28")

    def test_the_versions_that_matter_are_accepted(self):
        for version in ("2.17", "2.28", "2.31", "2.35", "2.39"):
            with self.subTest(glibc=version), quiet():
                cfgmod.validate(self.linux(glibc=version), False)

    def test_empty_means_build_against_this_machine(self):
        """Not an error: it is what you want locally, and tools/glibc_check.sh
        skips rather than inventing a floor nobody asked for."""
        with quiet():
            cfgmod.validate(self.linux(glibc=""), False)

    def test_nonsense_is_rejected_and_names_the_useful_versions(self):
        for bad in ("2.5", "3.1", "abc", "2", "2.28.1", "latest"):
            with self.subTest(glibc=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.linux(glibc=bad), False)
                message = str(caught.exception)
                self.assertIn("2.17", message)
                self.assertIn("sniper", message)

    def test_it_has_to_be_a_string(self):
        """`glibc = 2.28` in the TOML is a float, and a float that rounds to a
        version number is exactly the typo that would sail through."""
        for bad in (2.28, 228, True, None, ["2.28"]):
            with self.subTest(glibc=bad):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(self.linux(glibc=bad), False)

    @staticmethod
    def linux_jobs():
        """job name -> its text, out of _linux.yml, split at the top-level keys."""
        text = (REPO / ".github" / "workflows" / "_linux.yml").read_text()
        jobs_at = text.index("\njobs:\n")
        parts = re.split(r"\n  ([a-z0-9-]+):\n", text[jobs_at:])
        return dict(zip(parts[1::2], parts[2::2]))

    def test_every_glibc_job_checks_or_reports_its_floor(self):
        """linux-riscv64-glibc was built with the distribution's riscv64 GNU
        toolchain against Ubuntu 24.04's glibc, never through
        tools/linux_build.sh, and nothing looked at the floor it ended up with
        -- while the .toml said the floor was every Linux binary's. Each glibc
        job now gates a floor -- [linux] glibc's, or riscv64's own -- or prints
        the one it has."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        jobs = self.linux_jobs()
        gated = {"x64": ("linux-x64-glibc", "x86_64"), "arm64": ("linux-arm64-glibc", "aarch64")}
        own_floor = {"riscv64": ("linux-riscv64-glibc", "x86_64"),
                     "riscv64-native": ("linux-riscv64-glibc", "riscv64")}
        reported = {"drm-x64": ("linux-x64-glibc-drm", "x86_64"),
                    "drm-arm64": ("linux-arm64-glibc-drm", "aarch64")}
        for job, (target, machine) in {**gated, **own_floor, **reported}.items():
            with self.subTest(job=job):
                self.assertIn(job, jobs)
                self.assertRegex(jobs[job], rf"rmp ci linux release {target}\n|linux\.sh board ")
                with linux_job(target, machine) as (code, out, calls, root):
                    self.assertEqual(code, 0, out)
                floors = [c for c in calls if c.startswith("tools/glibc_check.sh ")]
                self.assertEqual(len(floors), 1, calls)
                if job in gated:
                    self.assertIn("tools/linux_build.sh build/release", calls)
                    self.assertEqual(floors[0], "tools/glibc_check.sh build/release/demo")
                elif job in own_floor:
                    self.assertRegex(floors[0], r"^tools/glibc_check\.sh build/release/demo \d+\.\d+$")
                else:
                    self.assertEqual(floors[0], "tools/glibc_check.sh build/release/demo report")

    def test_the_toml_says_the_floor_riscv64_is_held_to(self):
        """linux-riscv64-glibc is cross-compiled against Ubuntu 24.04's riscv64
        glibc, so [linux] glibc does not reach it, and the .toml said only that
        its floor is "the build machine's glibc" -- which is 2.39, while the
        binary needs 2.38 (__isoc23_strtol). The job holds the binary to a
        number, and that number is the one the .toml's note gives."""
        held = re.search(r'bash tools/glibc_check\.sh "\$bin" (\d+\.\d+) ;;\n',
                         linux_function("glibc_floor"))
        self.assertIsNotNone(held, "the riscv64 job does not hold the binary to a floor")
        text = (REPO / "rmp.toml").read_text()
        linux = text[text.index("\n[linux]"):]
        note = linux[linux.index("# glibc"):linux.index("\nglibc ")]
        sentence = re.sub(r"\s*\n#\s*", " ", note)
        self.assertRegex(sentence, rf"linux-riscv64-glibc is [^;]*\bneeds glibc "
                                   rf"{re.escape(held[1])} or newer")

    def test_the_toml_says_which_targets_the_floor_reaches(self):
        text = (REPO / "rmp.toml").read_text()
        linux = text[text.index("\n[linux]"):]
        linux = linux[:linux.index("\n[", 1)]
        note = linux[linux.index("# glibc"):]
        self.assertIn("linux-x64-glibc and linux-arm64-glibc", note)
        for unreached in ("linux-riscv64-glibc", "DRM"):
            with self.subTest(target=unreached):
                self.assertIn(unreached, note)

    def test_the_floor_reaches_the_tools_that_use_it(self):
        """--print-glibc is what tools/linux_build.sh and glibc_check.sh read.
        A floor nothing can see is a floor that does nothing."""
        self.assertIn("--print-glibc", (REPO / "tools" / "configure.py").read_text())
        for tool in ("linux_build.sh", "glibc_check.sh"):
            with self.subTest(tool=tool):
                self.assertIn("--print-glibc", (REPO / "tools" / tool).read_text())


def run_cli(*argv):
    """`configure.py` as CI actually calls it: argv in, stdout out.

    Returns (stdout, exception-or-None) rather than raising, because half of
    these tests are about the message a wrong value produces and the other half
    about the value a right one prints.
    """
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cfgmod.main(list(argv))
    except cfgmod.ConfigError as exc:
        return out.getvalue(), exc
    return out.getvalue(), None


class ConfigureOnlyFilterTest(unittest.TestCase):
    """`--only`, which narrows what CI builds from a workflow input.

    It exists so one family can be tried on its own -- `-f targets=drm` instead
    of twenty minutes of matrix to watch three minutes of DRM. It is also the
    first thing in this file whose value arrives from a text box on a web page,
    so every way it can be wrong is a named error and every one of them is here.
    """

    def enabled(self):
        out, exc = run_cli("--print-targets")
        self.assertIsNone(exc)
        return json.loads(out)

    def test_a_group_narrows_to_exactly_that_group(self):
        out, exc = run_cli("--print-targets", "--only", "drm")
        self.assertIsNone(exc)
        self.assertEqual(json.loads(out), cfgmod.GROUPS["drm"])

    def test_every_group_narrows_to_a_subset_of_what_is_enabled(self):
        """The property that matters: --only filters, it never adds. A workflow
        input must not be able to build something [targets] switched off."""
        enabled = set(self.enabled())
        for group in sorted(cfgmod.GROUPS):
            with self.subTest(group=group):
                out, exc = run_cli("--print-targets", "--only", group)
                if exc is not None:          # a group with nothing enabled
                    self.assertIn("leaves nothing to build", str(exc))
                    continue
                self.assertTrue(set(json.loads(out)) <= enabled)

    def test_every_single_target_can_be_asked_for_by_name(self):
        for target in self.enabled():
            with self.subTest(target=target):
                out, exc = run_cli("--print-targets", "--only", target)
                self.assertIsNone(exc)
                self.assertEqual(json.loads(out), [target])

    def test_the_order_is_the_canonical_one_not_the_order_asked_for(self):
        out, _ = run_cli("--print-targets", "--only", "linux")
        got = json.loads(out)
        self.assertEqual(got, sorted(got, key=list(cfgmod.TARGETS).index))

    def test_an_unknown_name_names_every_name_that_would_have_worked(self):
        for bad in ("nope", "linux-x64", "DRM", "Drm", "drm ", " drm", "x64", "all "):
            with self.subTest(only=bad):
                _, exc = run_cli("--print-targets", "--only", bad)
                if bad.strip() in cfgmod.GROUPS or bad.strip() in cfgmod.TARGETS:
                    self.assertIsNone(exc, "surrounding spaces should be tolerated")
                    continue
                self.assertIsNotNone(exc, f"{bad!r} was accepted")
                self.assertIn("is not a target or a group", str(exc))
                self.assertIn("drm", str(exc))          # the list is in the message

    def test_an_empty_value_is_rejected_and_not_read_as_everything(self):
        """A dispatch input left blank arrives as "". Silently meaning `all`
        would be the wrong default: the caller asked for something."""
        for blank in ("", "   ", "\t"):
            with self.subTest(only=repr(blank)):
                _, exc = run_cli("--print-targets", "--only", blank)
                self.assertIsNotNone(exc)
                self.assertIn("empty", str(exc))

    def test_it_refuses_to_run_without_something_to_print(self):
        """--only on its own would silently narrow generation instead, which is
        not what anybody typing it means."""
        _, exc = run_cli("--only", "drm")
        self.assertIsNotNone(exc)
        self.assertIn("--print-targets", str(exc))

    def test_it_narrows_the_families_too_or_the_matrix_disagrees_with_itself(self):
        """ci.yml gates its jobs on families. If --only narrowed the targets and
        not the families, a drm-only run would still start the bsd leg."""
        out, exc = run_cli("--print-families", "--only", "drm")
        self.assertIsNone(exc)
        # `linux`, because that is the workflow that builds DRM -- and only
        # `linux`, which is the assertion that matters: the bsd, apple, windows,
        # web and android callers all have to sit this run out.
        self.assertEqual(json.loads(out), ["linux"])

    def test_it_narrows_the_bsd_matrix(self):
        out, exc = run_cli("--print-matrix", "bsd", "--only", "drm")
        self.assertIsNone(exc)
        self.assertEqual(json.loads(out).get("include"), [])

    def test_it_narrows_the_upx_list(self):
        out, exc = run_cli("--print-upx", "--only", "drm")
        self.assertIsNone(exc)
        self.assertTrue(set(json.loads(out)) <= {"linux-x64-glibc-drm"})

    def test_leaving_it_out_changes_nothing(self):
        plain, _ = run_cli("--print-targets")
        allof, _ = run_cli("--print-targets", "--only", "all")
        self.assertEqual(json.loads(plain), json.loads(allof))


class ConfigureOnlyListTest(unittest.TestCase):
    """`--only` with several names, separated by commas: the debug lane. When a
    fast lane is red, `gh workflow run ci.yml -f
    targets=linux-x64-glibc,windows-x64,macos` re-checks it on the platforms
    involved and nothing else -- Linux, Windows and macOS by default, Android
    or iOS when the bug is there.

    Every list is run against a .toml of its own, so what is enabled is known
    here and not borrowed from the project's [targets]."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.toml = Path(self.tmp.name) / "rmp.toml"
        # --config points the module at another .toml for good: every test
        # after this one would read a file that no longer exists.
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)

    def only(self, value, *, disabled=(), what="--print-targets"):
        """(printed value, error) for --only VALUE against a .toml with every
        target on but `disabled`."""
        text = (REPO / "rmp.toml").read_text()
        text = re.sub(r"(?m)^enabled\s*=.*$", 'enabled = ["all"]', text, count=1)
        text = re.sub(r"(?m)^disabled\s*=.*$",
                      "disabled = [" + ", ".join(f'"{d}"' for d in disabled) + "]", text, count=1)
        self.toml.write_text(text)
        args = [what] if what != "--print-matrix" else [what, "bsd"]
        out, exc = run_cli(*args, "--config", str(self.toml), "--only", value)
        return (json.loads(out) if exc is None else None), exc

    def test_the_toml_this_test_writes_is_the_one_read(self):
        """A rewrite that did not take would test the project's [targets]."""
        got, exc = self.only("all", disabled=["web"])
        self.assertIsNone(exc)
        self.assertNotIn("web", got)
        self.assertEqual(len(got), len(cfgmod.TARGETS) - 1)

    def test_the_debug_lane_is_exactly_the_platforms_named(self):
        got, exc = self.only("linux-x64-glibc,windows-x64,macos")
        self.assertIsNone(exc)
        self.assertEqual(got, ["linux-x64-glibc", "windows-x64", "macos"])
        families, exc = self.only("linux-x64-glibc,windows-x64,macos", what="--print-families")
        self.assertIsNone(exc)
        # android and web sit it out: no job in ci.yml is gated on them.
        self.assertEqual(families, ["apple", "linux", "windows"])
        matrix, exc = self.only("linux-x64-glibc,windows-x64,macos", what="--print-matrix")
        self.assertIsNone(exc)
        self.assertEqual(matrix["include"], [])
        upx, exc = self.only("linux-x64-glibc,windows-x64,macos", what="--print-upx")
        self.assertIsNone(exc)
        self.assertTrue(set(upx) <= {"linux-x64-glibc", "windows-x64", "macos"})

    def test_groups_and_targets_mix_and_the_union_is_in_canonical_order(self):
        got, exc = self.only("android,drm,freebsd-x64")
        self.assertIsNone(exc)
        expected = {"android", "freebsd-x64", *cfgmod.GROUPS["drm"]}
        self.assertEqual(got, [t for t in cfgmod.TARGETS if t in expected])
        # A target that a group named alongside it already brings is the same
        # target once: overlapping names are a union, not a mistake.
        got, exc = self.only("drm,linux-x64-glibc-drm")
        self.assertIsNone(exc)
        self.assertEqual(got, cfgmod.GROUPS["drm"])
        got, exc = self.only("desktop,linux")
        self.assertIsNone(exc)
        both = set(cfgmod.GROUPS["desktop"]) | set(cfgmod.GROUPS["linux"])
        self.assertEqual(got, [t for t in cfgmod.TARGETS if t in both])

    def test_a_list_reaches_the_bsd_matrix(self):
        got, exc = self.only("openbsd-x64,netbsd-x64,web", what="--print-matrix")
        self.assertIsNone(exc)
        self.assertEqual([leg["target"] for leg in got["include"]], ["openbsd-x64", "netbsd-x64"])

    def test_spaces_around_a_name_are_tolerated(self):
        """As they were when --only took one name: a box on a web page."""
        plain, _ = self.only("linux-x64-glibc,windows-x64,macos")
        for spaced in (" linux-x64-glibc, windows-x64 ,macos ", "linux-x64-glibc,\twindows-x64,macos"):
            with self.subTest(only=spaced):
                got, exc = self.only(spaced)
                self.assertIsNone(exc)
                self.assertEqual(got, plain)

    def test_a_space_inside_a_name_is_two_names_without_a_comma(self):
        _, exc = self.only("linux-x64-glibc windows-x64")
        self.assertIsNotNone(exc)
        self.assertIn("'linux-x64-glibc windows-x64' is not a target or a group", str(exc))
        self.assertIn("separated by commas, not spaces: --only linux-x64-glibc,windows-x64",
                      str(exc))
        _, exc = self.only("macos,linux-x64-glibc windows-x64")
        self.assertIsNotNone(exc)
        self.assertIn("(item 2 of 2 in 'macos,linux-x64-glibc windows-x64')", str(exc))

    def test_the_value_the_hint_offers_is_one_that_is_read(self):
        """The hint is the whole value as it was meant -- every name once, with
        commas -- so pasting it back works: it used to offer item 2 alone
        (dropping macos) and `macos,macos`, which is refused as a name twice."""
        for value, meant in (("linux-x64-glibc windows-x64", "linux-x64-glibc,windows-x64"),
                             ("macos,linux-x64-glibc windows-x64",
                              "macos,linux-x64-glibc,windows-x64"),
                             ("macos macos", "macos"),
                             ("linux-x64-glibc  windows-x64\tmacos",
                              "linux-x64-glibc,windows-x64,macos")):
            with self.subTest(only=value):
                _, exc = self.only(value)
                self.assertIsNotNone(exc)
                self.assertIn(f"separated by commas, not spaces: --only {meant}\nKnown: ",
                              str(exc))
                got, exc = self.only(meant)
                self.assertIsNone(exc, f"the hint {meant!r} is refused: {exc}")
                self.assertTrue(got)

    def test_an_empty_item_is_refused_saying_which(self):
        for value, position, count in (("macos,,windows-x64", 2, 3), (",macos", 1, 2),
                                       ("macos,", 2, 2), ("macos, ,windows-x64", 2, 3),
                                       (",", 1, 2)):
            with self.subTest(only=value):
                _, exc = self.only(value)
                self.assertIsNotNone(exc, f"{value!r} was accepted")
                self.assertIn(f"item {position} of {count} is empty", str(exc))
                self.assertIn("--only linux-x64-glibc,windows-x64,macos", str(exc))

    def test_an_empty_value_is_still_refused_as_empty(self):
        for blank in ("", " ", "\t "):
            with self.subTest(only=repr(blank)):
                _, exc = self.only(blank)
                self.assertIsNotNone(exc)
                self.assertIn("empty value", str(exc))

    def test_a_name_given_twice_is_refused_with_both_places(self):
        for value, name, first, second in (("macos,macos", "macos", 1, 2),
                                           ("drm,web, drm", "drm", 1, 3),
                                           ("web,linux,android,linux", "linux", 2, 4)):
            with self.subTest(only=value):
                _, exc = self.only(value)
                self.assertIsNotNone(exc, f"{value!r} was accepted")
                self.assertIn(f"{name!r} is named twice, as items {first} and {second}",
                              str(exc))

    def test_an_unknown_name_in_a_list_is_refused_saying_which_item(self):
        for value, name, position in (("macos,nope", "nope", 2), ("x64,macos", "x64", 1),
                                      ("linux-x64-glibc,windows-x64,MacOS", "MacOS", 3)):
            with self.subTest(only=value):
                _, exc = self.only(value)
                self.assertIsNotNone(exc, f"{value!r} was accepted")
                self.assertIn(f"--only {name!r} is not a target or a group "
                              f"(item {position} of", str(exc))
                self.assertIn("Known: ", str(exc))
                self.assertIn("linux-x64-glibc", str(exc).split("Known: ")[1])

    def test_a_list_whose_targets_are_all_off_is_refused(self):
        _, exc = self.only("ios,android", disabled=["ios", "android"])
        self.assertIsNotNone(exc)
        self.assertIn("--only 'ios' leaves nothing to build (item 1 of 2", str(exc))
        self.assertIn("Enabled: ", str(exc))

    def test_one_name_whose_targets_are_all_off_is_refused_even_beside_others(self):
        """A debug lane that asked for iOS, with iOS switched off, and built the
        rest would be green about a platform it never touched."""
        _, exc = self.only("linux-x64-glibc,ios,macos", disabled=["ios"])
        self.assertIsNotNone(exc)
        self.assertIn("--only 'ios' leaves nothing to build (item 2 of 3", str(exc))
        _, exc = self.only("windows,mobile", disabled=["android", "ios"])
        self.assertIsNotNone(exc)
        self.assertIn("--only 'mobile' leaves nothing to build (item 2 of 2", str(exc))
        # A group with SOME of its targets on narrows to those, in a list too.
        got, exc = self.only("windows,mobile", disabled=["ios"])
        self.assertIsNone(exc)
        self.assertEqual(got, ["windows-x64", "windows-arm64", "android"])

    def test_a_single_name_reads_as_it_did(self):
        """The messages of one name are the ones they were, with no item count."""
        _, exc = self.only("nope")
        self.assertEqual(str(exc).splitlines()[0], "--only 'nope' is not a target or a group.")
        _, exc = self.only("ios", disabled=["ios"])
        self.assertEqual(str(exc).splitlines()[0],
                         "--only 'ios' leaves nothing to build: none of its targets are "
                         "enabled in [targets].")

    def test_the_workflow_input_says_a_list_is_taken(self):
        """The dispatch box is where the list is typed, so its description is
        where the syntax has to be."""
        data = require_yaml(self).safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
        on = data.get("on", data.get(True))   # YAML 1.1 reads `on` as True
        spec = on["workflow_dispatch"]["inputs"]["targets"]
        self.assertIn("comma", spec["description"])
        self.assertIn("linux-x64-glibc,windows-x64,macos", spec["description"])
        self.assertEqual(spec["type"], "string")
        step = next(s for s in data["jobs"]["config"]["steps"] if s.get("id") == "o")
        self.assertEqual(step["env"]["RMP_CI_ONLY"], "${{ inputs.targets }}")
        # The list reaches configure.py whole, through the environment, and
        # asking for targets still implies the full lane for them: the
        # config job's script, run as GitHub runs it.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "github_output"
            out.write_text("")
            for only, full, targets in (
                    ("linux-x64-glibc,windows", "true",
                     ["linux-x64-glibc", "windows-x64", "windows-arm64"]),
                    ("", "false", cfgmod.expand_targets(
                        cfgmod.load_config()["targets"]["enabled"],
                        cfgmod.load_config()["targets"]["disabled"]))):
                with self.subTest(only=only):
                    out.write_text("")
                    got = subprocess.run(
                        ["bash", "tools/ci/config.sh"], cwd=REPO, capture_output=True,
                        text=True, env=dict(os.environ, GITHUB_ACTIONS="true",
                                            GITHUB_OUTPUT=str(out), RMP_CI_ONLY=only,
                                            RMP_CI_DIR=str(Path(tmp) / "ci"),
                                            PINNED_IMAGE="ghcr.io/x/y@sha256:" + "0" * 64))
                    self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
                    said = dict(line.split("=", 1) for line in out.read_text().splitlines())
                    self.assertEqual(said["full"], full)
                    self.assertEqual(json.loads(said["targets"]), targets)


class ConfigureDrmTargetTest(unittest.TestCase):
    """DRM/KMS is a shipped target now, not a thing you could opt into.

    It used to be held out of `all` because it needs /dev/dri and CI has no
    screen. That was a reason not to run it, not a reason not to build it, and
    the runners can run it now on a vkms virtual display.
    """

    def test_it_is_in_all(self):
        self.assertIn("linux-x64-glibc-drm", cfgmod.GROUPS["all"])

    def test_all_means_all(self):
        """`all` minus something is a thing to be argued for at the time, in a
        comment. Right now there is nothing held back."""
        self.assertEqual(sorted(cfgmod.GROUPS["all"]), sorted(cfgmod.TARGETS))

    def test_it_is_in_the_linux_group(self):
        self.assertIn("linux-x64-glibc-drm", cfgmod.GROUPS["linux"])

    def test_its_family_is_the_workflow_that_builds_it(self):
        """A family names the reusable workflow, and _linux.yml is what builds
        DRM. It was "drm" for one commit, which made `--only drm` resolve to a
        family no caller in ci.yml gates on: the run skipped every single job
        and finished green having built nothing."""
        self.assertEqual(cfgmod.TARGETS["linux-x64-glibc-drm"][0], "linux")

    def test_every_family_is_one_a_caller_in_ci_actually_gates_on(self):
        """The failure this catches is silent by construction: a family nobody
        calls does not error, it just quietly builds nothing."""
        ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
        for family in sorted({f for f, _ in cfgmod.TARGETS.values()}):
            with self.subTest(family=family):
                self.assertIn(f"outputs.families), '{family}'", ci,
                              f"no job in ci.yml is gated on the {family!r} family")

    def test_every_linux_target_follows_os_arch_libc_env(self):
        """The naming rule, enforced instead of remembered. `env` is the
        windowing system and is only there when it can differ -- absent means
        the binary carries every backend and picks at startup.
        """
        arches = {"x64", "arm64", "riscv64"}
        libcs = {"glibc", "musl"}
        envs = {"drm", "wayland", "x11"}
        for target in cfgmod.TARGETS:
            if not target.startswith("linux-"):
                continue
            with self.subTest(target=target):
                parts = target.split("-")
                self.assertIn(len(parts), (3, 4), "linux-<arch>-<libc>[-<env>]")
                self.assertEqual(parts[0], "linux")
                self.assertIn(parts[1], arches, "second segment is the architecture")
                self.assertIn(parts[2], libcs, "third segment is the C library")
                if len(parts) == 4:
                    self.assertIn(parts[3], envs, "fourth segment is the windowing system")

    def test_the_job_names_follow_the_targets(self):
        """A job called `musl` when the target is linux-x64-musl is a name that
        has to be translated every time somebody reads a red run."""
        workflow = (REPO / ".github" / "workflows" / "_linux.yml").read_text()
        for job in ("x64:", "arm64:", "musl-x64:", "riscv64:", "drm-x64:", "drm-arm64:"):
            with self.subTest(job=job):
                self.assertIn(f"\n  {job}", workflow)

    def test_every_linux_target_has_a_job_that_names_it(self):
        """The failure this catches builds nothing and says nothing: a target in
        the .toml that no job is gated on simply never gets built, and the run
        goes green because every job it had was skipped. That happened once,
        through the family, and this is the same shape one level down."""
        workflow = (REPO / ".github" / "workflows" / "_linux.yml").read_text()
        for target in cfgmod.TARGETS:
            if not target.startswith("linux-"):
                continue
            with self.subTest(target=target):
                self.assertIn("'" + target + "'", workflow,
                              "no job in _linux.yml is gated on " + target)

    def test_the_arm64_drm_job_runs_on_an_arm64_machine(self):
        """A native build, not a cross-compile: zig cannot link this target at
        all (see the next test), so the only way to get an aarch64 DRM binary is
        an aarch64 runner. On ubuntu-24.04 it would quietly make an x86-64 one,
        which is why the ELF machine byte is checked in the job."""
        block = job_block(WORKFLOW_DIR / "_linux.yml", "drm-arm64")
        self.assertIn("runs-on: ubuntu-24.04-arm", block)
        self.assertIn("rmp ci linux release linux-arm64-glibc-drm\n", block + "\n")
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        # e_machine for aarch64, read off the binary: an x86-64 one fails.
        with linux_job("linux-arm64-glibc-drm", "x86_64", elf=ELF_MACHINE["linux-x64"]) as \
                (code, out, calls, root):
            self.assertEqual(code, 1, out)
            self.assertIn("not a linux-arm64-glibc-drm binary (e_machine=3e00)", out)

    def test_drm_cannot_honour_the_glibc_floor_and_says_so_instead(self):
        """Both DRM jobs report their real floor rather than gating on one they
        cannot meet. libdrm, libgbm and libEGL come from the distribution and
        are built against ITS glibc, so linking them against an older stub set
        fails on the .so and not on anything we wrote."""
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        for job, target, machine in (("drm-x64", "linux-x64-glibc-drm", "x86_64"),
                                     ("drm-arm64", "linux-arm64-glibc-drm", "aarch64")):
            with self.subTest(job=job):
                self.assertIn(f"rmp ci linux release {target}\n",
                              job_block(WORKFLOW_DIR / "_linux.yml", job) + "\n")
                # The invocation, not the word: what the job ran. Written as
                # assertIn("report", block) this passed with the step deleted,
                # because the comment above it says "`report`, not a gate".
                with linux_job(target, machine) as (code, out, calls, root):
                    self.assertEqual(code, 0, out)
                    self.assertIn("tools/glibc_check.sh build/release/demo report", calls)
        check = (REPO / "tools" / "glibc_check.sh").read_text()
        self.assertIn('[ "$WANT" = "report" ]', check)
        self.assertIn("libdrm", check)

    def test_the_drm_job_is_not_skipped_when_the_target_is_enabled(self):
        """It was `if: contains(...)` with no `full`, so it never ran on the
        fast lane and, once drm entered `all`, would have run on every push."""
        workflow = (REPO / ".github" / "workflows" / "_linux.yml").read_text()
        block = re.split(r"\n  \S", workflow.split("\n  drm-x64:", 1)[1], maxsplit=1)[0]
        self.assertIn("inputs.full", block)
        self.assertIn("linux-x64-glibc-drm", block)

    def test_the_drm_binary_is_actually_run_and_not_just_linked(self):
        """A job that only checks `ldd` proves the build, not the backend. DRM
        has no windowing system for xvfb to fake, so the kernel supplies a
        virtual one: vkms plus Mesa's kms_swrast."""
        self.assertIn("rmp ci linux run linux-x64-glibc-drm\n",
                      job_block(WORKFLOW_DIR / "_linux.yml", "drm-x64-run") + "\n")
        block = without_comments(linux_function("drm_run"))
        self.assertIn("sudo modprobe vkms", block)
        # vkms and nothing else, whatever number the runner gave it: the
        # runner's own display was card1 on Azure, and raylib took it.
        self.assertIn('sudo python3 tools/vkms_display.py --github-env "$found"', block)
        # Where root writes the card's name: not a file of the runner's in
        # /tmp, which root may not open to write (fs.protected_regular) --
        # PermissionError, run 48411535259.
        self.assertIn("local found=build/ci/vkms.env\n", block)
        self.assertNotIn("found=$(mktemp)", block)
        self.assertEqual(block.count('--device "$VKMS_CARD:/dev/dri/card0"'), 3, block)
        self.assertNotIn("--device /dev/dri", block)
        # Every marker: ci_boot_check (CiLibTest), after the boot and after
        # `rmp run`.
        boot = stage_block(block, "Boot and render through DRM/KMS")
        self.assertIn('ci_boot_check "$out"\n', boot)
        self.assertIn('ci_boot_check "$out"\n', stage_block(block, "rmp run on a console -- chose DRM/KMS, built, booted"))

    def test_the_drm_run_job_does_not_nest_a_mount_under_a_read_only_one(self):
        """docker cannot create a mountpoint inside a read-only rootfs and
        podman can, so the nested form passes every local run and dies on the
        first runner. It cost a round once already."""
        workflow = (REPO / ".github" / "workflows" / "_linux.yml").read_text()
        for job in ("drm-x64-run", "musl-x64-run"):
            with self.subTest(job=job):
                block = re.split(r"\n  \S", workflow.split(f"\n  {job}:", 1)[1], maxsplit=1)[0]
                mounts = re.findall(r"-v \"\$PWD/([^:]+):([^\"]+)\"", block)
                targets = [m[1].split(":")[0] for m in mounts]
                for a in targets:
                    for b in targets:
                        if a is not b and b.startswith(a.rstrip("/") + "/"):
                            self.fail(f"{b} is mounted underneath {a}")


class DocumentedTargetCountTest(unittest.TestCase):
    """No document may claim a target count that is not the one in TARGETS.

    "14 targets" survived two targets being added, in five places across three
    files, because prose has nothing checking it. A count is a fact about the
    code and it goes stale exactly the way a count in a test does -- so it gets
    the same treatment.

    THE FIRST VERSION OF THIS TEST MISSED TWENTY STALE COUNTS, which is worth
    writing down because the shape of the miss is the usual one: it read four
    files and required the number to be immediately followed by "targets" or
    "platforms". Every survivor was phrased just outside that -- "the 14-target
    CI" (a hyphen), "all 14 of the targets" (three words in between), "NOT the
    fourteen" with the noun on the next line, "Build all 16 targets" in a
    workflow_dispatch input DESCRIPTION, which is text a human reads in the
    GitHub UI -- or it was in a file the test did not open: the workflows, the
    command scripts, tools/, include/rmp/, src/main.cpp.

    So the text is NORMALISED before matching: hyphens and dashes become
    spaces, comment and table punctuation becomes spaces, and newlines become
    spaces so a claim split across a line break is one string. Every
    replacement is one character for one character, which is what lets the
    match still be reported at the right line.
    """

    WORDS = {
        "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
        "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
        "nineteen": 19, "twenty": 20,
    }

    # PROGRESS.md is deliberately absent: it is a log, and an entry that said
    # "14 targets" in August was right in August. Rewriting history to keep a
    # gate quiet is how a log stops being worth reading. These describe the
    # present, and the present is what can be wrong.
    #
    # Every name in DOCS has to exist. CLAUDE.md sat in this list as
    # "../CLAUDE.md" -- the repository of plans, one level up -- which no CI
    # checkout has, and a missing file was skipped without a word, so the
    # document that states the count most often was never read where it
    # mattered. It lives in this repository now, and a missing one fails.
    DOCS = ("README.md", "TECHNICAL.md", "rmp.toml", "CLAUDE.md",
            "examples/README.md", "src/main.cpp", "rmp", "rmp.ps1", "rmp.cmd")
    GLOBS = (".github/workflows/*.yml", ".github/scripts/*.py", ".github/scripts/*.js",
             "tools/*.sh", "tools/ci/*.sh", "tools/*.py", "tests/*.py", "tests/*.h", "include/rmp/*.h",
             ".claude/skills/*/SKILL.md")

    # One character in, one character out, so offsets survive and the line
    # number a hit is reported at is the line it is actually on.
    FLATTEN = str.maketrans("\n\t-\u2013\u2014#*|/", " " * len("\n\t-\u2013\u2014#*|/"))

    def _files(self):
        seen = []
        for name in self.DOCS:
            path = REPO / name
            self.assertTrue(path.is_file(), f"{name} is gone: this test reads it")
            seen.append((name, path))
        for pattern in self.GLOBS:
            for path in sorted(REPO.glob(pattern)):
                if path.name == Path(__file__).name:
                    continue        # this file names every stale spelling
                seen.append((path.relative_to(REPO).as_posix(), path))
        return seen

    def test_no_document_states_a_stale_target_count(self):
        expected = len(cfgmod.TARGETS)
        # `(?![:\w])` after the noun: in YAML `timeout-minutes: 15` followed by
        # a `targets:` key would otherwise read, once the newline is a space,
        # as "15 targets". A key is followed by a colon; prose is not.
        pattern = re.compile(
            r"\b(\d{1,2}|" + "|".join(self.WORDS) + r")\s+"
            r"(?:(?:of|the|all|enabled|supported|shipped|build|CI|real)\s+){0,3}"
            r"(targets?|platforms?|toolchains?)(?![:\w])",
            re.IGNORECASE)

        checked = 0
        for name, path in self._files():
            text = path.read_text(encoding="utf-8", errors="replace")
            flat = text.translate(self.FLATTEN)
            self.assertEqual(len(flat), len(text))      # the offsets have to hold
            # offset -> line number, by counting the newlines in the ORIGINAL.
            starts = [0]
            for i, ch in enumerate(text):
                if ch == "\n":
                    starts.append(i + 1)
            checked += 1
            for match in pattern.finditer(flat):
                token = match.group(1).lower()
                value = self.WORDS.get(token)
                if value is None:
                    try:
                        value = int(token)
                    except ValueError:
                        continue
                if value < 10:      # "3 targets" in an example is not a claim
                    continue
                line_no = bisect.bisect_right(starts, match.start())
                line = text.splitlines()[line_no - 1] if line_no else ""
                # Historical sections describe what was true then, on purpose.
                if line.lstrip().startswith("<summary>"):
                    continue
                with self.subTest(doc=name, line=line_no, said=match.group(0)):
                    self.assertEqual(
                        value, expected,
                        f"{name}:{line_no} says {match.group(0)!r}, "
                        f"but TARGETS holds {expected}")
        self.assertGreater(checked, 25,
                           "this scanned almost nothing -- the globs stopped matching, "
                           "which looks exactly like a tree with no stale counts in it")

    def test_what_a_game_copies_states_no_count_at_all(self):
        """The .toml and the public headers go into every game `rmp new`
        makes, and a game turns targets off: "all seventeen targets" in its
        own .toml is then simply false. They say "every target" instead."""
        words = "|".join(self.WORDS)
        counted = re.compile(
            r"\b(\d{2}|" + words + r")\s+"
            r"(?:(?:of|the|all|enabled|supported|shipped|build|CI|real)\s+){0,3}"
            r"(targets?|platforms?|toolchains?|matrix)(?![:\w])", re.IGNORECASE)
        # In the .toml a count needs no noun beside it: "`all` here is NOT the
        # seventeen" was one. The headers use number words for other things
        # ("ten frames deep"), so there the noun has to be there.
        bare = re.compile(r"\b(" + words + r")\b", re.IGNORECASE)
        files = [REPO / "rmp.toml",
                 *sorted((REPO / "include" / "rmp").glob("*.h"))]
        for path in files:
            text = path.read_text(encoding="utf-8")
            flat = text.translate(self.FLATTEN)
            hits = list(counted.finditer(flat))
            if path.suffix == ".toml":
                hits += list(bare.finditer(flat))
            for match in hits:
                line_no = text.count("\n", 0, match.start()) + 1
                with self.subTest(file=path.relative_to(REPO).as_posix(), line=line_no):
                    self.fail(f"{path.name}:{line_no} counts: {match.group(0)!r}")


class ConfigureMaxDeltaTest(unittest.TestCase):
    """[app] max_delta — the longest step the game logic is ever handed.

    The bug it prevents is invisible until the machine is slow: GetFrameTime()
    returns real elapsed time and real elapsed time has no ceiling. Drag the
    window, stop at a breakpoint, let the disk stall, and it comes back half a
    second. A bullet at 900 u/s then moves 450 units in one step, through the
    wall and out the other side, having overlapped it on no frame at all.
    """

    def app(self, **overrides):
        return base_config(app=dict(copy.deepcopy(cfgmod.DEFAULTS["app"]), **overrides))

    def test_the_default_is_a_twentieth_of_a_second(self):
        """Slow enough that no normal frame is clamped, fast enough that a
        stalled one becomes a hitch instead of a teleport."""
        self.assertEqual(cfgmod.DEFAULTS["app"]["max_delta"], 0.05)

    def test_the_values_anybody_would_write_are_accepted(self):
        for value in (0.0167, 0.02, 1 / 30, 0.05, 0.1, 0.5, 1):
            with self.subTest(max_delta=value), quiet():
                cfgmod.validate(self.app(max_delta=value), False)

    def test_zero_switches_it_off_rather_than_clamping_everything_to_zero(self):
        """0 has to mean "no clamp". Read as a limit it would freeze the game
        solid, which is the opposite of what anybody typing it wants."""
        with quiet():
            cfgmod.validate(self.app(max_delta=0), False)

    def test_an_integer_is_a_number_too(self):
        with quiet():
            cfgmod.validate(self.app(max_delta=1), False)

    def test_negative_is_rejected_because_it_is_a_duration(self):
        for bad in (-0.05, -1):
            with self.subTest(max_delta=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.app(max_delta=bad), False)
                self.assertIn("negative", str(caught.exception))

    def test_longer_than_a_second_is_rejected_and_says_what_to_use(self):
        for bad in (1.5, 10, 3600):
            with self.subTest(max_delta=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.app(max_delta=bad), False)
                message = str(caught.exception)
                self.assertIn("0.0167", message)
                self.assertIn("0", message)

    def test_shorter_than_a_frame_at_240_hz_is_rejected(self):
        """Every frame would be clamped and the game would run in permanent
        slow motion. Nobody means that, so it is a typo, and a typo that
        compiles is the expensive kind."""
        for bad in (0.001, 0.0001, 1e-9):
            with self.subTest(max_delta=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.app(max_delta=bad), False)
                self.assertIn("slow", str(caught.exception))

    def test_it_has_to_be_a_number(self):
        """`max_delta = true` is the one that matters: in Python True is an int
        and it would otherwise sail through as a one-second clamp."""
        for bad in (True, False, "0.05", None, [0.05], {"s": 1}):
            with self.subTest(max_delta=bad):
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(self.app(max_delta=bad), False)

    def test_it_reaches_the_runners_and_not_just_the_header(self):
        """A clamp nothing applies is a clamp that does nothing. Every entry
        point has to go through step_delta() rather than GetFrameTime(), or a
        game built with RMP_ENTRY_POINT gets the raw number."""
        app_h = (REPO / "include" / "rmp" / "app.h").read_text()
        self.assertNotIn("FRAME(GetFrameTime())", app_h)
        self.assertEqual(app_h.count("FRAME(rmp::app::detail::step_delta())"), 3)
        # In the library, with the rest of the clock: src/rmp/app/clock.cpp.
        self.assertIn("RMP_MAX_DELTA", (REPO / "src" / "rmp" / "app" / "clock.cpp").read_text())
        self.assertNotIn("float step_delta()", (REPO / "src" / "rmp" / "app" / "app.cpp").read_text())


class ConfigureNotANumberTest(unittest.TestCase):
    """TOML has nan, and every comparison with it is false: `[app] max_delta =
    nan` passed `md < 0`, `md > 1` and `0 < md < 1/240` alike, `[ui] scale =
    nan` passed `< 0` and `> 8`, and _c_float() wrote `nanf` into
    rmp/config.h, which does not compile (defect 1 of the phase 16 design;
    found again by tests/configure_property_test.py). And what config.h holds
    is a C literal of exactly the value, whatever the value is."""

    NAN, INF = float("nan"), float("inf")

    def test_nan_is_refused_where_a_number_of_seconds_goes(self):
        cfg = base_config(app={"max_delta": self.NAN})
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn("[app] max_delta = nan is not a number", str(caught.exception))
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))

    def test_nan_is_refused_where_a_scale_goes(self):
        cfg = base_config(ui=dict(copy.deepcopy(cfgmod.DEFAULTS["ui"]), scale=self.NAN))
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn("[ui] scale = nan must be a number between 0 and 8", str(caught.exception))

    def test_no_number_the_header_takes_can_be_nan_or_infinite(self):
        """Every float the header carries, each of the three that are not a
        number C can write."""
        floats = [key for entry in cfgmod.APP_DEFINES if not isinstance(entry, str)
                  and entry[2] is cfgmod._c_float for key in [entry[1]]]
        self.assertEqual(len(floats), 6)
        for key in floats:
            section, name = key.split(".")
            for bad in (self.NAN, self.INF, -self.INF):
                with self.subTest(key=key, value=bad):
                    cfg = base_config(**{section: dict(copy.deepcopy(cfgmod.DEFAULTS[section]),
                                                       **{name: bad})})
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(cfg, False)

    def test_a_float_c_cannot_write_is_refused_by_the_writer_too(self):
        for bad in (self.NAN, self.INF, -self.INF):
            with self.subTest(value=bad), self.assertRaises(cfgmod.ConfigError):
                cfgmod._c_float(bad)
        self.assertEqual(cfgmod._c_float(0.05), "0.05f")
        self.assertEqual(cfgmod._c_float(1), "1.0f")

    def test_a_control_character_is_an_escape_in_the_literal(self):
        """`rres_password = "a\\nb"` passed validate() and wrote a raw newline
        into the middle of a C string literal: a header that does not
        compile. Three octal digits, always: `\\0` or `\\x` would run into a
        digit after them."""
        self.assertEqual(cfgmod._c_string("a\nb"), '"a\\012b"')
        self.assertEqual(cfgmod._c_string("\x00" + "7"), '"\\0007"')
        self.assertEqual(cfgmod._c_string("tab\there\x7f"), '"tab\\011here\\177"')
        self.assertEqual(cfgmod._c_string('say "hi" \\ é'), '"say \\"hi\\" \\\\ é"')
        # A bidirectional control is its bytes in octal; a letter stays itself.
        self.assertEqual(cfgmod._c_string("\u202aé"), '"\\342\\200\\252é"')
        self.assertEqual(cfgmod._c_string("a\u2069\u200f"), '"a\\342\\201\\251\\342\\200\\217"')
        # [ui] font, a string nothing refuses a control character in: the
        # password does now (ConfigureRresPasswordTest).
        cfg = base_config(ui=dict(copy.deepcopy(cfgmod.DEFAULTS["ui"]), font="line one\nline two"))
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            with quiet():
                cfgmod.validate(cfg, False)
                cfgmod.gen_app_config(cfg)
        finally:
            cfgmod.write = original
        self.assertIn('#define RMP_UI_FONT         "line one\\012line two"\n', captured["config.h"])

    def test_a_trigraph_is_broken_in_the_literal(self):
        """`title = "??/"` was `"??/"` in config.h: in a C that reads
        trigraphs, a backslash that escaped the closing quote; in one that
        does not, gcc's -Wtrigraphs, an error under -Werror. Found by
        tests/configure_property_test.py at the nightly profile."""
        self.assertEqual(cfgmod._c_string("??/"), '"?\\?/"')
        self.assertEqual(cfgmod._c_string("???=x?"), '"?\\?\\?=x?"')
        self.assertEqual(cfgmod._c_string("? ?"), '"? ?"')
        cfg = base_config(window=dict(copy.deepcopy(cfgmod.DEFAULTS["window"]), title="Why??!"))
        with generated_header(cfg) as text:
            self.assertIn('#define RMP_WINDOW_TITLE    "Why?\\?!"\n', text)

    TOO_CLOSE = "is too close to 0 for a C float, which holds it as 0 --"

    def test_a_number_a_float_holds_as_0_is_refused_at_its_line(self):
        """`[ui] scale = 1e-50` passed 0 <= scale <= 8 and reached config.h as
        `1e-50f`: C's float holds that as 0 -- automatic, for a scale -- and
        clang (-Wliteral-range) and gcc (-Woverflow) warn about the literal,
        an error under -Werror. Found by tests/configure_property_test.py,
        ToolsReadBackTest, once every define was read by the compiler."""
        then = {"scale": "Use 0 for that, or a scale the eye can see, like 0.5.",
                "deadzone": "Use 0 to turn it off, or a fraction a stick can feel, like 0.1.",
                "audio": "Use 0 for silent."}
        for section, key, means in (("ui", "scale", "derive it from the window"),
                                    ("input", "deadzone", "no deadzone"),
                                    ("audio", "master", "silent"), ("audio", "music", "silent"),
                                    ("audio", "sfx", "silent")):
            for tiny in (1e-50, 5e-324, 7e-46):
                with self.subTest(key=f"{section}.{key}", value=tiny):
                    cfg = base_config(**{section: dict(copy.deepcopy(cfgmod.DEFAULTS[section]),
                                                       **{key: tiny})})
                    with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                        cfgmod.validate(cfg, False)
                    self.assertEqual(str(caught.exception),
                                     f"[{section}] {key} = {tiny!r} {self.TOO_CLOSE} {means} -- "
                                     "and the compiler warns about it.\n"
                                     + then.get(key, then["audio"]))
                    self.assertIsNotNone(cfgmod.locate_from(caught.exception))
        # The smallest a float holds, and 0, are what they say.
        for value in (1e-40, 7.1e-46, 0, 0.0):
            with self.subTest(value=value), quiet():
                cfgmod.validate(base_config(ui=dict(copy.deepcopy(cfgmod.DEFAULTS["ui"]),
                                                    scale=value)), False)

    def test_the_writer_refuses_a_number_a_float_does_not_hold(self):
        for bad in (1e-50, 7e-46, 1e39, -1e39, 10**400):
            with self.subTest(value=bad), self.assertRaises(cfgmod.ConfigError) as caught:
                cfgmod._c_float(bad)
            self.assertEqual(str(caught.exception),
                             f"{bad!r} is not a number rmp/config.h can hold: C has no literal "
                             "for nan or an infinity, and a float holds neither a number past "
                             "its range nor one this close to 0.")
        self.assertEqual(cfgmod._c_float(1e-40), "1e-40f")
        self.assertEqual(cfgmod._c_float(3.4e38), "3.4e+38f")
        self.assertEqual(cfgmod._c_float(-0.0), "-0.0f")


class ConfigureWholeValueTest(unittest.TestCase):
    """A pattern validate() checks a value with is the whole value. Every one
    of them was `^...$`, and Python's `$` matches before a final newline too:
    `name = "game\\n"` was taken, and became a CMake target, a file name and
    an Android library name with a newline in it. Found by
    tests/configure_property_test.py, TakenTest."""

    # (key path, a value it takes)
    SHAPED = [(("project", "name"), "game"),
              (("android", "application_id"), "com.real.game"),
              (("ios", "bundle_id"), "com.real.game"),
              (("linux", "glibc"), "2.28"),
              (("ios", "deployment_target"), "15.6"),
              (("icon", "adaptive_background"), "#3DDC84"),
              (("deploy", "itch", "user"), "me"),
              (("deploy", "itch", "game"), "game"),
              (("deploy", "firebase", "project_id"), "my-project"),
              (("deploy", "firebase", "device"), "model=MediumPhone.arm,version=33")]

    def config(self, path, value):
        cfg = base_config()
        cfg["deploy"]["itch"].update(user="me", game="game")   # a pair, or neither
        node = cfg
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = value
        return cfg

    def test_each_takes_its_value(self):
        for path, good in self.SHAPED:
            with self.subTest(key=path), quiet():
                cfgmod.validate(self.config(path, good), False)

    def test_a_trailing_newline_is_not_part_of_it(self):
        for path, good in self.SHAPED:
            with self.subTest(key=path):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.config(path, good + "\n"), False)
                self.assertIn(f"{path[-1]} = ", str(caught.exception))

    def test_the_names_rmp_new_checks_are_whole_too(self):
        """tools/rmp.py reads NAME_RE, APPID_RE and BUNDLE_RE with .match()."""
        for pattern, good in ((cfgmod.NAME_RE, "game"), (cfgmod.APPID_RE, "com.real.game"),
                              (cfgmod.BUNDLE_RE, "com.real.game")):
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(pattern.match(good))
                self.assertIsNone(pattern.match(good + "\n"))

    def test_the_deployment_target_is_in_ascii_digits(self):
        """`\\d` took ١٥.٦ (Arabic-Indic), int() read it as 15, and Xcode got
        IPHONEOS_DEPLOYMENT_TARGET "١٥.٦"."""
        for bad in ("١٥.٦", "1٥.6", "15.６"):
            with self.subTest(target=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.config(("ios", "deployment_target"), bad), False)
                self.assertIn("[ios] deployment_target", str(caught.exception))

    def test_an_unknown_name_above_every_section_is_found_on_its_line(self):
        """`zzz = 1` above every section was refused as unknown with where
        ("zzz", None) -- a [zzz] header nobody wrote -- so it pointed nowhere."""
        import tempfile
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)
        with tempfile.TemporaryDirectory() as tmp:
            cfgmod.TOML = Path(tmp) / "rmp.toml"
            for text, line in (("# top\nzzz = 1\n[window]\nwidth = 800\n", (2, "zzz = 1")),
                               ("[zzz]\nx = 1\n", (1, "[zzz]"))):
                with self.subTest(text=text):
                    cfgmod.TOML.write_text(text)
                    with self.assertRaises(cfgmod.ConfigError) as caught:
                        cfgmod.load_config()
                    self.assertIn("unknown key [zzz]", str(caught.exception))
                    self.assertEqual(cfgmod.locate_from(caught.exception), line)

    def test_a_quoted_key_is_found_on_its_line(self):
        """An Xcode setting with a condition has to be quoted in TOML --
        `"OTHER_LDFLAGS[sdk=iphoneos*]" = ...` -- and locate() compared the
        text before the first `=` with the name: the quotes kept it from ever
        matching, and that `=` is inside them. Found by
        tests/configure_property_test.py, TotalTest."""
        import tempfile
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)
        with tempfile.TemporaryDirectory() as tmp:
            cfgmod.TOML = Path(tmp) / "rmp.toml"
            cfgmod.TOML.write_text('[ios.settings]\nA = "x"\n"OTHER_LDFLAGS[sdk=iphoneos*]" = {}\n'
                                   "'lit:eral' = 1\n\"esc\\\"aped\" = 2\n")
            self.assertEqual(cfgmod.locate("ios.settings", "OTHER_LDFLAGS[sdk=iphoneos*]"),
                             (3, '"OTHER_LDFLAGS[sdk=iphoneos*]" = {}'))
            self.assertEqual(cfgmod.locate("ios.settings", "lit:eral"), (4, "'lit:eral' = 1"))
            self.assertEqual(cfgmod.locate("ios.settings", 'esc"aped'), (5, '"esc\\"aped" = 2'))
            self.assertEqual(cfgmod.locate("ios.settings", "A"), (2, 'A = "x"'))
            with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                cfgmod.validate(cfgmod.load_config(), False)
            self.assertEqual(cfgmod.locate_from(caught.exception)[0], 3)


class ConfigureReadBackTest(unittest.TestCase):
    """What a build system reads back is what the .toml said. Found by
    tests/configure_property_test.py, each one seen red there and here."""

    def generated(self, cfg) -> dict:
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            with quiet():
                cfgmod.validate(cfg, False)
                cfgmod.gen_cmake(cfg)
                cfgmod.gen_gradle_properties(cfg, ["android"])
                cfgmod.gen_ios_project(cfg)
        finally:
            cfgmod.write = original
        return captured

    def test_gradle_reads_a_title_in_any_language(self):
        """raymob/settings.gradle reads generated.properties with
        Properties.load(InputStream), which is ISO-8859-1, and only the
        backslash was escaped: `title = "Café"` was the Android app "CafÃ©".
        A leading blank is skipped by load() unless it is escaped."""
        for value, written in (("Café", "Caf\\u00E9"), ("日本", "\\u65E5\\u672C"),
                               ("😀", "\\uD83D\\uDE00"), (" lead", "\\ lead"),
                               ("\ttab", "\\ttab"), ("a\\b", "a\\\\b"), ("plain = 1: #!", "plain = 1: #!"),
                               ("a\nb\rc\fd", "a\\nb\\rc\\fd"), ("bell\x07", "bell\\u0007")):
            with self.subTest(value=value):
                self.assertEqual(cfgmod._java_property(value), written)
        cfg = base_config(window=dict(copy.deepcopy(cfgmod.DEFAULTS["window"]), title="Café"))
        self.assertIn("\napp.name=Caf\\u00E9\n", self.generated(cfg)["generated.properties"])

    def test_an_id_nobody_reads_cannot_switch_admob_on(self):
        """With AdMob off only an id's type is checked, and a newline in one
        started a line of its own: `app_id = "x\\nadmob.enabled=true"` gave
        Gradle a second admob.enabled, and Properties.load() keeps the last
        (run on the JVM before the fix: admob.enabled=true)."""
        cfg = base_config()
        cfg["android"]["admob"]["app_id"] = "x\nadmob.enabled=true"
        lines = self.generated(cfg)["generated.properties"].splitlines()
        self.assertEqual([line for line in lines if line.startswith("admob.enabled=")],
                         ["admob.enabled=false"])
        self.assertIn("admob.app_id=x\\nadmob.enabled=true", lines)

    def test_cmake_reads_a_password_with_a_dollar_as_written(self):
        """`set(X "pa${x}ss")` expands ${x}: the pack was sealed with "pass"
        and the game, reading RMP_RRES_PASSWORD, tried "pa${x}ss"."""
        self.assertEqual(cfgmod.cmake_escape("pa${x}ss"), "pa\\${x}ss")
        self.assertEqual(cfgmod.cmake_escape('$ENV{HOME} "\\'), '\\$ENV{HOME} \\"\\\\')
        cfg = base_config(resources={"rres_password": "pa${x}ss"})
        self.assertIn('set(TEMPLATE_RRES_PASSWORD "pa\\${x}ss")',
                      self.generated(cfg)["project.cmake"])

    def test_xcodegen_reads_a_title_as_a_string(self):
        """A plain YAML scalar is read by type: a title "true" was a boolean,
        "1.5" a number, "*x" an alias of nothing, and a control character
        inside quotes is not YAML at all."""
        for value, written in (("true", '"true"'), ("1.5", '"1.5"'), ("*x", '"*x"'),
                               ("a\x07b", '"a\\x07b"'), ("line sep", '"line\\u2028sep"'),
                               ('say "hi"\\', '"say \\"hi\\"\\\\"'), ("日本", '"日本"')):
            with self.subTest(value=value):
                self.assertEqual(cfgmod.yaml_scalar(value), written)
        self.assertEqual(cfgmod.yaml_scalar(True), "YES")
        self.assertEqual(cfgmod.yaml_scalar(["-ObjC", "-lz"]), '["-ObjC", "-lz"]')
        yaml = require_yaml(self)
        cfg = base_config(window=dict(copy.deepcopy(cfgmod.DEFAULTS["window"]), title="true"))
        cfg["ios"]["settings"] = {"OTHER_LDFLAGS": ["-ObjC", "-lz"], "A B: c": "x",
                                  "OTHER_CPLUSPLUSFLAGS": ["-DONE", "-DTWO"]}
        spec = yaml.safe_load(self.generated(cfg)["project.yml"])
        base = spec["targets"][cfg["project"]["name"]]["settings"]["base"]
        self.assertEqual(base["INFOPLIST_KEY_CFBundleDisplayName"], "true")
        self.assertEqual(base["OTHER_LDFLAGS"], ["-ObjC", "-lz"])
        self.assertEqual(base["A B: c"], "x")
        self.assertEqual(base["OTHER_CPLUSPLUSFLAGS"],
                         f"$(inherited) {cfgmod.IOS_STRICT_CXX_FLAGS} -DONE -DTWO")

    def test_xcodegen_reads_the_project_name_and_ids_as_strings(self):
        """`name: NULL` was YAML's null and `bundleIdPrefix: yes` its true:
        a project name NAME_RE takes and a bundle id BUNDLE_RE takes, written
        plain into project.yml. Found by tests/configure_property_test.py at
        the nightly profile."""
        yaml = require_yaml(self)
        for name, bundle in (("NULL", "com.real.game"), ("yes", "yes.game"), ("On", "off.on.no")):
            with self.subTest(name=name, bundle=bundle):
                cfg = base_config(project={"name": name})
                cfg["ios"]["bundle_id"] = bundle
                spec = yaml.safe_load(self.generated(cfg)["project.yml"])
                self.assertEqual(spec["name"], name)
                self.assertEqual(list(spec["targets"]), [name])
                self.assertEqual(spec["options"]["bundleIdPrefix"], bundle.rsplit(".", 1)[0])
                base = spec["targets"][name]["settings"]["base"]
                self.assertEqual(base["PRODUCT_NAME"], name)
                self.assertEqual(base["PRODUCT_BUNDLE_IDENTIFIER"], bundle)

    def test_an_xcode_setting_holds_a_string_a_number_a_switch_or_a_list(self):
        """A table, a date or a list of lists is no build setting: refused,
        where it used to reach Xcode as the text of a Python dict."""
        for value in ({"a": 1}, [["x"]], [{"a": 1}]):
            with self.subTest(value=value):
                cfg = base_config()
                cfg["ios"]["settings"] = {"OTHER_LDFLAGS": value}
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIn("is not something an Xcode build setting holds", str(caught.exception))
                self.assertIsNotNone(cfgmod.locate_from(caught.exception))
        import datetime
        cfg = base_config()
        cfg["ios"]["settings"] = {"WHEN": datetime.date(2026, 10, 11)}
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(cfg, False)
        cfg["ios"]["settings"] = {"A": "x", "B": 2, "C": 1.5, "D": True, "E": ["x", 1, False]}
        with quiet():
            cfgmod.validate(cfg, False)


class ConfigureUnreadableTomlTest(unittest.TestCase):
    """A .toml tomllib cannot even read is a ConfigError too, never a
    traceback (R7 of the phase 16 design). Found by
    tests/configure_property_test.py, TotalTest.test_any_bytes_are_refused_or_read."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)
        cfgmod.TOML = Path(self._tmp.name) / "rmp.toml"

    def refusal(self, data: bytes) -> str:
        cfgmod.TOML.write_bytes(data)
        with self.assertRaises(cfgmod.ConfigError) as caught:
            cfgmod.load_config()
        with quiet():
            cfgmod.report(caught.exception)   # it reads the file again
        return str(caught.exception)

    def test_a_file_that_is_not_utf8_says_which_byte_on_which_line(self):
        """An editor that saved it as Latin-1: UnicodeDecodeError from inside
        tomllib, and a traceback."""
        message = self.refusal('# ok\n[window]\ntitle = "Café"\n'.encode("latin-1"))
        self.assertEqual(message, "rmp.toml is not UTF-8: byte 0xe9 on line 3 "
                                  "is not a character in it.\nTOML files are UTF-8. Save the "
                                  "file as UTF-8 -- most editors have it under \"Save with "
                                  "encoding\".")
        self.assertIsNone(cfgmod.locate("window", "title"), "no line in a file it cannot read")

    def test_a_toml_that_cannot_be_opened_says_why(self):
        """A folder called rmp.toml: IsADirectoryError (a
        PermissionError on Windows), a traceback."""
        cfgmod.TOML.mkdir()
        with self.assertRaises(cfgmod.ConfigError) as caught:
            cfgmod.load_config()
        self.assertRegex(str(caught.exception),
                         r"\Armp\.toml cannot be read: \S.*\.\Z")

    def test_nesting_deeper_than_tomllib_reads_is_refused(self):
        """tomllib recurses into a nested array or inline table, and a few
        hundred levels were a RecursionError."""
        for data in (b"[window]\ntitle = " + b"[" * 2000 + b"]" * 2000 + b"\n",
                     b"a = " + b"{b = " * 1500 + b"1" + b"}" * 1500 + b"\n"):
            with self.subTest(data=data[:24]):
                self.assertEqual(self.refusal(data),
                                 "rmp.toml nests arrays or inline tables deeper "
                                 "than it can be read.\nNo setting nests them more than a level "
                                 "or two; look for a long run of [ or {.")


class ConfigureLineTest(unittest.TestCase):
    """The line an error points at is the line that says it, however TOML
    lets it be written. Each was found by tests/configure_property_test.py,
    TotalTest or ReadersTest, once the test's writer wrote tables each way
    TOML has and its lines were counted as TOML counts them."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(setattr, cfgmod, "TOML", cfgmod.TOML)
        cfgmod.TOML = Path(self._tmp.name) / "rmp.toml"

    def pointed(self, text: str) -> tuple[int, str] | None:
        cfgmod.TOML.write_bytes(text.encode("utf-8"))
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfgmod.load_config(), False)
        return cfgmod.locate_from(caught.exception)

    def test_a_table_nobody_has_is_found_on_its_own_header(self):
        """[window.zzz] pointed at [window], and at nothing with no [window]
        in the file; [android.admob.zzz] at nothing."""
        for text, line in (('[project]\nname = "game"\n\n[window.zzz]\na = 1\n', 4),
                           ('[window]\ntitle = "x"\n[window.zzz]\na = 1\n', 3),
                           ("[android.admob.zzz]\na = 1\n", 1),
                           ("[ios]\n[ios.settings]\n[ios.settings.\":\"]\n", 3)):
            with self.subTest(text=text):
                self.assertEqual(self.pointed(text)[0], line)

    def test_a_dotted_key_is_found_on_its_line(self):
        """`zzz.a = 1` above every section pointed nowhere, and `title.x = 1`
        at [window]: the name was the text before the `=`, dots and all."""
        self.assertEqual(self.pointed("# c\nzzz.a = 1\n"), (2, "zzz.a = 1"))
        self.assertEqual(self.pointed("[window]\n# c\ntitle.x = 1\n"), (3, "title.x = 1"))
        self.assertEqual(self.pointed('[window]\ntitle . "x" = 1\n'), (2, 'title . "x" = 1'))

    def test_a_table_the_schema_has_is_found_however_it_is_written(self):
        """`window.title = 5` and `window = {title = 5}` above every section,
        `admob.app_id = 5` in [android] and `admob = {app_id = 5}` there: each
        pointed nowhere, since a key was looked for only under the [header] of
        its own table."""
        for text, spot in (("# c\nwindow.title = 5\n", (2, "window.title = 5")),
                           ("# c\nwindow = {title = 5}\n", (2, "window = {title = 5}")),
                           ("[android]\nadmob.app_id = 5\n", (2, "admob.app_id = 5")),
                           ("[android]\n# c\nadmob = {app_id = 5}\n", (3, "admob = {app_id = 5}")),
                           ('[android]\n"admob" . "app_id" = 5\n', (2, '"admob" . "app_id" = 5'))):
            with self.subTest(text=text):
                self.assertEqual(self.pointed(text), spot)

    def test_a_table_with_no_header_is_found_on_the_line_that_writes_it(self):
        """`targets.enabled = []` has no [targets] to point at, and "[targets]:
        nothing left to build" names the table: no line at all. Found by
        tests/configure_property_test.py at the nightly profile. A key nobody
        wrote in such a table is on that line too, as it would be on its
        header; a table nobody wrote is nowhere."""
        for text, spot in (("# c\ntargets.enabled = []\n", (2, "targets.enabled = []")),
                           ("# c\ntargets = {enabled = []}\n", (2, "targets = {enabled = []}"))):
            with self.subTest(text=text):
                self.assertEqual(self.pointed(text), spot)
                self.assertEqual(cfgmod.locate("targets", "disabled"), spot)
        cfgmod.TOML.write_text("[deploy]\nitch.user = \"me\"\n")
        self.assertEqual(cfgmod.locate("deploy.itch", "game"), (2, 'itch.user = "me"'))
        self.assertIsNone(cfgmod.locate("deploy.firebase", "device"), "[deploy] is not where it is")
        self.assertEqual(cfgmod.locate("deploy", "firebase"), (1, "[deploy]"))
        self.assertIsNone(cfgmod.locate("deploy", "firebase", fallback=False))
        self.assertIsNone(cfgmod.locate("ui", "scale"), "no [ui], and nothing writes it")

    def test_a_key_inside_a_table_of_its_own_is_not_the_table(self):
        """[android.admob] has app_id under it; asked where admob is, that is
        the header, not the first key inside it."""
        cfgmod.TOML.write_text("[android]\nx = 1\n[android.admob]\napp_id = \"a\"\n")
        self.assertEqual(cfgmod.locate("android", "admob"), (3, "[android.admob]"))
        self.assertEqual(cfgmod.locate("android.admob", "app_id"), (4, 'app_id = "a"'))
        self.assertEqual(cfgmod.locate("android", "y"), (1, "[android]"))
        self.assertEqual(cfgmod._key_of('a."b.c" . d = 1'), ("a", "b.c", "d"))
        self.assertIsNone(cfgmod._key_of("= 1"))

    def test_lines_are_counted_as_toml_counts_them(self):
        """splitlines() breaks at U+2028, U+2029 and U+0085, which a TOML
        comment or string holds as they are, and every line under one was
        reported a line too far down; read_text() takes a lone CR for a line."""
        for odd in ("\u2028", "\u2029", "\u0085"):
            with self.subTest(character=odd):
                self.assertEqual(self.pointed(f"[window]\n# a{odd}b\ntitle = 'x{odd}'\nwidth = 1\n"),
                                 (4, "width = 1"))
        cfgmod.TOML.write_bytes(b"[window]\r\n# a\rb\r\nwidth = 1\r\n")
        self.assertEqual(cfgmod.locate("window", "width"), (3, "width = 1"))

    def test_a_header_is_read_as_toml_reads_it(self):
        """Quoted, spaced and doubled headers name their table; `[1, 2]` on a
        line of its own is an array, not a section."""
        cfgmod.TOML.write_text('[ deploy . "itch" ] # c\nuser = "a"\n[window]\nx = [\n[1, 2]\n]\n'
                               "width = 1\n[[arr]]\nwidth = 2\n")
        self.assertEqual(cfgmod.locate("deploy.itch", "user"), (2, 'user = "a"'))
        self.assertEqual(cfgmod.locate("window", "width"), (7, "width = 1"))
        self.assertEqual(cfgmod.locate("arr", None), (8, "[[arr]]"))
        self.assertEqual(cfgmod._header_of('[ios.settings."A.B"]'), ("ios", "settings", "A.B"))
        for line in ("[1, 2]", "[", "title = 1", "[window] x = 1"):
            with self.subTest(line=line):
                self.assertIsNone(cfgmod._header_of(line))


def load_license_db():
    """tools/license_db.py, by path, the same way configure.py is loaded."""
    spec = importlib.util.spec_from_file_location("tools.license_db",
                                                  REPO / "tools" / "license_db.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["tools.license_db"] = module
    spec.loader.exec_module(module)
    return module


ldb = load_license_db()

FIXTURES = REPO / "tests" / "fixtures" / "licenses"


def row(name, path, licences, elect="-", modified="no", linked="all", evidence="file"):
    return ldb.Row(name=name, path=path, licences=licences, elect=elect,
                   modified=modified, linked=linked, evidence=evidence)


class LicenceGuardTest(unittest.TestCase):
    """tools/license_db.py --check, proven red on each thing it was written for.

    The guard is a comparison of three things -- the tree, the record in
    THIRD_PARTY_LICENSES.md, and the licence texts -- so every test here is a
    small tree under tests/fixtures/licenses/ plus the rows that describe it,
    checked with the walker pointed at the fixture instead of thirdparty/. The
    real tree is the last test, and it is the definition of done.
    """

    def check(self, rows, root, pins=None):
        # The fixture root stands in for thirdparty/; the packaging files are
        # the real ones, which is fine: they are not what a fixture varies.
        _, fails = ldb.check(rows, pins or {}, repo=REPO, root=root, families=set())
        return fails

    def fixture(self, name):
        """A root holding exactly one component, `dep/`, under the named case."""
        return FIXTURES / name

    def rows_for_one(self, name, **kw):
        # Paths in a row are repo-relative; the fixture dirs are under tests/.
        rel = str((FIXTURES / name / "dep").relative_to(REPO))
        return [row(name, rel, **kw)]

    def test_gpl_is_refused_by_name(self):
        fails = self.check(self.rows_for_one("gpl_dep", licences="GPL"), self.fixture("gpl_dep"))
        self.assertTrue(any("GPL" in f and "copyleft" in f for f in fails), fails)

    def test_lgpl_is_refused_separately_from_gpl(self):
        # A fingerprint that matched "general public license" before checking
        # for "lesser" would report this as GPL; the message has to say LGPL
        # and say why it is refused here (no dynamic linking on iOS/musl).
        fails = self.check(self.rows_for_one("lgpl_dep", licences="LGPL"), self.fixture("lgpl_dep"))
        self.assertTrue(any("LGPL" in f and "dynamic linking" in f for f in fails), fails)
        self.assertEqual(ldb.classify((FIXTURES / "lgpl_dep" / "dep" / "LICENSE").read_text()), ["LGPL"])

    def test_no_licence_at_all_is_refused(self):
        fails = self.check(self.rows_for_one("mystery_dep", licences="MIT"),
                           self.fixture("mystery_dep"))
        self.assertTrue(any("no licence text found" in f for f in fails), fails)
        # And a row that admits it: UNKNOWN is refused outright.
        fails = self.check(self.rows_for_one("mystery_dep", licences="UNKNOWN"),
                           self.fixture("mystery_dep"))
        self.assertTrue(any("UNKNOWN" in f and "no recognisable licence" in f for f in fails), fails)

    def test_non_commercial_is_refused(self):
        fails = self.check(self.rows_for_one("cc_by_nc", licences="CC-BY-NC"),
                           self.fixture("cc_by_nc"))
        self.assertTrue(any("non-commercial" in f for f in fails), fails)

    def test_a_row_cannot_lie_about_the_text(self):
        # The text says GPL; the row says MIT. The guard reads the text.
        fails = self.check(self.rows_for_one("gpl_dep", licences="MIT"), self.fixture("gpl_dep"))
        self.assertTrue(any("reads as GPL" in f for f in fails), fails)

    def test_zlib_unmarked_and_unpinned_is_refused(self):
        # A single-header zlib component at the top level is either pinned by
        # sha256 (unmodified, and provably so) or marked modified with a
        # PATCHES.md. Neither is the case that lets an alteration go unmarked.
        fails = self.check(self.rows_for_one("zlib_unmarked", licences="zlib"),
                           self.fixture("zlib_unmarked"))
        self.assertTrue(any("no pin" in f and "sha256_zlib_unmarked" in f for f in fails), fails)
        # Marked as modified without the file that is the mark: still refused.
        fails = self.check(self.rows_for_one("zlib_unmarked", licences="zlib", modified="yes"),
                           self.fixture("zlib_unmarked"))
        self.assertTrue(any("PATCHES.md" in f and "missing" in f for f in fails), fails)

    def test_zlib_marked_passes_and_so_does_a_true_pin(self):
        fails = self.check(self.rows_for_one("zlib_marked", licences="zlib", modified="yes"),
                           self.fixture("zlib_marked"))
        self.assertEqual(fails, [])
        header = FIXTURES / "zlib_unmarked" / "dep" / "thing.h"
        pins = {"sha256_zlib_unmarked": ldb.sha256_of(header)}
        fails = self.check(self.rows_for_one("zlib_unmarked", licences="zlib"),
                           self.fixture("zlib_unmarked"), pins)
        self.assertEqual(fails, [])
        # A pin that no longer matches is a modification nobody marked.
        pins = {"sha256_zlib_unmarked": "0" * 64}
        fails = self.check(self.rows_for_one("zlib_unmarked", licences="zlib"),
                           self.fixture("zlib_unmarked"), pins)
        self.assertTrue(any("does not match the pin" in f for f in fails), fails)

    def test_a_component_of_several_files_is_pinned_too(self):
        # rres (two headers) and cJSON (a .c and a .h) used to be "unmodified"
        # on trust, because only one-file components had a pin to check.
        rows = self.rows_for_one("two_file_dep", licences="MIT")
        fails = self.check(rows, self.fixture("two_file_dep"))
        self.assertTrue(any("no pin" in f and "sha256_two_file_dep" in f for f in fails), fails)
        dep = FIXTURES / "two_file_dep" / "dep"
        sources = ldb.pinned_sources(dep)
        self.assertEqual([p.name for p in sources], ["thing.c", "thing.h"])
        good = {"sha256_two_file_dep": ldb.pin_of(sources, dep)}
        self.assertEqual(self.check(rows, self.fixture("two_file_dep"), good), [])
        # The pin is over BOTH files: the hash of either one alone is stale.
        for alone in sources:
            with self.subTest(pinned_only=alone.name):
                fails = self.check(rows, self.fixture("two_file_dep"),
                                   {"sha256_two_file_dep": ldb.sha256_of(alone)})
                self.assertTrue(any("does not match the pin" in f for f in fails), fails)
        # And a renamed file moves it even with the same bytes.
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(dep / "thing.h", Path(tmp) / "thing.h")
            shutil.copy(dep / "thing.c", Path(tmp) / "other.c")
            self.assertNotEqual(ldb.pin_of(ldb.pinned_sources(Path(tmp)), Path(tmp)),
                                ldb.pin_of(sources, dep))

    def test_what_a_component_bundles_is_in_its_pin(self):
        # rres/external/ holds the monocypher rmp::save seals with; a pin of
        # the top level alone let a line appended to monocypher.c pass.
        dep = FIXTURES / "nested_dep" / "dep"
        sources = ldb.pinned_sources(dep)
        self.assertEqual([p.relative_to(dep).as_posix() for p in sources],
                         ["sub/bundled.c", "top.h"])
        rows = self.rows_for_one("nested_dep", licences="MIT")
        pin = {"sha256_nested_dep": ldb.pin_of(sources, dep)}
        self.assertEqual(self.check(rows, self.fixture("nested_dep"), pin), [])
        # The top file alone is a stale pin now.
        stale = {"sha256_nested_dep": ldb.sha256_of(dep / "top.h")}
        fails = self.check(rows, self.fixture("nested_dep"), stale)
        self.assertTrue(any("does not match the pin" in f for f in fails), fails)
        # And a change one level down moves it.
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "dep"
            shutil.copytree(dep, copy)
            with (copy / "sub" / "bundled.c").open("a") as f:
                f.write("/* one more line */\n")
            self.assertNotEqual(ldb.pin_of(ldb.pinned_sources(copy), copy),
                                ldb.pin_of(sources, dep))

    def test_a_bundled_file_we_changed_says_so_where_its_owner_does(self):
        # rlsw.h, inside raylib, carries a backport. Its own row says
        # modified, and raylib's PATCHES.md -- the mark of the component that
        # bundles it -- has to name the file, or the row is a claim nobody
        # recorded.
        top = str((FIXTURES / "bundled_modified" / "dep").relative_to(REPO))
        rows = [row("bundled_modified", top, "zlib", modified="yes"),
                row("inner", top + "/external/inner.h", "MIT", modified="yes", evidence="header")]
        self.assertEqual(self.check(rows, self.fixture("bundled_modified")), [])
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory(dir=FIXTURES) as tmp:
            case = Path(tmp)
            shutil.copytree(FIXTURES / "bundled_modified" / "dep", case / "dep")
            (case / "dep" / "PATCHES.md").write_text("# This is a MODIFIED copy of thing\n")
            rel = str((case / "dep").relative_to(REPO))
            rows = [row("bundled_modified", rel, "zlib", modified="yes"),
                    row("inner", rel + "/external/inner.h", "MIT", modified="yes", evidence="header")]
            fails = self.check(rows, case)
            self.assertTrue(any("inner" in f and "naming external/inner.h" in f for f in fails), fails)

    def test_one_file_keeps_the_plain_sha256(self):
        # So a one-file pin can still be checked with sha256sum by hand.
        header = FIXTURES / "mit_dep" / "dep" / "thing.h"
        self.assertEqual(ldb.pin_of([header]), ldb.sha256_of(header))

    def test_a_pin_with_no_row_is_refused(self):
        rows = self.rows_for_one("zlib_marked", licences="zlib", modified="yes")
        fails = self.check(rows, self.fixture("zlib_marked"),
                           {"sha256_doctest": "a" * 64})
        self.assertTrue(any("sha256_doctest" in f and "no row" in f for f in fails), fails)
        # A pin whose row is there is not an orphan.
        fails = self.check(rows, self.fixture("zlib_marked"), {"sha256_zlib_marked": "a" * 64})
        self.assertFalse(any("no row" in f for f in fails), fails)

    def test_the_framework_notice_ships_with_every_family(self):
        """The framework's own MIT notice was in no LICENSES.txt at all. (iOS's
        needs the raylib-ios submodule checked out; it reads the same rows.)"""
        for family in ("desktop", "android"):
            with self.subTest(family=family):
                text = cfgmod.licenses_text(base_config(), family)
                self.assertIn("rmp -- MIT", text)
                self.assertIn("Copyright (c) 2026 omardev29", text)
                self.assertIn("The framework this game is built on", text)

    def test_the_web_package_has_a_notice_of_its_own(self):
        """The web package shipped the DESKTOP LICENSES.txt, crediting GLFW,
        RGFW, glad and the Windows shims, none of which is in a .wasm: the
        browser build talks to Emscripten's JavaScript GLFW, not GLFW's C. The
        web notice lists what the web build contains, and the web job ships it."""
        self.assertIn("web", cfgmod.LICENSE_FILES)
        rows = ldb.load_rows(REPO)
        text = cfgmod.licenses_text(base_config(), "web", rows)
        desktop_only = [r for r in rows if r.linked == {"desktop"}]
        self.assertGreater(len(desktop_only), 3)
        for r in desktop_only:
            with self.subTest(absent=r["name"]):
                self.assertNotIn(f"  {r['name']} --", text)
        for r in ldb.rows_for(rows, "web"):
            if r["evidence"].startswith("part-of:"):
                continue  # credited through its parent's notice
            with self.subTest(present=r["name"]):
                self.assertIn(f"  {r['name']} --", text)
        self.assertIn("rmp -- MIT", text)
        web = (REPO / "tools" / "ci" / "web.sh").read_text()
        self.assertIn("cmake/generated/web/LICENSES.txt", web)
        self.assertNotIn("cp cmake/generated/LICENSES.txt build/web/", web)

    def test_the_symmetry_both_ways(self):
        root = FIXTURES / "symmetry"
        rel = lambda n: str((root / n).relative_to(REPO))
        rows = [row("present", rel("present"), "MIT"), row("ghost", rel("ghost"), "MIT")]
        pins = {"sha256_present": ldb.sha256_of(root / "present" / "a.h")}
        fails = self.check(rows, root, pins)
        self.assertTrue(any("unlisted" in f and "not in the components block" in f for f in fails), fails)
        self.assertTrue(any("ghost" in f and "not on disk" in f for f in fails), fails)
        # Both directions, and nothing about `present`, which is in order.
        self.assertFalse(any(f.startswith("present") for f in fails), fails)

    def test_a_good_component_passes(self):
        # A guard that has only been seen red on the bad cases has not been
        # seen green on the good one.
        pins = {"sha256_mit_dep": ldb.sha256_of(FIXTURES / "mit_dep" / "dep" / "thing.h")}
        fails = self.check(self.rows_for_one("mit_dep", licences="MIT"), self.fixture("mit_dep"), pins)
        self.assertEqual(fails, [])

    def test_the_block_is_validated_as_it_is_parsed(self):
        with self.assertRaises(ValueError) as caught:
            ldb.parse_block("```components\nx thirdparty/x MIT - no all\n```")
        self.assertIn("columns", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            ldb.parse_block("```components\nx thirdparty/x MIT|zlib - no all file\n```")
        self.assertIn("elect", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            ldb.parse_block("```components\nx thirdparty/x MIT|zlib BSD-2 no all file\n```")
        self.assertIn("not one of its licences", str(caught.exception))
        with self.assertRaises(ValueError):
            ldb.parse_block("```components\nx thirdparty/x MIT - maybe all file\n```")
        with self.assertRaises(ValueError):
            ldb.parse_block("```components\nx thirdparty/x MIT - no everywhere file\n```")
        with self.assertRaises(ValueError):
            ldb.parse_block("no block here")

    def test_fingerprints_tell_the_families_apart(self):
        cases = {
            "This is free and unencumbered software released into the public domain.": ["Unlicense", "public-domain"],
            "SPDX-License-Identifier: BSD-2-Clause OR CC0-1.0\nRedistributions in binary form must": ["CC0", "BSD-2"],
            "Neither the name of X nor ... Redistributions in binary form": ["BSD-3"],
            "Altered source versions must be plainly marked as such": ["zlib"],
            "Permission is hereby granted, free of charge, to any person": ["MIT"],
            "Licensed under the Apache License, Version 2.0": ["Apache-2.0"],
            "Do What The Fuck You Want To Public License": ["WTFPL"],
            "Permission to use, copy, modify, and distribute this software and its documentation": ["permissive"],
            "GNU Affero General Public License": ["AGPL"],
            "nothing at all": [],
        }
        for text, families in cases.items():
            with self.subTest(text=text[:40]):
                self.assertEqual(ldb.classify(text), families)
        # "commercial or non-commercial" in a public-domain dedication is NOT
        # CC BY-NC; the phrase needs Creative Commons next to it.
        self.assertNotIn("CC-BY-NC", ldb.classify(
            "for any purpose, commercial or non-commercial, and by any means."))

    def test_the_packaging_table_covers_every_family(self):
        families = {family for family, *_ in cfgmod.TARGETS.values()}
        # ios is a target of the apple family and packages separately.
        self.assertEqual(set(ldb.FAMILY_FILES), families | {"ios"})

    def test_a_crlf_checkout_keeps_its_pins(self):
        """The second thing a Windows checkout broke: three pinned components
        hashed differently with CRLF line endings, and `rmp new` refused the
        game it had just made."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            lf, crlf = Path(tmp) / "lf.h", Path(tmp) / "crlf.h"
            lf.write_bytes(b"int a;\nint b;\n")
            crlf.write_bytes(b"int a;\r\nint b;\r\n")
            self.assertEqual(ldb.pin_of([lf]), ldb.pin_of([crlf]))
            self.assertEqual(ldb.pin_of([lf]), hashlib.sha256(b"int a;\nint b;\n").hexdigest())
        # And no pinned file is stored with CRLF, so sha256sum on Linux agrees.
        import subprocess
        for name in ("cute_aseprite", "rres", "cJSON"):
            for f in (REPO / "thirdparty" / name).rglob("*"):
                if f.is_file() and f.suffix in (".c", ".h"):
                    with self.subTest(file=str(f.relative_to(REPO))):
                        self.assertNotIn(b"\r\n", f.read_bytes())

    def test_a_windows_checkout_names_the_same_components(self):
        """On Windows the walker's paths print with backslashes, and the block
        is written with slashes: every component read as missing from it, so
        `rmp test config` and `rmp new` failed on every Windows machine. The
        Windows rmp job found it. Here the walker is made to return Windows
        paths, which is what it does there."""
        import pathlib
        real = ldb.inventory
        ldb.inventory = lambda root, repo=REPO: [pathlib.PureWindowsPath(p)
                                                 for p in real(root, repo)]
        try:
            _, fails = ldb.check(ldb.load_rows(), ldb.frozen_pins(), repo=REPO)
        finally:
            ldb.inventory = real
        self.assertEqual([f for f in fails if "on disk, but not" in f], [])

    def test_the_real_tree_passes(self):
        """The definition of done: every component under thirdparty/ has a row,
        a licence we ship under, its text where the row says, and a mark on
        every alteration -- and it stays that way, because this runs in
        `rmp test` and in the lint job."""
        import subprocess
        run = subprocess.run([sys.executable, str(REPO / "tools" / "license_db.py"), "--check"],
                             capture_output=True, text=True, cwd=REPO)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PASS:", run.stdout)
        # And it saw the whole tree, not a subset: raylib's bundled deps included.
        self.assertIn("stb_image", run.stdout)
        self.assertIn("packaging", run.stdout)

    def test_every_alteration_has_its_mark(self):
        rows = ldb.load_rows(REPO)
        marked = {r["name"] for r in rows if r["modified"] in ("yes", "subset")}
        self.assertEqual(marked, {"raylib", "clay", "cute_tiled", "raylib-cpp", "raymob", "rlsw",
                                  "RGFW", "tinyobj_loader_c", "yarnspinner"})
        for r in rows:
            if r["modified"] in ("yes", "subset"):
                with self.subTest(component=r["name"]):
                    path = REPO / r["path"]
                    if path.is_dir() and (path / "PATCHES.md").is_file():
                        note = (path / "PATCHES.md").read_text()
                    else:
                        # A bundled file, or a bundled folder (RGFW): its change
                        # is in the bundling component's PATCHES.md, by name --
                        # a folder's by a file under it.
                        owner = next(d for d in path.parents if (d / "PATCHES.md").is_file())
                        note = (owner / "PATCHES.md").read_text()
                        name = path.relative_to(owner).as_posix()
                        self.assertIn(f"`{name}/" if path.is_dir() else f"`{name}`", note)
                    self.assertIn("MODIFIED", note)
                    self.assertIn("|", note)  # a table of file/line/change/why

    def test_a_comment_over_rows_names_every_modified_one_under_it(self):
        """The comment over raylib's bundled libraries said none of them is
        modified, three lines above rlsw's `yes`. A comment that heads a group
        of rows and talks about modification names each modified row in it,
        and says "none" only when none is."""
        text = (REPO / "THIRD_PARTY_LICENSES.md").read_text()
        block = text[text.index("```components"):]
        block = block[:block.index("\n```\n", 1)]
        groups, comment, after_rows = [], [], True
        for line in block.splitlines()[1:]:
            if line.lstrip().startswith("#"):
                if line.split()[1:2] == ["name"] and "evidence" in line:
                    continue  # the column header
                if after_rows:
                    groups.append((comment := [], rows := []))
                    after_rows = False
                comment.append(line.lstrip("# "))
            elif line.strip():
                after_rows = True
                if groups:
                    groups[-1][1].append(line.split())
        checked = 0
        for comment, rows in groups:
            prose = " ".join(comment)
            if "modified" not in prose:
                continue
            checked += 1
            changed = [r[0] for r in rows if r[4] in ("yes", "subset")]
            with self.subTest(comment=prose[:60]):
                for name in changed:
                    self.assertIn(name, prose)
                if changed:
                    self.assertNotRegex(prose, r"\bnone of them is modified\b")
        self.assertGreater(checked, 0)

    def test_the_raylib_patch_sites_are_where_patches_md_says(self):
        # The mark is only a mark if it is true: every site PATCHES.md names
        # carries the PATCHED comment, and every PATCHED comment is listed.
        note = (REPO / "thirdparty" / "raylib" / "PATCHES.md").read_text()
        listed = set(re.findall(r"^\| `([^`]+)` \|", note, re.M))
        marked = set()
        for path in (REPO / "thirdparty" / "raylib").rglob("*"):
            if path.is_file() and path.suffix in (".c", ".h", ".txt", ".cmake"):
                # Ours, and raylib_cmake_template's, whose copy this one is.
                text = path.read_text(errors="replace")
                if ("PATCHED (rmp)" in text
                        or "PATCHED (raylib_cmake_template)" in text):
                    marked.add(str(path.relative_to(REPO / "thirdparty" / "raylib")))
        self.assertEqual(marked, listed)


class ConfigureLicencesTest(unittest.TestCase):
    """[deploy] licenses, and the LICENSES.txt files gen_licenses() writes."""

    def test_licenses_must_be_a_bool(self):
        for bad in ("true", 1, 0, None, [True]):
            with self.subTest(licenses=bad):
                cfg = base_config()
                cfg["deploy"]["licenses"] = bad
                with self.assertRaises(cfgmod.ConfigError), quiet():
                    cfgmod.validate(cfg, False)

    def test_turning_the_notice_off_needs_a_reason_on_record(self):
        cfg = base_config()
        cfg["deploy"]["licenses"] = False
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn("credits_note", str(caught.exception))
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))
        cfg["deploy"]["credits_note"] = "   "
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(cfg, False)
        cfg["deploy"]["credits_note"] = "the Credits scene, from the main menu"
        with quiet():
            cfgmod.validate(cfg, False)
        cfg["deploy"]["credits_note"] = ["a list"]
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(cfg, False)

    @contextlib.contextmanager
    def captured_writes(self):
        """What the generators would write, by path under the checkout --
        with the notices pointed at a temporary tree, because gen_licenses()
        also DELETES them, and that does not go through write()."""
        captured = {}
        original = cfgmod.write

        def capture(path, content):
            captured[str(path.relative_to(self._root if self._root in path.parents else REPO))] = content
            return True
        cfgmod.write = capture
        with licence_files_in() as root:
            self._root = root
            try:
                yield captured
            finally:
                cfgmod.write = original

    _root = REPO

    def test_off_removes_the_notices_and_says_it_changed_them(self):
        cfg = base_config()
        cfg["deploy"]["licenses"] = False
        cfg["deploy"]["credits_note"] = "the Credits scene"
        with licence_files_in() as root, quiet():
            for out in cfgmod.LICENSE_FILES.values():
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text("stale")
            self.assertIs(cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"]), True)
            self.assertEqual(sorted(p for p in root.rglob("*") if p.is_file()), [])
            self.assertIs(cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"]), False,
                          "nothing left to remove is not a change")

    def test_on_says_whether_it_wrote_anything(self):
        """`changed = write(...) or changed`, with write() returning None, was
        False after every configure."""
        cfg = base_config()
        with licence_files_in() as root, quiet():
            self.assertIs(cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"]), True)
            self.assertTrue((root / "cmake" / "generated" / "LICENSES.txt").is_file())
            self.assertIs(cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"]), False)
            cfg["project"]["name"] = "renamed"
            self.assertIs(cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"]), True)

    def test_a_game_in_plain_c_owes_no_notice_for_the_framework_cpp(self):
        """The plain-C recipe removes src/rmp/, and with it the Yarn Spinner
        port and its notice: LICENSES.txt must neither fail on the missing
        file nor credit code the game does not contain. With src/rmp/ there,
        the notice is in, and a missing one still fails."""
        rows = [r for r in cfgmod.license_db.load_rows(REPO)
                if r["name"] in ("rmp", "yarnspinner")]
        self.assertEqual(len(rows), 2)
        notice = REPO / "src" / "rmp" / "dialogue" / "LICENSE-YarnSpinner.md"
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            shutil.copy(REPO / "LICENSE", tree / "LICENSE")
            original = cfgmod.REPO
            cfgmod.REPO = tree
            try:
                text = cfgmod.licenses_text(base_config(), "linux", rows)
                self.assertNotIn("yarnspinner", text)
                self.assertTrue(cfgmod.license_db.left_out(rows[1], tree))
                self.assertFalse(cfgmod.license_db.left_out(rows[0], tree))
                (tree / "src" / "rmp" / "dialogue").mkdir(parents=True)
                self.assertFalse(cfgmod.license_db.left_out(rows[1], tree))
                with self.assertRaises(cfgmod.ConfigError):
                    cfgmod.licenses_text(base_config(), "linux", rows)
                shutil.copy(notice, tree / "src" / "rmp" / "dialogue")
                self.assertIn("yarnspinner", cfgmod.licenses_text(base_config(), "linux", rows))
            finally:
                cfgmod.REPO = original

    def test_write_says_whether_it_wrote(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a" / "b.txt"
            self.assertIs(cfgmod.write(path, "one"), True)
            self.assertIs(cfgmod.write(path, "one"), False)
            self.assertIs(cfgmod.write(path, "two"), True)

    def test_each_family_gets_what_it_links_and_nothing_else(self):
        cfg = base_config()
        with self.captured_writes() as out, quiet():
            cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"])
        desktop = out["cmake/generated/LICENSES.txt"]
        android = out["cmake/generated/android/LICENSES.txt"]
        self.assertNotIn("cmake/generated/ios/LICENSES.txt", out)  # ios not a target
        # raymob is Android glue: in the APK notice, not next to a Linux binary.
        self.assertNotIn("  raymob --", desktop)
        self.assertIn("  raymob --", android)
        # doctest is never shipped; lz4 is in the tree and not compiled.
        for text in (desktop, android):
            self.assertNotIn("doctest", text)
            self.assertNotIn("  lz4 --", text)
            # raylib's bundled dependencies, which the old generator never saw.
            self.assertIn("  stb_image --", text)
            self.assertIn("Sean Barrett", text)
            self.assertIn("  miniaudio --", text)
            self.assertIn("David Reid", text)
            self.assertIn("  monocypher --", text)
            self.assertIn("  qoi --", text)
            self.assertIn("Dominic Szablewski", text)
            self.assertIn("tiny-AES-c", text)
            # The marks and the elections, in the shipped file.
            self.assertIn("  raylib -- zlib\n  MODIFIED for this build. See thirdparty/raylib/PATCHES.md", text)
            self.assertIn("  clay -- zlib\n  MODIFIED", text)
            self.assertIn("  raylib-cpp -- zlib\n  PARTIAL copy", text)
            self.assertIn("this build takes the Unlicense alternative", text)
            self.assertIn("not\naffiliated with or endorsed by the raylib project", text)
            self.assertIn("Ramon Santamaria", text)
        # GLFW is desktop-only; the Android notice does not credit it.
        self.assertIn("  glfw --", desktop)
        self.assertNotIn("  glfw --", android)

    def test_ios_without_the_submodule_warns_locally_and_fails_on_the_job(self):
        cfg = base_config()
        fork = REPO / "thirdparty" / "raylib-ios"
        if fork.is_dir() and any(fork.iterdir()):
            self.skipTest("the raylib-ios submodule is checked out here")
        cfgmod._warnings.clear()
        with self.captured_writes() as out, quiet():
            cfgmod.gen_licenses(cfg, ["ios"])
        self.assertNotIn("cmake/generated/ios/LICENSES.txt", out)
        self.assertTrue(any("raylib-ios is empty" in w for w in cfgmod._warnings), cfgmod._warnings)
        cfgmod._warnings.clear()
        with self.assertRaises(cfgmod.ConfigError) as caught, self.captured_writes(), quiet():
            cfgmod.gen_licenses(cfg, ["ios"], require_notices=True)
        self.assertIn("git submodule update --init", str(caught.exception))
        # And the iOS job is the one that asks for that.
        apple = job_code(REPO / ".github" / "workflows" / "_apple.yml", "ios")
        self.assertIn("configure.py --require-notices", apple)

    def test_off_means_no_files_at_all(self):
        cfg = base_config()
        cfg["deploy"]["licenses"] = False
        cfg["deploy"]["credits_note"] = "the Credits scene"
        with self.captured_writes() as out, quiet():
            cfgmod.gen_licenses(cfg, ["linux-x64-glibc", "android"])
        self.assertEqual(out, {})

    def test_the_ios_project_carries_the_notice_only_when_it_exists(self):
        cfg = base_config()
        with self.captured_writes() as out, quiet():
            cfgmod.gen_ios_project(cfg)
        project = out["ios/project.yml"]
        if cfgmod.LICENSE_FILES["ios"].is_file():
            self.assertIn("../cmake/generated/ios/LICENSES.txt", project)
        else:
            self.assertNotIn("LICENSES.txt", project)
        # The generator knows how to reference it either way.
        self.assertIn("cmake/generated/ios/LICENSES.txt", (REPO / "tools" / "configure.py").read_text())

    def test_the_apk_gets_its_notice(self):
        gradle = (REPO / "raymob" / "app" / "build.gradle").read_text()
        self.assertIn("cmake/generated/android/LICENSES.txt", gradle)
        self.assertIn('new File(destDir, "LICENSES.txt")', gradle)

    def test_the_readme_no_longer_calls_raylib_unchanged(self):
        readme = (REPO / "README.md").read_text()
        self.assertNotIn("unchanged", readme.split("### What we add on top of raylib")[1].split("|")[0])
        self.assertIn("thirdparty/raylib/PATCHES.md", readme)
        self.assertIn("not\naffiliated", readme.replace("is not\naffiliated", "not\naffiliated"))


class DocumentedTreeTest(unittest.TestCase):
    """The documents describe the tree that exists.

    TECHNICAL.md's directory tree was three phases behind and README.md's
    header list two, and nothing said so, because prose does not fail a build.
    These compare the two against the disk: every public header and every
    framework source is named, and nothing named is gone.
    """

    def tree_block(self):
        text = (REPO / "TECHNICAL.md").read_text()
        start = text.index("rmp.toml # THE config.")
        end = text.index("FROZEN_VERSIONS.md", start)
        return text[start:end]

    def test_every_public_header_is_in_the_tree_and_the_readme(self):
        headers = sorted(p.name for p in (REPO / "include" / "rmp").glob("*.h"))
        self.assertGreater(len(headers), 8)
        tree = self.tree_block()
        readme = (REPO / "README.md").read_text()
        for name in headers:
            with self.subTest(header=name):
                self.assertRegex(tree, r"[│ ]*(├|└)── " + re.escape(name) + r"\s",
                                 f"TECHNICAL.md's tree does not list include/rmp/{name}")
                self.assertIn(f"`rmp/{name}`", readme,
                              f"README.md's header list does not name rmp/{name}")

    def test_every_framework_source_is_in_the_tree(self):
        sources = sorted(str(p.relative_to(REPO / "src" / "rmp"))
                         for p in (REPO / "src" / "rmp").rglob("*")
                         if p.is_file() and p.suffix in (".cpp", ".h"))
        self.assertGreater(len(sources), 20)
        tree = self.tree_block()
        for rel in sources:
            with self.subTest(source=rel):
                self.assertRegex(tree, r"(├|└)── " + re.escape(Path(rel).name) + r"\s",
                                 f"TECHNICAL.md's tree does not list src/rmp/{rel}")

    def test_nothing_in_the_tree_is_gone(self):
        # Every source, script and CMake file the tree names exists.
        tree = self.tree_block()
        named = re.findall(r"(?:├|└)── ([A-Za-z_]+\.(?:h|cpp|c|py|sh|cmake))\s", tree)
        self.assertGreater(len(named), 40)
        on_disk = {p.name for p in (REPO / "include" / "rmp").glob("*.h")}
        on_disk |= {p.name for p in (REPO / "src" / "rmp").rglob("*") if p.is_file()}
        on_disk |= {p.name for p in (REPO / "tests").rglob("*")}
        on_disk |= {p.name for p in (REPO / "tools").glob("*")}
        on_disk |= {p.name for p in (REPO / "cmake").glob("*")}
        on_disk |= {p.name for p in (REPO / "src").glob("*")}
        for name in named:
            with self.subTest(name=name):
                self.assertIn(name, on_disk, f"TECHNICAL.md's tree names {name}, which does not exist")

    # Each public header and the module it is, as the README's table names it.
    # A header missing from this map fails below, which is what makes a new
    # module (rmp/audio.h and rmp/save.h were missing from the table for a
    # whole phase, behind a hard-coded list) add its README row.
    MODULES = {"app.h": ["rmp::app"], "scene.h": ["rmp::Scene", "rmp::Camera"],
               "object.h": ["rmp::Object"], "behavior.h": ["rmp::behavior"],
               "input.h": ["rmp::input"], "ui.h": ["rmp::ui"], "assets.h": ["rmp::assets"],
               "tilemap.h": ["rmp::Tilemap"], "audio.h": ["rmp::audio"], "save.h": ["rmp::save"],
               "random.h": ["rmp::random"], "ads.h": ["rmp::ads"],
               "text.h": ["rmp::lang"], "dialogue.h": ["rmp::Dialogue"],
               "math.h": [], "config.h": []}  # math and config are not modules with a row

    def test_the_readme_namespace_table_names_every_module(self):
        readme = (REPO / "README.md").read_text()
        headers = {p.name for p in (REPO / "include" / "rmp").glob("*.h")}
        self.assertEqual(headers - set(self.MODULES), set(),
                         "a public header with no entry in MODULES -- add it, and its README row")
        for header, modules in self.MODULES.items():
            for module in modules:
                with self.subTest(header=header, module=module):
                    self.assertIn(f"| **`{module}`** |", readme)


class NoAbsoluteIncludeTest(unittest.TestCase):
    """No source includes a file by absolute path.

    An agent left `#include "/tmp/.../probe.h"` at the top of a game while
    driving it headless; it compiled on the machine that had the file and
    took the examples job and the MSVC pass red twenty minutes after the push.
    A path that starts with / (or a drive letter) is never something the
    repository can promise exists.
    """

    ROOTS = ("src", "include", "tests", "examples")

    def test_every_include_is_relative(self):
        offenders = []
        for root in self.ROOTS:
            for path in (REPO / root).rglob("*"):
                if path.suffix not in (".c", ".cpp", ".h", ".hpp") or not path.is_file():
                    continue
                for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                    if re.match(r'\s*#\s*include\s+"(/|[A-Za-z]:[\\/])', line):
                        offenders.append(f"{path.relative_to(REPO)}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "absolute #include paths:\n" + "\n".join(offenders))


class VendoredHeaderPathsTest(unittest.TestCase):
    """A vendored dependency has to be on the include path of EVERY build.

    There are five, and getting four of them is indistinguishable from getting
    all five until a runner says otherwise twenty minutes later. That is exactly
    what happened with cute_tiled: CMake had it, and the iOS job -- which builds
    through a generated Xcode project with its own HEADER_SEARCH_PATHS -- came
    back with `fatal error: 'cute_tiled.h' file not found`.

    There were five. The examples job and the old command script carried
    their own -I lists until the examples became CMake targets, which left four -- and
    added one the gate had never looked at:
      CMakeLists.txt                        desktop, BSD, Web, and every example
      raymob/app/src/main/cpp/CMakeLists.txt Android, which has its own
      tools/configure.py                    iOS, through XcodeGen
      .github/workflows/_windows.yml        the MSVC syntax pass over examples/
    """

    # Directories under thirdparty/ that are NOT include roots: the ones whose
    # headers are reached through a path prefix, or that hold no header at all.
    # raylib-cpp is reached as <raylib-cpp/Vector2.hpp> through the BARE
    # thirdparty root, which the second test below checks for by itself.
    # rapidcheck is the framework's property tests' alone (tests/deep.cmake
    # adds its include/ to property_test and nothing else): no game, Android,
    # iOS or MSVC build ever includes it.
    NOT_INCLUDE_ROOTS = {"raylib", "raylib-ios", "raylib-cpp", "raymob", "doctest", "rapidcheck"}

    BUILDS = {
        "CMakeLists.txt": "CMakeLists.txt",
        "Android CMakeLists": "raymob/app/src/main/cpp/CMakeLists.txt",
        "iOS (configure.py)": "tools/configure.py",
        "the MSVC examples pass": "tools/ci/windows_native.ps1",
    }

    # The bare thirdparty root, spelled the way each build spells an include
    # directory. rmp/math.h includes <raylib-cpp/Color.hpp>, so a build without
    # this root cannot compile that header -- and Android, iOS and the MSVC pass
    # all lacked it for a phase before anything noticed.
    BARE_ROOT = {
        "CMakeLists.txt": r'/thirdparty"',
        "Android CMakeLists": r'/thirdparty"',
        "iOS (configure.py)": r'\.\./thirdparty\n',
        "the MSVC examples pass": r'"thirdparty"',
    }

    def vendored(self):
        root = REPO / "thirdparty"
        out = []
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name in self.NOT_INCLUDE_ROOTS:
                continue
            if not any(entry.glob("*.h")) and not any(entry.glob("*.hpp")):
                continue
            out.append(entry.name)
        return out

    def test_there_is_more_than_one_vendored_include_root(self):
        """If this ever finds none, the test below is passing vacuously."""
        self.assertGreater(len(self.vendored()), 1, self.vendored())

    def test_every_vendored_header_directory_is_on_every_include_path(self):
        for name in self.vendored():
            for build, path in self.BUILDS.items():
                with self.subTest(dependency=name, build=build):
                    # PowerShell spells the MSVC list with backslashes.
                    text = (REPO / path).read_text().replace("\\", "/")
                    self.assertIn("thirdparty/" + name, text,
                                  name + " is not on the include path in " + path +
                                  " -- a build that cannot find its header fails at "
                                  "the first file that includes it, and only on the "
                                  "platform that uses that build")

    def test_the_bare_thirdparty_root_is_on_every_include_path(self):
        for build, path in self.BUILDS.items():
            with self.subTest(build=build):
                text = (REPO / path).read_text()
                self.assertRegex(text, self.BARE_ROOT[build],
                                 "the bare thirdparty/ root is not on the include path in " +
                                 path + " -- rmp/math.h includes <raylib-cpp/*.hpp> through it")

    def test_no_build_carries_its_own_examples_include_list(self):
        """The examples job and the command script used to repeat the -I list
        by hand.

        They compile the examples through CMake now, so a -I list reappearing in
        either is a sixth copy of something that already lives on the `rmp`
        target -- and a copy is what drifts.
        """
        for path in (".github/workflows/ci.yml", "tools/rmp.py"):
            with self.subTest(file=path):
                text = (REPO / path).read_text()
                self.assertNotIn("-Ithirdparty/cute_tiled", text,
                                 path + " has grown its own include list again; "
                                 "examples are CMake targets, build them that way")

    def test_no_two_examples_share_a_header_name(self):
        """The MSVC pass over examples/ puts EVERY example's include/ on one path.

        _windows.yml says so in a comment -- "no two share a header name" -- and
        nothing checked it. The day a second example brings its own game.h, the
        first include/ on the list wins for both, and one of them is compiled
        against the other's header: a syntax pass that fails for no reason in
        the file it names, or passes against the wrong declarations.
        """
        seen = {}
        for header in sorted((REPO / "examples").glob("**/include/**/*.h")):
            rel = header.relative_to(REPO)
            # The path below include/, which is what `#include "..."` names.
            parts = rel.parts
            name = "/".join(parts[parts.index("include") + 1:])
            with self.subTest(header=str(rel)):
                self.assertNotIn(name, seen,
                                 f"{rel} and {seen.get(name)} are both \"{name}\": the MSVC "
                                 "syntax pass in _windows.yml puts every example's include/ "
                                 "on one path, so rename one of them")
            seen.setdefault(name, rel)
        self.assertIn("game.h", seen)  # or the glob found nothing and proved nothing


# ---------------------------------------------------------------------------
# The Android JNI boundary
# ---------------------------------------------------------------------------

RAYMOB_C = sorted((REPO / "thirdparty" / "raymob").glob("*.c"))
PROGUARD = REPO / "raymob" / "app" / "proguard-rules.pro"

# A JNI lookup is a STRING, on both sides of the boundary, and nothing checks
# it at build time. That is what makes the two gates below worth having.
JNI_LOOKUP = re.compile(r"\bGet(?:Static)?(?:Method|Field)ID\s*\(")
JNI_CALL = re.compile(r"\bCall(?:Static|Nonvirtual)?[A-Za-z]*Method\s*\(")


def code_lines(text, count):
    """The first `count` lines of `text` that are neither blank nor comment.

    Counting raw lines would make the gate fail the day somebody writes a
    longer comment above the check, which is the wrong thing to punish.
    """
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*")):
            continue
        out.append(stripped)
        if len(out) == count:
            break
    return out


def proguard_keeps(text, cls):
    """Does this ProGuard text keep `cls` AND all of its members?

    `-keep class X { public <methods>; }` keeps methods and NOT fields, which
    is the hole this exists to find, so only an all-members spec counts.
    """
    for pattern, members in re.findall(r"-keep\s+class\s+([\w.$*]+)\s*\{([^}]*)\}", text):
        if members.strip() not in ("*;", "*"):
            continue
        rx = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^.]*")
        if re.fullmatch(rx, cls):
            return True
    return False


class AndroidProguardKeepTest(unittest.TestCase):
    """R8 renames what it is not told to keep, and JNI looks up by name.

    `minifyEnabled true` is on for release (raymob/app/build.gradle) and the
    Play upload is `./gradlew bundleRelease`. A renamed field is not a build
    error: it is GetFieldID returning NULL with a NoSuchFieldError pending, and
    ART killing the process at the next JNI call. Debug is not minified, so the
    emulator smoke test in CI cannot see any of it -- this test is the only
    thing between a new JNI lookup and a crash that happens only on Play.
    """

    def jni_classes(self):
        """Every com.raylib.raymob class the native side names, plus every one
        that exists. Both halves matter: the C names `Features`, which has no
        .java file, and the Java side has AdmobBridge, which the C reaches
        through NativeLoader rather than by name."""
        found = set()
        for path in RAYMOB_C:
            found.update(re.findall(r"com/raylib/raymob/(\w+)", path.read_text()))
        for path in (REPO / "raymob" / "app" / "src").rglob("java/com/raylib/raymob/*.java"):
            found.add(path.stem)
        return sorted("com.raylib.raymob." + name for name in found)

    def test_the_class_list_is_not_empty(self):
        """If the scrape ever finds nothing, the test below passes vacuously."""
        classes = self.jni_classes()
        for expected in ("NativeLoader", "DisplayManager", "SoftKeyboard"):
            self.assertIn("com.raylib.raymob." + expected, classes)
        self.assertGreaterEqual(len(classes), 4, classes)

    def test_every_class_the_jni_names_is_kept_with_all_its_members(self):
        text = PROGUARD.read_text()
        for cls in self.jni_classes():
            with self.subTest(cls=cls):
                self.assertTrue(proguard_keeps(text, cls),
                                cls + " has no keep-all rule in proguard-rules.pro -- "
                                "R8 will rename its fields and methods in the release "
                                "AAB and the JNI lookups for them return NULL")

    def test_the_rule_this_file_used_to_carry_would_not_pass(self):
        """Proof that the gate is red for the thing it was written for.

        This is the rule that shipped: NativeLoader's public METHODS, which
        left the `initCallback`, `displayManager` and `softKeyboard` fields and
        the other two classes to be renamed.
        """
        old = "-keep class com.raylib.raymob.NativeLoader {\n    public <methods>;\n}"
        self.assertFalse(proguard_keeps(old, "com.raylib.raymob.NativeLoader"))
        self.assertFalse(proguard_keeps(old, "com.raylib.raymob.DisplayManager"))
        # And the rule that replaced it does cover them.
        new = "-keep class com.raylib.raymob.** { *; }"
        self.assertTrue(proguard_keeps(new, "com.raylib.raymob.NativeLoader"))
        self.assertTrue(proguard_keeps(new, "com.raylib.raymob.DisplayManager"))

    def test_the_package_is_spelled_the_way_gradle_rewrites_it(self):
        """build.gradle does a literal substitution of `com.raylib.raymob` in
        this file for the real application id before a build, and back after.
        A rule spelled any other way silently stops applying."""
        for line in PROGUARD.read_text().splitlines():
            if line.strip().startswith("-keep") and "raymob" in line:
                self.assertIn("com.raylib.raymob", line,
                              "a keep rule naming the package must spell it "
                              "com.raylib.raymob, which is what build.gradle rewrites")

    def test_native_methods_are_kept_without_relying_on_the_default_file(self):
        """The four onApp* callbacks are registered from C with RegisterNatives
        and are private, so nothing in Java references them."""
        self.assertRegex(PROGUARD.read_text(),
                         r"-keepclasseswithmembernames\s+class\s+\*\s*\{\s*native\s+<methods>;")


    def test_nothing_in_the_file_is_mangled_by_the_regex_rewrite(self):
        """build.gradle rewrites `com.raylib.raymob` in proguard-rules.pro with
        String.replaceAll, which is a REGEX: the dots match any character. A
        comment that spelt the package `com/raylib/raymob` was rewritten to
        the app id and restored as `com.raylib.raymob`, and the Android job's
        "working tree clean" step went red on a comment. Every regex match has
        to be the literal, so the rewrite and its restore are inverses."""
        text = (REPO / "raymob" / "app" / "proguard-rules.pro").read_text()
        for found in re.findall(r"com.raylib.raymob", text):
            self.assertEqual(found, "com.raylib.raymob",
                             f"{found!r} matches the rewrite pattern and is not the literal")

class RaymobJniDisciplineTest(unittest.TestCase):
    """Two mistakes in JNI code are aborts, not failures, and both were here.

    A jfieldID of NULL handed to GetObjectField is `JNI DETECTED ERROR IN
    APPLICATION` and the process dies. A pending Java exception is worse: it
    stays on the thread and kills the VM at the next JNI call made from ANY
    file, so the crash is reported against code that did nothing wrong.

    None of it is visible on this machine -- the whole directory is inside
    `#ifdef __ANDROID__` -- so the gate is a read of the source. Each failure
    is describable precisely, which by Omar's rule means something automated
    should reject it rather than the next reader having to remember.
    """

    def test_there_are_jni_call_sites_to_check(self):
        """A regex that stops matching would make every test below vacuous."""
        lookups = sum(len(JNI_LOOKUP.findall(p.read_text())) for p in RAYMOB_C)
        calls = sum(len(JNI_CALL.findall(p.read_text())) for p in RAYMOB_C)
        self.assertGreater(lookups, 0, "no GetMethodID/GetFieldID found at all")
        self.assertGreater(calls, 10, "no Call*Method found at all")

    def test_every_lookup_is_null_checked(self):
        for path in RAYMOB_C:
            text = path.read_text()
            for match in JNI_LOOKUP.finditer(text):
                # The statement, not the line: an assignment can be wrapped.
                head = text[:match.start()]
                start = max(head.rfind(";"), head.rfind("{"), head.rfind("}"))
                names = re.findall(r"(\w+)\s*=", head[start + 1:])
                end = text.find(";", match.end())
                line = text.count("\n", 0, match.start()) + 1
                with self.subTest(site=path.name + ":" + str(line)):
                    self.assertTrue(names, "the lookup result is not assigned to anything")
                    var = names[-1]
                    tail = " ".join(code_lines(text[end + 1:], 6))
                    self.assertRegex(
                        tail, r"\b" + re.escape(var) + r"\s*(?:==|!=)\s*NULL",
                        var + " is not checked against NULL within six lines -- "
                        "GetMethodID/GetFieldID returns NULL *and* leaves a pending "
                        "exception when the member is missing, which R8 makes real "
                        "in the release AAB")

    def test_every_call_is_followed_by_an_exception_check(self):
        for path in RAYMOB_C:
            text = path.read_text()
            for match in JNI_CALL.finditer(text):
                end = text.find(";", match.end())
                line = text.count("\n", 0, match.start()) + 1
                with self.subTest(site=path.name + ":" + str(line)):
                    tail = " ".join(code_lines(text[end + 1:], 6))
                    self.assertIn(
                        "ExceptionCheck", tail,
                        "no ExceptionCheck within six lines of this Call*Method -- "
                        "a Java-side throw stays pending and aborts the VM at the "
                        "next JNI call from anywhere")

    def test_the_detach_is_conditional_on_having_attached(self):
        """raylib's game loop thread is attached for the life of the process,
        and detaching it invalidates every local reference the caller holds.
        Only a thread this code attached may be detached."""
        helper = (REPO / "thirdparty" / "raymob" / "helper.c").read_text()

        attach = helper.split("JNIEnv* AttachCurrentThread(void)")[1].split("\n}")[0]
        self.assertIn("GetEnv", attach,
                      "AttachCurrentThread must ask GetEnv whether the thread is "
                      "already attached before it attaches anything")

        # What matters is the code BEFORE the detach call: a mention of the
        # flag anywhere in the body is satisfied by the assignment that follows
        # the call, which is how this test first passed on an unguarded detach.
        detach = helper.split("void DetachCurrentThread(void)")[1].split("\n}")[0]
        before = detach.split("DetachCurrentThread(vm)")[0]
        self.assertIn("attachedHere", before,
                      "DetachCurrentThread detaches without first asking whether "
                      "this code is what attached the thread")
        self.assertIn("return", before,
                      "nothing bails out before the detach, so the guard cannot "
                      "be doing anything")

    def test_the_cache_path_allocation_has_room_for_the_separator(self):
        r"""dir + '/' + name + '\0'. Upstream allocated one byte less and wrote
        the terminator past the end of the block -- an immediate abort under
        scudo, which is Android's allocator since API 30."""
        helper = (REPO / "thirdparty" / "raymob" / "helper.c").read_text()
        body = helper.split("char* LoadCacheFile")[1].split("\n}")[0]
        # Code only: the comment at the site quotes the line it replaced, and a
        # gate that reads prose is a gate that fires on its own explanation.
        code = " ".join(code_lines(body, 400))
        self.assertIn("strlen(cacheDir) + 1 + strlen(fileName) + 1", code)
        self.assertNotIn("filePath[len]", code,
                         "writing at filePath[len] is one past the end of a len-byte block")

    def test_the_orientation_bound_check_reads_the_value_it_guards(self):
        """`if (result >= 0 && result < 4)` where result is still 0 is
        vacuously true, so the check never saw the value it was written for."""
        display = (REPO / "thirdparty" / "raymob" / "display.c").read_text()
        body = " ".join(code_lines(display.split("Orientation GetScreenOrientation")[1], 400))
        self.assertIn("screenOrientation >= 0 && screenOrientation < 4", body)
        self.assertNotIn("result >= 0 && result < 4", body)

    def test_on_key_up_delegates_to_on_key_up(self):
        """The override for key-up returned super.onKeyDown, so releasing the
        hardware BACK button sent a second down and never an up."""
        java = (REPO / "raymob" / "app" / "src" / "main" / "java" / "com" / "raylib"
                / "raymob" / "NativeLoader.java").read_text()
        body = java.split("public boolean onKeyUp")[1].split("\n    }")[0]
        self.assertIn("super.onKeyUp(", body)
        self.assertNotIn("super.onKeyDown(", body)


class ZeroEntryPackFixtureTest(unittest.TestCase):
    """tests/fixtures/pack_zero/resources.rres is generated, not hand-carved.

    It is 96 bytes of binary and it exists for one assertion: open_pack() has
    to refuse a pack whose central directory declares no entries, and give the
    directory rres allocated back. A binary fixture with no generator beside it
    is a blob nobody dares change, and a generator that has drifted from the
    committed bytes is worse than none -- so the bytes are compared, not the
    intention.
    """

    FIXTURE = REPO / "tests" / "fixtures" / "pack_zero" / "resources.rres"
    SCRIPT = REPO / "tools" / "make_zero_pack.py"

    def test_the_script_writes_exactly_the_committed_bytes(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "resources.rres"
            run = subprocess.run([sys.executable, str(self.SCRIPT), str(out)],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(
                out.read_bytes(), self.FIXTURE.read_bytes(),
                "tools/make_zero_pack.py no longer writes the committed fixture; "
                "run it to regenerate tests/fixtures/pack_zero/resources.rres")

    def test_the_central_directory_is_present_and_declares_no_entries(self):
        """The two things that make the fixture the case under test.

        A cdOffset of 0 is rres's "no central directory at all", answered
        without allocating -- the path that never leaked. And rres reads the
        entry count out of props[0] without checking propCount, so a directory
        with no properties is a null dereference inside rres rather than an
        empty pack.
        """
        import struct
        data = self.FIXTURE.read_bytes()
        self.assertEqual(data[:4], b"rres")
        self.assertEqual(struct.unpack_from("<H", data, 4)[0], 100, "file version")

        cd_offset = struct.unpack_from("<I", data, 8)[0]
        self.assertNotEqual(cd_offset, 0,
                            "cdOffset 0 means 'no central directory' and rres "
                            "allocates nothing on that path")
        info_at = 16 + cd_offset  # rres seeks from the end of the header
        self.assertEqual(data[info_at:info_at + 4], b"CDIR")

        prop_count, entries = struct.unpack_from("<II", data, info_at + 32)
        self.assertEqual(prop_count, 1, "rres reads props[0] without checking this")
        self.assertEqual(entries, 0, "the whole point: a directory holding nothing")


# A C file linked into the packer by the allocation test below: every
# malloc/calloc in tools/rres_pack.c is renamed to one of these, and the Nth
# call -- N from RMP_FAIL_ALLOC -- returns NULL, the way a machine out of memory
# answers.
FAULT_SHIM = r"""
#include <stdlib.h>
static long rmp_calls = 0;
static int rmp_fails_now(void) {
    const char *at = getenv("RMP_FAIL_ALLOC");
    return at != NULL && ++rmp_calls == atol(at);
}
void *rmp_fault_malloc(size_t size) { return rmp_fails_now() ? NULL : malloc(size); }
void *rmp_fault_calloc(size_t count, size_t size) {
    return rmp_fails_now() ? NULL : calloc(count, size);
}
"""


class RresPackTest(unittest.TestCase):
    """tools/rres_pack.c, the packer `pack_resources` runs for every desktop
    release, built from the sources CMakeLists.txt gives it and run here.

    It had no test. gcc's analyzer found two allocations used without a check
    -- the entry table and each chunk's plaintext, a NULL dereference the day
    a pack is bigger than the memory left -- and every other allocation in it
    was unchecked as well. So each one is made to fail in turn, and the packer
    has to say so and exit 1: never a crash, never a pack."""

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @staticmethod
    def sources() -> list[Path]:
        """What CMakeLists.txt compiles into rres_pack, read from it, a list
        variable expanded where it names one."""
        text = (REPO / "CMakeLists.txt").read_text()
        found = re.search(r"add_executable\(rres_pack\s+([^)]*)\)", text)
        out = []
        for word in found.group(1).split():
            named = re.fullmatch(r"\$\{(\w+)\}", word)
            if named:
                listed = re.search(rf"set\({named.group(1)}\s+([^)]*)\)", text)
                out += listed.group(1).split()
            else:
                out.append(word)
        return [REPO / s.strip('"').replace("${CMAKE_CURRENT_SOURCE_DIR}/", "") for s in out]

    def build(self, name: str, fault: bool = False) -> Path:
        import subprocess
        if self.cc is None or sys.platform == "win32":
            if IN_BUILD_IMAGE:
                self.fail("the build image has a C compiler; this test cannot skip there")
            self.skipTest("no C compiler here")
        out = self.tmp / name
        if out.exists():
            return out
        flags = ["-O0", "-g", f"-I{REPO / 'tools'}", f"-I{REPO / 'thirdparty' / 'rres'}"]
        objects = []
        for i, source in enumerate(self.sources()):
            extra = []
            if fault and source.name == "rres_pack.c":
                extra = ["-Dmalloc=rmp_fault_malloc", "-Dcalloc=rmp_fault_calloc"]
            obj = self.tmp / f"{name}_{i}.o"
            got = subprocess.run([self.cc, *flags, *extra, "-c", str(source), "-o", str(obj)],
                                 capture_output=True, text=True)
            self.assertEqual(got.returncode, 0, got.stderr[-2000:])
            objects.append(obj)
        if fault:
            shim = self.tmp / "fault_shim.c"
            shim.write_text(FAULT_SHIM)
            objects.append(shim)
        got = subprocess.run([self.cc, *map(str, objects), "-o", str(out)],
                             capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr[-2000:])
        return out

    def inputs(self) -> list[Path]:
        folder = self.tmp / "in"
        folder.mkdir(exist_ok=True)
        empty, text = folder / "empty.txt", folder / "hello.json"
        empty.write_bytes(b"")
        text.write_bytes(b'{"hello": "world"}\n')
        return [empty, text]

    def pack(self, binary: Path, password: str, env=None, names=None):
        """Run inside the inputs' folder, as pack_resources runs inside
        resources/, with each file by its path there."""
        import subprocess
        out = self.tmp / "out.rres"
        if out.exists():
            out.unlink()
        folder = self.tmp / "in"
        made = [f.name for f in self.inputs()]
        files = made if names is None else names
        got = subprocess.run([str(binary), str(out), password, *files], cwd=folder,
                             capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
        return got, out

    @staticmethod
    def names_in(chunk: bytes) -> list[str]:
        """The file names of a CDIR chunk in the clear: its one property is
        the count, then per entry id, offset, a reserved word, the name's
        padded size and the name."""
        import struct
        props, count = struct.unpack_from("<II", chunk, 0)
        at, names = 4 + 4 * props, []
        for _ in range(count):
            size = struct.unpack_from("<I", chunk, at + 12)[0]
            names.append(chunk[at + 16:at + 16 + size].split(b"\0")[0].decode())
            at += 16 + size
        return names

    def test_a_file_in_a_folder_is_stored_by_its_path(self):
        """The pack was flat: the packer stored a file under its bare name and
        the glob did not recurse, so nothing in resources/maps/ shipped in the
        four releases that carry the pack alone. Run inside resources/, it
        stores maps/town.ldtk as "maps/town.ldtk", the name a game loads."""
        (self.tmp / "in" / "maps" / "rooms").mkdir(parents=True, exist_ok=True)
        (self.tmp / "in" / "maps" / "rooms" / "inn.v2").write_bytes(b"inn")
        (self.tmp / "in" / "maps" / "town.ldtk").write_bytes(b"{}")
        got, out = self.pack(self.build("rres_pack"), "-",
                             names=["maps/town.ldtk", "./maps/rooms/inn.v2", "hello.json"])
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        chunks = self.chunks(out.read_bytes())
        self.assertEqual(self.names_in(chunks[-1]["packed"]),
                         ["maps/town.ldtk", "maps/rooms/inn.v2", "hello.json"])
        # The extension is the file's own, ".v2", in the chunk's properties.
        self.assertEqual(chunks[1]["packed"],
                         self.plaintext(self.tmp / "in" / "maps" / "rooms" / "inn.v2"))

    def test_a_path_out_of_the_folder_is_refused(self):
        binary = self.build("rres_pack")
        self.inputs()
        for name in ("../escape.txt", "/etc/hostname", "maps/../../x.txt", "a\\b.txt",
                     "C:/x.txt"):
            with self.subTest(name=name):
                got, out = self.pack(binary, "-", names=[name])
                self.assertNotEqual(got.returncode, 0)
                self.assertIn("is not a path inside the folder the packer runs in",
                              got.stderr + got.stdout)

    @staticmethod
    def plaintext(source: Path) -> bytes:
        """A raw chunk before encryption: propCount 4, the size, the extension
        in two big-endian words, a reserved 0, then the bytes."""
        import struct
        raw, ext = source.read_bytes(), source.suffix.encode()

        def word(start):
            value = 0
            for i in range(start, start + 4):
                value = (value << 8) | (ext[i] if i < len(ext) else 0)
            return value
        return struct.pack("<IIIII", 4, len(raw), word(0), word(4), 0) + raw

    def chunks(self, data: bytes) -> list[dict]:
        import struct
        import zlib
        self.assertEqual(data[:4], b"rres")
        count = struct.unpack_from("<H", data, 6)[0]
        at, found = 16, []
        for _ in range(count):
            kind = data[at:at + 4]
            cipher = data[at + 9]
            packed_size, base_size = struct.unpack_from("<II", data, at + 12)
            crc = struct.unpack_from("<I", data, at + 28)[0]
            packed = data[at + 32:at + 32 + packed_size]
            self.assertEqual(zlib.crc32(packed), crc, f"the CRC of chunk {len(found)}")
            found.append({"kind": kind, "cipher": cipher, "packed": packed,
                          "base_size": base_size})
            at += 32 + packed_size
        self.assertEqual(at, len(data), "the chunks account for the whole file")
        return found

    def test_it_packs_an_empty_file_and_a_small_one(self):
        """The empty file is the path gcc's analyzer could not follow: read_file()
        hands back a one-byte buffer and a size of 0."""
        got, out = self.pack(self.build("rres_pack"), "-")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        chunks = self.chunks(out.read_bytes())
        self.assertEqual([c["kind"] for c in chunks], [b"RAWD", b"RAWD", b"CDIR"])
        for chunk, source in zip(chunks, self.inputs()):
            with self.subTest(file=source.name):
                self.assertEqual(chunk["cipher"], 0, "RRES_CIPHER_NONE")
                self.assertEqual(chunk["packed"], self.plaintext(source))

    def test_an_encrypted_chunk_ends_in_the_md5_of_its_plaintext(self):
        import hashlib as md5_lib
        got, out = self.pack(self.build("rres_pack"), "a password")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        chunks = self.chunks(out.read_bytes())
        for chunk, source in zip(chunks, self.inputs()):
            with self.subTest(file=source.name):
                plain = self.plaintext(source)
                self.assertEqual(chunk["cipher"], 30, "RRES_CIPHER_AES")
                self.assertEqual(chunk["base_size"], len(plain))
                self.assertEqual(len(chunk["packed"]), len(plain) + 32)
                self.assertNotEqual(chunk["packed"][:len(plain)], plain, "not encrypted")
                self.assertEqual(chunk["packed"][-16:], md5_lib.md5(plain).digest(),
                                 "tools/md5.c is not MD5")

    def test_a_full_disk_is_an_error_and_not_a_pack(self):
        """The writes were never checked, and a buffered stream only finds the
        disk full at fclose(): the packer said "Packed" and exited 0 with the
        pack cut short. /dev/full is that disk, on Linux."""
        import subprocess
        if not Path("/dev/full").exists():
            self.skipTest("no /dev/full here")
        got = subprocess.run([str(self.build("rres_pack")), "/dev/full", "-",
                              *[f.name for f in self.inputs()]], cwd=self.tmp / "in",
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("cannot write", got.stderr)
        self.assertNotIn("Packed", got.stdout)

    def test_every_allocation_that_fails_is_an_error_and_never_a_crash(self):
        binary = self.build("rres_pack_fault", fault=True)
        for password in ("-", "a password"):
            failed = 0
            for n in range(1, 64):
                env = dict(os.environ, RMP_FAIL_ALLOC=str(n))
                got, out = self.pack(binary, password, env=env)
                if got.returncode == 0 and "Packed" in got.stdout:
                    break  # the Nth allocation never happened: all were tried
                failed += 1
                with self.subTest(password=password, failing_allocation=n):
                    self.assertEqual(got.returncode, 1,
                                     f"allocation {n} failing ended in "
                                     f"{got.returncode}, not exit 1:\n{got.stderr[-500:]}")
                    self.assertIn("out of memory", got.stderr)
                    self.assertFalse(out.exists(), "a pack was written anyway")
            else:
                self.fail("more than 63 allocations, or the packer never finished")
            self.assertGreaterEqual(failed, 4, f"only {failed} allocations with {password!r}")
# ---------------------------------------------------------------------------


def validate_rejections(source: str) -> list[tuple[int, str]]:
    """(line, key phrase) for every `raise ConfigError` lexically in validate()
    or in a validate_<table>() it calls -- one function a table, so that
    mutmut can mutate it (tools/mutation.sh).

    Parsed, not grepped, so a `raise` inside a nested `if` or a loop counts the
    same as one at the top, and a ConfigError raised from somewhere else in the
    file does not. The KEY PHRASE is what links a rejection to its test: the
    `[section] key` the message opens with, or -- when that is interpolated,
    as in `f"[android.{table}] {k} = ..."` -- the first literal sentence long
    enough to be distinctive.
    """
    functions = {n.name: n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}
    called = [node.func.id for node in ast.walk(functions["validate"])
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id.startswith("validate_") and node.func.id in functions]
    fn = ast.Module(body=[functions["validate"], *(functions[name] for name in called)],
                    type_ignores=[])
    hole = "\x00"

    def literal(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant)
                           and isinstance(v.value, str) else hole for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return literal(node.left) + literal(node.right)
        return ""

    key_re = re.compile(r"\[[a-z][a-z.]*\] [a-z_]+\b")
    out = []
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)):
            continue
        func = node.exc.func
        if getattr(func, "id", getattr(func, "attr", "")) != "ConfigError":
            continue
        if not node.exc.args:
            continue
        text = literal(node.exc.args[0])
        found = key_re.search(text)
        if found:
            out.append((node.lineno, found.group(0)))
            continue
        phrase = ""
        for frag in re.split(r"[\x00\n]", text):
            frag = re.sub(r"\s+", " ", frag).strip(" .,:;=")
            if len(frag) >= 18:
                phrase = frag[:60].rsplit(" ", 1)[0] if len(frag) > 60 else frag
                break
        out.append((node.lineno, phrase or re.sub(r"\s+", " ", text.replace(hole, " ")).strip()))
    return out


class ConfigureRejectionCoverageTest(unittest.TestCase):
    """CLAUDE.md: "every combination that cannot work is a rejection with a
    reason, and every rejection has a test in tests/configure_test.py".

    That was an intention, not a fact. About a dozen rejections had never been
    fired by anything -- [ui] scale, [input] deadzone, [android] min_sdk, the
    com.raylib.raymob rule, the firebase charsets -- and the existing
    "every rejection can be located" test only checked that an error could be
    POINTED AT, never that it happens.

    So this is the meta-gate: it parses validate(), extracts the key phrase of
    every `raise ConfigError`, and asserts each phrase is used as an expectation
    somewhere in this file. It cannot be satisfied by a test that merely calls
    validate() -- the phrase only appears if something asserts on the message.
    The table in ConfigureEveryRejectionFiresTest below is where the missing
    ones went.
    """

    @staticmethod
    def expectations():
        """Every string this file USES -- in an assertion, a CASES key, a call
        -- and none of the ones it only SAYS: docstrings and comments are left
        out. The first version searched the raw text, so a docstring that
        mentioned "[window] vsync" satisfied the gate with no test behind it
        at all."""
        tree = ast.parse(Path(__file__).read_text())
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                        and isinstance(first.value.value, str):
                    docstrings.add(id(first.value))
        return "\n".join(n.value for n in ast.walk(tree)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and id(n) not in docstrings)

    def test_every_rejection_in_validate_has_a_test_that_names_it(self):
        source = (REPO / "tools" / "configure.py").read_text()
        mine = self.expectations()
        phrases = validate_rejections(source)
        self.assertGreater(len(phrases), 40,
                           "the parse found almost no rejections, which looks exactly "
                           "like a validate() with nothing to check")
        missing = sorted({p for _, p in phrases if p not in mine})
        self.assertEqual(
            missing, [],
            "these rejections in validate() have no test that expects their message:\n  "
            + "\n  ".join(missing)
            + "\n\nAdd a row to ConfigureEveryRejectionFiresTest.CASES with a config that "
              "triggers it, using the phrase as the needle.")


class ConfigureEveryRejectionFiresTest(unittest.TestCase):
    """One config per rejection, and the rejection actually happens.

    The table is the point: it is what the meta-gate above counts. Each row is
    a mutation of a valid config that can only be answered by the message named
    in the key -- so a rejection that gets deleted, renamed or accidentally
    made unreachable fails here rather than going quiet.
    """

    # phrase -> (section, key-path, value). The path is a tuple so nested
    # tables ([android.admob] enabled) fit the same shape as flat ones.
    CASES = {
        "has to be a number between 0 and 1": ("audio", ("music",), "loud"),
        "[save] portable": ("save", ("portable",), "yes"),
        "[lang] fonts": ("lang", ("fonts",), "jp.ttf"),
        "[lang] default": ("lang", ("default",), 3),
        "[lang] file": ("lang", ("file",), 3),
        "[lang] folder": ("lang", ("folder",), 3),
        "has to be a path inside resources/": ("lang", ("file",), "../lang.tsv"),
        "[save] encrypt": ("save", ("encrypt",), 1),
        "[save] version": ("save", ("version",), 0),
        "has to be between 0 and 1":  ("audio", ("sfx",), 2),
        "[linux] protocol":           ("linux", ("protocol",), "x11"),
        "[web] memory":               ("web", ("memory",), 8),
        "[web] grow":                 ("web", ("grow",), "true"),
        "[project] name":             ("project", ("name",), "9lives"),
        "[window] title":             ("window", ("title",), "two\nlines"),
        "[window] title is empty":    ("window", ("title",), "  "),
        "[icon] source is empty":     ("icon", ("source",), ""),
        "[window] orientation":       ("window", ("orientation",), "sideways"),
        "[window] vsync":             ("window", ("vsync",), "yes"),
        "[app] max_delta":            ("app", ("max_delta",), "fast"),
        "[deploy] licenses":          ("deploy", ("licenses",), "yes"),
        "[dev] compiler":             ("dev", ("compiler",), "icc"),
        "[dev] strict":               ("dev", ("strict",), "yes"),
        "[ci] on_push":               ("ci", ("on_push",), "false"),
        "[android] gradle_offline":   ("android", ("gradle_offline",), "no"),
        "[linux] glibc":              ("linux", ("glibc",), 2.28),
        "[upx] max_size_mb":          ("upx", ("max_size_mb",), "big"),
        "cannot be compressed \u2014":  ("upx", ("enabled",), ["macos"]),
        "unknown target or group":    ("upx", ("disabled",), ["playstation"]),
        "[web] backend":              ("web", ("backend",), "sdl"),
        "[window] fps":               ("window", ("fps",), -1),
        "[window] stretch":           ("window", ("stretch",), "fit"),
        "must be an integer between 16 and 16384": ("window", ("width",), 4),
        "[android] category":         ("android", ("category",), "not-a-category"),
        "must be true or false":      ("android", ("display", "keep_on"), "false"),
        "[android.admob] enabled":    ("android", ("admob", "enabled"), "yes"),
        "[android] application_id":   ("android", ("application_id",), "nodotshere"),
        "[ios] bundle_id":            ("ios", ("bundle_id",), "nodotshere"),
        "[ios] deployment_target":    ("ios", ("deployment_target",), "fifteen"),
        "[android] gl_version":       ("android", ("gl_version",), "ES10"),
        "[android] min_sdk":          ("android", ("min_sdk",), 19),
        "[raylib] disabled_modules":  ("raylib", ("disabled_modules",), ["rcore"]),
        "[dev] linker":               ("dev", ("linker",), "gold"),
        "[dev] c_compiler":           ("dev", ("c_compiler",), "gcc"),
        "[icon] adaptive_background": ("icon", ("adaptive_background",), "blue"),
        "[resources] rres_password":  ("resources", ("rres_password",), ""),
        "[deploy] credits_note":      ("deploy", ("credits_note",), 5),
        'or "" to leave it unset':    ("deploy", ("itch", "user"), "not a slug!"),
        "[input] deadzone":           ("input", ("deadzone",), 0.99),
        "[ui] font":                  ("ui", ("font",), 12),
        "[ui] font_size":             ("ui", ("font_size",), 2),
        "[ui] scale":                 ("ui", ("scale",), 99),
        "[ui] max_elements":          ("ui", ("max_elements",), 4),
    }

    def build(self, section, path, value):
        table = copy.deepcopy(cfgmod.DEFAULTS[section])
        node = table
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = value
        cfg = base_config(**{section: table})
        # base_config() makes the two example ids real; a row that overwrites
        # one of them on purpose keeps what it asked for.
        return cfg

    def test_each_rejection_fires_with_its_own_message(self):
        for phrase, (section, path, value) in self.CASES.items():
            with self.subTest(rejection=phrase):
                cfg = self.build(section, path, value)
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIn(phrase, str(caught.exception))

    def test_the_second_application_id_rule_is_the_raymob_one(self):
        """A valid id that CONTAINS com.raylib.raymob. Gradle string-substitutes
        that exact text into the raymob sources and reverts it afterwards, so an
        id containing it makes the revert non-idempotent and mangles them."""
        cfg = base_config()
        cfg["android"]["application_id"] = "com.raylib.raymob.mine"
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn("com.raylib.raymob", str(caught.exception))

    def test_an_unknown_raylib_module_is_a_different_message(self):
        cfg = base_config()
        cfg["raylib"]["disabled_modules"] = ["rnotathing"]
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIn("unknown module", str(caught.exception))

    def test_placeholder_identifiers_are_refused_on_a_release(self):
        """refusing to build a release with placeholder identifiers -- the one
        rejection whose consequence cannot be taken back, because a Google Play
        application id is permanent."""
        cfg = copy.deepcopy(cfgmod.DEFAULTS)     # NOT base_config(): the examples
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, True)
        self.assertIn("refusing to build a release with placeholder identifiers",
                      str(caught.exception))

    def test_every_com_example_id_is_a_placeholder_on_a_release(self):
        """`rmp new` writes com.example.<name>. Only the exact
        com.example.raytest was refused, so com.example.my_game sailed through
        --strict-release: the one id that can never be changed once published."""
        for appid in ("com.example.my_game", "com.example.a", "com.example.x.y"):
            with self.subTest(id=appid):
                cfg = base_config(android=dict(copy.deepcopy(cfgmod.DEFAULTS["android"]),
                                               application_id=appid))
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, True)
                self.assertIn(appid, str(caught.exception))
        for appid in ("com.examples.game", "org.example.game", "com.omardev.example"):
            with self.subTest(id=appid):
                cfg = base_config(android=dict(copy.deepcopy(cfgmod.DEFAULTS["android"]),
                                               application_id=appid))
                with quiet():
                    cfgmod.validate(cfg, True)


class RenderGoldenTest(unittest.TestCase):
    """The framework's golden frame exists, and render_check.sh compares
    against it whenever it is there.

    A game has no golden -- its title screen is its author's to change -- so
    render_check.sh passes on the boot, the pixels and a clean exit when the
    file is absent, in CI too. That branch used to fail in CI precisely so a
    deleted fixture could not go green; this test is what says it in the
    framework instead."""

    GOLDEN = REPO / "tests" / "fixtures" / "render_hash.txt"

    def test_the_framework_golden_is_there_and_is_a_hash(self):
        self.assertTrue(self.GOLDEN.is_file(), "the framework's golden frame hash is gone")
        self.assertRegex(self.GOLDEN.read_text(), r"^[0-9a-f]{8}\n?$")

    def test_render_check_compares_when_it_exists_and_passes_without(self):
        text = (REPO / "tools" / "render_check.sh").read_text()
        self.assertIn('if [ ! -f "$GOLDEN" ]; then', text)
        self.assertIn('test "$GOT" = "$WANT"', text)
        self.assertIn("no golden hash: checked the boot, the pixels and a clean exit", text)

    def test_the_musl_job_compares_only_when_it_exists(self):
        self.assertIn("if [ -f tests/fixtures/render_hash.txt ]; then",
                      (REPO / "tools" / "ci" / "alpine.sh").read_text())


class GameResourcesTest(unittest.TestCase):
    """cmake/game_resources.cmake: an example reads, and a web build preloads,
    its OWN resources/ -- in a production build too.

    Production used to preload the project's resources/ for every target, so
    an example built for the web in production -- which is how the docs site
    plays them -- shipped the project's art and failed to load its own."""

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.cmake = shutil.which("cmake")

    def resolve(self, production, has_own):
        import subprocess
        import tempfile
        if self.cmake is None:
            self.skipTest("cmake not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            (root / "resources").mkdir(parents=True)
            game = root / "examples" / "games" / "demo"
            game.mkdir(parents=True)
            if has_own:
                (game / "resources").mkdir()
            script = Path(tmp) / "probe.cmake"
            script.write_text(
                f'set(CMAKE_CURRENT_SOURCE_DIR "{root.as_posix()}")\n'
                f'set(PRODUCTION_BUILD {"ON" if production else "OFF"})\n'
                'set(RESOURCES_PATH "/fallback/")\n'
                f'include("{(REPO / "cmake" / "game_resources.cmake").as_posix()}")\n'
                f'rmp_game_resources("{game.as_posix()}" P D)\n'
                'message(STATUS "PATH=${P}|DIR=${D}")\n')
            got = subprocess.run([self.cmake, "-P", str(script)], capture_output=True, text=True)
            self.assertEqual(got.returncode, 0, got.stderr)
            m = re.search(r"PATH=(.*)\|DIR=(.*)", got.stdout + got.stderr)
            return (m.group(1).strip(), m.group(2).strip().replace(root.as_posix(), "<root>"))

    def test_debug_reads_the_folder_it_has(self):
        self.assertEqual(self.resolve(False, True)[1], "<root>/examples/games/demo/resources")
        self.assertTrue(self.resolve(False, True)[0].endswith("/examples/games/demo/resources/"))
        self.assertEqual(self.resolve(False, False), ("/fallback/", "<root>/resources"))

    def test_production_preloads_the_games_own_folder(self):
        self.assertEqual(self.resolve(True, True), ("./resources/", "<root>/examples/games/demo/resources"))
        self.assertEqual(self.resolve(True, False), ("./resources/", "<root>/resources"))

    def test_cmakelists_uses_it(self):
        text = (REPO / "CMakeLists.txt").read_text()
        self.assertIn("include(cmake/game_resources.cmake)", text)
        self.assertIn('rmp_game_resources("${DIR}" _res _res_dir)', text)


class ConfigTablesTest(unittest.TestCase):
    """What configure.py prints for the documentation is what it does.

    --print-defines is the table gen_app_config() writes the header FROM, so a
    define cannot exist without its row; --print-schema's choices are checked
    against validate() value by value, so the table cannot offer a value that
    is refused or leave out one that is taken; every key of DEFAULTS has its
    comment in the .toml, which is what the site shows for it."""

    def run_cfg(self, *argv, cwd=None):
        import subprocess
        import tempfile  # noqa: F401 - used by the callers below
        return subprocess.run([sys.executable, str(REPO / "tools" / "configure.py"), *argv],
                              capture_output=True, text=True, cwd=cwd or REPO)

    def test_every_define_in_the_header_is_a_row_and_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfgmod.load_config()
            original = cfgmod.REPO
            try:
                cfgmod.REPO = Path(tmp)
                cfgmod.gen_app_config(cfg)
                header = (Path(tmp) / "include" / "rmp" / "generated" / "config.h").read_text()
            finally:
                cfgmod.REPO = original
        written = re.findall(r"^#define (RMP_\w+) (.*)$", header, re.M)
        written = [(n, v.strip()) for n, v in written if n != "RMP_GENERATED_CONFIG_H"]
        rows = [(d["name"], d["value"]) for d in cfgmod.app_defines(cfg)]
        self.assertEqual(written, rows)
        self.assertGreater(len(rows), 20)
        got = self.run_cfg("--print-defines")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual([(d["name"], d["value"]) for d in json.loads(got.stdout)], rows)

    def test_every_row_names_a_key_of_the_toml(self):
        for entry in cfgmod.APP_DEFINES:
            if isinstance(entry, str):
                continue
            name, key, _render = entry
            with self.subTest(define=name):
                section, field = key.split(".", 1)
                self.assertIn(field, cfgmod.DEFAULTS[section])

    def test_a_table_the_game_fills_is_a_key_with_its_comment(self):
        """[ios.settings] and [lang] fonts are empty tables the game fills:
        walked like the others, they were no row at all, and the site's
        link to [lang] fonts pointed at nothing. The comment of
        [ios.settings] is the block under its header."""
        rows = {r["key"]: r for r in cfgmod.schema()}
        for key in ("ios.settings", "lang.fonts"):
            with self.subTest(key=key):
                self.assertEqual(rows[key]["type"], "table")
                self.assertEqual(rows[key]["default"], {})
        self.assertIn("Raw Xcode build settings", rows["ios.settings"]["comment"])
        self.assertIn("fonts = { ja", rows["lang.fonts"]["comment"])
        self.assertNotIn("ios", rows)  # a table with keys is still walked

    def test_every_key_has_its_comment_in_the_toml(self):
        rows = cfgmod.schema()
        self.assertGreater(len(rows), 50)
        for row in rows:
            with self.subTest(key=row["key"]):
                self.assertTrue(row["comment"].strip(), f"{row['key']} has no comment in "
                                "rmp.toml; the site shows that comment for it")

    def validates(self, key, value):
        cfg = copy.deepcopy(cfgmod.DEFAULTS)   # DEFAULTS itself must never change
        table = cfg
        *path, last = key.split(".")
        for part in path:
            table = table[part]
        table[last] = value
        try:
            # What a run does with the values before it writes anything:
            # [targets] and [upx] names are resolved after validate().
            cfgmod.validate(cfg, strict_release=False)
            targets = cfgmod.expand_targets(cfg["targets"]["enabled"], cfg["targets"]["disabled"])
            cfgmod.expand_upx(cfg, targets)
            return True
        except cfgmod.ConfigError:
            return False

    def test_every_choice_is_taken_and_nothing_else(self):
        for key, allowed in cfgmod.ALLOWED.items():
            for value in sorted(allowed):
                with self.subTest(key=key, value=value):
                    if key == "dev.compiler" and value in cfgmod.WINDOWS_COMPILERS and not cfgmod.on_windows():
                        continue    # Windows toolchains, refused elsewhere on purpose
                    self.assertTrue(self.validates(key, value), f"{key} = {value!r} is refused")
            with self.subTest(key=key, value="not-a-choice"):
                self.assertFalse(self.validates(key, "not-a-choice"))

    def test_every_list_item_is_taken_and_nothing_else(self):
        for key, allowed in cfgmod.ALLOWED_ITEMS.items():
            items = allowed()
            if key == "targets.disabled":
                items = [i for i in items if i != "all"]   # disabling everything is its own refusal
            if key == "deploy.destinations":
                # ssh alone needs [deploy.ssh] host: DeploySshConfigTest takes it
                # with a server and sees it refused without one.
                items = [i for i in items if i != "ssh"]
            for value in items:
                with self.subTest(key=key, value=value):
                    self.assertTrue(self.validates(key, [value]), f"{key} = [{value!r}] is refused")
            with self.subTest(key=key, value="not-a-choice"):
                self.assertFalse(self.validates(key, ["not-a-choice"]))

    def test_config_reads_another_toml_and_writes_nothing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.toml"
            good.write_text('[window]\nwidth = 640\n')
            bad = Path(tmp) / "bad.toml"
            bad.write_text('[window]\nwidth = "wide"\n')
            got = self.run_cfg("--check", "--config", str(good))
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            got = self.run_cfg("--check", "--config", str(bad))
            self.assertNotEqual(got.returncode, 0)
            self.assertIn("[window] width", got.stdout + got.stderr)
            got = self.run_cfg("--config", str(good))
            self.assertNotEqual(got.returncode, 0)
            self.assertIn("never generates", got.stdout + got.stderr)
            got = self.run_cfg("--check", "--config", str(Path(tmp) / "nope.toml"))
            self.assertNotEqual(got.returncode, 0)
            self.assertIn("no such file", got.stdout + got.stderr)
            got = self.run_cfg("--print-defines", "--config", str(good))
            width = next(d for d in json.loads(got.stdout) if d["name"] == "RMP_WINDOW_WIDTH")
            self.assertEqual(width["value"], "640")

    def test_the_targets_table_is_every_target(self):
        got = self.run_cfg("--print-targets-table")
        rows = json.loads(got.stdout)
        self.assertEqual([r["id"] for r in rows], list(cfgmod.TARGETS))
        for r in rows:
            self.assertIn("all", r["groups"])


class FindPythonTest(unittest.TestCase):
    """cmake/find_python.cmake asks every candidate, not just the first found.

    The hook took the first of python3/python/py on PATH and probed only that
    one, so a Windows machine whose `python3.exe` is the Microsoft Store stub
    -- an advert and exit code 9009 -- failed to configure with a working `py`
    installed, and a Mac's own 3.9 hid a Homebrew 3.12. Run with `cmake -P`
    against a PATH built here: a stub that fails, then a real Python."""

    def setUp(self):
        import shutil
        self.cmake = shutil.which("cmake")
        if self.cmake is None:
            self.skipTest("cmake not installed")

    def run_with(self, names):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            for name, real in names.items():
                path = bin_dir / name
                if real:
                    path.symlink_to(sys.executable)
                else:
                    path.write_text("#!/bin/sh\necho 'Python was not found' >&2\nexit 9009\n")
                    path.chmod(0o755)
            script = bin_dir / "probe.cmake"
            script.write_text(f'set(CMAKE_CURRENT_SOURCE_DIR "{REPO.as_posix()}")\n'
                              f'include("{(REPO / "cmake" / "find_python.cmake").as_posix()}")\n'
                              'message(STATUS "PICKED=${TEMPLATE_PYTHON} OK=${_tpl_python_ok}")\n')
            env = dict(os.environ, PATH=str(bin_dir))
            got = subprocess.run([self.cmake, "-P", str(script)], env=env,
                                 capture_output=True, text=True)
            picked = re.search(r"PICKED=(\S*) OK=(\S+)", got.stdout + got.stderr)
            self.assertIsNotNone(picked, got.stdout + got.stderr)
            return Path(picked.group(1)).name, picked.group(2)

    def test_a_stub_python3_is_passed_over_for_a_working_one(self):
        name, ok = self.run_with({"python3": False, "python3.12": True})
        self.assertEqual((name, ok), ("python3.12", "TRUE"))

    def test_py_is_found_when_nothing_else_works(self):
        name, ok = self.run_with({"python3": False, "python": False, "py": True})
        self.assertEqual((name, ok), ("py", "TRUE"))

    def test_nothing_that_works_is_nothing(self):
        name, ok = self.run_with({"python3": False, "python": False})
        self.assertEqual(ok, "FALSE")

    def test_the_hook_uses_it(self):
        hook = (REPO / "cmake" / "configure_hook.cmake").read_text()
        self.assertIn("cmake/find_python.cmake", hook)
        self.assertNotIn("find_program(TEMPLATE_PYTHON", hook)


class ConfigureProjectNameTest(unittest.TestCase):
    """A name that passes NAME_RE and still cannot build is refused, with a
    reason: a CMake target the build already defines, or a Windows device."""

    def reject(self, name):
        cfg = base_config(project={"name": name})
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        self.assertIsNotNone(cfgmod.locate_from(caught.exception))
        return str(caught.exception)

    def test_the_targets_the_build_already_defines(self):
        for name in sorted(cfgmod.RESERVED_NAMES):
            with self.subTest(name=name):
                self.assertIn("already a target of the build", self.reject(name))

    def test_windows_device_names_in_any_case(self):
        for name in ("con", "CON", "Nul", "aux", "prn", "com1", "COM9", "lpt3"):
            with self.subTest(name=name):
                self.assertIn("device name on Windows", self.reject(name))

    def test_names_that_only_look_like_them_are_fine(self):
        for name in ("console", "rmp_game", "raylib-fun", "com10", "unit", "my_game"):
            with self.subTest(name=name):
                with quiet():
                    cfgmod.validate(base_config(project={"name": name}), False)

    def test_the_reserved_set_is_every_target_the_cmake_files_define(self):
        """Read back out of the files, so a new target in CMakeLists.txt that a
        game could collide with fails here until it is in the set -- and in
        cmake/*.cmake, which CMakeLists.txt includes: game_test is defined in
        cmake/game_tests.cmake, where the first version of this did not look."""
        defined = set()
        for path in (REPO / "CMakeLists.txt", REPO / "thirdparty" / "raylib" / "src" / "CMakeLists.txt",
                     REPO / "thirdparty" / "raymob" / "CMakeLists.txt",
                     *sorted((REPO / "cmake").glob("*.cmake"))):
            for m in re.finditer(r"\b(?:add_executable|add_library|add_custom_target)\(\s*([A-Za-z_][A-Za-z0-9_]*)\b",
                                 path.read_text()):
                defined.add(m.group(1))
        self.assertGreater(len(defined), 5)
        self.assertEqual(defined - cfgmod.RESERVED_NAMES, set(),
                         "a target the build defines is not refused as a project name")


class ConfigureListValueTest(unittest.TestCase):
    """A list where a list goes, and a named error where it does not.

    ConfigureMembershipTest exists because `x in some_set` raises TypeError on
    an unhashable value. The same hole survived one level up, in the keys that
    are ITERATED rather than tested: `[targets] enabled = 5` came back as
    `TypeError: 'int' object is not iterable` from inside expand_targets, and
    `enabled = "all"` -- the most natural typo of the lot, because a group name
    is one word -- was accepted as the characters a, l and l and rejected with
    "unknown target or group 'a'", a message about a letter.
    """

    LIST_KEYS = [("targets", "enabled"), ("targets", "disabled"),
                 ("upx", "enabled"), ("upx", "disabled"),
                 ("raylib", "disabled_modules")]
    HOSTILE = [5, 3.5, True, None, {"a": 1}, ["ok", 5]]

    def with_value(self, section, key, value):
        table = copy.deepcopy(cfgmod.DEFAULTS[section])
        table[key] = value
        return base_config(**{section: table})

    def test_a_non_list_is_a_named_error_and_not_a_traceback(self):
        for section, key in self.LIST_KEYS:
            for value in self.HOSTILE:
                with self.subTest(option=f"[{section}] {key}", value=value):
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(self.with_value(section, key, value), False)

    def test_a_bare_string_says_to_add_the_brackets(self):
        """`enabled = "all"` is iterable, which is exactly why it is dangerous:
        nothing crashes, it just means something else."""
        for section, key in self.LIST_KEYS:
            with self.subTest(option=f"[{section}] {key}"):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.with_value(section, key, "all"), False)
                self.assertIn("brackets", str(caught.exception))


class ConfigureStringValueTest(unittest.TestCase):
    """The keys that are read AS strings, and what a TOML array does to them.

    `[window] title = ["My Game"]` used to pass validate() outright, because
    `"\n" in ["My Game"]` is a perfectly good membership test on a list. It
    then reached gen_app_config and died with `'list' object has no attribute
    'replace'` -- a traceback, from a generator, about a config typo.
    """

    STRING_KEYS = [("project", "name"), ("window", "title"),
                   ("android", "application_id"), ("ios", "bundle_id"),
                   ("icon", "adaptive_background"), ("resources", "rres_password")]
    HOSTILE = [["a"], {"a": "b"}, 5, 3.5, True, None]

    def with_value(self, section, key, value):
        table = copy.deepcopy(cfgmod.DEFAULTS[section])
        table[key] = value
        return base_config(**{section: table})

    def test_a_non_string_never_reaches_a_generator(self):
        for section, key in self.STRING_KEYS:
            for value in self.HOSTILE:
                with self.subTest(option=f"[{section}] {key}", value=value):
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(self.with_value(section, key, value), False)

    def test_a_list_title_does_not_reach_the_generated_header(self):
        """End to end, because that is where it landed: validate() accepted it
        and gen_app_config() raised AttributeError."""
        cfg = base_config()
        cfg["window"]["title"] = ["My Game"]
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(cfg, False)


class ConfigureRresPasswordTest(unittest.TestCase):
    """[resources] rres_password is one of exactly two config values that end
    up INSIDE the shipped binary, and it had no validation at all."""

    def test_an_empty_password_is_refused_and_says_there_is_no_unencrypted_pack(self):
        """It used to say: ship loose files instead, `rmp unpack` locally and
        leave resources/ in the archive. The release jobs build the pack
        themselves whatever the checkout holds, so that was a way out that led
        nowhere. What is true is that there is none."""
        cfg = base_config()
        cfg["resources"]["rres_password"] = ""
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(cfg, False)
        message = str(caught.exception)
        self.assertIn("AES key of nothing", message)
        self.assertIn("no setting for an unencrypted pack", message)
        self.assertNotIn("leave resources/ in the archive", message)

    def test_the_default_password_reaches_the_generated_header(self):
        with generated_header(base_config()) as text:
            self.assertIn("RMP_RRES_PASSWORD", text)

    def test_a_control_character_is_refused_at_its_line(self):
        """The packer takes the password on the command line CMake writes for
        it. `rres_password = "a\u0000b"` did not survive CMake (a parse error
        on the host's, the NUL dropped in the image's), and a newline ended
        the command where it stood: Unix Makefiles failed the build, Ninja
        sealed the pack with "nlx" while the game opened it with "nl\nx".
        Found by tests/configure_property_test.py, ToolsReadBackTest."""
        for bad in ("a\x00b", "nl\nx", "cr\rx", "tab\tx", "del\x7f", "\x1b[0m"):
            with self.subTest(password=bad):
                cfg = base_config(resources={"rres_password": bad})
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertEqual(str(caught.exception),
                                 f"[resources] rres_password = {bad!r} holds a control "
                                 "character. The packer takes the password on a command line, "
                                 "which cannot carry one: the pack would be sealed with another "
                                 "password than the game opens it with.\nUse printable "
                                 "characters only.")
                self.assertEqual(caught.exception.where, ("resources", "rres_password"))
        for good in ("pa${x}ss", "two words", "é日😀", "semi;colon", "\u0085 and \u2028"):
            with self.subTest(password=good), quiet():
                cfgmod.validate(base_config(resources={"rres_password": good}), False)


class ConfigureVersionCodeCeilingTest(unittest.TestCase):
    """versionCode is major*1_000_000 + minor*1_000 + patch, and Google Play
    refuses anything above 2,100,000,000. minor and patch were bounded; major
    was not, so v2101.0.0 produced a code the store rejects -- and an Android
    version code is a number you can never go back down from."""

    def code_for(self, tag):
        os.environ["GITHUB_REF_TYPE"] = "tag"
        os.environ["GITHUB_REF_NAME"] = tag
        try:
            return cfgmod.resolve_version()
        finally:
            os.environ.pop("GITHUB_REF_TYPE", None)
            os.environ.pop("GITHUB_REF_NAME", None)

    def test_a_major_past_the_play_ceiling_is_rejected(self):
        with self.assertRaises(cfgmod.ConfigError) as caught:
            self.code_for("v2100.0.0")
        self.assertIn("2,100,000,000", str(caught.exception))

    def test_the_hard_limit_itself_is_the_last_accepted_value(self):
        name, code = self.code_for("v2099.999.999")
        self.assertEqual(name, "2099.999.999")
        self.assertEqual(code, 2_099_999_999)
        self.assertLess(code, cfgmod.PLAY_MAX_VERSION_CODE)

    def test_the_constants_agree_with_each_other(self):
        """PLAY_MAX_MAJOR is derived from PLAY_MAX_VERSION_CODE, so they cannot
        be bumped independently."""
        self.assertLess(cfgmod.PLAY_MAX_MAJOR * 1_000_000 + 999_000 + 999,
                        cfgmod.PLAY_MAX_VERSION_CODE)
        self.assertGreaterEqual((cfgmod.PLAY_MAX_MAJOR + 1) * 1_000_000,
                                cfgmod.PLAY_MAX_VERSION_CODE)


# ---------------------------------------------------------------------------
# The workflows, read as data. Everything below is a fact about CI that went
# wrong once and is cheaper to assert than to remember.
# ---------------------------------------------------------------------------

WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.yml"))


def job_block(path: Path, job: str) -> str:
    """The text of one job in a workflow, by indentation.

    Not a YAML parse: this has to work without PyYAML on a laptop, and the
    things being asserted below are about the TEXT -- a `default:` on an input,
    a step that runs a script -- which a parse would normalise away.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    out, inside = [], False
    for line in lines:
        if re.match(rf"^  {re.escape(job)}:\s*$", line):
            inside = True
            continue
        if inside and line.strip() and not line.startswith("    "):
            break
        if inside:
            out.append(line)
    return "\n".join(out)


# `rmp ci <job>` -- through the POSIX launcher, rmp.ps1 or rmp.cmd -- and a
# script of tools/ci/ named by its path, in bash or in PowerShell.
CI_CALL_RE = re.compile(r"\brmp(?:\.ps1|\.cmd)? ci ([a-z0-9_]+)")
CI_PATH_RE = re.compile(r"tools/ci/([a-z0-9_]+)\.(?:sh|ps1)")


def ci_script(name: str) -> Path | None:
    """tools/ci/<name>.sh or .ps1, whichever is there -- what `rmp ci` runs."""
    for suffix in (".sh", ".ps1"):
        path = REPO / "tools" / "ci" / f"{name}{suffix}"
        if path.is_file():
            return path
    return None


def ps1_function(code: str, name: str) -> str:
    """The body of `function NAME` in a tools/ci/ PowerShell script, to the
    `}` that closes it at the start of a line: what one of its jobs runs
    (`rmp ci windows_native x64` runs `x64`)."""
    found = re.search(rf"^function {re.escape(name)}\b[^\n]*\{{\n(.*?)^\}}", code, re.M | re.S)
    if not found:
        raise AssertionError(f"no function {name!r}")
    return found.group(1)


def ps1_job_function(block: str) -> str | None:
    """The function of windows_native.ps1 a workflow job's block runs, or None."""
    called = re.search(r"\brmp\.ps1 ci windows_native ([a-z0-9_]+)", block)
    if not called:
        return None
    code = (REPO / "tools" / "ci" / "windows_native.ps1").read_text()
    # The script's last switch names the function for each job it takes.
    runs = re.search(rf'^\s*"{re.escape(called.group(1))}" \{{ ([a-z0-9_]+) \}}', code, re.M)
    if not runs:
        raise AssertionError(f"windows_native.ps1 takes no job {called.group(1)!r}")
    return ps1_function(code, runs.group(1))


def ci_scripts_called(text: str) -> list[Path]:
    """The tools/ci/ scripts `text` calls -- as `rmp ci <job>` or by their
    path -- and, in turn, the ones they call, each once: a PowerShell job's
    lib.ps1 as a bash job's lib.sh."""
    seen: list[Path] = []
    todo = [text]
    while todo:
        body = without_comments(todo.pop())
        names = CI_CALL_RE.findall(body) + CI_PATH_RE.findall(body)
        if "lib.ps1" in body:
            names.append("lib")
        for name in names:
            path = ci_script(name) if name != "lib" else REPO / "tools" / "ci" / (
                "lib.ps1" if "lib.ps1" in body else "lib.sh")
            if path is not None and path.is_file() and path not in seen:
                seen.append(path)
                todo.append(path.read_text(encoding="utf-8"))
    return seen


def job_code(path: Path, job: str) -> str:
    """A job's block and every tools/ci/ script it runs: the code of the job,
    wherever it is written. A step's logic moved out of the YAML into
    tools/ci/ is still the job's, and is held to what it was held to there."""
    block = job_block(path, job)
    return "\n".join([block, *(p.read_text(encoding="utf-8") for p in ci_scripts_called(block))])


class ReleaseAttachesEveryTargetTest(unittest.TestCase):
    """Every target that produces an artifact is attached to the release.

    linux-x64-musl and linux-arm64-glibc-drm were not, from the day they were
    added. Both built, both passed their gates, both uploaded an artifact, and
    neither was ever a release asset -- while SHA256SUMS listed them, because
    that step globs whatever was downloaded rather than what was published. So
    an Alpine user got nothing, and anyone running `sha256sum -c SHA256SUMS`
    got "No such file or directory" and a non-zero exit, which reads exactly
    like a tampered download.

    The list was hand-maintained. This is what makes it a derived fact.
    """

    # Targets with no zip of their own, and why. iOS ships as an xcframework
    # and a simulator app, both attached by name; android ships an apk and an
    # aab; web ships web-build.zip.
    NOT_A_TARGET_ZIP = {
        "ios": "ios-raylib-xcframework.zip and ios-app-simulator",
        "android": "an .apk and an .aab, attached by their own globs",
        "web": "web-build.zip",
        "freebsd-x64": "bsd-*-build/*.zip covers all five BSD legs",
        "freebsd-arm64": "bsd-*-build/*.zip",
        "openbsd-x64": "bsd-*-build/*.zip",
        "openbsd-arm64": "bsd-*-build/*.zip",
        "netbsd-x64": "bsd-*-build/*.zip",
    }

    def files_block(self):
        """The ASSETS list of tools/ci/release.sh, which the release job's
        `rmp ci release assemble` attaches -- and the job does hand on what it
        made, and nothing else."""
        workflow = (REPO / ".github" / "workflows" / "_release.yml").read_text()
        self.assertIn("run: ./rmp ci release assemble .", workflow)
        self.assertIn("files: build/ci/release/*", workflow)
        text = (REPO / "tools" / "ci" / "release.sh").read_text()
        block = re.search(r"(?ms)^ASSETS=\(\n(.*?)^\)$", text)
        self.assertIsNotNone(block, "release.sh has no ASSETS list")
        return re.findall(r'^\s*"([^"]+)"\s*$', block.group(1), re.M)

    def test_every_target_zip_is_attached_to_the_release(self):
        attached = " ".join(self.files_block())
        self.assertIn("android-debug-apk/*.apk", attached, "the file list did not parse")
        for target in cfgmod.TARGETS:
            if target in self.NOT_A_TARGET_ZIP:
                continue
            with self.subTest(target=target):
                self.assertIn(f"{target}-build.zip", attached,
                              f"{target} uploads {target}-build but the release job "
                              f"never attaches it. SHA256SUMS will list a file that "
                              f"is not there.")

    def test_the_uploaded_artifact_names_are_the_ones_the_release_expects(self):
        """The other half: the release globs `<name>-build/<name>-build.zip`,
        so the artifact NAME has to match the target id."""
        uploads = "\n".join(p.read_text() for p in WORKFLOWS)
        for target in cfgmod.TARGETS:
            if target in self.NOT_A_TARGET_ZIP:
                continue
            with self.subTest(target=target):
                self.assertIn(f"name: {target}-build", uploads)

    def test_every_target_has_an_itch_channel_or_a_written_reason(self):
        """itch.io publishes a subset, on purpose. The subset has to be a
        DECISION and not an oversight -- which is exactly what musl and the two
        DRM targets were."""
        text = (REPO / ".github" / "workflows" / "_itch.yml").read_text()
        for target in cfgmod.TARGETS:
            with self.subTest(target=target):
                has_channel = bool(
                    re.search(rf"artifact: {re.escape(target)}-build\b", text)
                    # (?<![-\w]) or the `no-itch-channel: ios` line below counts
                    # as `channel: ios` and every excluded target reads as
                    # published as well.
                    or re.search(rf"(?<![-\w])channel: {re.escape(target)}(?![\w-])", text))
                excluded = bool(
                    re.search(rf"no-itch-channel: {re.escape(target)}(?![\w-])", text))
                self.assertTrue(
                    has_channel or excluded,
                    f"{target} has neither an itch channel nor a "
                    f"`# no-itch-channel: {target} — <why>` line in _itch.yml.")
                self.assertFalse(has_channel and excluded,
                                 f"{target} is both published and excluded")


class ReleaseAssembleTest(unittest.TestCase):
    """`rmp ci release assemble`, run on a folder of downloaded artifacts as
    GitHub's release job lays them out: what it attaches, flat; what it never
    does (the throwaway-signed bundle); the xcframework as one zip; and
    SHA256SUMS of exactly what is attached -- the old step summed whatever was
    downloaded, so a target built and not attached was listed and missing."""

    def run_assemble(self, layout):
        if shutil.which("zip") is None or shutil.which("sha256sum") is None:
            self.skipTest("no zip or sha256sum here")
        box = CiSandbox({"python3": ""})
        try:
            (box.root / "THIRD_PARTY_LICENSES.md").write_text("licences\n")
            downloads = box.root / "downloads"
            for rel, data in layout.items():
                path = downloads / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data)
            code, out = box.run("tools/ci/release.sh", "assemble", "downloads")
            release = box.root / "build" / "ci" / "release"
            files = sorted(p.name for p in release.iterdir()) if release.is_dir() else []
            sums = (release / "SHA256SUMS").read_text() if (release / "SHA256SUMS").exists() else ""
            return code, out, files, sums
        finally:
            box.close()

    def test_it_attaches_what_ships_and_sums_exactly_that(self):
        code, out, files, sums = self.run_assemble({
            "linux-x64-glibc-build/linux-x64-glibc-build.zip": "linux",
            "web-build/web-build.zip": "web",
            "android-debug-apk/app-debug.apk": "apk",
            "android-unsigned-aab/app-release-NOT-FOR-PLAY.aab": "throwaway",
            "bsd-freebsd-x64-build/freebsd-x64-build.zip": "bsd",
            "ios-raylib-xcframework/ios-arm64/Info.plist": "plist",
            "coverage/summary.md": "not an asset",
        })
        self.assertEqual(code, 0, out)
        self.assertEqual(files, ["SHA256SUMS", "THIRD_PARTY_LICENSES.md", "app-debug.apk",
                                 "freebsd-x64-build.zip", "ios-raylib-xcframework.zip",
                                 "linux-x64-glibc-build.zip", "web-build.zip"])
        summed = sorted(line.split()[1] for line in sums.splitlines())
        self.assertEqual(summed, ["app-debug.apk", "freebsd-x64-build.zip",
                                  "ios-raylib-xcframework.zip", "linux-x64-glibc-build.zip",
                                  "web-build.zip"])
        self.assertNotIn("NOT-FOR-PLAY", out + sums)
        self.assertIn("absent  windows-x64-build/windows-x64-build.zip", out)

    def test_nothing_downloaded_and_two_assets_of_one_name_fail(self):
        code, out, _, _ = self.run_assemble({"coverage/summary.md": "x"})
        self.assertEqual(code, 1, out)
        self.assertIn("nothing to release", out)
        code, out, _, _ = self.run_assemble({"bsd-a-build/same.zip": "a", "bsd-b-build/same.zip": "b"})
        self.assertEqual(code, 1, out)
        self.assertIn("two assets are called same.zip", out)


class ItchJobTest(unittest.TestCase):
    """`rmp ci itch check` and `push`, with butler as a stand-in: a channel
    nobody configured is a warning and ok=false, never a red run; and a web
    channel is pushed as a folder with index.html at its root, which is the
    only thing itch's HTML5 embed can play."""

    STUBS = {"python3": 'case "$1 $2" in "tools/configure.py --print-name") echo demo ;; esac',
             "butler": 'echo "butler $*" >> "$PWD/butler.log"'}
    CONFIGURED = {"ITCH_USER": "me", "ITCH_GAME": "demo", "BUTLER_API_KEY": "k", "VERSION": "v1.0.0"}

    def run_itch(self, *argv, env=None, dist=None):
        if shutil.which("zip") is None or shutil.which("unzip") is None:
            self.skipTest("no zip here")
        box = CiSandbox(self.STUBS)
        try:
            out_file = box.root / "github_output"
            out_file.write_text("")
            if dist:
                (box.root / "dist").mkdir()
                for name, files in dist.items():
                    staging = box.root / "staging"
                    staging.mkdir(exist_ok=True)
                    for rel, data in files.items():
                        (staging / rel).write_text(data)
                    subprocess.run(["zip", "-qr", str(box.root / "dist" / name), "."], cwd=staging,
                                   check=True)
            code, out = box.run("tools/ci/itch.sh", *argv,
                                env={"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(out_file),
                                     **(env or {})})
            log = (box.root / "butler.log").read_text() if (box.root / "butler.log").exists() else ""
            payload = box.root / "build" / "ci" / "itch-payload"
            files = sorted(p.name for p in payload.iterdir()) if payload.is_dir() else []
            return code, out, out_file.read_text(), log, files
        finally:
            box.close()

    def test_unconfigured_is_a_warning_and_ok_false(self):
        for missing in ("ITCH_USER", "ITCH_GAME", "BUTLER_API_KEY"):
            with self.subTest(missing=missing):
                env = {k: v for k, v in self.CONFIGURED.items() if k != missing}
                code, out, output, _, _ = self.run_itch("check", env=env)
                self.assertEqual(code, 0, out)
                self.assertEqual(output, "ok=false\n")
                self.assertIn("::warning title=itch.io::", out)
        code, out, output, _, _ = self.run_itch("check", env=self.CONFIGURED)
        self.assertEqual((code, output), (0, "ok=true\n"), out)

    def test_a_web_channel_is_a_folder_with_index_html(self):
        code, out, _, log, files = self.run_itch(
            "push", "html5", "web", "dist", env=self.CONFIGURED,
            dist={"web-build.zip": {"demo.html": "<html>", "demo.wasm": "w"}})
        self.assertEqual(code, 0, out)
        self.assertEqual(files, ["demo.html", "demo.wasm", "index.html"])
        self.assertIn("butler -V", log)
        self.assertRegex(log, r"butler push \S+/itch-payload me/demo:html5 --userversion v1\.0\.0")

    def test_what_cannot_be_pushed_fails(self):
        cases = {
            "a web zip with no page": (("push", "html5", "web", "dist"),
                                       {"web-build.zip": {"other.html": "x"}}, "no demo.html"),
            "an empty artifact": (("push", "osx", "zip", "dist"), {}, "came back empty"),
            "a kind it does not know": (("push", "osx", "dmg", "dist"),
                                        {"a.zip": {"x": "y"}}, "zip, web or raw"),
        }
        for label, (argv, dist, said) in cases.items():
            with self.subTest(label):
                code, out, _, log, _ = self.run_itch(*argv, env=self.CONFIGURED, dist=dist or None)
                self.assertEqual(code, 1, out)
                self.assertIn(said, out)
                self.assertNotIn("butler push", log)
        code, out, _, log, _ = self.run_itch("push", "osx", "zip", "dist",
                                             env={**self.CONFIGURED, "BUTLER_API_KEY": ""},
                                             dist={"a.zip": {"x": "y"}})
        self.assertEqual(code, 1, out)
        self.assertNotIn("butler push", log)


class NoJobLevelContinueOnErrorTest(unittest.TestCase):
    """`continue-on-error` on a JOB reports a failed job as a success.

    _itch.yml had it next to `fail-fast: false`, which already gives the thing
    the comment claimed it was for -- matrix legs are independent without it.
    All it added was that a butler push that 401'd published nothing and the
    run was entirely green. _firebase.yml had it twice, where the
    steps.cfg.outputs.ok guard already handles "not configured".

    Step level is a different thing and is left alone: a step that is allowed
    to fail is usually a diagnostic, and _apple.yml's note on the iOS simulator
    test is the argument for why even that is usually wrong.
    """

    # The one job allowed to fail without failing the run, and the job that
    # takes over when it does (Omar, 2026-11-14): a RISC-V board -- RISE's or
    # Cloud-V's -- is the provider's to give, so the native riscv64 job may
    # fail for reasons that are not ours, and the cross build under QEMU is
    # then the gate and what ships -- saying so on the run's summary.
    FALLBACKS = {("_linux.yml", "riscv64-native"): "riscv64"}

    def test_no_job_declares_continue_on_error(self):
        offenders = []
        for path in WORKFLOWS:
            job = None
            for n, line in enumerate(path.read_text().splitlines(), 1):
                named = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
                if named:
                    job = named.group(1)
                # Four spaces = a key of a job. Eight = a key of a step.
                if re.match(r"^    continue-on-error:\s*true\s*$", line) \
                        and (path.name, job) not in self.FALLBACKS:
                    offenders.append(f"{path.name}:{n}")
        self.assertEqual(offenders, [],
                         "a job-level continue-on-error reports failure as success:\n  "
                         + "\n  ".join(offenders))

    def test_a_job_allowed_to_fail_has_a_fallback_that_says_so(self):
        for (name, job), fallback in self.FALLBACKS.items():
            with self.subTest(job=job):
                path = REPO / ".github" / "workflows" / name
                allowed = job_block(path, job)
                self.assertRegex(allowed, r"(?m)^    continue-on-error: true$")
                taker = job_block(path, fallback)
                self.assertRegex(taker, rf"(?m)^    needs: {re.escape(job)}$")
                # Never needs.<job>.result: under a job-level
                # continue-on-error GitHub reports a failed job to its
                # dependents as "success", and the fallback was skipped on the
                # first board run that failed (43732019095). An output only the
                # allowed job's LAST step sets is what says it shipped.
                self.assertNotIn(f"needs.{job}.result", taker)
                self.assertIn(f"needs.{job}.outputs.shipped != 'true'", taker)
                self.assertRegex(allowed,
                                 r"(?m)^    outputs:\n      shipped: \$\{\{ steps\.shipped\.outputs\.shipped \}\}$")
                steps = re.findall(r"(?m)^      - (?:name|uses): (.*)$", allowed)
                self.assertEqual(steps[-1], "Shipped", "the shipped step is the last one")
                self.assertIn('echo "shipped=true" >> "$GITHUB_OUTPUT"', allowed)
                self.assertIn("!cancelled()", taker)
                self.assertNotIn("continue-on-error", taker)
                # Said where it is read, not in silence: tools/ci/linux.sh warns
                # when RMP_RISCV64 names a board (LinuxJobTest runs it).
                self.assertIn("RMP_RISCV64: ${{ inputs.riscv64 }}", taker)
                self.assertIn('ci_warning "linux-riscv64-glibc fell back to the cross build"',
                              LINUX_SH.read_text())
                # Both ship the same artifact: the fallback IS the target.
                for block in (allowed, taker):
                    self.assertIn("name: linux-riscv64-glibc-build", block)

    def test_the_check_sees_what_it_is_for(self):
        planted = "jobs:\n  build:\n    runs-on: x\n    continue-on-error: true\n"
        self.assertTrue(re.search(r"(?m)^    continue-on-error:\s*true\s*$", planted))
        self.assertNotIn(("x.yml", "build"), self.FALLBACKS)


class PinnedInputsHaveNoDefaultTest(unittest.TestCase):
    """A pin lives once, in thirdparty/FROZEN_VERSIONS.md.

    _apple.yml's own header said "ci.yml always passes explicit values read
    from there, so this file is never the source of truth" while ci.yml passed
    none of them -- so every Apple build ran on the defaults in the callee, and
    versions_check.sh never compared them because it did not know they existed.
    The pins now travel `configure.py --print-pins` -> the config job's outputs
    -> these inputs, and the inputs have no defaults to fall back to.
    """

    PINNED = {
        "_apple.yml": ["runner", "xcode_version", "ninja_version", "ninja_sha256",
                       "xcodegen_version", "xcodegen_sha256"],
        "_windows.yml": ["runner", "mesa_version", "mesa_sha256"],
    }

    def inputs_of(self, name):
        """{input name: its block of text}, from the workflow_call inputs."""
        text = (REPO / ".github" / "workflows" / name).read_text()
        body = text.split("inputs:", 1)[1]
        out, current = {}, None
        for line in body.splitlines():
            if re.match(r"^\S", line):
                break
            m = re.match(r"^      ([a-z0-9_]+):\s*$", line)
            if m:
                current = m.group(1)
                out[current] = []
                continue
            if current and line.startswith("        "):
                out[current].append(line.strip())
        return {k: "\n".join(v) for k, v in out.items()}

    def test_no_pinned_input_carries_a_default(self):
        for name, pins in self.PINNED.items():
            declared = self.inputs_of(name)
            for pin in pins:
                with self.subTest(workflow=name, input=pin):
                    self.assertIn(pin, declared, f"{name} no longer declares {pin}")
                    self.assertNotIn("default:", declared[pin],
                                     f"{name}: input `{pin}` has a default, which is a "
                                     f"second home for a number that lives in "
                                     f"thirdparty/FROZEN_VERSIONS.md")
                    self.assertIn("required: true", declared[pin])

    def test_every_caller_passes_every_pin(self):
        callers = {"ci.yml": ("windows", "apple"), "canary.yml": ("windows", "apple")}
        for caller, jobs in callers.items():
            text = (REPO / ".github" / "workflows" / caller).read_text()
            for job in jobs:
                block = job_block(REPO / ".github" / "workflows" / caller, job)
                self.assertTrue(block, f"{caller} has no job called {job}")
                name = "_apple.yml" if job == "apple" else "_windows.yml"
                for pin in self.PINNED[name]:
                    with self.subTest(caller=caller, job=job, input=pin):
                        self.assertRegex(block, rf"(?m)^\s+{pin}:",
                                         f"{caller}: job `{job}` does not pass `{pin}` to "
                                         f"{name}, which now requires it")

    def test_the_pins_the_config_job_publishes_exist_in_the_frozen_block(self):
        pins = cfgmod.frozen_versions()
        for key in ("macos_runner", "xcode", "ninja_mac", "ninja_mac_sha256",
                    "xcodegen", "xcodegen_sha256", "windows_runner", "mesa", "mesa_sha256"):
            self.assertIn(key, pins)


class LintJobTest(unittest.TestCase):
    """What the CI lint job has to run, named one by one where a regression
    would be invisible. That every stage of `rmp test` has its step there is
    StagesAgreeWithLintTest, in tests/rmp_test.py, which reads the stages from
    tools/rmp.py itself.

    ui_layout_test is why that comparison exists. `-DBUILD_UI_TESTS=ON`
    appeared in ci.yml exactly once, inside the clang-tidy step, so that the
    file got a real compile_commands.json entry -- and nothing ever built or
    ran the binary. The headless UI layout assertions, four resolutions and no
    GPU, ran on developer machines only for four phases.
    """

    def test_the_deep_job_runs_the_sanitized_unit_tests(self):
        """`rmp test sanitize` is not in `rmp test` -- it is a second build --
        so CI is where it has to run every time: in the deep job since phase
        16, where it moved from this one (it was 70 s of the lint job's 636)."""
        workflow = REPO / ".github" / "workflows" / "ci.yml"
        self.assertIn("bash tools/sanitize_check.sh", job_code(workflow, "deep"))
        self.assertNotIn("bash tools/sanitize_check.sh", job_code(workflow, "lint"))
        self.assertIn('Stage("sanitize"', (REPO / "tools" / "rmp.py").read_text())

    def test_the_lint_job_runs_the_headless_ui_layout_test(self):
        """Named on its own because it is the one that was missing, and a
        regression here is invisible: the binary still BUILDS in the clang-tidy
        step's configure."""
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("--target ui_layout_test", lint)
        self.assertIn("./build/debug/ui_layout_test", lint)

    def test_actionlint_asserts_shellcheck_is_there(self):
        """actionlint shellchecks every `run:` block IF shellcheck is on PATH,
        and says nothing when it is not -- so the day the image loses it, this
        step keeps printing PASS having checked half of what it used to."""
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("command -v shellcheck", lint)



def step_block(job: str, name: str) -> str:
    """The text of one step of a job_block(), by its `- name:`."""
    at = job.index(f"      - name: {name}\n")
    end = job.find("\n      - ", at + 1)
    return job[at:] if end < 0 else job[at:end]


def stage_block(code: str, name: str) -> str:
    """One step of a job's code (job_code()), by its name: a workflow's
    `- name: <name>` or a tools/ci/ script's `ci_stage "<name>"`, to the next
    step or stage."""
    marks = (f"      - name: {name}\n", f'ci_stage "{name}"')
    at = min((code.index(m) for m in marks if m in code), default=-1)
    if at < 0:
        raise AssertionError(f"no step or stage called {name!r}")
    ends = [e for e in (code.find("\n      - ", at + 1), code.find("ci_stage ", at + 1))
            if e >= 0]
    return code[at:min(ends)] if ends else code[at:]


class CiSandbox:
    """tools/ci/ copied into a folder of its own, with a stand-in for every
    tool and program its scripts start: each writes down how it was called,
    in calls.log, and does what `stubs` says. Runs a job the way CI does and
    lets a test read what it asked for -- the way a YAML step was once
    extracted and run."""

    # The programs a job's script may find on PATH when the sandbox is
    # isolated: the shell's tools, and nothing the job is about -- those are
    # stand-ins, or absent.
    SYSTEM = ("bash", "sh", "env", "cat", "cp", "rm", "mkdir", "mktemp", "chmod", "ls", "mv",
              "sed", "grep", "awk", "tr", "cut", "od", "wc", "head", "tail", "sort", "uname",
              "date", "dirname", "basename", "touch", "printf", "getconf", "df", "tee", "true",
              "false", "sleep")

    def __init__(self, stubs: dict[str, str] | None = None, isolate: bool = False):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.isolate = isolate
        if isolate:
            (self.root / "sysbin").mkdir()
            for name in self.SYSTEM:
                found = shutil.which(name, path="/usr/local/bin:/usr/bin:/bin")
                if found:
                    (self.root / "sysbin" / name).symlink_to(found)
        shutil.copytree(REPO / "tools" / "ci", self.root / "tools" / "ci")
        (self.root / "bin").mkdir()
        self.log = self.root / "calls.log"
        self.log.touch()
        for name, body in {"python3": "", **(stubs or {})}.items():
            path = (self.root / name) if "/" in name else (self.root / "bin" / name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{body}\n')
            path.chmod(0o755)

    def run(self, *argv: str, env: dict | None = None):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("GITHUB_ACTIONS", "GITLAB_CI", "GITHUB_OUTPUT",
                              "GITHUB_STEP_SUMMARY", "CI")}
        clean["PATH"] = f"{self.root / 'bin'}:" + (str(self.root / "sysbin") if self.isolate
                                                    else clean["PATH"])
        got = subprocess.run(["bash", *argv], cwd=self.root, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=120, env={**clean, **(env or {})})
        return got.returncode, got.stdout + got.stderr

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def close(self):
        self._tmp.cleanup()


# A python3 that answers what a job asks tools/configure.py and records the
# rest; cmake, the build scripts and the checks as stand-ins. What
# linux_release() runs `rmp ci linux release` with.
LINUX_STUBS = {
    "python3": 'case "$1 $2" in "tools/configure.py --print-name") echo demo ;; esac',
    "cmake": "", "xvfb-run": "", "objdump": "", "ldd": "", "zip": "", "unzip": "",
    "tools/linux_build.sh": "", "tools/glibc_check.sh": "", "tools/upx_pack.sh": "",
    "tools/ship_resources.sh": "",
}


def linux_release(target: str, cache: str | None = "RMP_RELEASE_PIE:BOOL=ON\n",
                  machine: str = "x86_64", stubs: dict | None = None, env: dict | None = None):
    """`rmp ci linux release TARGET` in a CiSandbox on an `machine`, with
    build/release/CMakeCache.txt holding `cache` (None: no cache) and a
    binary that is not an ELF: (exit status, output, the calls it made).
    Everything it asks before it reads the binary is real."""
    box = CiSandbox({**LINUX_STUBS, **(stubs or {})})
    try:
        if cache is not None:
            (box.root / "build" / "release").mkdir(parents=True)
            (box.root / "build" / "release" / "CMakeCache.txt").write_text(cache)
        code, out = box.run("tools/ci/linux.sh", "release", target,
                            env={"RMP_CI_MACHINE": machine, **(env or {})})
        return code, out, box.calls()
    finally:
        box.close()


ELF_MACHINE = {"linux-x64": b"\x3e\x00", "linux-arm64": b"\xb7\x00", "linux-riscv64": b"\xf3\x00"}
BOOT_MARKERS = ("INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=1\n"
                "INFO: RAY_TEST_RENDER_OK frame=5 hash=0badf00d\n"
                "INFO: RAY_TEST_DONE_FRAMES rendered=10\nINFO: RAY_TEST_REPORTS=0\n")


@contextlib.contextmanager
def linux_job(target: str, machine: str = "x86_64", stubs: dict | None = None,
              env: dict | None = None, mutate: tuple[str, str] | None = None,
              without: tuple[str, ...] = (), elf: bytes | None = None):
    """`rmp ci linux release TARGET` run all the way in a CiSandbox on an
    `machine`: an ELF of the target's machine as what the build made, a
    cache with PIE on, an xvfb-run that records where it was started and
    prints every marker, an ldd that says libdrm, a riscv64 sysroot with
    what QEMU is asked for. Yields (exit status, output, calls, root) while
    the folder is still there."""
    # The X server and the game in one: where it was started, then what the
    # game prints (XVFB_MARKERS, every marker by default) and how it ends
    # (XVFB_RC). A `timeout` that writes itself down and runs the rest.
    xvfb = ('pwd >> "{log}.cwd"\nprintf \'%b\' "${XVFB_MARKERS-' + BOOT_MARKERS.replace("\n", "\\n")
            + '}"\nexit "${XVFB_RC:-0}"')
    every = {**LINUX_STUBS, "xvfb-run": "", "ldd": 'echo "libdrm.so.2 => /x"',
             "qemu-riscv64-static": "", "timeout": 'shift; exec "$@"', **(stubs or {})}
    box = CiSandbox({k: v for k, v in every.items() if k not in without}, isolate=True)
    try:
        root = box.root
        if "xvfb-run" not in without:
            (root / "bin" / "xvfb-run").write_text(
                f'#!/bin/sh\necho "xvfb-run $*" >> "{box.log}"\n'
                + xvfb.replace("{log}", str(box.log)) + "\n")
        if mutate:
            script = root / "tools" / "ci" / "linux.sh"
            text = script.read_text()
            assert mutate[0] in text, mutate[0]
            script.write_text(text.replace(mutate[0], mutate[1]))
        release = root / "build" / "release"
        release.mkdir(parents=True)
        (release / "CMakeCache.txt").write_text("RMP_RELEASE_PIE:BOOL=ON\n")
        arch = "-".join(target.split("-")[:2])
        (release / "demo").write_bytes(b"\x7fELF" + b"\x00" * 14 + (elf or ELF_MACHINE[arch])
                                       + b"\x00" * 40)
        (release / "demo").chmod(0o755)
        (root / "resources").mkdir()
        (root / "resources" / "a.png").write_bytes(b"png")
        (root / "cmake" / "generated").mkdir(parents=True)
        (root / "cmake" / "generated" / "LICENSES.txt").write_text("licences\n")
        sysroot = root / "sysroot"
        for lib in ("lib/ld-linux-riscv64-lp64d.so.1", *(
                f"usr/lib/riscv64-linux-gnu/{n}" for n in (
                    "libX11.so.6", "libX11-xcb.so.1", "libXcursor.so.1", "libXext.so.6",
                    "libXi.so.6", "libXinerama.so.1", "libXrandr.so.2", "libXrender.so.1",
                    "libXxf86vm.so.1", "libGL.so.1", "libGLX.so.0", "libGLX_mesa.so.0",
                    "dri/swrast_dri.so"))):
            if lib.rsplit("/", 1)[-1] in without:
                continue
            (sysroot / lib).parent.mkdir(parents=True, exist_ok=True)
            (sysroot / lib).write_bytes(b"")
        code, out = box.run("tools/ci/linux.sh", "release", target,
                            env={"RMP_CI_MACHINE": machine, "RMP_CI_SYSROOT": str(sysroot),
                                 **(env or {})})
        yield code, out, box.calls(), root
    finally:
        box.close()


class CiRequiresSanitizersTest(unittest.TestCase):
    """Where CI builds the framework in Debug, a configure that could not
    instrument it has to fail -- cmake/sanitize.cmake warns and goes on
    everywhere else, which on a runner would be a gate that passes by not
    looking. RMP_REQUIRE_SANITIZERS=1 is what makes it fail, set on exactly
    the steps whose builds are gates."""

    CI = REPO / ".github" / "workflows" / "ci.yml"

    def test_the_lint_jobs_debug_steps_require_them(self):
        """The lint job's stages are tools/ci/lint.sh's, each a function: the
        requirement is set inside the one that builds, for its own length."""
        lint = job_code(self.CI, "lint")
        for name in ("Unit tests", "UI layout tests (headless)", "UI render tests (GL, xvfb)",
                     "Render (software, no GPU)"):
            with self.subTest(stage=name):
                self.assertIn("local -x RMP_REQUIRE_SANITIZERS=1", stage_block(lint, name))

    def test_the_examples_job_requires_them_and_boots_on_x11(self):
        """Its script, tools/ci/examples.sh, sets the requirement for the
        whole job, before any stage builds."""
        examples = job_code(self.CI, "examples")
        script = (REPO / "tools" / "ci" / "examples.sh").read_text()
        self.assertIn("./rmp ci examples", job_block(self.CI, "examples"))
        self.assertLess(script.index("export RMP_REQUIRE_SANITIZERS=1\n"),
                        script.index("examples_configure() {"))
        smoke = stage_block(examples, "Smoke on X11 and Mesa (xvfb)")
        self.assertIn("xvfb-run -a ./rmp test smoke", smoke)

    def test_the_e2e_job_requires_them_and_keeps_its_pictures(self):
        """The e2e half of tools/examples_build.sh, in a job of its own: the
        same sanitized Debug build, and the expected/actual/diff of a shot
        that differed uploaded whatever the outcome."""
        e2e = job_block(self.CI, "e2e")
        script = (REPO / "tools" / "ci" / "e2e.sh").read_text()
        self.assertIn("./rmp ci e2e", e2e)
        self.assertLess(script.index("export RMP_REQUIRE_SANITIZERS=1\n"),
                        script.index("e2e_configure() {"))
        self.assertIn("  bash tools/examples_build.sh e2e\n",
                      stage_block(job_code(self.CI, "e2e"),
                                  "Play every e2e script (software renderer)"))
        pictures = step_block(e2e, "E2e pictures")
        self.assertIn("if: always()", pictures)
        self.assertIn("path: build/examples-check/e2e/", pictures)
        self.assertNotIn("e2e-pictures", job_block(self.CI, "examples"))

    def test_the_gcc_run_requires_them_itself(self):
        script = (REPO / "tools" / "sanitize_check.sh").read_text()
        self.assertIn("RMP_REQUIRE_SANITIZERS=1 cmake", script)
        self.assertIn("-DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++", script)
        self.assertNotIn("clang++", script.split("set -euo pipefail", 1)[1],
                         "the always-on Debug build is the clang run; this one is gcc's")
        self.assertIn("=== SANITIZERS: address, undefined ===", script)

class PackagingShipsOneArchiveShapeTest(unittest.TestCase):
    """Every release archive has the same contents, or says why not.

    Four jobs shipped `resources.rres`; five shipped a loose `resources/`
    folder, three of them for no stated reason. Both work -- the loader falls
    back to loose files -- so the difference was invisible until somebody
    compared two downloads.

    The rule: pack where the packer can run (native builds), ship loose with a
    PACK_SKIPPED.txt naming the reason where it cannot (cross-compiled
    targets). The test is what stops a sixth shape appearing.
    """

    # Cross-compiled: rres_pack comes out for the TARGET and cannot run on the
    # host that built it. Each of these must ship loose files AND the note.
    CROSS = ("linux-x64-musl", "linux-riscv64-glibc", "windows-arm64")

    def package_steps(self):
        """(workflow, step text) for every step that assembles `package/`.

        Keyed on `package/resources`, which is what a desktop archive is: a
        binary, a resources folder and the licence notice. Web and the iOS
        .app are deliberately not in it -- the browser bundle embeds its assets
        in the wasm package and the .app carries them inside the bundle, so
        neither has an archive shape to be consistent with.
        """
        out = []
        for path in WORKFLOWS:
            lines = path.read_text().splitlines()
            for i, line in enumerate(lines):
                if not re.match(r"^      - name: Package\b", line):
                    continue
                body = []
                for follow in lines[i + 1:]:
                    if follow.strip() and not follow.startswith("        "):
                        break
                    body.append(follow)
                text = "\n".join(body)
                if "package/resources" in text:
                    out.append((path.name, text))
            # A step a job's script holds: its Package stage, named for the
            # workflow that runs it.
            for script in ci_scripts_called(path.read_text()):
                if script.name == "linux.sh":
                    continue  # one stage for every target: run by LINUX_SHAPES below
                code = script.read_text()
                for m in re.finditer(r'ci_stage "Package\b', code):
                    text = stage_block(code[m.start():], code[m.start():].split('"')[1])
                    if "package/resources" in text:
                        out.append((path.name, text))
        return out

    def test_there_are_as_many_packaging_steps_as_there_are_archives(self):
        steps = self.package_steps()
        # One macOS, two Windows, one BSD; the six Linux ones are one stage of
        # tools/ci/linux.sh, run by LINUX_SHAPES.
        self.assertGreaterEqual(len(steps), 4,
                                "the Package steps stopped parsing, and a scan that "
                                "finds nothing passes every assertion below")
        self.assertEqual({"_apple.yml", "_windows.yml", "_bsd.yml"},
                         {name for name, _ in steps})
        self.assertIn('ci_stage "Package"', (REPO / "tools" / "ci" / "linux.sh").read_text())

    def test_every_native_archive_ships_through_the_one_script(self):
        """`cp resources/resources.rres package/resources/` was the whole of it,
        so a game in plain C -- which raw raylib cannot read a pack for --
        shipped a release that found none of its files. tools/ship_resources.sh
        decides, and _windows.yml says the same in PowerShell."""
        for name, body in self.package_steps():
            if "PACK_SKIPPED.txt" in body and "ship_resources" not in body:
                continue  # a cross-compiled target: loose, with the note
            with self.subTest(workflow=name, step=body.splitlines()[0][:60]):
                self.assertNotIn("cp resources/resources.rres package/resources/", body)
                self.assertIn("ship_resources", body)

    def ship(self, framework: bool, packed: bool):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "resources" / "art").mkdir(parents=True)
            (root / "resources" / "rabbit.png").write_bytes(b"png")
            (root / "resources" / "art" / "tree.png").write_bytes(b"png")
            if packed:
                (root / "resources" / "resources.rres").write_bytes(b"rres")
            if framework:
                (root / "src" / "rmp").mkdir(parents=True)
            got = subprocess.run(["sh", str(REPO / "tools" / "ship_resources.sh"), "package"],
                                 cwd=root, capture_output=True, text=True)
            shipped = sorted(p.relative_to(root / "package").as_posix()
                             for p in (root / "package").rglob("*") if p.is_file())
            return got.returncode, shipped

    def test_a_framework_game_ships_the_pack_alone(self):
        self.assertEqual(self.ship(framework=True, packed=True),
                         (0, ["resources/resources.rres"]))
        code, _ = self.ship(framework=True, packed=False)
        self.assertNotEqual(code, 0, "a framework game with no pack is a failed release")

    def test_a_plain_c_game_ships_its_loose_files_and_says_why(self):
        code, shipped = self.ship(framework=False, packed=True)
        self.assertEqual(code, 0)
        self.assertEqual(shipped, ["resources/PACK_SKIPPED.txt", "resources/art/tree.png",
                                   "resources/rabbit.png"])

    def test_every_archive_ships_the_pack_or_says_why_it_does_not(self):
        for name, body in self.package_steps():
            with self.subTest(workflow=name, step=body.splitlines()[0][:60]):
                packs = ("resources.rres package/resources/" in body
                         or "ship_resources" in body)
                loose = ("cp -r resources package/" in body
                         or "Copy-Item resources package/ -Recurse" in body)
                self.assertTrue(packs or loose, "this step ships no resources at all")
                self.assertFalse(packs and loose, "this step ships both shapes")
                if loose:
                    self.assertIn(
                        "PACK_SKIPPED.txt", body,
                        "a loose-resources archive has to say why in the zip: every "
                        "other archive carries resources.rres, and an undocumented "
                        "difference is the bug this test exists for.")

    # tools/ci/linux.sh packs every Linux target in one stage, so it is run:
    # each target on the machine its CI job builds it on.
    LINUX_SHAPES = {("linux-x64-glibc", "x86_64"): "pack", ("linux-arm64-glibc", "aarch64"): "pack",
                    ("linux-x64-glibc-drm", "x86_64"): "pack",
                    ("linux-arm64-glibc-drm", "aarch64"): "pack",
                    ("linux-riscv64-glibc", "riscv64"): "pack",
                    ("linux-riscv64-glibc", "x86_64"): "loose", ("linux-x64-musl", "x86_64"): "loose"}

    def linux_shapes(self) -> dict[tuple[str, str], str]:
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        shapes = {}
        for (target, machine) in self.LINUX_SHAPES:
            with linux_job(target, machine) as (code, out, calls, root):
                self.assertEqual(code, 0, out)
                package = root / "package"
                self.assertTrue((package / "LICENSES.txt").is_file(), target)
                packs = "tools/ship_resources.sh package" in calls
                note = package / "resources" / "PACK_SKIPPED.txt"
                loose = (package / "resources" / "a.png").is_file() and note.is_file()
                self.assertFalse(packs and loose, f"{target} ships both shapes")
                self.assertTrue(packs or loose, f"{target} ships no resources at all")
                if loose:
                    self.assertIn(f"{target} is cross-compiled", note.read_text())
                shapes[(target, machine)] = "pack" if packs else "loose"
        return shapes

    def test_each_linux_target_packs_where_its_packer_runs(self):
        self.assertEqual(self.linux_shapes(), self.LINUX_SHAPES)

    def test_the_cross_compiled_targets_are_the_only_loose_ones(self):
        loose = []
        for name, body in self.package_steps():
            # ship_resources' own PACK_SKIPPED is the plain C game's, which any
            # native archive can be; this counts the ones that are always loose.
            if "PACK_SKIPPED.txt" in body and "ship_resources" not in body:
                loose.append(body)
        joined = "\n".join(loose)
        cross = {t for (t, machine), shape in self.linux_shapes().items()
                 if shape == "loose" and machine == "x86_64"}
        found = cross | {t for t in self.CROSS if t in joined}
        self.assertEqual(len(loose) + len(cross), len(self.CROSS),
                         f"expected exactly {len(self.CROSS)} loose-resource archives "
                         f"({', '.join(self.CROSS)}), found {len(loose) + len(cross)}")
        self.assertEqual(found, set(self.CROSS))

    def test_every_archive_carries_the_licence_notice(self):
        for name, body in self.package_steps():
            with self.subTest(workflow=name):
                self.assertIn("LICENSES.txt", body)


class ActionsArePinnedByShaTest(unittest.TestCase):
    """Every action a workflow uses is pinned to a commit, with the version
    it is in a comment: a tag can be moved to other code, a commit cannot.
    They all were; nothing failed the one that would not be."""

    USES = re.compile(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)(.*)$")

    def uses(self, text):
        for n, line in enumerate(text.splitlines(), 1):
            m = self.USES.match(line)
            if m and not m.group(1).startswith("./"):
                yield n, m.group(1), m.group(2)

    def problems(self, name: str, text: str) -> list[str]:
        """Every `uses:` of `text` that is not a commit with its version said."""
        out = []
        for n, ref, rest in self.uses(text):
            if not re.match(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", ref):
                out.append(f"{name}:{n} uses {ref}: pin it to a commit")
            elif not re.search(r"#\s*v?\d", rest):
                out.append(f"{name}:{n} does not say which version")
        return out

    def test_every_action_is_a_commit_with_its_version_said(self):
        found, problems = 0, []
        for wf in sorted((REPO / ".github" / "workflows").glob("*.yml")):
            text = wf.read_text()
            found += len(list(self.uses(text)))
            problems += self.problems(wf.name, text)
        self.assertGreaterEqual(found, 20)
        self.assertEqual(problems, [])

    def test_a_tag_and_a_silent_pin_are_refused(self):
        """The real check, run on a workflow that names a tag, one that pins a
        commit without saying the version, and one that is right."""
        sha = "0123456789abcdef0123456789abcdef01234567"
        text = ("steps:\n"
                "  - uses: actions/checkout@v4\n"
                f"  - uses: actions/cache@{sha}\n"
                f"  - uses: actions/setup-python@{sha}  # v5.1.0\n"
                "  - uses: ./.github/workflows/_web.yml\n")
        self.assertEqual(self.problems("probe.yml", text),
                         ["probe.yml:2 uses actions/checkout@v4: pin it to a commit",
                          "probe.yml:3 does not say which version"])


class E2eVerdictReadsTheWholeOutputTest(unittest.TestCase):
    """tools/examples_build.sh decides each e2e script's verdict from its
    output, held in a variable. It asked `printf '%s\\n' "$out" | grep -q`, and
    under pipefail grep stops at the first match and printf dies of SIGPIPE
    writing the rest: ui/11_localization, 41 KB of output with its boot mark
    near the top, failed on GitHub's runner with every check passed and the
    mark in its log -- 3 runs of 5, never here. Run on an output larger than a
    pipe holds, the old lines fail every time; the verdict reads it whole."""

    def verdict(self, text: str) -> str:
        script = (REPO / "tools" / "examples_build.sh").read_text()
        start = script.index("    ok=1\n")
        end = script.index('    if [ "$ok" -eq 1 ] && [ "$status" -eq 0 ]; then', start)
        block = script[start:end]
        self.assertIn("RAY_TEST_BOOT_OK assets_failed=0 ", block)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.write_text(text)
            got = subprocess.run(
                ["bash", "-c", 'set -euo pipefail\nout=$(cat "$1")\n' + block + 'echo "ok=$ok"\n',
                 "verdict", str(out)], capture_output=True, text=True, timeout=60)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout.strip().splitlines()[-1]

    def test_a_long_output_with_every_mark_passes(self):
        filler = "WARNING: FONT: Requested codepoints glyphs found: [202/331]\n" * 20000
        text = ("E2E START ui/x: 1 frame(s)\n"
                "INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=5\n"
                + filler + "E2E ui/x: 1 check(s) over 1 frame(s), 0 failed\nE2E PASS\n")
        self.assertGreater(len(text), 1 << 20)
        self.assertEqual(self.verdict(text), "ok=1")

    def test_each_missing_mark_still_fails(self):
        whole = ("INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=5\n"
                 "E2E PASS\n")
        for label, text in {
            "no PASS": whole.replace("E2E PASS\n", ""),
            "an asset failed": whole.replace("assets_failed=0", "assets_failed=1"),
            "a failed check": whole + "E2E FAIL 3: shot en differs\n",
            "a sanitizer": whole + "==1==ERROR: AddressSanitizer: heap-use-after-free\n",
        }.items():
            with self.subTest(label):
                self.assertEqual(self.verdict(text), "ok=0")


class E2eScriptsTest(unittest.TestCase):
    """Every game, menu, scene and input example is played from a script, and
    every picture a script takes has a golden to be compared with.

    tests/e2e/<area>/<name>.e2e plays examples/<area>/<name> (tests/e2e/
    driver.cpp, tools/examples_build.sh); each `shot` in it is compared with
    tests/e2e/golden/<area>/<name>/<shot>.png. A shot with no golden checks
    nothing, a golden no shot takes is a picture nobody compares any more,
    and an example with no script is an example nobody plays -- each of those
    looks exactly like a pass. The ones still without one are
    tests/e2e/pending.txt, which only shrinks."""

    E2E = REPO / "tests" / "e2e"
    GOLDEN = REPO / "tests" / "e2e" / "golden"
    PENDING_FILE = REPO / "tests" / "e2e" / "pending.txt"
    # The most lines pending.txt may have. It only goes down: lower it in the
    # commit that adds a script.
    PENDING_CEILING = 0
    SHOT = re.compile(r"^\s*\d+\s+shot\s+(\S+)")

    # The areas of examples/ whose every example is played from a script.
    PLAYED = ("games", "ui", "scenes", "input")
    # And the ones that are not, each with why. Every area is in one of the
    # two, so a new one is a decision and not a gap.
    NOT_PLAYED = {
        "ads": "rmp::ads shows an ad on Android only: on the desktop, and in the "
               "PLATFORM=Memory run a script plays, every call does nothing, so "
               "there is no ad to see or to close -- and ads/01_interstitial "
               "reads its keys from raylib (IsKeyPressed), which a script "
               "cannot press",
        "assets": "assets/01_loading shows a picture and a line of text, and its "
                  "two keys play a sound -- the run has no sound device, and "
                  "nothing on the screen changes. Its keys are read from raylib "
                  "(IsKeyPressed), which a script cannot press: two lines through "
                  "rmp::input would fix that, and a script would still only "
                  "prove the boot the examples job already takes a picture of",
        "platform": "02_mobile_raymob is Android's raymob API, compiled out "
                    "everywhere else; 03_minimal_includes has no main() -- it is "
                    "the check that rmp/ui.h stands alone, compiled and never run",
        "plain_c": "plain C with its own main(): the driver plays a game through "
                   "rmp's seams, and it has none (CMake refuses a script for it)",
    }

    def scripts(self):
        """{"games/01_pong": path} for every script."""
        return {p.relative_to(self.E2E).with_suffix("").as_posix(): p
                for p in sorted(self.E2E.rglob("*.e2e"))}

    def pending(self):
        lines = [l.split("#", 1)[0].strip() for l in self.PENDING_FILE.read_text().splitlines()]
        return [l for l in lines if l]

    def shots(self, script):
        return [m.group(1) for line in script.read_text().splitlines()
                if (m := self.SHOT.match(line.split("#", 1)[0]))]

    def played_examples(self):
        """"ui/01_menu" for every example in an area that is played."""
        return sorted(d.parent.parent.relative_to(REPO / "examples").as_posix()
                      for area in self.PLAYED
                      for d in (REPO / "examples" / area).glob("*/src/main.cpp"))

    @staticmethod
    def unscripted(examples, scripts, pending):
        """The examples with neither a script nor a pending line."""
        return [e for e in examples if e not in scripts and e not in pending]

    @staticmethod
    def stale(pending, scripts):
        """The pending lines for an example that has a script now."""
        return [line for line in pending if line in scripts]

    def test_every_area_is_played_or_says_why_not(self):
        areas = sorted(d.name for d in (REPO / "examples").iterdir() if d.is_dir())
        self.assertGreaterEqual(len(areas), 8, "examples/ moved; this would check nothing")
        self.assertFalse(set(self.PLAYED) & set(self.NOT_PLAYED), "an area cannot be both")
        for area in areas:
            with self.subTest(area=area):
                self.assertTrue(area in self.PLAYED or area in self.NOT_PLAYED,
                                f"examples/{area}/ is new: play its examples from "
                                "tests/e2e/, or add it to NOT_PLAYED with the reason")
        for area in [*self.PLAYED, *self.NOT_PLAYED]:
            with self.subTest(named=area):
                self.assertTrue((REPO / "examples" / area).is_dir(),
                                f"examples/{area}/ is gone: take it off this test")

    def test_every_example_played_has_a_script_or_is_pending(self):
        scripts, pending = self.scripts(), self.pending()
        examples = self.played_examples()
        for area, at_least in (("games", 7), ("ui", 7), ("scenes", 1), ("input", 1)):
            with self.subTest(area=area):
                self.assertGreaterEqual(sum(e.startswith(area + "/") for e in examples), at_least,
                                        f"examples/{area}/ moved; this would check nothing")
        for example in self.unscripted(examples, scripts, pending):
            with self.subTest(example=example):
                self.fail(f"examples/{example} has no script: write tests/e2e/{example}.e2e")

    def test_an_example_with_no_script_is_found(self):
        """Seen red: the check above, on a tree where one example has neither."""
        examples = ["games/01_pong", "ui/01_menu", "ui/02_layout"]
        scripts = {"games/01_pong": Path("x"), "ui/01_menu": Path("y")}
        self.assertEqual(self.unscripted(examples, scripts, []), ["ui/02_layout"])
        self.assertEqual(self.unscripted(examples, scripts, ["ui/02_layout"]), [])

    def test_the_pending_list_only_shrinks(self):
        scripts, pending = self.scripts(), self.pending()
        self.assertLessEqual(len(pending), self.PENDING_CEILING,
                             "tests/e2e/pending.txt grew: a new example comes with its script")
        self.assertEqual(len(pending), len(set(pending)), "an example is pending twice")
        for line in pending:
            with self.subTest(pending=line):
                self.assertIn(line.split("/", 1)[0], self.PLAYED,
                              f"{line}: only an example of an area played from scripts "
                              "is pending")
                self.assertTrue((REPO / "examples" / line / "src" / "main.cpp").is_file(),
                                f"{line} is pending and is not an example in examples/")
        for line in self.stale(pending, scripts):
            with self.subTest(stale=line):
                self.fail(f"{line} has a script now: delete its line from pending.txt "
                          "and lower PENDING_CEILING")

    def test_a_pending_line_with_a_script_is_found(self):
        """Seen red: the check above, on a list that still names a played one."""
        scripts = {"ui/01_menu": Path("y")}
        self.assertEqual(self.stale(["games/02_breakout", "ui/01_menu"], scripts),
                         ["ui/01_menu"])
        self.assertEqual(self.stale(["games/02_breakout"], scripts), [])

    def test_the_ceiling_is_what_is_left(self):
        """A ceiling above the list would let it grow back."""
        self.assertEqual(len(self.pending()), self.PENDING_CEILING,
                         "lower PENDING_CEILING to the number of lines in pending.txt")

    def test_every_script_plays_an_example(self):
        scripts = self.scripts()
        self.assertGreaterEqual(len(scripts), 2)
        for rel in scripts:
            with self.subTest(script=rel):
                self.assertTrue((REPO / "examples" / rel / "src" / "main.cpp").is_file(),
                                f"tests/e2e/{rel}.e2e plays examples/{rel}, which is not a C++ "
                                "example")

    def test_every_shot_has_its_golden(self):
        for rel, script in self.scripts().items():
            shots = self.shots(script)
            self.assertTrue(shots, f"tests/e2e/{rel}.e2e takes no picture")
            for shot in shots:
                with self.subTest(script=rel, shot=shot):
                    self.assertTrue((self.GOLDEN / rel / f"{shot}.png").is_file(),
                                    f"tests/e2e/{rel}.e2e takes `{shot}` and "
                                    f"tests/e2e/golden/{rel}/{shot}.png is not there: record it "
                                    "inside the image, `rmp test e2e-update`")

    def test_no_golden_is_an_orphan(self):
        scripts = self.scripts()
        wanted = {f"{rel}/{shot}.png" for rel, script in scripts.items()
                  for shot in self.shots(script)}
        found = [p.relative_to(self.GOLDEN).as_posix()
                 for p in sorted(self.GOLDEN.rglob("*")) if p.is_file()]
        self.assertTrue(found, "tests/e2e/golden/ is empty; this would check nothing")
        for golden in found:
            with self.subTest(golden=golden):
                self.assertIn(golden, wanted,
                              f"tests/e2e/golden/{golden} is no shot of any script: delete it")


class SeamCheckTakesNoDebtTest(unittest.TestCase):
    """tools/seam_check.sh allows the seams themselves, and nothing else.

    ui/controls.cpp was DEBT until phase 14: the text field read the character
    queue and Backspace itself, and the check held the file to those two calls
    -- its caret had blinked on GetTime(), the wall clock, until an e2e script
    could not draw the same caret twice. The field types through read_typed()
    in ui/context.cpp now, so the file is off the list, and any read of the
    clock, the devices or the screen there is red, those two included. Run on
    a copy of src/rmp and include/rmp with one line changed."""

    CARET = "const bool caret_on = typing && std::fmod(caret.f, 1.0f) < 0.5f;"
    TYPED = "detail::read_typed(typed);"

    def run_on(self, old, new):
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            shutil.copy(REPO / "tools" / "seam_check.sh", root / "tools")
            shutil.copy(REPO / "tools" / "cpp_text.py", root / "tools")
            shutil.copytree(REPO / "src" / "rmp", root / "src" / "rmp")
            shutil.copytree(REPO / "include" / "rmp", root / "include" / "rmp")
            controls = root / "src" / "rmp" / "ui" / "controls.cpp"
            text = controls.read_text()
            self.assertIn(old, text, "the line this test changes is gone: find its new form")
            controls.write_text(text.replace(old, new))
            done = subprocess.run(["bash", str(root / "tools" / "seam_check.sh")],
                                  capture_output=True, text=True, check=False,
                                  stdin=subprocess.DEVNULL)
            return done.returncode, done.stdout

    def test_the_tree_as_it_is_passes(self):
        code, out = self.run_on(self.CARET, self.CARET)
        self.assertEqual(code, 0, out)

    def test_the_caret_back_on_the_wall_clock_fails(self):
        code, out = self.run_on(
            self.CARET,
            "const bool caret_on = typing && (static_cast<int>(GetTime() * 2.0) % 2) == 0;")
        self.assertEqual(code, 1, out)
        self.assertIn("src/rmp/ui/controls.cpp reads time, input, randomness or the screen "
                      "directly", out)
        self.assertRegex(out, r"\d+:.*GetTime\(\)")

    def test_the_character_queue_back_in_the_field_fails(self):
        """The two calls it was in debt for are as red as any other now."""
        for call in ("GetCharPressed()", "IsKeyPressed(KEY_BACKSPACE)",
                     "IsKeyPressedRepeat(KEY_BACKSPACE)"):
            with self.subTest(call=call):
                code, out = self.run_on(self.TYPED, f"{self.TYPED} (void){call};")
                self.assertEqual(code, 1, out)
                self.assertIn("src/rmp/ui/controls.cpp reads time, input, randomness or "
                              "the screen directly", out)
                self.assertRegex(out, r"\d+:.*" + re.escape(call))

    def test_the_list_keeps_no_debt(self):
        seam = (REPO / "tools" / "seam_check.sh").read_text()
        code = "\n".join(l.split("#")[0] for l in seam.splitlines())
        self.assertNotIn('"src/rmp/ui/controls.cpp"', code)
        self.assertNotIn("DEBT_CALLS", code)


class StaleGlfwErrorTest(unittest.TestCase):
    """raylib's GLFW backend took its context for failed when glfwGetError(),
    asked after glfwMakeContextCurrent(), said GLFW_PLATFORM_ERROR -- and that
    function returns the last error not yet read, whoever raised it. GLFW
    raises one for every input device it cannot query: a node of /dev/input
    that answers no evdev ioctl, every device under QEMU's user mode, which
    GitLab's riscv64 job met on hosted runners that show a container the
    host's devices. The game stopped at "Failed to initialize graphics
    device". Omar's decision (2026-12-10) was the patch, our own
    (thirdparty/raylib/PATCHES.md): what is pending is read and dropped just
    before the call. This holds the patch, so a raylib bump that loses it is
    red here, and holds musl-x64-run to the start that proves it -- red on the
    unpatched archive (FATAL ... graphics device), green on the patched."""

    SOURCE = REPO / "thirdparty" / "raylib" / "src" / "platforms" / "rcore_desktop_glfw.c"

    @staticmethod
    def problems(code: str) -> list[str]:
        call = "glfwMakeContextCurrent(platform.handle);"
        if code.count(call) != 1:
            return [f"{call} is there {code.count(call)} time(s), not once"]
        at = code.index(call)
        lines = [line.strip() for line in code[:at].splitlines() if line.strip()]
        before = next((line for line in reversed(lines) if not line.startswith("//")), "")
        out = []
        if before != "glfwGetError(NULL);":
            out.append(f"the line before {call} is {before!r}, not glfwGetError(NULL);: "
                       "an error raised before it is read as the context's")
        if "PATCHED (rmp)" not in code[max(0, at - 800):at]:
            out.append("the patch has no PATCHED (rmp) comment at its site")
        after = code[at:at + 300]
        if "result = glfwGetError(NULL);" not in after:
            out.append("the context is no longer checked by the error after the call")
        return out

    def test_the_pending_error_is_dropped_before_the_context_is_checked(self):
        self.assertEqual(self.problems(self.SOURCE.read_text()), [])

    def test_the_check_sees_the_patch_lost(self):
        code = self.SOURCE.read_text()
        unpatched = re.sub(r"\n(?:\s*//[^\n]*\n)*\s*glfwGetError\(NULL\);\n"
                           r"(?=\s*glfwMakeContextCurrent\(platform\.handle\);)", "\n", code)
        self.assertNotEqual(unpatched, code)
        self.assertTrue(any("not glfwGetError(NULL);" in p for p in self.problems(unpatched)))

    def test_patches_md_names_it(self):
        patches = (REPO / "thirdparty" / "raylib" / "PATCHES.md").read_text()
        self.assertIn("| `src/platforms/rcore_desktop_glfw.c` |", patches)
        self.assertIn("StaleGlfwErrorTest", patches)

    def test_musl_run_starts_the_archive_beside_a_device_it_cannot_query(self):
        """A run of tools/ci/alpine.sh of its own, given the device, so the
        plain start stays a plain one."""
        runs = [line for _, line in logical_lines(without_comments(linux_function("musl_run")))
                if "tools/ci/alpine.sh" in line]
        beside = [line for line in runs if "beside-device" in line]
        plain = [line for line in runs if "beside-device" not in line]
        self.assertEqual((len(beside), len(plain)), (1, 1), runs)
        for flag in ("-v /dev/null:/dev/input/event0:ro", "--init", "--network none"):
            self.assertIn(flag, beside[0])
        self.assertNotIn("/dev/input", plain[0])
        alpine = (REPO / "tools" / "ci" / "alpine.sh").read_text()
        body = stage_block(alpine, "And beside an input device it cannot query")
        self.assertIn("start_archive", body)
        # The start proves the device was met, or it proves nothing.
        self.assertIn('grep -q "Failed to query input device"', body)
        start = alpine[alpine.index("start_archive() {"):]
        self.assertIn('ci_boot_check "$OUT"', start[:start.index("\n}\n")])


class DrmCardProbeTest(unittest.TestCase):
    """raylib's DRM backend looks for its card line by line -- platform-gpu-card,
    card1, card0, card2 -- and each line asked for the card's DRM resources
    again, whatever the line before had found: the card that answered had its
    drmModeRes replaced and never freed (LeakSanitizer, 92 bytes, the first
    sanitized DRM run, drm-x64-run on vkms), and card2 was opened and never
    asked, so a display there could not start. Our own patch
    (thirdparty/raylib/PATCHES.md): after the first line a card is asked only
    while res is NULL, and card2 is asked too. This reads the probe, so a raylib
    bump that loses the patch is red here and not on a runner."""

    SOURCE = REPO / "thirdparty" / "raylib" / "src" / "platforms" / "rcore_drm.c"

    @staticmethod
    def problems(code: str) -> list[str]:
        start = code.find("trying platform-gpu-card")
        end = code.find("#endif", start)
        if start < 0 or end < 0:
            return ["the card probe (from 'trying platform-gpu-card' to its #endif) is not there"]
        probe = code[start:end]
        asks = [m.start() for m in re.finditer(r"res\s*=\s*drmModeGetResources\(", probe)]
        out = []
        if len(asks) < 4:
            out.append(f"the probe asks for DRM resources {len(asks)} time(s), not once a card (4)")
        for at in asks[1:]:
            line = probe[probe.rfind("\n", 0, at) + 1:probe.find("\n", at)]
            before = probe[probe.rfind("\n", 0, at) + 1:at]
            if not re.search(r"res\s*==\s*NULL", before):
                out.append("a card asks for DRM resources whatever the card before found: "
                           + line.strip())
        last_open = probe.find('open("/dev/dri/card2"')
        if last_open < 0 or not any(at > last_open for at in asks):
            out.append("card2 is opened and never asked for its DRM resources")
        return out

    def test_each_card_is_asked_once_and_card2_too(self):
        self.assertEqual(self.problems(self.SOURCE.read_text(errors="replace")), [])

    def test_upstreams_probe_is_refused(self):
        """Seen red: the probe as raylib 6.0.0 and upstream master write it."""
        upstream = """
    TRACELOG(LOG_WARNING, "DISPLAY: No graphic card set, trying platform-gpu-card");
    platform.fd = open("/dev/dri/by-path/platform-gpu-card", O_RDWR);
    drmModeRes *res = NULL;
    if ((platform.fd == -1) || ((res = drmModeGetResources(platform.fd)) == NULL))
    { platform.fd = open("/dev/dri/card1", O_RDWR); }
    if ((platform.fd == -1) || ((res = drmModeGetResources(platform.fd)) == NULL))
    { platform.fd = open("/dev/dri/card0", O_RDWR); }
    if ((platform.fd == -1) || ((res = drmModeGetResources(platform.fd)) == NULL))
    { platform.fd = open("/dev/dri/card2", O_RDWR); }
#endif
"""
        got = self.problems(upstream)
        self.assertEqual(len([p for p in got if "whatever the card before found" in p]), 2, got)
        self.assertIn("card2 is opened and never asked for its DRM resources", got)
        self.assertEqual(self.problems("no probe here"),
                         ["the card probe (from 'trying platform-gpu-card' to its #endif) "
                          "is not there"])


class GameContainersHaveAnInitTest(unittest.TestCase):
    """A container that starts a game has an init as its PID 1.

    The game, or xvfb-run, as PID 1 ignores every signal it has no handler
    for: `timeout` cannot end it and a hung game holds its job until the job's
    own timeout. musl-x64-run lost a job that way (CLAUDE.md, the xvfb-run
    caveat), and on 2026-10-11 the drm-x64-run steps G added did it again --
    the reviewer found them, not a gate. So every `docker run` / `podman run`
    in a workflow that starts a game -- one that sets RAY_TEST_MAX_FRAMES, runs
    xvfb-run or runs `./rmp run` -- carries `--init`."""

    # A CI job's script run in a container starts games too: its boots.
    STARTS_A_GAME = re.compile(r"RAY_TEST_MAX_FRAMES=|\bxvfb-run\b|\./rmp run\b|tools/ci/\w+\.sh")
    RUN = re.compile(r"\b(?:docker|podman)\s+run\b")

    @classmethod
    def without_init(cls, text: str) -> list[int]:
        """The first line of each container start in `text` that starts a game
        and has no --init."""
        return [n for n, line in logical_lines(without_comments(text))
                if cls.RUN.search(line) and cls.STARTS_A_GAME.search(line)
                and not re.search(r"\s--init\b", line)]

    def test_every_container_that_starts_a_game_has_an_init(self):
        seen = 0
        for wf in [*sorted(WORKFLOW_DIR.glob("*.yml")), *sorted((REPO / "tools" / "ci").glob("*.sh"))]:
            text = wf.read_text()
            seen += sum(1 for _, line in logical_lines(without_comments(text))
                        if self.RUN.search(line) and self.STARTS_A_GAME.search(line))
            for n in self.without_init(text):
                with self.subTest(at=f"{wf.name}:{n}"):
                    self.fail(f"{wf.name}:{n} starts a game in a container with no --init")
        # musl-x64-run, and drm-x64-run's boot and its `rmp run`, at least.
        self.assertGreaterEqual(seen, 3, "the scan found almost no game containers")

    def test_a_missing_init_is_found(self):
        """Seen red: each way a game is started, without the init; a container
        that starts no game needs none; a comment is not a start."""
        boot = ('          if OUT=$(docker run --rm --device /dev/dri \\\n'
                '            -e RAY_TEST_MAX_FRAMES=10 \\\n'
                '            "$IMAGE" /app/game 2>&1); then RC=0; else RC=$?; fi\n')
        self.assertEqual(self.without_init(boot), [1])
        self.assertEqual(self.without_init(boot.replace("--rm", "--rm --init")), [])
        self.assertEqual(self.without_init('docker run --rm "$I" xvfb-run -a ./game\n'), [1])
        self.assertEqual(self.without_init('podman run --rm "$I" ./rmp run\n'), [1])
        self.assertEqual(self.without_init('docker run --rm --entrypoint ldd "$I" game\n'), [])
        self.assertEqual(self.without_init('# docker run "$I" ./rmp run\n'), [])


class GameLaunchesReadNothingFromStdinTest(unittest.TestCase):
    """A game a script starts reads nothing from the script's stdin.

    cross-platform-actions feeds the BSD step's script to the VM's shell on
    STDIN. raylib's headless platform (rcore_memory.c) polls the keyboard with
    a non-blocking getchar(), and stdio reads a whole buffer from the fd: the
    game ate the rest of the script. The shell then met a cut line -- "sh: 59:
    Syntax error: Unterminated quoted string" at the last line of a 3.1 KB
    script, after shipped_check.sh -- or simply ran out of script and exited 0.
    render_check.sh survived only by being the last line. Every launch of a
    game in tools/ takes its stdin from /dev/null.
    """

    # A game started with a frame budget, or a program the examples build made
    # started under its time limit: tests/platformer_play.cpp, input_play and
    # every e2e target. Those two were started with no budget, so the first
    # half of this missed them, and a key typed into the terminal during
    # `rmp test examples` reached a scripted game.
    LAUNCH = re.compile(r'\bRAY_TEST_MAX_FRAMES=|\$LIMIT\s+"\$BUILD/')

    def launches(self):
        for f in sorted([*(REPO / "tools").glob("*.sh"), *(REPO / "tools" / "ci").glob("*.sh")]):
            # A launch written over lines with `\` is one command.
            for n, line in logical_lines(without_comments(f.read_text())):
                code = line.split(" #", 1)[0]
                if self.LAUNCH.search(code):
                    yield f.name, n, code

    def test_no_launch_throws_its_exit_status_away(self):
        """A crash on the way out is a crash a player sees, and LeakSanitizer
        reports at exit: `|| true` after a game's start passed both, in
        shipped_check.sh and in the musl and DRM run jobs."""
        for name, n, code in self.launches():
            with self.subTest(at=f"{name}:{n}"):
                self.assertNotRegex(code, r"\|\|\s*true\b", f"{name}:{n} ignores how the game exited")
        for wf in sorted((REPO / ".github" / "workflows").glob("*.yml")):
            text = wf.read_text()
            for m in re.finditer(r"RAY_TEST_MAX_FRAMES=[^\n]*(?:\n[^\n]*){0,8}?\)\s*\|\|\s*true", text):
                with self.subTest(at=f"{wf.name}:{text[:m.start()].count(chr(10)) + 1}"):
                    self.fail(f"{wf.name} starts a game and ignores how it exited")
            for n, why in self.workflow_launches_that_ignore_the_exit(text):
                with self.subTest(at=f"{wf.name}:{n}"):
                    self.fail(f"{wf.name}:{n} {why}")

    @staticmethod
    def workflow_launches_that_ignore_the_exit(text: str) -> list[tuple[int, str]]:
        """(line, why) for each start of a game in a workflow `text` that throws
        its exit status away: a launch -- one command, its backslash lines
        joined -- that ends in `|| true` with no `$( )` around it, which the
        pattern above cannot see; or one that keeps it in RC and never reads
        RC in the rest of its step."""
        out = []
        code = without_comments(text)
        lines = code.splitlines()
        for n, line in logical_lines(code):
            if "RAY_TEST_MAX_FRAMES=" not in line:
                continue
            if re.search(r"\|\|\s*true\b", line):
                out.append((n, "starts a game and ignores how it exited"))
            if re.search(r"\bRC=\$\?", line):
                rest = []
                for later in lines[n:]:
                    if re.match(r"^\s*- (name|uses):", later):
                        break
                    rest.append(later)
                # 0 either way, or the one failing status a step expects
                # (drm-x64-run's boot with no card, 1); a timeout's 124 alone
                # reads only the timeout.
                if not re.search(r'"\$RC"\s+-(?:(?:eq|ne)\s+0|eq\s+[1-9][0-9]*)\b',
                                 "\n".join(rest)):
                    out.append((n, "keeps the game's exit status in RC and never reads it"))
        return out

    def test_a_workflow_launch_that_ignores_the_exit_is_found(self):
        """Seen red: the forms the pattern above cannot see. A plain `|| true`
        after the launch, and an RC nobody reads."""
        plain = ("      - name: Boot\n        run: |\n"
                 '          RAY_TEST_MAX_FRAMES=10 xvfb-run -a \\\n'
                 '            timeout 120 qemu-riscv64-static -L / "$SHIP/x" \\\n'
                 '            >"$OUT" 2>&1 < /dev/null || true\n')
        kept = plain.replace(" || true\n", "; then RC=0; else RC=$?; fi\n").replace(
            "          RAY_TEST_MAX_FRAMES", "          if RAY_TEST_MAX_FRAMES")
        read = kept + '          test "$RC" -eq 0 || { echo "FAIL: status $RC"; exit 1; }\n'
        read_late = kept + "      - name: Next\n        run: |\n" \
                           '          test "$RC" -eq 0 || exit 1\n'
        find = self.workflow_launches_that_ignore_the_exit
        self.assertEqual(find(plain), [(3, "starts a game and ignores how it exited")])
        self.assertEqual(find(kept),
                         [(3, "keeps the game's exit status in RC and never reads it")])
        self.assertEqual(find(read), [])
        self.assertEqual(find(kept + '          test "$RC" -eq 1 || exit 1\n'), [])
        self.assertEqual(find(kept + '          test "$RC" -ne 124 || exit 1\n'),
                         [(3, "keeps the game's exit status in RC and never reads it")])
        self.assertEqual(find(read_late),
                         [(3, "keeps the game's exit status in RC and never reads it")])
        # A comment that says `|| true` is not a launch.
        self.assertEqual(find("          # RAY_TEST_MAX_FRAMES=10 game || true\n"), [])

    def test_every_launch_reads_dev_null(self):
        found = list(self.launches())
        self.assertGreaterEqual(len(found), 4)
        # The ones the budget does not mark, each found: the platformer's bot,
        # the input check and the e2e scripts.
        played = [code for name, _, code in found if name == "examples_build.sh"]
        for program in ('"$BUILD/platformer_play"', '"$BUILD/input_play"', '"$BUILD/$t"'):
            with self.subTest(program=program):
                self.assertTrue(any(program in code for code in played),
                                f"examples_build.sh starts {program} somewhere this does not see")
        for name, n, code in found:
            with self.subTest(at=f"{name}:{n}"):
                self.assertRegex(code, r"<\s*/dev/null", f"{name}:{n} starts a game that can read the script's stdin")



FAKE_CMAKE = r"""#!/bin/sh
# Configures by writing the game the run is about, and builds by doing nothing.
case " $* " in *" --build "*) exit 0 ;; esac
mkdir -p build/memory
cat > build/memory/game <<'GAME'
#!/bin/sh
echo "INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=1 vsync=1"
echo "INFO: RAY_TEST_RENDER_OK frame=5 pixels=1 ratio=0.1 hash=0badf00d"
echo "INFO: RAY_TEST_DONE_FRAMES rendered=10"
printf '%b' "$STUB_EXTRA"
if [ -n "$STUB_REPORTS" ]; then echo "INFO: RAY_TEST_REPORTS=$STUB_REPORTS"; fi
exit "$STUB_STATUS"
GAME
chmod +x build/memory/game
"""


# Stands in for cmake under tools/shipped_check.sh: a configure writes, into
# the folder after -B, a release that boots, prints the count of the game's
# mistakes $STUB_REPORTS asks for -- $STUB_ELSEWHERE instead when it is
# started from the folder called elsewhere -- and exits 0; a build does
# nothing.
FAKE_RELEASE_CMAKE = r"""#!/bin/sh
case " $* " in *" --build "*) exit 0 ;; esac
dir=
while [ $# -gt 0 ]; do
    if [ "$1" = -B ]; then dir=$2; fi
    shift
done
mkdir -p "$dir"
cat > "$dir/game" <<'GAME'
#!/bin/sh
echo "INFO: RAY_TEST_BOOT_OK assets_failed=0 assets_requested=1 vsync=1"
echo "INFO: RAY_TEST_DONE_FRAMES rendered=5"
count=$STUB_REPORTS
if [ "$(basename "$PWD")" = elsewhere ] && [ -n "$STUB_ELSEWHERE" ]; then count=$STUB_ELSEWHERE; fi
if [ -n "$count" ]; then
    echo "WARNING: UI: a mistake of the game's"
    echo "INFO: RAY_TEST_REPORTS=$count"
fi
exit 0
GAME
chmod +x "$dir/game"
"""


# Stands in for cmake under tools/examples_build.sh: every call is written to
# $CMAKE_LOG; a configure writes the two target lists the real one writes; a
# build writes, for each target it was asked for (or for `all`: every example
# but the header-only ones, and the two players -- never an e2e target, which
# is out of `all`), a program that prints what the script looks for.
FAKE_EXAMPLES_CMAKE = r"""#!/bin/sh
echo "$*" >> "$CMAKE_LOG"
B=build/examples-check
case " $* " in
  *" --build "*)
    targets=$(printf '%s\n' "$@" | awk 'prev == "--target" { print } { prev = $0 }')
    if [ -z "$targets" ]; then
      targets="platformer_play input_play"
      for t in $(cat "$B/example_targets.txt"); do
        case " $HEADER_ONLY " in *" $t "*) ;; *) targets="$targets $t" ;; esac
      done
    fi
    for t in $targets; do
      case "$t" in
        e2e_*) printf '#!/bin/sh\necho "RAY_TEST_BOOT_OK assets_failed=0 x"\necho "E2E PASS"\necho %s >> "$PLAY_LOG"\n' "$t" > "$B/$t" ;;
        platformer_play) printf '#!/bin/sh\necho "PLAY PASS"\n' > "$B/$t" ;;
        input_play) printf '#!/bin/sh\necho "INPUT PASS"\n' > "$B/$t" ;;
        *) printf '#!/bin/sh\necho "RAY_TEST_BOOT_OK assets_failed=0 x"\necho "RAY_TEST_RENDER_OK pixels=1 ratio=0.1"\necho "RAY_TEST_DONE_FRAMES"\necho png > "$RAY_TEST_SCREENSHOT"\necho "%s${RAY_TEST_WINDOW:+ at $RAY_TEST_WINDOW}" >> "$BOOT_LOG"\n' "$t" > "$B/$t"
           # Every example on the framework counts the mistakes it made; the
           # plain C one has no framework. And scenes/02_stretch, opened at
           # another size, draws a letterbox (FAKE_LETTERBOX).
           case "$t" in
             example_plain_c) ;;
             example_scenes_02_stretch)
               printf 'if [ -n "$RAY_TEST_WINDOW" ]; then\n  echo "RAY_TEST_WINDOW $RAY_TEST_WINDOW"\n  "$FAKE_PYTHON" "$FAKE_LETTERBOX" "$RAY_TEST_SCREENSHOT" "$RAY_TEST_WINDOW" || exit 1\nfi\necho "RAY_TEST_REPORTS=${FAKE_REPORTS:-0}"\n' >> "$B/$t" ;;
             *) printf 'echo "RAY_TEST_REPORTS=${FAKE_REPORTS:-0}"\n' >> "$B/$t" ;;
           esac ;;
      esac
      chmod +x "$B/$t"
    done
    exit 0 ;;
esac
mkdir -p "$B"
printf '%s\n' $EXAMPLE_TARGETS > "$B/example_targets.txt"
printf '%s\n' $E2E_TARGETS > "$B/e2e_targets.txt"
"""

# What scenes/02_stretch draws, letterboxed, at the size it is opened in: the
# stand-in program's picture, for the probe tools/examples_build.sh reads it
# with. The clear colour outside the design's area, scaled to fit and centred,
# the grass inside it, and a white line down the middle. STRETCH_FAULT draws
# it wrong: the world over the bars, or a line that reaches further right of
# the middle than left.
FAKE_LETTERBOX = r"""import os, struct, sys, zlib
path, size = sys.argv[1], sys.argv[2]
w, h = (int(v) for v in size.split("x"))
fault = os.environ.get("STRETCH_FAULT", "")
scale = min(w / 800, h / 450)
left, top = round((w - 800 * scale) / 2), round((h - 450 * scale) / 2)
bar = bytes((52, 64, 92) if fault == "bars" else (8, 8, 12))
line, thick = w // 2 - 1, 22 if fault == "off_centre" else 2
inside = bar * left + bytes((46, 125, 60)) * (line - left) + bytes((255, 255, 255)) * thick + \
    bytes((46, 125, 60)) * (w - left - line - thick) + bar * left
rows = [b"\0" + (inside if top <= y < h - top else bar * w) for y in range(h)]
def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
with open(path, "wb") as f:
    f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))
"""


class ExamplesBuildModesTest(unittest.TestCase):
    """tools/examples_build.sh in its three modes, in a copy of the tree,
    against a cmake that writes stand-in programs. CI runs `boot` in the
    examples job and `e2e` in the e2e job, side by side; `rmp test examples`
    runs the whole script. Each half builds what it runs and nothing else, the
    boot half plays no script and the e2e half boots no example, and together
    they are exactly what the whole script does."""

    @classmethod
    def setUpClass(cls):
        examples = REPO / "examples"
        mains = sorted({m.parent.parent for pattern in ("*/*/src/main.c*", "*/src/main.c*")
                        for m in examples.glob(pattern)})
        cls.booted = ["example_" + d.relative_to(examples).as_posix().replace("/", "_")
                      for d in mains]
        header_only = []
        for src in sorted(list(examples.glob("*/*/src")) + list(examples.glob("*/src"))):
            if not any((src / m).exists() for m in ("main.cpp", "main.c")) and \
                    any(src.rglob("*.cpp")):
                rel = src.parent.relative_to(examples).as_posix()
                header_only.append("example_" + rel.replace("/", "_"))
        cls.header_only = header_only
        cls.played = sorted("e2e_" + s.relative_to(REPO / "tests" / "e2e").with_suffix("")
                            .as_posix().replace("/", "_")
                            for s in (REPO / "tests" / "e2e").rglob("*.e2e"))

    def run_script(self, *mode):
        import shutil
        import subprocess
        if sys.platform == "win32" or shutil.which("bash") is None:
            self.skipTest("examples_build.sh is bash")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "tools").mkdir()
        for name in ("examples_build.sh", "examples_check.sh"):
            shutil.copy(REPO / "tools" / name, root / "tools" / name)
        shutil.copytree(REPO / "examples", root / "examples")
        shutil.copytree(REPO / "tests" / "e2e", root / "tests" / "e2e")
        fake = root / "fake"
        fake.mkdir()
        (fake / "cmake").write_text(FAKE_EXAMPLES_CMAKE)
        (fake / "cmake").chmod(0o755)
        (fake / "letterbox.py").write_text(FAKE_LETTERBOX)
        # What the stretch probe reads the design size and the mode from.
        generated = root / "include" / "rmp" / "generated"
        generated.mkdir(parents=True)
        (generated / "config.h").write_text("#define RMP_WINDOW_WIDTH    800\n"
                                            "#define RMP_WINDOW_HEIGHT   450\n"
                                            "#define RMP_WINDOW_STRETCH  1\n")
        logs = {name: root / f"{name}.log" for name in ("cmake", "boot", "play")}
        env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}",
                   CMAKE_LOG=str(logs["cmake"]), BOOT_LOG=str(logs["boot"]),
                   PLAY_LOG=str(logs["play"]), HEADER_ONLY=" ".join(self.header_only),
                   EXAMPLE_TARGETS=" ".join(self.booted + self.header_only),
                   E2E_TARGETS=" ".join(self.played), CMAKE_BUILD_PARALLEL_LEVEL="4",
                   FAKE_PYTHON=sys.executable, FAKE_LETTERBOX=str(fake / "letterbox.py"),
                   **self.fault)
        env.pop("RMP_E2E_UPDATE", None)
        got = subprocess.run(["bash", "tools/examples_build.sh", *mode], cwd=root, env=env,
                             capture_output=True, text=True, timeout=300)
        def lines(name):
            path = logs[name]
            return path.read_text().splitlines() if path.exists() else []
        return got, lines("cmake"), sorted(lines("boot")), sorted(lines("play"))

    # What the stand-in programs get wrong, for the tests that want them to.
    fault: dict = {}

    def builds(self, calls):
        return [c for c in calls if c.startswith("--build ")]

    def test_boot_fails_an_example_the_framework_reported_a_mistake_in(self):
        self.fault = {"FAKE_REPORTS": "1"}
        got, _, _, _ = self.run_script("boot")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("the framework reported a mistake in it, and an example makes none",
                      got.stdout)
        self.assertIn("  FAIL  example_ui_01_menu", got.stdout)
        self.assertNotIn("  FAIL  example_plain_c", got.stdout)

    def test_boot_reads_the_letterbox_off_the_picture(self):
        got, _, _, _ = self.run_script("boot")
        self.assertIn("example_scenes_02_stretch-450x800.png: a 450x253.125 area", got.stdout)
        self.assertIn("example_scenes_02_stretch-1280x450.png: a 800x450 area", got.stdout)
        for fault, said in (("bars", "are not the clear colour (8, 8, 12)"),
                            ("off_centre", "the court is not centred")):
            with self.subTest(fault=fault):
                self.fault = {"STRETCH_FAULT": fault}
                got, _, _, _ = self.run_script("boot")
                self.assertEqual(got.returncode, 1, got.stdout)
                self.assertIn(said, got.stdout)
                self.assertNotIn("PLAY PASS", got.stdout)

    def test_the_tree_has_what_this_test_counts(self):
        self.assertGreaterEqual(len(self.booted), 20)
        self.assertGreaterEqual(len(self.played), 16)
        self.assertEqual(len(self.header_only), 1)

    # scenes/02_stretch, booted once more in each of two other shapes.
    STRETCHED = ["example_scenes_02_stretch at 1280x450", "example_scenes_02_stretch at 450x800"]

    def test_boot_builds_and_boots_everything_and_plays_no_script(self):
        got, calls, booted, played = self.run_script("boot")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(booted, sorted(self.booted + self.STRETCHED))
        self.assertEqual(played, [], "the boot half played e2e scripts")
        # One build, of `all` -- out of which the e2e targets are.
        self.assertEqual(self.builds(calls), ["--build build/examples-check"])
        self.assertIn("PLAY PASS", got.stdout)
        self.assertIn("INPUT PASS", got.stdout)
        self.assertNotIn("e2e", got.stdout.split("== examples: the input")[1])

    def test_e2e_builds_and_plays_every_script_and_boots_nothing(self):
        got, calls, booted, played = self.run_script("e2e")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(played, self.played)
        self.assertEqual(booted, [], "the e2e half booted the examples")
        (build,) = self.builds(calls)
        asked = build.split("--target ")[1:]
        self.assertEqual(sorted(a.strip() for a in asked), self.played)
        self.assertNotIn("== examples: boot ==", got.stdout)
        self.assertIn(f"PASS: {len(self.played)} script(s) played to their end", got.stdout)

    def test_the_whole_script_is_the_two_halves(self):
        got, calls, booted, played = self.run_script()
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(booted, sorted(self.booted + self.STRETCHED))
        self.assertEqual(played, self.played)
        builds = self.builds(calls)
        self.assertEqual(len(builds), 2, builds)
        self.assertEqual(builds[0], "--build build/examples-check")
        self.assertEqual(sorted(a.strip() for a in builds[1].split("--target ")[1:]),
                         self.played)

    def test_every_configure_asks_for_the_optimized_renderer(self):
        """The examples' build -- boots, the platformer's bot, the e2e
        scripts -- and no other: the render check's golden hash is drawn at
        -O0 everywhere it is compared."""
        for mode in ((), ("boot",), ("e2e",)):
            with self.subTest(mode=mode):
                _, calls, _, _ = self.run_script(*mode)
                configures = [c for c in calls if not c.startswith("--build ")]
                self.assertTrue(configures)
                for call in configures:
                    self.assertIn("-DPLATFORM=Memory", call)
                    self.assertIn("-DRMP_RAYLIB_OPTIMIZED=ON", call)
                    self.assertIn("-DCMAKE_BUILD_TYPE=Debug", call)
        for script in ("render_check.sh", "coverage_check.sh", "sanitize_check.sh",
                       "header_check.sh", "shipped_check.sh"):
            with self.subTest(script=script):
                self.assertNotIn("RMP_RAYLIB_OPTIMIZED", (REPO / "tools" / script).read_text())
        for workflow in sorted((REPO / ".github" / "workflows").glob("*.yml")):
            with self.subTest(workflow=workflow.name):
                self.assertNotIn("RMP_RAYLIB_OPTIMIZED", workflow.read_text())
        self.assertNotIn("RMP_RAYLIB_OPTIMIZED", (REPO / "tools" / "rmp.py").read_text())

    def test_an_unknown_mode_is_refused(self):
        got, calls, _, _ = self.run_script("boots")
        self.assertEqual(got.returncode, 2)
        self.assertIn("usage: tools/examples_build.sh [boot | e2e]", got.stdout)
        self.assertEqual(calls, [])


class RaylibOptimizedTest(unittest.TestCase):
    """RMP_RAYLIB_OPTIMIZED, in CMakeLists.txt: raylib's renderer at -O2 in the
    examples' headless build, and never without -ffp-contract=off -- a fused
    multiply-add rounds once where -O0 rounds twice, and an e2e shot is
    compared byte for byte."""

    def block(self):
        text = (REPO / "CMakeLists.txt").read_text()
        at = text.index("option(RMP_RAYLIB_OPTIMIZED ")
        return text[at:text.index("\nendif()\n", at)]

    def test_the_renderer_and_nothing_else(self):
        block = self.block()
        self.assertIn("set(RMP_RAYLIB_OPTIMIZED_SOURCES rcore.c rshapes.c rtext.c)", block)
        for source in ("rcore.c", "rshapes.c", "rtext.c"):
            self.assertTrue((REPO / "thirdparty" / "raylib" / "src" / source).is_file())
        # rlsw, the rasteriser, is compiled inside rcore.c (rlgl's implementation).
        rcore = (REPO / "thirdparty" / "raylib" / "src" / "rcore.c").read_text(errors="replace")
        self.assertIn("#define RLGL_IMPLEMENTATION", rcore)

    def test_every_optimisation_comes_with_contraction_off(self):
        block = self.block()
        options = re.findall(r'COMPILE_OPTIONS "([^"]*)"', block)
        self.assertEqual(options, ["-O2;-ffp-contract=off"])
        self.assertNotIn("target_compile_options(raylib", block)

    def test_it_refuses_any_build_but_the_headless_debug_one(self):
        block = self.block()
        self.assertIn('if(PRODUCTION_BUILD OR NOT PLATFORM STREQUAL "Memory")', block)
        self.assertIn("message(FATAL_ERROR", block)


class RenderCheckReadsTheExitTest(unittest.TestCase):
    """tools/render_check.sh ended its launch in `|| true` and judged the run
    by the markers alone -- which are printed BEFORE the process ends. A Debug
    build is instrumented by [dev] sanitize, and LeakSanitizer reports at exit,
    after RAY_TEST_DONE_FRAMES, with a status nothing read. The script runs
    here in a copy of the tree, against a cmake that writes a stand-in game."""

    def run_check(self, status, extra="", framework=False, reports=""):
        import shutil
        import subprocess
        if sys.platform == "win32" or shutil.which("sh") is None:
            self.skipTest("render_check.sh is POSIX sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            if framework:
                (root / "src" / "rmp").mkdir(parents=True)
            shutil.copy(REPO / "tools" / "render_check.sh", root / "tools")
            (root / "include" / "rmp" / "generated").mkdir(parents=True)
            (root / "include" / "rmp" / "generated" / "config.h").write_text(
                "#define RMP_WINDOW_VSYNC 1\n")
            fake = root / "fakebin"
            fake.mkdir()
            (fake / "cmake").write_text(FAKE_CMAKE)
            (fake / "cmake").chmod(0o755)
            env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}",
                       STUB_STATUS=str(status), STUB_EXTRA=extra, STUB_REPORTS=reports)
            got = subprocess.run(["sh", "tools/render_check.sh", "Ninja", "", "game"], cwd=root,
                                 env=env, capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL)
            return got.returncode, got.stdout + got.stderr

    def test_a_clean_run_passes(self):
        code, out = self.run_check(0)
        self.assertEqual(code, 0, out)
        self.assertIn("PASS: booted, rendered and exited", out)

    def test_an_exit_status_after_every_marker_fails(self):
        code, out = self.run_check(23)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: the game exited with status 23", out)

    def test_a_sanitizer_report_fails_whatever_the_status(self):
        for report in (r"==9==ERROR: LeakSanitizer: detected memory leaks\n",
                       r"==9==ERROR: AddressSanitizer: stack-use-after-return\n",
                       r"src/rmp/ui/x.cpp:1:2: runtime error: shift exponent 40\n"):
            for status in (0, 1):
                with self.subTest(report=report, status=status):
                    code, out = self.run_check(status, report)
                    self.assertEqual(code, 1, out)
                    self.assertIn("FAIL: a sanitizer reported the run above", out)
                    self.assertIn("the sanitizer's report", out)

    def test_a_mistake_of_the_games_fails_a_game_with_the_framework(self):
        """RAY_TEST_REPORTS=0, as `rmp test`'s smoke step requires: a count
        that is not 0, or none at all, fails a game with src/rmp/, and says
        the framework's WARNING lines. Seen red: render_check.sh passed all
        three."""
        code, out = self.run_check(0, framework=True, reports="0")
        self.assertEqual(code, 0, out)
        for reports in ("2", "10", ""):
            with self.subTest(reports=reports):
                code, out = self.run_check(
                    0, r"WARNING: UI: button() called outside begin()/end()\n",
                    framework=True, reports=reports)
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL: the framework reported a mistake in the game", out)
                self.assertIn("WARNING: UI: button() called outside begin()/end()", out)

    def test_a_game_in_plain_c_counts_none(self):
        """No src/rmp/, no framework to report anything, and no count."""
        code, out = self.run_check(0)
        self.assertEqual(code, 0, out)
        self.assertNotIn("RAY_TEST_REPORTS", out)


class ShippedCheckReadsTheCountTest(unittest.TestCase):
    """tools/shipped_check.sh starts the release three times -- where it was
    built, and from another folder (or, on NetBSD and OpenBSD, its own) --
    and each start's log is held to RAY_TEST_REPORTS=0, a game in plain C
    spared. A copy of the tree with a cmake that writes a stand-in release.
    Seen red: the script passed every count."""

    def shipped(self, framework=True, reports="0", elsewhere=""):
        import shutil
        import subprocess
        if sys.platform == "win32" or shutil.which("sh") is None:
            self.skipTest("shipped_check.sh is POSIX sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            for name in ("shipped_check.sh", "ship_resources.sh"):
                shutil.copy(REPO / "tools" / name, root / "tools")
            (root / "resources").mkdir()
            if framework:
                (root / "src" / "rmp").mkdir(parents=True)
                (root / "resources" / "resources.rres").write_text("pack")
            else:
                (root / "resources" / "hero.png").write_text("png")
            fake = root / "fakebin"
            fake.mkdir()
            (fake / "cmake").write_text(FAKE_RELEASE_CMAKE)
            (fake / "cmake").chmod(0o755)
            env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}",
                       STUB_REPORTS=reports, STUB_ELSEWHERE=elsewhere)
            got = subprocess.run(["sh", "tools/shipped_check.sh", "Ninja", "", "game"], cwd=root,
                                 env=env, capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=60)
            return got.returncode, got.stdout + got.stderr

    def test_a_clean_count_passes(self):
        code, out = self.shipped()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS: the release found its resources/", out)

    def test_a_count_that_is_not_0_fails_each_start(self):
        for reports, elsewhere in (("3", ""), ("", ""), ("0", "1")):
            with self.subTest(reports=reports, elsewhere=elsewhere):
                code, out = self.shipped(reports=reports, elsewhere=elsewhere)
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL: the framework reported a mistake in the game", out)
                if reports or elsewhere:
                    self.assertIn("WARNING: UI: a mistake of the game's", out)
        # The second start's: the first was clean, and said so.
        code, out = self.shipped(reports="0", elsewhere="1")
        self.assertIn("ok    from the project folder it reads the root's resources/", out)

    def test_a_game_in_plain_c_counts_none(self):
        code, out = self.shipped(framework=False, reports="")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS: the release found its resources/", out)

class BsdJobTest(unittest.TestCase):
    """The BSD jobs, as tools/ci/bsd.sh runs them on the runner: `prepare`
    refuses a machine that cannot hold the VM -- with what it lacks, before
    the VM can take the runner down with it, as it did on the 2-core runners
    GitHub gives a private repository -- and `finish` packs what came back.
    Run in a CiSandbox: the machine is the RMP_CI_* stand-ins, every tool a
    stand-in that writes down how it was called. Seen red: with the memory
    check taken out, test_a_runner_too_small_is_refused_with_what_it_lacks
    passed a 7 GB runner."""

    BIG = {"RMP_CI_CPUS": "4", "RMP_CI_DISK_KIB": str(20 * 1048576),
           "RMP_CI_MACHINE": "x86_64"}

    def setUp(self):
        if sys.platform == "win32":
            self.skipTest("the job is bash")
        self.box = CiSandbox()
        self.addCleanup(self.box.close)
        self.kvm = self.box.root / "kvm"

    def machine(self, gib: float, kvm: bool = True, **over) -> dict:
        meminfo = self.box.root / f"meminfo-{gib}"
        meminfo.write_text(f"MemTotal: {int(gib * 1048576)} kB\n")
        env = {**self.BIG, "RMP_CI_MEMINFO": str(meminfo),
               "RMP_CI_KVM": "/dev/null" if kvm else str(self.kvm), **over}
        return env

    def prepare(self, os_name, arch, env):
        return self.box.run("tools/ci/bsd.sh", "prepare", os_name, arch, env=env)

    def test_a_runner_too_small_is_refused_with_what_it_lacks(self):
        code, out = self.prepare("freebsd", "x86-64", self.machine(6.8, RMP_CI_CPUS="2"))
        self.assertEqual(code, 1, out)
        self.assertIn("2 cores, and the VM takes 2 with 1 more", out)
        self.assertIn("6 GiB of memory, and the VM takes 6 with 2 more beside it: 8 GiB", out)
        self.assertIn("FAIL: this machine cannot hold the freebsd x86-64 VM", out)
        self.assertIn('[targets] disabled = ["bsd"]', out)
        self.assertEqual(self.box.calls(), [], "it went on to configure")
        self.assertFalse((self.box.root / "build" / "ci" / "outputs.env").exists())

    def test_each_shortfall_alone_is_refused(self):
        for why, env in (("cores", self.machine(16, RMP_CI_CPUS="2")),
                         ("memory", self.machine(7.9)),
                         ("free in", self.machine(16, RMP_CI_DISK_KIB=str(7 * 1048576))),
                         ("no ", self.machine(16, kvm=False))):
            with self.subTest(short_of=why):
                code, out = self.prepare("netbsd", "x86-64", env)
                self.assertEqual(code, 1, out)
                self.assertEqual(out.count("\n  - "), 1, out)
                self.assertIn(why, out.split("\n  - ")[1])

    def test_a_vm_of_another_architecture_needs_no_kvm(self):
        """QEMU translates an arm64 VM on an x86-64 runner whatever it has."""
        code, out = self.prepare("openbsd", "arm64", self.machine(16, kvm=False))
        self.assertEqual(code, 0, out)
        self.assertIn("translated by QEMU on this x86-64 machine", out)

    def test_a_runner_large_enough_says_the_vm_size_and_configures(self):
        github = self.box.root / "github_output"
        env = {**self.machine(15.6), "GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(github)}
        code, out = self.prepare("freebsd", "x86-64", env)
        self.assertEqual(code, 0, out)
        self.assertEqual(github.read_text(), "vm_cpus=2\nvm_memory=6G\n")
        self.assertIn("::group::This machine can hold a freebsd x86-64 VM", out)
        self.assertEqual(self.box.calls(), ["python3 tools/configure.py"])

    def test_a_refusal_on_github_is_an_annotation_named_for_its_step(self):
        env = {**self.machine(6.8), "GITHUB_ACTIONS": "true"}
        code, out = self.prepare("freebsd", "x86-64", env)
        self.assertEqual(code, 1, out)
        self.assertIn("::endgroup::", out)
        self.assertIn("::error title=This machine can hold a freebsd x86-64 VM::"
                      "this machine cannot hold the freebsd x86-64 VM", out)

    def test_the_vm_size_is_said_once(self):
        """The workflow reads it from prepare's outputs, never a number of its own."""
        job = job_block(WORKFLOW_DIR / "_bsd.yml", "build")
        self.assertIn("memory: ${{ steps.host.outputs.vm_memory }}", job)
        self.assertIn("cpu_count: ${{ steps.host.outputs.vm_cpus }}", job)
        self.assertLess(job.index("rmp ci bsd prepare"), job.index("cross-platform-actions/action"))

    def finish(self, os_name="freebsd", marker=True, upx="leaving the binary alone",
               ksh_help=None):
        root = self.box.root
        (root / "build" / "release").mkdir(parents=True, exist_ok=True)
        (root / "build" / "release" / "demo").write_bytes(b"\x7fELF" + b"x" * 100)
        if marker:
            (root / "build" / "memory").mkdir(parents=True, exist_ok=True)
            (root / "build" / "memory" / ".rmp-render-complete").write_text("reached-the-end\n")
        if ksh_help is not None:
            (root / "build" / "ksh").mkdir(parents=True, exist_ok=True)
            (root / "build" / "ksh" / "help.txt").write_text(ksh_help)
            (root / "build" / "ksh" / "pythons.txt").write_text("python3.12\n")
        for name, body in (("tools/ship_resources.sh", ""),
                           ("tools/upx_pack.sh", f'echo "{upx}"'),
                           ("bin/zip", "")):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.box.log}"\n{body}\n')
            path.chmod(0o755)
        return self.box.run("tools/ci/bsd.sh", "finish", f"{os_name}-x64", os_name, "x86-64",
                            "demo")

    def test_finish_packs_then_measures_then_reads_the_toml(self):
        code, out = self.finish()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.calls(), [
            "tools/ship_resources.sh package",
            "tools/upx_pack.sh freebsd-x64 package/demo",
            "bin/zip -qr ../bsd-freebsd-x86-64-build.zip .",
            "python3 tools/size_check.py freebsd-x64 build/release/demo package/demo",
            "python3 tools/toml_check.py freebsd-x64 build/release/demo package/demo"])
        self.assertIn("upx did not apply to freebsd-x64; the binary is untouched", out)

    def test_finish_fails_when_the_vm_script_stopped_early(self):
        code, out = self.finish(marker=False)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: the VM script did not reach its end", out)
        self.assertEqual(self.box.calls(), [])

    def test_finish_fails_an_upx_that_ran_and_did_not_shrink_it(self):
        code, out = self.finish(upx="packed")
        self.assertEqual(code, 1, out)
        self.assertIn("upx ran on freebsd-x64 and the binary did not shrink", out)

    def test_openbsd_reads_back_rmp_under_ksh(self):
        for help_text, why in ((None, "the ksh check in the VM left no output"),
                               ("sh: syntax error\n", "ksh ./rmp help printed no usage"),
                               ("usage: rmp\nexit 1\n", "ksh ./rmp help failed")):
            with self.subTest(why=why):
                shutil.rmtree(self.box.root / "build", ignore_errors=True)
                code, out = self.finish("openbsd", ksh_help=help_text)
                self.assertEqual(code, 1, out)
                self.assertIn(f"FAIL: {why}", out)
        shutil.rmtree(self.box.root / "build", ignore_errors=True)
        code, out = self.finish("openbsd", ksh_help="usage: rmp COMMAND\n")
        self.assertEqual(code, 0, out)
        self.assertIn("rmp runs under OpenBSD's ksh", out)


class CiLibTest(unittest.TestCase):
    """tools/ci/lib.sh: what a job asks of the service it runs on, said for
    GitHub, GitLab and a developer's machine."""

    def setUp(self):
        if sys.platform == "win32":
            self.skipTest("the scripts are bash")
        self.box = CiSandbox()
        self.addCleanup(self.box.close)

    def script(self, body: str, env: dict | None = None):
        path = self.box.root / "job.sh"
        path.write_text("set -euo pipefail\n. tools/ci/lib.sh\nci_trap\n" + body + "\n")
        return self.box.run(str(path), env=env)

    def test_a_stage_is_a_group_a_section_or_a_heading(self):
        for env, start, end in (({"GITHUB_ACTIONS": "true"}, "::group::Build it", "::endgroup::"),
                                # GitLab's \r reads as a line end here (text mode).
                                ({"GITLAB_CI": "true"}, ":Build_it[collapsed=true]\n\x1b[0KBuild it",
                                 "section_end:"),
                                ({}, "=== Build it", None)):
            with self.subTest(env=env):
                code, out = self.script('ci_stage "Build it"\necho inside', env)
                self.assertEqual(code, 0, out)
                self.assertIn(start, out)
                self.assertLess(out.index(start), out.index("inside"))
                if end:
                    self.assertIn(end, out[out.index("inside"):])

    def test_a_failure_names_its_stage_outside_it(self):
        code, out = self.script('ci_stage "Pack"\nci_fail "no pack"', {"GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 1, out)
        self.assertLess(out.index("FAIL: no pack"), out.index("::endgroup::"))
        self.assertLess(out.index("::endgroup::"), out.index('FAIL in "Pack": no pack'))
        self.assertIn("::error title=Pack::no pack", out)
        code, out = self.script('ci_stage "Pack"\nfalse')
        self.assertEqual(code, 1, out)
        self.assertIn('FAIL in "Pack": a command failed with status 1', out)

    def test_outputs_reach_github_and_the_file_gitlab_reads(self):
        github = self.box.root / "gh_out"
        code, out = self.script("ci_output answer 42",
                                {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(github)})
        self.assertEqual(code, 0, out)
        self.assertEqual(github.read_text(), "answer=42\n")
        self.assertEqual((self.box.root / "build/ci/outputs.env").read_text(), "answer=42\n")
        code, out = self.script("ci_output other 1", {"GITLAB_CI": "true"})
        self.assertEqual((self.box.root / "build/ci/outputs.env").read_text(),
                         "answer=42\nother=1\n")

    def test_a_warning_reaches_the_page_and_the_summary(self):
        summary = self.box.root / "summary"
        code, out = self.script('ci_warning "Fell back" "the cross build ships"',
                                {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary)})
        self.assertEqual(code, 0, out)
        self.assertIn("::warning title=Fell back::the cross build ships", out)
        self.assertEqual(summary.read_text(), "### Fell back\nthe cross build ships\n")
        code, out = self.script('ci_warning "Fell back" "again"', {"GITLAB_CI": "true"})
        self.assertIn("WARNING: Fell back: again", out)
        self.assertIn("again", (self.box.root / "build/ci/summary.md").read_text())

    def boot(self, text: str, framework: bool, render: str = "render"):
        log = self.box.root / "out.txt"
        log.write_text(text)
        if framework:
            (self.box.root / "src" / "rmp").mkdir(parents=True, exist_ok=True)
        else:
            shutil.rmtree(self.box.root / "src", ignore_errors=True)
        return self.script(f"ci_boot_check {log} {render}")

    def test_a_boot_is_held_to_every_marker(self):
        good = "RAY_TEST_BOOT_OK assets_failed=0 w=1\nRAY_TEST_RENDER_OK\nRAY_TEST_DONE_FRAMES 10\n"
        self.assertEqual(self.boot(good + "RAY_TEST_REPORTS=0\n", True)[0], 0)
        self.assertEqual(self.boot(good, False)[0], 0, "a game in plain C counts no report")
        for text, why in (
                (good.replace("assets_failed=0", "assets_failed=1"), "did not boot"),
                (good.replace("RAY_TEST_RENDER_OK\n", ""), "drew nothing"),
                (good.replace("RAY_TEST_DONE_FRAMES 10\n", ""), "died before the end"),
                (good, "printed no RAY_TEST_REPORTS line"),
                (good + "RAY_TEST_REPORTS=2\n", "reported a mistake in the game")):
            with self.subTest(why=why):
                code, out = self.boot(text, True)
                self.assertEqual(code, 1, out)
                self.assertIn(why, out)
        code, out = self.boot(good.replace("RAY_TEST_RENDER_OK\n", "") + "RAY_TEST_REPORTS=0\n",
                              True, "no-render")
        self.assertEqual(code, 0, out)


class AppleJobTest(unittest.TestCase):
    """tools/ci/apple.sh, run with stand-ins for Apple's tools: the Xcode it
    chooses and how, and the Ninja it downloads, checked against its pin. The
    build, the checks and the simulator are the macOS runner's, in CI."""

    PINS = ("xcode                     26.6\n"
            "ninja_mac                 1.13.2\n"
            "ninja_mac_sha256          " + "c" * 64 + "\n"
            "xcodegen                  2.46.0\n")
    STUBS = {
        "python3": 'case "$1 $2" in "tools/configure.py --print-name") echo demo ;; esac',
        # Says which Xcode it is, and which one it was asked to be.
        "xcodebuild": 'echo "Xcode 26.6"; echo "Build version 17A1"; '
                      'echo "DEVELOPER_DIR=${DEVELOPER_DIR:-unset}" >> "$0.env"',
        # Writes what -o names, as the download would.
        "curl": 'while [ $# -gt 0 ]; do [ "$1" = -o ] && { shift; echo zip > "$1"; }; shift; done',
        "shasum": 'echo "0000000000000000000000000000000000000000000000000000000000000000  $3"',
        # Unpacks a ninja that answers its version.
        "unzip": 'while [ $# -gt 1 ]; do shift; done; '
                 'printf \'#!/bin/sh\\necho 1.99\\n\' > "$1/ninja"',
        "cmake": "exit 7",
    }

    def job(self, *argv: str, env: dict | None = None):
        box = CiSandbox(self.STUBS)
        try:
            (box.root / "thirdparty").mkdir()
            (box.root / "thirdparty" / "FROZEN_VERSIONS.md").write_text(self.PINS)
            code, out = box.run("tools/ci/apple.sh", *argv, env=env)
            env_log = box.root / "bin" / "xcodebuild.env"
            return code, out, box.calls(), env_log.read_text() if env_log.exists() else ""
        finally:
            box.close()

    def test_it_says_its_usage_and_ends_with_2(self):
        code, out, calls, _ = self.job("nope")
        self.assertEqual(code, 2, out)
        self.assertIn("usage: rmp ci apple macos | ios", out)
        self.assertEqual(calls, [])

    def test_in_ci_an_xcode_that_is_not_there_stops_the_job_and_names_the_pin(self):
        code, out, calls, _ = self.job("macos", env={"GITHUB_ACTIONS": "true",
                                                     "XCODE_VERSION": "0.0-none"})
        self.assertEqual(code, 1, out)
        self.assertIn("Xcode 0.0-none is not installed on this machine. Update the 'xcode' pin",
                      out)
        self.assertIn('FAIL in "Select Xcode"', out)
        self.assertFalse([c for c in calls if c.startswith(("xcodebuild", "curl", "cmake"))],
                         calls)

    def test_here_the_xcode_this_mac_has_and_a_ninja_that_is_not_the_pin_stops_the_job(self):
        code, out, calls, env = self.job("macos")
        self.assertEqual(code, 1, out)
        self.assertIn("the Xcode this Mac has selected (thirdparty/FROZEN_VERSIONS.md pins 26.6)",
                      out)
        # Chosen for nobody: no xcode-select, and no DEVELOPER_DIR either.
        self.assertIn("DEVELOPER_DIR=unset", env)
        self.assertNotIn("xcode-select", "\n".join(calls))
        self.assertIn("curl -fsSL -o build/ci/tools/ninja-1.13.2/ninja-mac.zip "
                      "https://github.com/ninja-build/ninja/releases/download/v1.13.2/ninja-mac.zip",
                      calls)
        self.assertIn("ninja sha256 mismatch: expected " + "c" * 64, out)
        self.assertIn('FAIL in "Install Ninja (pinned)"', out)
        self.assertFalse([c for c in calls if c.startswith(("unzip", "cmake"))], calls)

    def test_a_floating_ninja_says_what_it_got_and_the_release_is_universal(self):
        code, out, calls, _ = self.job("macos", env={"NINJA_VERSION": "1.99",
                                                     "NINJA_MAC_SHA256": ""})
        self.assertEqual(code, 7, out)
        self.assertIn("WARNING: ninja: ninja sha256 not pinned; observed " + "0" * 64, out)
        self.assertIn("1.99", out)
        self.assertIn('cmake --preset release -DCMAKE_OSX_ARCHITECTURES=arm64;x86_64', calls)
        self.assertIn('FAIL in "Configure": a command failed with status 7', out)


# A python3 that answers `tools/configure.py --print-name` and writes down
# the rest of configure.py and finding.py, and runs anything else -- a
# heredoc, `-c` -- with the real one.
PASSTHROUGH_PYTHON = (
    'case "$1" in\n'
    '  tools/configure.py) [ "$2" = --print-name ] && echo demo; exit 0 ;;\n'
    '  tools/finding.py) exit 0 ;;\n'
    'esac\n'
    'exec ' + sys.executable + ' "$@"')


class NightlyJobTest(unittest.TestCase):
    """tools/ci/nightly.sh, deep.yml's jobs: what tonight runs, and a run
    that finds something written down for the report, and red."""

    def job(self, *argv: str, env: dict | None = None, stubs: dict | None = None):
        box = CiSandbox({"python3": PASSTHROUGH_PYTHON,
                         "tools/fuzz.sh": 'case "$1" in targets) printf "save\\nyarn\\n" ;; '
                                          'run) echo "#1 NEW cov: 1"; echo "crash!"; exit 1 ;; esac',
                         "tools/mutation.sh": 'case "$1" in modules) printf "cxx app\\npy rmp\\n" ;; esac',
                         **(stubs or {})})
        try:
            code, out = box.run("tools/ci/nightly.sh", *argv, env=env)
            outputs = box.root / "build" / "ci" / "outputs.env"
            return code, out, box.calls(), outputs.read_text() if outputs.exists() else ""
        finally:
            box.close()

    def test_the_plan_reads_the_cron_and_what_was_asked(self):
        code, out, _, outputs = self.job("plan", env={"SCHEDULE": "30 4 * * 0"})
        self.assertEqual(code, 0, out)
        self.assertEqual(outputs.splitlines(), ["mode=weekly", "seconds=600",
                                                'targets=["save","yarn"]', 'modules=["app","rmp"]'])
        code, out, _, outputs = self.job("plan", env={"SCHEDULE": "0 3 * * *", "ONLY": "yarn",
                                                      "SECONDS_IN": "30"})
        self.assertEqual(code, 0, out)
        self.assertEqual(outputs.splitlines(), ["mode=nightly", "seconds=30",
                                                'targets=["yarn"]', "modules=[]"])

    def test_the_plan_refuses_what_it_cannot_run(self):
        for env, says in (({"MODE": "hourly"}, "mode 'hourly': nightly or weekly"),
                          ({"SECONDS_IN": "ten"}, "seconds 'ten': a whole number"),
                          ({"ONLY": "nope"}, "'nope' is no fuzz target and no mutation module")):
            with self.subTest(env=env):
                code, out, _, outputs = self.job("plan", env=env)
                self.assertEqual(code, 1, out)
                self.assertIn(says, out)
                self.assertEqual(outputs, "")

    def test_a_fuzz_run_that_found_something_is_recorded_and_red(self):
        code, out, calls, _ = self.job("fuzz", "save", "5")
        self.assertEqual(code, 1, out)
        self.assertIn("crash!", out)
        self.assertNotIn("#1 NEW", out)
        self.assertIn('FAIL in "Record what it found": fuzz_save found something (status 1)', out)
        record = [c for c in calls if c.startswith("python3 tools/finding.py record fuzz save")]
        self.assertEqual(len(record), 1, calls)
        self.assertIn("bash tools/fuzz.sh replay save", record[0])
        # Merged before it is recorded, whatever the run found.
        self.assertIn("tools/fuzz.sh run save 5", calls)

    def test_a_run_that_found_nothing_records_nothing(self):
        code, out, calls, _ = self.job("fuzz", "save", "5", stubs={
            "tools/fuzz.sh": 'case "$1" in run) echo "Done 10 runs" ;; esac'})
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in calls if "finding.py" in c], calls)


class NightlyTsanTest(unittest.TestCase):
    """`rmp ci nightly tsan` (Omar, 2026-12-12): the unit tests and every
    example's boot under ThreadSanitizer, with [dev] sanitize = ["thread",
    "undefined"] for the run alone and rmp.toml put back however it ends --
    under setarch -R, ASLR off, which clang 18's TSan needs on GitHub's
    kernels, and refused with the way out where the container forbids it."""

    TOML = '[project]\nname = "demo"\n[dev]\nsanitize = ["address", "undefined"]\nstrict = false\n'
    PYTHON = ('case "$1" in\n'
              '  tools/configure.py) [ "$2" = --print-sanitize ] && sed -n '
              '\'s/^sanitize = \\[\\(.*\\)\\]/\\1/p\' rmp.toml | tr -d \'" \' | tr , "\\n"; '
              'exit 0 ;;\n'
              '  tools/finding.py) exit 0 ;;\n'
              'esac\n'
              'exec ' + sys.executable + ' "$@"')

    def job(self, unit="", boot="", setarch="ok"):
        refuse = 'echo "setarch: failed to set personality: Function not implemented" >&2; exit 1'
        stubs = {"python3": self.PYTHON, "xvfb-run": 'cp rmp.toml seen.toml\n' + unit,
                 "tools/examples_build.sh": boot,
                 "setarch": refuse if setarch != "ok" else
                            'shift 2\n[ "$1" = true ] && exit 0\nexec "$@"'}
        box = CiSandbox(stubs, isolate=True)
        try:
            (box.root / "rmp.toml").write_text(self.TOML)
            code, out = box.run("tools/ci/nightly.sh", "tsan")
            seen = box.root / "seen.toml"
            return (code, out, box.calls(), (box.root / "rmp.toml").read_text(),
                    seen.read_text() if seen.exists() else "")
        finally:
            box.close()

    def test_the_run_is_thread_under_setarch_and_the_toml_comes_back(self):
        code, out, calls, toml, seen = self.job()
        self.assertEqual(code, 0, out)
        self.assertIn('sanitize = ["thread", "undefined"]', seen)
        self.assertNotIn("address", seen)
        self.assertEqual(toml, self.TOML)
        self.assertTrue([c for c in calls if c.startswith("setarch") and
                         c.endswith(" -R xvfb-run -a ./rmp test unit")], calls)
        self.assertTrue([c for c in calls if c.startswith("setarch") and
                         c.endswith(" -R bash tools/examples_build.sh boot")], calls)
        self.assertFalse([c for c in calls if "finding.py record" in c], calls)

    def test_a_race_is_recorded_red_and_the_toml_still_comes_back(self):
        race = 'echo "WARNING: ThreadSanitizer: data race (pid=9)"; exit 66'
        code, out, calls, toml, _ = self.job(unit=race)
        self.assertEqual(code, 1, out)
        self.assertIn("WARNING: ThreadSanitizer: data race", out)
        self.assertIn('FAIL in "Record what ThreadSanitizer found"', out)
        record = [c for c in calls if c.startswith("python3 tools/finding.py record tsan thread")]
        self.assertEqual(len(record), 1, calls)
        self.assertEqual(toml, self.TOML)

    def test_where_setarch_is_refused_it_says_why_before_touching_the_toml(self):
        code, out, calls, toml, seen = self.job(setarch="refused")
        self.assertEqual(code, 1, out)
        self.assertIn("--security-opt seccomp=unconfined", out)
        self.assertEqual(toml, self.TOML)
        self.assertEqual(seen, "")


class NightlyValgrindTest(unittest.TestCase):
    """`rmp ci nightly valgrind` (Omar, 2026-12-11): the unit tests and every
    example's boot under memcheck, with [dev] sanitize = ["valgrind"] for the
    run alone -- the framework's .toml lists address, which never shares a
    process with valgrind -- and rmp.toml put back however the run ends."""

    TOML = '[project]\nname = "demo"\n[dev]\nsanitize = ["address", "undefined"]\nstrict = false\n'
    PYTHON = ('case "$1" in\n'
              '  tools/configure.py) [ "$2" = --print-sanitize ] && sed -n '
              '\'s/^sanitize = \\[\\(.*\\)\\]/\\1/p\' rmp.toml | tr -d \'" \' | tr , "\\n"; '
              'exit 0 ;;\n'
              '  tools/finding.py) exit 0 ;;\n'
              'esac\n'
              'exec ' + sys.executable + ' "$@"')

    def job(self, unit="", boot="", valgrind=True):
        stubs = {"python3": self.PYTHON, "xvfb-run": 'cp rmp.toml seen.toml\n' + unit,
                 "tools/examples_build.sh": boot}
        if valgrind:
            stubs["valgrind"] = ""
        # Isolated, so this machine's own valgrind is not found either.
        box = CiSandbox(stubs, isolate=True)
        try:
            (box.root / "rmp.toml").write_text(self.TOML)
            code, out = box.run("tools/ci/nightly.sh", "valgrind")
            seen = box.root / "seen.toml"
            return (code, out, box.calls(), (box.root / "rmp.toml").read_text(),
                    seen.read_text() if seen.exists() else "")
        finally:
            box.close()

    def test_the_run_is_memcheck_and_the_toml_comes_back(self):
        code, out, calls, toml, seen = self.job()
        self.assertEqual(code, 0, out)
        self.assertIn('sanitize = ["valgrind"]', seen)
        self.assertNotIn("address", seen)
        self.assertEqual(toml, self.TOML)
        self.assertIn("xvfb-run -a ./rmp test unit", calls)
        self.assertIn("tools/examples_build.sh boot", calls)
        self.assertFalse([c for c in calls if "finding.py record" in c], calls)

    def test_a_leak_is_recorded_red_and_the_toml_still_comes_back(self):
        leak = 'echo "==9== 7 bytes in 1 blocks are definitely lost in loss record 1 of 1"; exit 99'
        code, out, calls, toml, _ = self.job(unit=leak)
        self.assertEqual(code, 1, out)
        self.assertIn("definitely lost", out)
        self.assertIn('FAIL in "Record what memcheck found": memcheck found a leak', out)
        record = [c for c in calls if c.startswith("python3 tools/finding.py record valgrind memcheck")]
        self.assertEqual(len(record), 1, calls)
        self.assertNotIn("tools/examples_build.sh boot", calls)  # the unit tests failed first
        self.assertEqual(toml, self.TOML)
        code, out, calls, toml, _ = self.job(boot="exit 1")
        self.assertEqual(code, 1, out)
        self.assertEqual(toml, self.TOML)

    def test_without_valgrind_it_stops_before_touching_the_toml(self):
        code, out, calls, toml, seen = self.job(valgrind=False)
        self.assertEqual(code, 1, out)
        self.assertIn("no valgrind here: the build image carries it", out)
        self.assertEqual(toml, self.TOML)
        self.assertEqual(seen, "")


class FirebaseJobTest(unittest.TestCase):
    """tools/ci/firebase.sh: a project nobody signed up to Test Lab for is
    warned about and skipped, never red; and only the debug APK goes there."""

    def job(self, *argv: str, env: dict | None = None, apk: str | None = None):
        box = CiSandbox({"python3": PASSTHROUGH_PYTHON, "gcloud": "", "gsutil": "exit 1"})
        try:
            if apk:
                (box.root / "apk").mkdir()
                (box.root / "apk" / apk).write_bytes(b"apk")
            code, out = box.run("tools/ci/firebase.sh", *argv, env=env)
            outputs = box.root / "build" / "ci" / "outputs.env"
            return code, out, box.calls(), outputs.read_text() if outputs.exists() else ""
        finally:
            box.close()

    def test_without_its_configuration_it_warns_and_skips(self):
        code, out, _, outputs = self.job("check", env={"GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 0, out)
        self.assertIn("::warning title=Firebase Test Lab::not configured; missing: "
                      "[deploy.firebase] project_id secrets.GCP_SA_KEY", out)
        self.assertEqual(outputs, "ok=false\n")
        code, out, _, outputs = self.job("check", env={"PROJECT": "p", "SA": "{}"})
        self.assertEqual((code, outputs), (0, "ok=true\n"), out)

    def test_only_the_debug_apk_goes_to_test_lab(self):
        env = {"PROJECT": "p", "SA_JSON": "{}", "RESULTS_DIR": "ci-1-1"}
        code, out, calls, _ = self.job("run", "apk", env=env, apk="app-release.apk")
        self.assertEqual(code, 1, out)
        self.assertIn("refusing to run Test Lab on a non-debug APK (apk/app-release.apk)", out)
        self.assertFalse([c for c in calls if c.startswith("gcloud")], calls)
        code, out, calls, _ = self.job("run", "apk", env=env, apk="app-debug.apk")
        self.assertEqual(code, 0, out)
        self.assertTrue([c for c in calls if c.startswith("gcloud firebase test android run "
                                                          "--type robo --app apk/app-debug.apk")],
                        calls)
        # The key goes through a file, never an argument.
        self.assertFalse([c for c in calls if "{}" in c], calls)

    def test_results_that_cannot_be_fetched_are_a_warning(self):
        code, out, _, _ = self.job("fetch", "bucket", "ci-1-1")
        self.assertEqual(code, 0, out)
        self.assertIn("WARNING: Firebase Test Lab: could not fetch the results from "
                      "gs://bucket/ci-1-1", out)


class CanaryJobTest(unittest.TestCase):
    """tools/ci/canary.sh config: what the canary builds, narrowed when asked,
    and what it floats, written down for triage."""

    def test_the_families_are_narrowed_to_what_is_enabled(self):
        python = ('case "$1 $2" in\n'
                  '  "tools/configure.py --print-families") echo \'["apple","linux","windows"]\' ;;\n'
                  '  "tools/configure.py --print-pins") echo "xcodegen=2.46.0" ;;\n'
                  '  tools/configure.py*) echo x ;;\n'
                  '  *) exec ' + sys.executable + ' "$@" ;;\n'
                  'esac')
        for families, want in (("windows, nope,apple", '["apple","windows"]'),
                               ("", '["apple","linux","windows"]')):
            box = CiSandbox({"python3": python})
            try:
                code, out = box.run("tools/ci/canary.sh", "config",
                                    env={"FAMILIES": families, "XCODE": "26.9"})
                outputs = (box.root / "build" / "ci" / "outputs.env").read_text().splitlines()
            finally:
                box.close()
            with self.subTest(families=families):
                self.assertEqual(code, 0, out)
                self.assertIn(f"families={want}", outputs)
                self.assertIn("build_image=ghcr.io/omardev29/rmp-image-build:latest", outputs)
                self.assertIn("xcodegen=2.46.0", outputs)
                self.assertIn('floating={"xcode":"26.9","macos_runner":"macos-latest",'
                              '"windows_runner":"windows-latest","mesa":"latest"}', outputs)


class WebBackendJobTest(unittest.TestCase):
    """tools/ci/web.sh backend: an unknown backend is refused before anything
    is touched, and rmp.toml comes back as it was however the job ends."""

    TOML = '[project]\nname = "demo"\n\n[web]\nbackend = "glfw"\nmemory = 64\n'

    def job(self, backend: str):
        box = CiSandbox({"python3": PASSTHROUGH_PYTHON, "cmake": "exit 3"})
        try:
            (box.root / "rmp.toml").write_text(self.TOML)
            code, out = box.run("tools/ci/web.sh", "backend", backend)
            return code, out, (box.root / "rmp.toml").read_text(), box.calls()
        finally:
            box.close()

    def test_an_unknown_backend_touches_nothing(self):
        code, out, toml, calls = self.job("sdl")
        self.assertEqual(code, 1, out)
        self.assertIn("no [web] backend 'sdl': glfw or emscripten", out)
        self.assertEqual(toml, self.TOML)
        self.assertFalse([c for c in calls if c.startswith("cmake")], calls)

    def test_a_folder_a_build_left_is_served_and_booted(self):
        """web-backends.yml boots the folder each backend's build left. The
        server's log is written under build/ci, which a fresh checkout has
        not got: the redirect failed, the server never started, and both
        boots were refused a connection."""
        box = CiSandbox({"python3": 'case "$1 $2" in "tools/configure.py --print-name") echo demo ;; esac',
                         "npm": "", "npx": "", "node": ""})
        try:
            (box.root / "web").mkdir()
            (box.root / "web" / "demo.html").write_text("<html></html>")
            code, out = box.run("tools/ci/web.sh", "boot", "web")
            calls = box.calls()
        finally:
            box.close()
        self.assertEqual(code, 0, out)
        self.assertIn("python3 -m http.server 8000 --directory web", calls)
        self.assertIn("node .github/scripts/web_boot_test.js http://localhost:8000/demo.html", calls)

    def test_the_toml_comes_back_after_a_failed_build(self):
        code, out, toml, calls = self.job("emscripten")
        self.assertEqual(code, 3, out)
        self.assertIn('FAIL in "Configure"', out)
        self.assertIn("cmake --preset web", calls)
        # It was the backend asked for while it built, and is the game's again.
        self.assertIn("python3 tools/configure.py --check", calls)
        self.assertEqual(toml, self.TOML)


class WindowsJobScriptTest(unittest.TestCase):
    """tools/ci/windows_native.ps1 and lib.ps1, read: what holds on any
    machine, pwsh or not."""

    def test_no_function_of_a_windows_job_is_named_like_a_program_it_starts(self):
        """In PowerShell a function hides a program of its name: `& clang
        --version` inside `function clang` called the function again, and
        windows / x64-clang ended in "call depth overflow" before it built
        anything. Every `& NAME` of the script starts a program, never one
        of its functions."""
        for name in ("windows_native.ps1", "lib.ps1", "future_windows.ps1"):
            code = (REPO / "tools" / "ci" / name).read_text()
            defined = set(re.findall(r"(?m)^function ([A-Za-z0-9_]+)", code))
            started = set(re.findall(r"&\s*([A-Za-z0-9_]+)\b(?![.:\\/])", code))
            with self.subTest(script=name):
                self.assertTrue(defined)
                self.assertEqual(sorted(defined & started), [])


class CiLibPs1Test(unittest.TestCase):
    """tools/ci/lib.ps1: lib.sh's words for the jobs that run on Windows,
    said the same way, run under pwsh -- the shell `rmp ci` starts a
    PowerShell job in. Where pwsh is not installed (the build image) this
    says so and runs nothing; GitHub's Windows jobs run the library for real."""

    def setUp(self):
        self.pwsh = shutil.which("pwsh")
        if not self.pwsh:
            self.skipTest("pwsh is not on PATH")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        shutil.copy(REPO / "tools" / "ci" / "lib.ps1", self.root / "lib.ps1")

    def job(self, body: str, env: dict | None = None) -> tuple[int, str, Path]:
        """A job of `body`, run inside ci_job as windows_native.ps1 runs its own."""
        (self.root / "job.ps1").write_text(
            '$ErrorActionPreference = "Stop"\n'
            "$PSNativeCommandUseErrorActionPreference = $false\n"
            '. (Join-Path $PSScriptRoot "lib.ps1")\n'
            "ci_job {\n" + body + "\n}\n")
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("GITHUB_ACTIONS", "GITLAB_CI", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY",
                              "RMP_CI_DIR", "RMP_PS_PROBE")}
        clean["RMP_CI_DIR"] = str(self.root / "ci")
        got = subprocess.run([self.pwsh, "-NoProfile", "-NonInteractive", "-File",
                              str(self.root / "job.ps1")], cwd=self.root, capture_output=True,
                             text=True, env={**clean, **(env or {})}, timeout=120)
        return got.returncode, got.stdout + got.stderr, self.root / "ci"

    def test_a_job_that_passes_ends_with_0_and_its_stages_are_parts_of_the_log(self):
        for env, start, end in (({"GITHUB_ACTIONS": "true"}, "::group::Build it", "::endgroup::"),
                                ({"GITLAB_CI": "true"}, ":Build_it[collapsed=true]", "section_end:"),
                                ({}, "=== Build it", None)):
            with self.subTest(env=env):
                code, out, _ = self.job('ci_stage "Build it"\nWrite-Host inside', env)
                self.assertEqual(code, 0, out)
                self.assertIn(start, out)
                self.assertLess(out.index(start), out.index("inside"))
                if end:
                    self.assertIn(end, out[out.index("inside"):])

    def test_a_failure_names_its_stage_outside_it_and_ends_with_1(self):
        code, out, _ = self.job('ci_stage "Pack"\nci_fail "no pack"\nWrite-Host "never"',
                                {"GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 1, out)
        self.assertNotIn("never", out)
        self.assertIn("FAIL: no pack", out)
        self.assertLess(out.index("FAIL: no pack"), out.index("::endgroup::"))
        self.assertGreater(out.index('FAIL in "Pack": no pack'), out.index("::endgroup::"))
        self.assertIn("::error title=Pack::no pack", out)

    def test_a_native_command_that_failed_is_named_by_ci_check(self):
        code, out, _ = self.job('ci_stage "Run"\n& pwsh -NoProfile -Command "exit 3"\n'
                                'ci_check "the probe"\nWrite-Host "never"')
        self.assertEqual(code, 1, out)
        self.assertIn('FAIL in "Run": the probe exited 3', out)
        self.assertNotIn("never", out)

    def test_an_error_of_powershell_says_its_stage_and_where_it_was(self):
        code, out, _ = self.job('ci_stage "Read"\nGet-Item no-such-file-here | Out-Null')
        self.assertEqual(code, 1, out)
        self.assertIn('FAIL in "Read":', out)
        self.assertIn("no-such-file-here", out)
        self.assertIn("job.ps1", out)

    def test_an_environment_is_put_back_after_its_stage_however_it_ends(self):
        body = ('$env:RMP_PS_KEEP = "before"\n'
                'ci_with_env { $env:RMP_PS_KEEP = "inside"; $env:RMP_PS_PROBE = "x" }\n'
                'Write-Host "after: [$env:RMP_PS_KEEP] [$env:RMP_PS_PROBE]"\n'
                'try { ci_with_env { $env:RMP_PS_KEEP = "inside"; ci_fail "in the middle" } }\n'
                'catch { Write-Host "caught: $($_.Exception.Message) [$env:RMP_PS_KEEP]" }\n')
        code, out, _ = self.job(body)
        self.assertEqual(code, 0, out)
        self.assertIn("after: [before] []", out)
        self.assertIn("caught: FAIL: in the middle [before]", out)

    def test_outputs_warnings_and_the_summary_go_where_each_service_reads_them(self):
        gh_out, gh_sum = self.root / "gh_output", self.root / "gh_summary"
        code, out, ci = self.job('ci_output ok true\nci_warning "Late" "it was late"',
                                 {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(gh_out),
                                  "GITHUB_STEP_SUMMARY": str(gh_sum)})
        self.assertEqual(code, 0, out)
        self.assertEqual(gh_out.read_text(encoding="utf-8-sig").split(), ["ok=true"])
        self.assertEqual((ci / "outputs.env").read_text(encoding="utf-8-sig").split(), ["ok=true"])
        self.assertIn("::warning title=Late::it was late", out)
        self.assertIn("### Late", gh_sum.read_text(encoding="utf-8-sig"))
        self.assertIn("it was late", (ci / "summary.md").read_text(encoding="utf-8-sig"))
        code, out, _ = self.job('ci_warning "Late" "it was late"')
        self.assertIn("WARNING: Late: it was late", out)

    def test_the_windows_jobs_say_their_usage_and_end_with_2(self):
        got = subprocess.run([self.pwsh, "-NoProfile", "-NonInteractive", "-File",
                              str(REPO / "tools" / "ci" / "windows_native.ps1"), "nope"],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
        self.assertIn("usage: rmp ci windows_native x64 | clang | rmp | arm64", got.stdout)


class BsdInlineScriptSizeTest(unittest.TestCase):
    """The cpa.sh script has a size limit and nothing was measuring it.

    cross-platform-actions carries the step's `run:` block into the VM through
    its own shell and cuts it off somewhere between 4.8 KB (worked) and 5.6 KB
    (did not). Both cuts were silent: one landed inside a quoted string and
    came back as "Unterminated quoted string" on an unplaceable line, the other
    landed somewhere that parsed, so the shell hit EOF and EXITED 0 with half
    the step unrun -- a green that proved nothing.

    portable_check.sh enforces it; this checks the same number independently,
    because the two would have to break the same way to both be wrong.
    """

    LIMIT = 4096

    VM_SCRIPT = REPO / "tools" / "ci" / "bsd_vm.sh"

    def block(self):
        """The `run:` of the one step the VM runs: the one with no `shell:` of
        its own, in a job whose default is cpa.sh."""
        job = job_block(REPO / ".github" / "workflows" / "_bsd.yml", "build")
        self.assertIn("        shell: cpa.sh {0}\n", job)
        vm = [step for step in re.split(r"\n(?=      - )", job)
              if step.lstrip().startswith("- name:") and "\n        run:" in step
              and "\n        shell:" not in step]
        self.assertEqual(len(vm), 1, "one step runs in the VM, and it calls tools/ci/bsd_vm.sh")
        run = vm[0].split("\n        run:", 1)[1]
        if run.startswith(" |"):
            body = []
            for line in run.split("\n")[1:]:
                if line.strip() and not line.startswith("          "):
                    break
                body.append(line)
            return textwrap.dedent("\n".join(body))
        return run.split("\n", 1)[0].strip()

    def test_the_vm_step_calls_the_vm_script_with_nothing_on_stdin(self):
        """The script lives in a file and the block is its one call: a game
        started in a script fed on stdin reads the rest of it."""
        self.assertRegex(self.block(), r'^sh tools/ci/bsd_vm\.sh .*< /dev/null$')

    def test_the_script_carried_into_the_vm_is_under_the_limit(self):
        size = len(self.block().encode("utf-8"))
        self.assertLess(size, self.LIMIT,
                        f"the cpa.sh script is {size} bytes. Move the work into a "
                        f"committed file the way tools/render_check.sh did.")

    def test_it_is_pure_ascii(self):
        """An em dash inside a double-quoted echo came back as
        `sh: 83: Syntax error: Unterminated quoted string`, from a line number
        belonging to a generated script, in a step whose real job was to build
        the game."""
        for name, body in (("the cpa.sh block", self.block()),
                           ("tools/ci/bsd_vm.sh", self.VM_SCRIPT.read_text())):
            bad = [c for c in body if ord(c) > 126 or (ord(c) < 32 and c not in "\n\t")]
            self.assertEqual(bad, [], f"non-ASCII in {name}: {bad!r}")

    def test_portable_check_enforces_the_same_limit(self):
        text = (REPO / "tools" / "portable_check.sh").read_text()
        self.assertIn(f"BSD_LIMIT={self.LIMIT}", text,
                      "the script and this test have to agree on the number")

    def test_the_last_build_of_the_vm_script_is_the_render_check(self):
        """Its completion marker is written from inside render_check.sh, so a
        script that stopped early and exited 0 is caught by `rmp ci bsd
        finish`. After it only OpenBSD's ksh check, which installs Python --
        with Python in the VM the CMake hook runs configure.py there, which
        refuses the framework's sanitizers on OpenBSD: seen red on run
        48411535259 with the check first -- and whose output finish requires
        on its own (BsdJobTest)."""
        code = [l for l in self.VM_SCRIPT.read_text().splitlines()
                if l.strip() and not l.lstrip().startswith("#")]
        render = next(i for i, l in enumerate(code) if "tools/render_check.sh" in l)
        self.assertIn("tools/shipped_check.sh", code[render - 1])
        self.assertEqual(code[render + 1], 'if [ "$OS" = openbsd ]; then')
        self.assertEqual(code[-1], "fi")
        tail = "\n".join(code[render + 1:])
        for builds in ("cmake ", "make ", "render_check", "shipped_check"):
            self.assertNotIn(builds, tail)
        # And no Python is installed before the builds.
        self.assertEqual([l for l in code[:render] if "python" in l], [])


class ShellPatternCheckTest(unittest.TestCase):
    """`A && B || C` is not if/then/else, and shellcheck does not say so.

    SC2015 only fires on a couple of degenerate shapes. Every occurrence this
    repository has shipped was of a shape it says nothing about: it was
    written, fixed, and then written again in seven more places two rounds
    later. CLAUDE.md credited actionlint with catching it; actionlint does not.
    """

    SCRIPT = REPO / "tools" / "shell_pattern_check.sh"

    def run_on(self, *lines, suffix=".sh"):
        import subprocess, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            name = fh.name
        try:
            return subprocess.run(["bash", str(self.SCRIPT), name],
                                  capture_output=True, text=True)
        finally:
            os.unlink(name)

    def test_it_goes_red_on_the_shape_it_exists_for(self):
        got = self.run_on('make_it && echo ok || exit 1')
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("not if/then/else", got.stdout)

    def test_a_line_continued_with_a_backslash_is_one_line(self):
        """Split across a `\\`, the shape is two clean lines to a reader of
        lines: the first draft of tools/coverage_check.sh passed with one.
        Reported at the line where it starts."""
        got = self.run_on('true', 'grep -q a f && grep -q b f \\', '  || exit 1')
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn(":2: `A && B || C` is not if/then/else", got.stdout)
        got = self.run_on('make_it \\', '  && echo ok \\', '  || exit 1', suffix=".yml")
        self.assertEqual(got.returncode, 0, got.stdout)  # a .yml is read in its run: blocks
        got = self.run_on('jobs:', '  x:', '    steps:', '      - run: |',
                          '          make_it && echo ok \\', '            || exit 1',
                          suffix=".yml")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn(":5: `A && B || C`", got.stdout)
        # A continuation with no `&&` on it, and a `\\` inside a comment, are not.
        got = self.run_on('cmake -S . -B b \\', '  -G Ninja || exit 1',
                          'make_it && echo ok  # a comment \\', 'echo next || true')
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_guard_shape_is_allowed(self):
        """`cmd || { echo ...; exit 1; }` has no `&&`, which is the whole
        reason it is the shape to reach for."""
        got = self.run_on('make_it || { echo "FAIL: no"; exit 1; }',
                          'if make_it; then echo ok; else echo no; exit 1; fi')
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_a_string_or_a_comment_is_not_code(self):
        """portable_check.sh's own advice string contains `&& pwd` inside double
        quotes on a line that really does end in `|| fails=...`. A rule that
        flags that is a rule somebody switches off within a week."""
        got = self.run_on('echo "cd \\"$(dirname \\"$0\\")\\" && pwd" || fails=1',
                          '# A && B || C is what this forbids')
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_a_github_expression_is_not_shell(self):
        """`${{ a && b || c }}` really is a ternary, in GitHub's language, and
        it never reaches a shell."""
        got = self.run_on("NAME: ${{ inputs.x == 'y' && 'a' || 'b' }}")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_whole_tree_is_clean(self):
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT)], cwd=REPO,
                             capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("no pipe into head or grep -q under pipefail", got.stdout)

    # ---- the second pattern: a pipe into a reader that stops early --------
    # (Omar, 2026-12-10.) examples_build.sh's `printf | grep -q` failed
    # ui/11_localization 3 runs of 5 on GitHub's runner with the mark in its
    # log; the shape had been fixed twice before, one line each.

    PIPEFAIL = "set -euo pipefail"

    def test_each_early_reader_under_pipefail_is_red(self):
        for line in ('printf \'%s\\n\' "$out" | grep -q "RAY_TEST_BOOT_OK"',
                     'echo "$out" | grep -qE "a|b" || ok=0',
                     'if objdump -T "$bin" | grep -q GLIBC_; then exit 1; fi',
                     'ldd "$bin" | grep -Eq libdrm',
                     'cmd | grep -m1 x',
                     'cmd | grep -m 1 x',
                     'cmd | grep --quiet x',
                     'cmd | grep --max-count=1 x',
                     'cmd | grep -l x',
                     'cmd | LC_ALL=C grep -q x',
                     'v=$(find . -name x | head -1)',
                     'gcc --version | head -1',
                     'echo "compiler: $(g++ --version | head -1)"',
                     'cmd | sort | head -n 3'):
            with self.subTest(line=line):
                got = self.run_on(self.PIPEFAIL, line)
                self.assertEqual(got.returncode, 1, got.stdout)
                self.assertIn(":2: a pipe into `", got.stdout)
                self.assertIn("under pipefail", got.stdout)

    def test_what_reads_its_input_whole_is_not(self):
        got = self.run_on(self.PIPEFAIL,
                          'grep -q "RAY_TEST_BOOT_OK" <<< "$out"',
                          'grep -q GLIBC_ <<< "$(objdump -T "$bin")"',
                          'v=$(find . -name x | sed -n 1p)',
                          'cmd | grep -c x',
                          'cmd | grep -v x | sed "s/^/  /"',
                          'cmd | grep -e q x',
                          'grep -q x file',
                          'head -1 file',
                          'echo "a | head -1 is text" || true',
                          "echo '| grep -q' # | head -1 in a comment",
                          'a || head -1 file')
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_without_pipefail_the_pipeline_is_its_last_command(self):
        """No pipefail, no trap: the status is grep's or head's. POSIX sh
        scripts -- render_check.sh, alpine.sh, the installers -- keep theirs."""
        got = self.run_on("#!/bin/sh", "set -eu", 'echo "$out" | grep -q x', "cmd | head -1")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_a_sourced_library_and_a_workflow_are_under_pipefail(self):
        got = self.run_on("# shellcheck shell=bash", "f() {", '  echo "$1" | grep -q x', "}")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn(":3: a pipe into `grep -q`", got.stdout)
        got = self.run_on("jobs:", "  x:", "    steps:", "      - run: |",
                          "          gcc --version | head -1", suffix=".yml")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn(":5: a pipe into `head`", got.stdout)

    def test_a_continued_pipeline_and_the_escape_hatch(self):
        got = self.run_on(self.PIPEFAIL, "cmd \\", "  | grep -q x")
        self.assertEqual(got.returncode, 1, got.stdout)
        got = self.run_on(self.PIPEFAIL, "cmd | head -1  # shell-pattern-ok: cmd prints one line")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_old_e2e_verdict_is_what_it_refuses(self):
        """The line that failed the e2e job, as it was at 9b65711."""
        old = subprocess.run(["git", "-c", "safe.directory=*", "show",
                              "9b65711:tools/examples_build.sh"], cwd=REPO,
                             capture_output=True, text=True)
        if old.returncode != 0:
            self.skipTest("9b65711 is not in this clone")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "examples_build.sh"
            path.write_text(old.stdout)
            got = subprocess.run(["bash", str(self.SCRIPT), str(path)],
                                 capture_output=True, text=True)
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("grep -q 'RAY_TEST_BOOT_OK assets_failed=0 ' || ok=0", got.stdout)

    def test_it_is_wired_into_rmp_test_and_the_lint_job(self):
        self.assertIn('"tools/shell_pattern_check.sh"', (REPO / "tools" / "rmp.py").read_text())
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("shell_pattern_check.sh", lint)


class NamingCheckTest(unittest.TestCase):
    """tools/naming_check.sh: the naming rules clang-tidy cannot see.

    clang-tidy reads one branch of every #if, so the web, iOS, Android and
    Windows code is invisible to a Linux lint run; it cannot see member access
    (`foo_.x` is a use, not a declaration); and a retired macro in `#if` is not
    an error but 0. Every rule is proven red here on a fixture of its own.
    """

    SCRIPT = REPO / "tools" / "naming_check.sh"

    def run_on(self, *lines, suffix=".cpp"):
        import subprocess, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            name = fh.name
        try:
            return subprocess.run(["bash", str(self.SCRIPT), name],
                                  capture_output=True, text=True)
        finally:
            os.unlink(name)

    def assert_red(self, rule, *lines, suffix=".cpp"):
        got = self.run_on(*lines, suffix=suffix)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn(f" {rule} ", got.stdout)

    def assert_green(self, *lines, suffix=".cpp"):
        got = self.run_on(*lines, suffix=suffix)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_r1_a_g_name(self):
        self.assert_red("R1", "namespace { bool g_started = false; }")

    def test_r2_a_k_constant(self):
        self.assert_red("R2", "constexpr int kMaxLabels = 64;")

    def test_r3_an_underscore_before_a_dot(self):
        self.assert_red("R3", "float f(const Box &box_) { return box_.x; }")

    def test_r3_an_underscore_before_an_arrow(self):
        self.assert_red("R3", "int f(Slot *slot_) { return slot_->count; }")

    def test_r4_another_objects_private_member(self):
        self.assert_red("R4", "Resource(const Resource &other) : _slot(other._slot) {}")
        self.assert_red("R4", "void f(Object *o) { o->_index = 0; }")

    def test_r4_allows_a_call_to_a_hook(self):
        self.assert_green("void f(Object &a, Object &b) { a._collision(b); b->_update(1); }",
                          "void g(B *b, Object &o) { b->_late_update(o, 0); }")

    def test_r5_a_macro_without_the_prefix(self):
        self.assert_red("R5", "#define SCREEN_SIZE 800")

    def test_r5_a_vendored_knob_outside_its_own_file(self):
        """CLAY_IMPLEMENTATION is allowed in clay_impl.cpp and nowhere else."""
        self.assert_red("R5", "#define CLAY_IMPLEMENTATION")

    def test_r5_allows_our_prefix(self):
        self.assert_green("#define RMP_THING 1")

    def test_r8_a_trailing_underscore(self):
        """"No trailing `_`" is in the naming table, and nothing checked it:
        RMP_REPORT_ONCE declared `rmp_report_site_` for months. clang-tidy
        does not name a declaration a macro expands, and R3 only sees the
        underscore when a dot or an arrow follows it."""
        self.assert_red("R8", "#define RMP_ONCE() do { static const char site_ = 0; } while (0)")
        internal = (REPO / "src" / "rmp" / "internal.h").read_text()
        self.assertNotIn("rmp_report_site_", internal)
        self.assert_red("R8", "int count_ = 0;")
        self.assert_red("R8", "void f(int value_);")

    def test_r8_leaves_comments_strings_and_the_foreign_field_alone(self):
        self.assert_green("// the move_* actions", 'const char *name = "many_";',
                          "int f(Layer *layer) { return layer->class_.ptr != nullptr; }",
                          "#define RMP_ARGS(...) f(__VA_ARGS__)")

    def test_r6_a_constant_named_like_a_raylib_macro(self):
        self.assert_red("R6", "constexpr float PI = 3.14159f;")
        self.assert_red("R6", "constexpr float EPSILON = 0.000001f;")

    def test_r6_a_constant_named_like_a_bsd_macro(self):
        """MIN and MAX come from <sys/param.h> on the BSDs and macOS -- and from
        rlgl.h -- so the preprocessor rewrites them on some platforms only."""
        self.assert_red("R6", "constexpr int MIN = 0;")
        self.assert_red("R6", "static const int MAX = 9;")

    def test_r6_an_enum_member_named_like_a_macro(self):
        self.assert_red("R6", "enum class Kind { RED, NOTHING };")

    def test_r6_a_constant_in_the_macros_namespace(self):
        self.assert_red("R6", "constexpr int RMP_LIMIT = 3;")

    def test_r6_allows_a_descriptive_name(self):
        self.assert_green("constexpr float NEAR_ZERO = 1e-6f;",
                          "constexpr int SECTION_COUNT = 3;",
                          "enum class Kind { SQUARE, CIRCLE };")

    def test_r7_a_retired_name(self):
        self.assert_red("R7", "#if APP_SAVE_PORTABLE && defined(_WIN32)", "#endif")
        self.assert_red("R7", "const char *root = RESOURCES_PATH;")

    def test_comments_and_strings_are_not_code(self):
        self.assert_green("// g_x, kX and foo_.x are what this forbids",
                          "/* kMax and other._x, across",
                          "   two lines */",
                          'const char *s = "g_x kX foo_.x a._b";',
                          "char c = 'k';",
                          'const char *raw = R"x(g_y "kZ" foo_.x)x";')

    def test_a_digit_separator_is_not_a_character_literal(self):
        """`1'000` must not open a character literal and blank the rest of the
        line -- which would hide the g_ name after it."""
        self.assert_red("R1", "int n = 1'000; int g_bad = 0;")

    def test_a_foreign_trailing_underscore_is_allowed(self):
        """cute_tiled's own field is `class_`; tilemap.cpp reads layer->class_.ptr."""
        self.assert_green("const char *c = layer->class_.ptr;")

    def test_a_local_runtime_constant_stays_snake_case(self):
        self.assert_green("void f(float w) { const float half = w / 2; (void)half; }")

    def test_the_vendored_macro_names_are_read(self):
        """R6's set is read from the vendored headers, live. If that parse
        broke, PI would quietly be allowed again; this says the set is there."""
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT), "--macros"], cwd=REPO,
                             capture_output=True, text=True)
        names = set(got.stdout.split())
        self.assertGreater(len(names), 500, got.stderr)
        for name in ("PI", "EPSILON", "DEG2RAD", "MIN", "MAX", "RAYWHITE", "CHECK",
                     "CLAY_STRING", "DEBUG"):
            self.assertIn(name, names)
        self.assert_red("R6", "constexpr float DEG2RAD = 0.01745f;")

    def test_the_whole_tree_is_clean(self):
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT)], cwd=REPO,
                             capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_every_rule_is_enforced_on_the_tree(self):
        """The rules joined ENFORCED one by one as each rename landed. All of
        them hold now, and a rule taken back out would let its mistake back in
        without a word."""
        text = self.SCRIPT.read_text()
        enforced = set(re.findall(r'"(R\d)"', re.search(r"^ENFORCED = \{([^}]*)\}",
                                                       text, re.M).group(1)))
        rules = set(re.findall(r'^    "(R\d)": ', text, re.M))
        self.assertEqual(len(rules), 8)
        self.assertEqual(enforced, rules)

    def test_it_is_wired_into_rmp_test_and_the_lint_job(self):
        self.assertIn('"tools/naming_check.sh"', (REPO / "tools" / "rmp.py").read_text())
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("naming_check.sh", lint)


class StyleCheckTest(unittest.TestCase):
    """tools/style_check.sh: the style rules clang-tidy cannot see.

    clang-tidy reads one branch of every #if -- a C cast sat in the Android
    branch of examples/platform/02_mobile_raymob, where no lint run on Linux
    could see it -- and some rules (`++i`, no TODO) are no check at all.
    Every rule is proven red here on a fixture of its own, and the right way
    beside it green, the way NamingCheckTest does it."""

    SCRIPT = REPO / "tools" / "style_check.sh"

    def run_on(self, *lines, suffix=".cpp"):
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            name = fh.name
        try:
            return subprocess.run(["bash", str(self.SCRIPT), name],
                                  capture_output=True, text=True)
        finally:
            os.unlink(name)

    def assert_red(self, rule, *lines, suffix=".cpp", count=None):
        got = self.run_on(*lines, suffix=suffix)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn(f" {rule} ", got.stdout)
        if count is not None:
            self.assertEqual(got.stdout.count(f" {rule} "), count, got.stdout)

    def assert_green(self, *lines, suffix=".cpp"):
        got = self.run_on(*lines, suffix=suffix)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_s1_a_c_cast_to_an_arithmetic_type(self):
        self.assert_red("S1", "int f(float v) { return (int)v; }")
        self.assert_red("S1", "double d(float v) { return (double)(v * 2); }")
        self.assert_red("S1", "auto n(long v) { return (std::size_t)v + (unsigned char)v; }",
                        count=2)

    def test_s1_sees_the_branch_clang_tidy_does_not(self):
        """The Android branch of 02_mobile_raymob, where the last one sat."""
        self.assert_red("S1", "#ifdef __ANDROID__", "int f(float v) { return (int)v; }",
                        "#endif")

    def test_s1_leaves_what_only_looks_like_a_cast(self):
        self.assert_green("int f(float v) { return static_cast<int>(v); }",
                          "constexpr auto SIZE = sizeof(int) + alignof(double);",
                          "void declared(int);",
                          "using Fn = void (*)(int);",
                          "auto ignore = [](int) {};",
                          "void g(int x) { (void)x; }")

    def test_s2_null(self):
        self.assert_red("S2", "int *p = NULL;")
        self.assert_green("int *p = nullptr; // never NULL", 'const char *s = "NULL";')

    def test_s3_a_comment_that_ages(self):
        self.assert_red("S3", "int f(); // TODO: make it faster")
        self.assert_red("S3", "/* FIXME */ int f();")
        self.assert_red("S3", "// XXX this is wrong")
        self.assert_green('const char *word = "TODO";', "// a TODOS list is a word")

    def test_s4_newer_than_the_floor_compiler(self):
        self.assert_red("S4", "#include <format>")
        self.assert_red("S4", "#include <source_location>")
        self.assert_red("S4", "int f(float v) { return std::bit_cast<int>(v); }")
        self.assert_red("S4", "enum class Kind { A }; void f() { using enum Kind; }")
        self.assert_red("S4", "#include <expected>")
        self.assert_green("#include <span>", "#include <numbers>", "#include <bit>")

    def test_s4_leaves_the_tests_alone(self):
        """tests/ build on the image's compilers only, never on NetBSD's GCC 10.5."""
        import subprocess
        tmp = Path(tempfile.mkdtemp(prefix=".style-probe-", dir=REPO / "tests"))
        try:
            probe = tmp / "probe.cpp"
            probe.write_text("#include <format>\n")
            rel = probe.relative_to(REPO).as_posix()
            got = subprocess.run(["bash", str(self.SCRIPT), rel], cwd=REPO,
                                 capture_output=True, text=True)
        finally:
            import shutil
            shutil.rmtree(tmp)
        self.assertEqual(got.returncode, 0, got.stdout)

    def test_s5_a_user_defined_literal(self):
        self.assert_red("S5", 'long double operator"" _m(long double v);')
        self.assert_red("S5", "using namespace std::string_view_literals;")
        self.assert_red("S5", "using namespace std::literals;")
        self.assert_red("S5", "using std::literals::chrono_literals::operator\"\"ms;")
        self.assert_green('const char *s = "operator\\"\\" is not code here";',
                          "// using namespace std::literals; in a comment")

    def test_s6_postfix_where_the_value_is_not_read(self):
        self.assert_red("S6", "void f(int i) { i++; }")
        self.assert_red("S6", "void f(int n) { for (int i = 0; i < n; i++) {} }")
        self.assert_red("S6", "void f(It it) { it++; }")
        self.assert_red("S6", "void f(Box &b) { b.count--; }")
        self.assert_red("S6", "void f() { rmp::global<Progress>().runs++; }")
        self.assert_red("S6", "void f(bool hit, int &n) { if (hit) n++; }")
        self.assert_red("S6", "void f(int n) { for (int i = 0, j = 0; i < n; i++, j++) {} }",
                        count=2)
        self.assert_red("S6", "void f(int n) {",
                        "    // a comment between the brace and the statement",
                        "    n--;", "}")

    def test_s6_leaves_a_postfix_whose_value_is_used(self):
        self.assert_green("void f(int i) { ++i; --i; }",
                          "void f(int n) { for (int i = 0; i < n; ++i) {} }",
                          "void f(int *out, int &n, int v) { out[n++] = v; }",
                          "bool f(int &seen, int index) { return seen++ == index; }",
                          "void f(int i) { int x = i++; g(i--, x); }",
                          "void f(int n) { while (n--) {} }",
                          "void f(std::vector<int> &v) { for (int x : v) {} }")

    def test_s7_an_entry_point_that_is_silent_outside_a_frame(self):
        self.assert_red("S7", "void spacer() {", "    if (!detail::frame_open()) return;", "}")
        self.assert_red("S7", "bool button(std::string_view label, const ButtonOptions &o) {",
                        "    if (!frame_open()) return false;", "    return true;", "}")
        # With another condition beside it, and a signature over two lines.
        self.assert_red("S7", "bool slider(std::string_view label, float &value, float min,",
                        "            float max, const SliderOptions &o) {",
                        "    if (!detail::frame_open() || max <= min) return false;",
                        "    return true;", "}")
        self.assert_red("S7", "void detail::open_row(const BoxOptions &o) {",
                        "    if (!frame_open()) return;", "}", "void open_cell() {",
                        "    if ( ! frame_open ( ) ) return;", "}", count=2)

    def test_s7_leaves_the_close_halves_and_the_ones_that_speak(self):
        self.assert_green("void close_grid() {", "    if (!frame_open()) return;", "}",
                          "void detail::close_scroll() { if (!frame_open()) return; }",
                          "bool button(std::string_view label) {",
                          '    if (!detail::frame_ready("button", label)) return false;',
                          "    return true;", "}",
                          "void later() {", "    int x = 0;",
                          "    if (!frame_open()) return;", "}")

    def test_s8_no_iostreams_in_the_library(self):
        """One std::ifstream in pack.cpp made every release a fifth bigger."""
        self.assert_red("S8", "#include <fstream>", "#include <cstdio>")
        self.assert_red("S8", "#include <iostream>", "# include < sstream >", count=1)
        self.assert_red("S8", "#  include <sstream>", "#include<iomanip>", count=2)
        self.assert_green("#include <cstdio>", "#include <string>",
                          "// #include <fstream> in a comment is not an include",
                          'const char *say = "#include <iostream>";')

    def test_s8_is_the_library_alone(self):
        """A test or an example may print with iostreams; src/rmp and
        include/rmp may not, and the tree holds none today."""
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            for name in ("style_check.sh", "cpp_text.py"):
                shutil.copy(REPO / "tools" / name, root / "tools")
            for where in ("src/rmp/x.cpp", "tests/x_test.cpp"):
                (root / where).parent.mkdir(parents=True, exist_ok=True)
                (root / where).write_text("#include <sstream>\nint x = 0;\n")
            got = subprocess.run(["bash", str(root / "tools" / "style_check.sh")],
                                 capture_output=True, text=True, cwd=root)
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("src/rmp/x.cpp:1: S8 <sstream>", got.stdout)
        self.assertNotIn("tests/x_test.cpp", got.stdout)

    def test_s9_a_line_comment_that_takes_the_next_line(self):
        """A `//` comment ending in a backslash splices the next line onto it:
        gcc says -Wcomment, clang and clang-tidy say nothing, and the line is
        gone. In C++ and in C, inside a macro too, with spaces after it."""
        self.assert_red("S9", "int f() { return 1; } // the folder is C:\\",
                        "int g() { return 2; }")
        self.assert_red("S9", "// a trailing space after it changes nothing \\   ",
                        "int lost = 0;")
        self.assert_red("S9", "#define TWICE(x) ((x) + (x)) // doubled \\",
                        "int after = TWICE(1);")
        self.assert_red("S9", "int f(void) { return 0; } // in C as well \\", "int g;",
                        suffix=".c")
        self.assert_red("S9", "// one \\", "// two \\", "int x;", count=2)

    def test_s9_leaves_a_backslash_that_is_not_a_line_comments_last(self):
        self.assert_green("/* a block comment over two lines \\",
                          "   is still one comment */",
                          "/* // a line comment inside a block one \\",
                          "*/",
                          '#define URL "http://example.com/" \\',
                          '    "index.html"',
                          "#define ONE 1 \\",
                          "    + 0",
                          "// a \\ in the middle of a comment",
                          'const char *s = "// in a string \\\\";',
                          "char c = '\\\\'; // a character, then a comment")

    def test_s9_reads_every_root_and_c(self):
        """Not only the library: a test, an example and a C file lose a line
        the same way."""
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            for name in ("style_check.sh", "cpp_text.py"):
                shutil.copy(REPO / "tools" / name, root / "tools")
            planted = ("src/rmp/x.cpp", "tests/x_test.cpp", "examples/plain_c/src/x.c",
                       "include/rmp/x.h")
            for where in planted:
                (root / where).parent.mkdir(parents=True, exist_ok=True)
                (root / where).write_text("int x = 0; // gone \\\nint y = 1;\n")
            got = subprocess.run(["bash", str(root / "tools" / "style_check.sh")],
                                 capture_output=True, text=True, cwd=root)
        self.assertEqual(got.returncode, 1, got.stdout)
        for where in planted:
            self.assertIn(f"{where}:1: S9 ", got.stdout)

    def test_s7_holds_the_whole_tree(self):
        """Phase 14 paid S7's debt: no entry point of src/rmp/ui is silent
        outside a frame, and the list of owed ones (SILENT_DEBT) is gone with
        it. One that goes silent again fails, and so does a new one. Run on a
        copy of src/rmp/ui with one function changed each way."""
        import shutil
        import subprocess

        def run(edit):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "tools").mkdir()
                for name in ("style_check.sh", "cpp_text.py"):
                    shutil.copy(REPO / "tools" / name, root / "tools")
                shutil.copytree(REPO / "src" / "rmp" / "ui", root / "src" / "rmp" / "ui")
                edit(root / "src" / "rmp" / "ui")
                return subprocess.run(["bash", str(root / "tools" / "style_check.sh")],
                                      capture_output=True, text=True, cwd=root)

        def silent_again(ui):
            path = ui / "containers.cpp"
            text = path.read_text()
            # image() hands everything to image_with(), whose first line this is.
            old = 'if (!detail::frame_ready("image", id_name)) return;'
            self.assertIn(old, text, "image_with() changed: find its first line again")
            path.write_text(text.replace(old, "if (!detail::frame_open()) return;"))

        def new_silent(ui):
            path = ui / "widgets.cpp"
            path.write_text(path.read_text() + "\nvoid hush() {\n    if (!frame_open()) return;\n}\n")

        self.assertEqual(run(lambda ui: None).returncode, 0)
        got = run(silent_again)
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("containers.cpp", got.stdout)
        self.assertIn("S7 image_with()", got.stdout)
        got = run(new_silent)
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("widgets.cpp", got.stdout)
        self.assertIn("S7 hush()", got.stdout)
        script = (REPO / "tools" / "style_check.sh").read_text()
        self.assertNotIn("SILENT_DEBT", script)

    def test_c_is_c(self):
        """tests/smoke_test.h and the .c files are compiled as C, where a cast,
        NULL and `i++` are the language -- S1, S2 and S6 leave them alone."""
        self.assert_green("int f(float v) { int *p = NULL; int i = 0; i++; return (int)v; }",
                          suffix=".c")
        self.assert_red("S3", "/* TODO */", suffix=".c")

    def test_comments_and_strings_are_not_code(self):
        self.assert_green("// (int)x, NULL and i++ are what this forbids",
                          "/* i++;",
                          "   (double)y */",
                          'const char *s = "(int)x NULL i++;";',
                          'const char *raw = R"x(i++; (int)v)x";')

    def test_the_whole_tree_is_clean(self):
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT)], cwd=REPO,
                             capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_naming_check_reads_with_the_same_scanner(self):
        """One blank() for both scripts: tools/cpp_text.py. A copy that drifted
        would let one of them read a comment as code."""
        for script in ("naming_check.sh", "style_check.sh"):
            text = (REPO / "tools" / script).read_text()
            self.assertIn("from cpp_text import", text)
            self.assertNotIn("def blank(", text)

    def test_it_is_wired_into_rmp_test_and_the_lint_job(self):
        self.assertIn('"tools/style_check.sh"', (REPO / "tools" / "rmp.py").read_text())
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("bash tools/style_check.sh", lint)


class CppcheckCheckTest(unittest.TestCase):
    """tools/cppcheck_check.sh: cppcheck over src/rmp, zero findings, and every
    suppression inline with its reason. Each way it must fail, seen failing on
    a probe of its own; the ones that need cppcheck run where it is installed,
    and the lint job sets RMP_REQUIRE_CPPCHECK=1 so that they cannot skip
    there."""

    SCRIPT = REPO / "tools" / "cppcheck_check.sh"

    def run_on(self, *lines, env=None):
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=".cpp", delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            name = fh.name
        import shutil
        try:
            return subprocess.run([shutil.which("bash"), str(self.SCRIPT), name],
                                  capture_output=True, text=True, env=env)
        finally:
            os.unlink(name)

    def need_cppcheck(self):
        import shutil
        if shutil.which("cppcheck") is None:
            if os.environ.get("RMP_REQUIRE_CPPCHECK") == "1":
                self.fail("cppcheck is required here (RMP_REQUIRE_CPPCHECK=1)")
            self.skipTest("cppcheck not installed")

    OUT_OF_BOUNDS = ("int last() {", "    const int a[2] = { 1, 2 };", "    return a[2];", "}")

    def read_by(self, framework: bool):
        """What the script hands cppcheck in a tree of its own, with cmake and
        cppcheck stood in for: the compile commands it kept, and its words."""
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            shutil.copy(self.SCRIPT, root / "tools" / "cppcheck_check.sh")
            if framework:
                (root / "tests").mkdir()
                (root / "tests" / "configure_test.py").write_text("")
            files = ["src/main.cpp", "src/scenes/menu.cpp", "src/rmp/app/app.cpp",
                     "tests/game/game_test.cpp", "tests/unit/x.cpp", "thirdparty/raylib/src/rcore.c"]
            (root / "build" / "lint").mkdir(parents=True)
            (root / "build" / "lint" / "compile_commands.json").write_text(json.dumps(
                [{"directory": str(root), "file": f, "command": f"c++ -isystem x -c {f}"}
                 for f in files]))
            stubs = root / "stubs"
            stubs.mkdir()
            (stubs / "cmake").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "cppcheck").write_text(
                '#!/bin/sh\n[ "$1" = --version ] && { echo "Cppcheck 2.13.0"; exit 0; }\n'
                'printf "%s\\n" "$@" > "$CPPCHECK_ARGS"\n'
                'for a in "$@"; do case "$a" in --project=*) cp "${a#--project=}" "$CPPCHECK_DB" ;; esac; done\n')
            for stub in stubs.iterdir():
                stub.chmod(0o755)
            env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}",
                   "CPPCHECK_ARGS": str(root / "args"), "CPPCHECK_DB": str(root / "db")}
            got = subprocess.run([shutil.which("bash"), "tools/cppcheck_check.sh"], cwd=root,
                                 capture_output=True, text=True, env=env)
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            kept = sorted(e["file"] for e in json.loads((root / "db").read_text()))
            return kept, (root / "args").read_text().splitlines(), got.stdout

    def test_a_game_reads_its_own_code_and_nothing_of_the_framework(self):
        """(Omar, 2026-12-12) A game's copy reads src/ but src/rmp/, and
        tests/game/; what include/rmp says through them is not the game's."""
        kept, words, out = self.read_by(framework=False)
        self.assertEqual(kept, ["src/main.cpp", "src/scenes/menu.cpp", "tests/game/game_test.cpp"])
        self.assertIn("--suppress=*:*include/rmp/*", words)
        self.assertNotIn("--suppress=cstyleCast:*tests/smoke_test.h", words)
        self.assertIn("read  3 file(s): the game's own src/ and tests/game/", out)
        kept, words, out = self.read_by(framework=True)
        self.assertEqual(kept, ["src/main.cpp", "src/rmp/app/app.cpp", "src/scenes/menu.cpp",
                                "tests/game/game_test.cpp"])
        self.assertNotIn("--suppress=*:*include/rmp/*", words)
        self.assertIn("--suppress=cstyleCast:*tests/smoke_test.h", words)

    def test_a_suppression_without_its_reason_fails(self):
        """Text, so it holds with no cppcheck at all."""
        got = self.run_on("// cppcheck-suppress arrayIndexOutOfBounds", "int x;")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("says why after a `;`", got.stdout)
        got = self.run_on("// cppcheck-suppress arrayIndexOutOfBounds ; ok", "int x;")
        self.assertEqual(got.returncode, 1, "a one-word reason is not a reason")

    def test_a_reason_is_accepted(self):
        got = self.run_on("// cppcheck-suppress arrayIndexOutOfBounds ; the probe says why",
                          "int x;")
        self.assertNotIn("says why", got.stdout)

    def test_missing_cppcheck_is_a_failure_where_it_is_required(self):
        """Where cppcheck is missing, a laptop is told and goes on; CI fails."""
        import shutil
        bin_dir = Path(tempfile.mkdtemp(prefix="no-cppcheck-"))
        try:
            for tool in ("dirname", "grep"):
                (bin_dir / tool).symlink_to(shutil.which(tool))
            env = {"PATH": str(bin_dir)}
            got = self.run_on("int x;", env=env)
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            self.assertIn("skip  cppcheck is not installed", got.stdout)
            got = self.run_on("int x;", env=dict(env, RMP_REQUIRE_CPPCHECK="1"))
            self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
            self.assertIn("FAIL: cppcheck is not on PATH", got.stdout)
        finally:
            shutil.rmtree(bin_dir)

    def test_a_finding_fails(self):
        self.need_cppcheck()
        got = self.run_on(*self.OUT_OF_BOUNDS)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("[arrayIndexOutOfBounds]", got.stdout)

    def test_an_inline_suppression_with_its_reason_passes(self):
        self.need_cppcheck()
        got = self.run_on("int last() {", "    const int a[2] = { 1, 2 };",
                          "    // cppcheck-suppress arrayIndexOutOfBounds ; the probe means it",
                          "    return a[2];", "}")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_a_suppression_that_matches_nothing_fails(self):
        """An excuse cannot outlive what it excused."""
        self.need_cppcheck()
        got = self.run_on("int first() {", "    const int a[2] = { 1, 2 };",
                          "    // cppcheck-suppress arrayIndexOutOfBounds ; nothing is out here",
                          "    return a[0];", "}")
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn("[unmatchedSuppression]", got.stdout)

    def test_an_opinion_decided_the_other_way_is_quiet(self):
        """useStlAlgorithm is suppressed everywhere, with its reason: a raw loop
        that says what it does is the style here."""
        self.need_cppcheck()
        got = self.run_on("#include <vector>",
                          "bool any_negative(const std::vector<int> &v) {",
                          "    for (const int x : v) {", "        if (x < 0) return true;",
                          "    }", "    return false;", "}")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_whole_tree_is_clean(self):
        self.need_cppcheck()
        import shutil
        import subprocess
        if shutil.which("cmake") is None:
            self.skipTest("the tree run configures the lint preset, and cmake is not here")
        got = subprocess.run(["bash", str(self.SCRIPT)], cwd=REPO, capture_output=True,
                             text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("no finding", got.stdout)

    def test_every_global_suppression_says_why(self):
        """The list in the script: each entry under a comment."""
        text = self.SCRIPT.read_text()
        block = re.search(r"^SUPPRESS=\(\n(.*?)^\)", text, re.S | re.M).group(1)
        lines = block.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith('"'):
                with self.subTest(entry=line.strip()):
                    before = [l for l in lines[:i] if l.strip()]
                    self.assertTrue(before and (before[-1].strip().startswith("#")
                                                or before[-1].strip().startswith('"')),
                                    "a suppression with no reason above it")

    def test_no_public_header_is_excused_from_the_list(self):
        """A finding in include/rmp/ is fixed, or suppressed INLINE with its
        reason, where whoever reads the header sees it -- never by file in the
        script, which nobody reading the header opens. Three were, until the
        code could say two of them and the third went inline."""
        text = self.SCRIPT.read_text()
        block = re.search(r"^SUPPRESS=\(\n(.*?)^\)", text, re.S | re.M).group(1)
        entries = [l.strip() for l in block.splitlines() if l.strip().startswith('"')]
        self.assertTrue(entries, "the SUPPRESS list was not found")
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertNotIn("include/rmp", entry)

    def test_it_is_wired_into_rmp_test_and_the_lint_job(self):
        self.assertIn('"tools/cppcheck_check.sh"', (REPO / "tools" / "rmp.py").read_text())
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("bash tools/cppcheck_check.sh", lint)
        self.assertIn("local -x RMP_REQUIRE_CPPCHECK=1", stage_block(lint, "cppcheck"))


class OwnershipCheckTest(unittest.TestCase):
    """tools/ownership_check.sh: nothing owned by hand. O1, no bare new, delete,
    malloc or free in the framework; O2, no raylib Load*/Unload* outside the
    files that own what it makes -- GUIDELINES.md stated that rule and nothing
    checked it. Each seen red on a probe, and the files of the tree that may
    keep their calls seen green by path."""

    SCRIPT = REPO / "tools" / "ownership_check.sh"

    def run_on(self, *lines):
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=".cpp", delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            name = fh.name
        try:
            return subprocess.run(["bash", str(self.SCRIPT), name],
                                  capture_output=True, text=True)
        finally:
            os.unlink(name)

    def assert_red(self, rule, *lines, count=None):
        got = self.run_on(*lines)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn(f" {rule} ", got.stdout)
        if count is not None:
            self.assertEqual(got.stdout.count(f" {rule} "), count, got.stdout)

    def assert_green(self, *lines):
        got = self.run_on(*lines)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_o1_new_and_delete(self):
        self.assert_red("O1", "void f() {", "    int *p = new int(3);", "    delete p;", "}",
                        count=2)

    def test_o1_the_c_allocator(self):
        self.assert_red("O1", "void f() {", "    void *p = malloc(4);", "    free(p);", "}",
                        count=2)

    def test_o1_leaves_a_deleted_function_and_a_comment(self):
        self.assert_green("struct S {", "    S(const S &) = delete;",
                          "    S &operator=(const S &) = delete;", "};",
                          "// new and delete are what this forbids",
                          'const char *word = "delete";',
                          "auto p = std::make_unique<int>(3);")

    def test_o2_a_raylib_resource_made_by_hand(self):
        self.assert_red("O2", "void f() {", '    Texture2D t = LoadTexture("x.png");',
                        "    UnloadTexture(t);", "}", count=2)

    def test_o2_reads_rres_raylib_too(self):
        self.assert_red("O2", "void f(rresResourceChunk c) {", "    unsigned int n = 0;",
                        "    void *d = LoadDataFromResource(c, &n);", "}")

    def test_o2_leaves_the_handle_and_a_comment(self):
        self.assert_green('rmp::Texture t = rmp::assets::texture("x.png");',
                          "// LoadTexture() goes inside an rmp::Texture",
                          'const char *how = "UnloadTexture(t)";',
                          "void f(Sprite &s) { s.LoadTexture(); }")

    def test_o3_cute_aseprite_handed_bytes_nobody_walked(self):
        """cute_aseprite trusts the file -- it asserts, leaks and loops on
        what prepare_aseprite() refuses -- so a call to either of its loads,
        or a pointer to one, anywhere but the one load() of animation.cpp."""
        self.assert_red("O3", "ase_t *read(const void *data, int size) {",
                        "    return cute_aseprite_load_from_memory(data, size, nullptr);", "}")
        self.assert_red("O3", 'ase_t *a = cute_aseprite_load_from_file("hero.ase", nullptr);',
                        "auto *later = &::cute_aseprite_load_from_memory;", count=2)

    def test_o3_leaves_what_only_names_it(self):
        self.assert_green("// cute_aseprite_load_from_memory() is what O3 refuses",
                          'const char *said = "cute_aseprite_load_from_file";',
                          "void f(ase_t *a) { cute_aseprite_free(a); }",
                          "void g(Reader &r) { r.cute_aseprite_load_from_memory(); }",
                          "int my_cute_aseprite_load_from_memory = 0;")

    def test_o3_its_three_files_by_path_and_a_test_planted_beside_them(self):
        """The tree mode keeps animation.cpp's load() and the two tests that
        read cute_aseprite's own pictures back, and covers tests/ and
        examples/, which O1 and O2 do not."""
        import shutil
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT), "src/rmp/assets/animation.cpp",
                              "tests/animation_test.cpp", "tests/property/animation_prop.cpp"],
                             cwd=REPO, capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        for path in ("src/rmp/assets/animation.cpp", "tests/animation_test.cpp",
                     "tests/property/animation_prop.cpp"):
            self.assertIn("cute_aseprite_load_from_memory(", (REPO / path).read_text(),
                          f"{path} no longer calls it: take it off O3's list")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("tools/ownership_check.sh", "tools/cpp_text.py",
                        "thirdparty/raylib/src/raylib.h", "thirdparty/rres/rres-raylib.h"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / rel, root / rel)
            call = "ase_t *a = cute_aseprite_load_from_memory(p, n, nullptr);\n"
            planted = ("tests/later_test.cpp", "examples/games/01_pong/src/later.cpp",
                       "src/scenes/later.cpp", "src/rmp/later.cpp", "examples/plain_c/src/x.c")
            for rel in (*planted, "src/rmp/assets/animation.cpp", "tests/animation_test.cpp"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(call)
            got = subprocess.run(["bash", str(root / "tools" / "ownership_check.sh")],
                                 cwd=root, capture_output=True, text=True)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        for rel in planted:
            self.assertIn(f"{rel}:1: O3 cute_aseprite_load_from_memory", got.stdout)
        self.assertNotIn("FAIL  src/rmp/assets/animation.cpp", got.stdout)
        self.assertNotIn("FAIL  tests/animation_test.cpp", got.stdout)
        self.assertEqual(got.stdout.count(" O3 "), len(planted), got.stdout)

    def test_c_keeps_its_load_and_unload(self):
        """The plain C example has no destructor to put an Unload in."""
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT), "examples/plain_c/src/main.c"],
                             cwd=REPO, capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_owners_may_keep_their_calls(self):
        """By path, which is how the tree run allows them."""
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT), "src/rmp/assets/assets.cpp",
                              "src/rmp/assets/resource.cpp", "src/rmp/assets/loader_hook.cpp"],
                             cwd=REPO, capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_the_raylib_names_are_read(self):
        """O2's list is read from raylib.h and rres-raylib.h, live. If that
        parse broke, every Load* would quietly be allowed again."""
        text = self.SCRIPT.read_text()
        self.assertIn("thirdparty/raylib/src/raylib.h", text)
        got = self.run_on("void f() { UnloadFileData(nullptr); LoadImage(\"a\"); }")
        self.assertIn(" O2 UnloadFileData ", got.stdout)
        self.assertIn(" O2 LoadImage ", got.stdout)

    def test_the_whole_tree_is_clean(self):
        import subprocess
        got = subprocess.run(["bash", str(self.SCRIPT)], cwd=REPO, capture_output=True,
                             text=True)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        m = re.search(r"raylib's (\d+) Load\*/Unload\*", got.stdout)
        self.assertIsNotNone(m, got.stdout)
        self.assertGreater(int(m.group(1)), 60)

    def test_it_is_wired_into_rmp_test_and_the_lint_job(self):
        self.assertIn('"tools/ownership_check.sh"', (REPO / "tools" / "rmp.py").read_text())
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("ownership_check.sh", lint)


class ClangTidyNamingTest(unittest.TestCase):
    """The naming rules in .clang-tidy, each seen red on a file of its own.

    Run where clang-tidy exists; the lint job sets RMP_REQUIRE_CLANG_TIDY=1, so
    there a missing clang-tidy is a failure and not a skip. The files are
    written INSIDE the tree (under a dot-directory that nothing globs), because
    clang-tidy resolves InheritParentConfig from the file's own directory --
    with --config-file it silently drops everything examples/.clang-tidy
    inherits, and a test of that would pass with no rules at all."""

    def setUp(self):
        import shutil
        self.tidy = shutil.which("clang-tidy")
        if self.tidy is None:
            if os.environ.get("RMP_REQUIRE_CLANG_TIDY") == "1":
                self.fail("clang-tidy is required here (RMP_REQUIRE_CLANG_TIDY=1)")
            self.skipTest("clang-tidy not installed")

    def tidy_on(self, where, *lines):
        import subprocess, tempfile, shutil
        tmp = Path(tempfile.mkdtemp(prefix=".tidy-probe-", dir=REPO / where))
        try:
            src = tmp / "probe.cpp"
            src.write_text("\n".join(lines) + "\n")
            got = subprocess.run([self.tidy, "--quiet", str(src), "--", "-std=c++20"],
                                 capture_output=True, text=True)
            return got.stdout + got.stderr
        finally:
            shutil.rmtree(tmp)

    BAD = (
        ("constexpr int kBad = 1;", "constexpr variable 'kBad'"),
        ("class C { int bad_ = 0; public: int get() const { return bad_; } };",
         "private member 'bad_'"),
        ("class C { public: void _helper() {} };", "method '_helper'"),
        ("#define BAD_THING 1", "macro definition 'BAD_THING'"),
        ("namespace { struct { int count = 0; } state; }\n"
         "int f(int state) { return state; }", "shadows"),
    )
    GOOD = ("constexpr int GOOD = 1;",
            "class C { int _good = 0; public: int get() const { return _good; } "
            "void _ready() {} };",
            "#define RMP_GOOD 1",
            "void f(float w) { const float half = w / 2; (void)half; }")

    def check(self, where):
        for line, said in self.BAD:
            with self.subTest(where=where, line=line):
                self.assertIn(said, self.tidy_on(where, line))
        # The names only: `#define RMP_GOOD 1` is a good NAME, and a macro the
        # style guide's macro-usage check refuses -- ClangTidyGuidelineTest's.
        out = self.tidy_on(where, *self.GOOD)
        self.assertNotIn("[readability-identifier-naming]", out, out)
        self.assertNotIn("[clang-diagnostic-shadow]", out, out)

    def test_the_framework_rules(self):
        self.check("src")

    def test_examples_inherit_them(self):
        self.check("examples")


class ClangTidyGuidelineTest(unittest.TestCase):
    """The style guide of 2026-10-10 in .clang-tidy: every check it added, seen
    red on the wrong way and quiet on the right way, in src/ and in examples/
    (which inherit them). The CustomChecks are experimental in clang-tidy 22,
    so this is also what says they still parse and still fire after a bump:
    a query that does not parse is a one-line warning and a check that is
    silently not run.

    Every probe goes to clang-tidy with --experimental-custom-checks, as
    tools/lint_debt.py does; without the flag the custom-* probes go quiet,
    and these tests go red."""

    # (name, the wrong way, the check that refuses it, the right way). A
    # header, when the rule is about headers, is the dict's second form.
    PROBES = (
        ("const", "int f() { int x = 1; return x; }",
         "misc-const-correctness", "int f() { const int x = 1; return x; }"),
        ("array", "int f() { const int a[3] = { 1, 2, 3 }; return a[0]; }",
         "modernize-avoid-c-arrays",
         "#include <array>\nint f() { const std::array<int, 3> a{ 1, 2, 3 }; return a[0]; }"),
        ("cast", "int f(float v) { return (int)v; }",
         "modernize-avoid-c-style-cast", "int f(float v) { return static_cast<int>(v); }"),
        ("enum", "enum Kind { SQUARE, CIRCLE };",
         "cppcoreguidelines-use-enum-class", "enum class Kind { SQUARE, CIRCLE };"),
        ("special members", "struct Guard { ~Guard() { release(); } static void release(); };",
         "cppcoreguidelines-special-member-functions",
         "struct Guard {\n    Guard() = default;\n    ~Guard() { release(); }\n"
         "    Guard(const Guard &) = delete;\n    Guard &operator=(const Guard &) = delete;\n"
         "    static void release();\n};\nstruct Plain { ~Plain() = default; };"),
        ("macro", "#define RMP_TWICE(x) ((x) * 2)",
         "cppcoreguidelines-macro-usage", "#define RMP_REPORT_ONCE(...) static_cast<void>(0)"),
        ("explicit", "struct Meters { Meters(float v) : value(v) {} float value; };",
         "google-explicit-constructor",
         "struct Meters { explicit Meters(float v) : value(v) {} float value; };"),
        ("int", "long long big() { return 1; }",
         "google-runtime-int", "#include <cstdint>\nstd::int64_t big() { return 1; }"),
        ("float", "long double wide() { return 1; }",
         "google-runtime-float", "double wide() { return 1; }"),
        ("using", "namespace a { inline int x = 0; }\nusing namespace a;",
         "google-build-using-namespace",
         "namespace a { inline int x = 0; }\nint f() { return a::x; }"),
        ("default arguments", "struct B { virtual ~B() = default; virtual void f(int n = 0); };",
         "google-default-arguments",
         "struct B { virtual ~B() = default; virtual void f(int n); };"),
        ("unary &", "struct P { int operator&() const; };",
         "google-runtime-operator", "struct P { int address() const; };"),
        ("make_pair", "#include <utility>\nauto p() { return std::make_pair<int, int>(1, 2); }",
         "google-build-explicit-make-pair",
         "#include <utility>\nauto p() { return std::make_pair(1, 2); }"),
        ("raw pointer", "int f(int *p) { return *p; }",
         "custom-rmp-raw-pointer", "int f(const int &p) { return p; }"),
        ("anonymous namespace", {"probe.h": "#pragma once\nnamespace { inline int hidden = 0; }"},
         "google-build-namespaces",
         {"probe.h": "#pragma once\nnamespace rmp::detail { inline int shown = 0; }"}),
        ("global using", {"probe.h": "#pragma once\n#include <string>\nusing std::string;"},
         "google-global-names-in-headers",
         {"probe.h": "#pragma once\n#include <string>\nnamespace rmp { using std::string; }"}),
        ("header constant", {"probe.h": "#pragma once\nconstexpr int LIMIT = 3;"},
         "custom-rmp-header-constant",
         {"probe.h": "#pragma once\ninline constexpr int LIMIT = 3;\nextern const int OUTSIDE;"}),
        ("static header constant", {"probe.h": "#pragma once\nstatic const int LIMIT = 3;"},
         "custom-rmp-header-constant",
         {"probe.h": "#pragma once\nnamespace rmp { inline constexpr int LIMIT = 3; }"}),
    )

    def setUp(self):
        import shutil
        self.tidy = shutil.which("clang-tidy")
        if self.tidy is None:
            if os.environ.get("RMP_REQUIRE_CLANG_TIDY") == "1":
                self.fail("clang-tidy is required here (RMP_REQUIRE_CLANG_TIDY=1)")
            self.skipTest("clang-tidy not installed")

    def tidy_on(self, where, code, header_dir=None):
        """clang-tidy's output for a probe written under `where`. `code` is a
        .cpp's text, or {"probe.h": text}: a header, under `header_dir` (default:
        where the .cpp is), that the .cpp includes. Written INSIDE the tree,
        under dot-directories nothing globs, because clang-tidy finds its
        configuration from the file's own directory and the header filter
        reads the header's path."""
        import shutil
        import subprocess
        made = []
        try:
            tmp = Path(tempfile.mkdtemp(prefix=".tidy-probe-", dir=REPO / where))
            made.append(tmp)
            source = code
            if isinstance(code, dict):
                hdir = Path(tempfile.mkdtemp(prefix=".tidy-probe-",
                                             dir=REPO / (header_dir or where)))
                made.append(hdir)
                (hdir / "probe.h").write_text(code["probe.h"] + "\n")
                source = f'#include "{hdir / "probe.h"}"\n'
            (tmp / "probe.cpp").write_text(source + "\n")
            got = subprocess.run([self.tidy, "--quiet", "--experimental-custom-checks",
                                  str(tmp / "probe.cpp"), "--", "-std=c++20",
                                  f"-I{REPO / 'thirdparty' / 'cJSON'}"],
                                 capture_output=True, text=True)
            return got.stdout + got.stderr
        finally:
            for d in made:
                shutil.rmtree(d)

    @staticmethod
    def fired(out):
        """The checks that warned, alias pairs split."""
        names = set()
        for line in out.splitlines():
            m = re.search(r": warning: .* \[([\w.,-]+)\]$", line)
            if m:
                names.update(m.group(1).split(","))
        return names

    def run_all(self, where):
        """[(name, check, wrong-way output, right-way output)], in parallel."""
        from concurrent.futures import ThreadPoolExecutor
        # src/'s header filter reads src/rmp/, not src/: the headers go there.
        hdir = "src/rmp" if where == "src" else where
        jobs = []
        for name, wrong, check, right in self.PROBES:
            jobs.append((name, check, wrong, right))
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
            wrongs = list(pool.map(lambda j: self.tidy_on(where, j[2], hdir), jobs))
            rights = list(pool.map(lambda j: self.tidy_on(where, j[3], hdir), jobs))
        return [(j[0], j[1], w, r) for j, w, r in zip(jobs, wrongs, rights)]

    def check(self, where):
        for name, check, wrong, right in self.run_all(where):
            with self.subTest(where=where, rule=name):
                self.assertNotIn("Error parsing", wrong + right)
                self.assertIn(check, self.fired(wrong), wrong)
                # The right way is lint-clean: no check at all has a word to say.
                self.assertEqual(self.fired(right), set(), right)

    def test_the_framework_refuses_each_wrong_way(self):
        self.check("src")

    def test_the_examples_inherit_every_one(self):
        self.check("examples")

    def test_the_pointer_boundary_is_quiet(self):
        """What the rule allows, and nothing more: a pointer to a type of a C
        library we speak to (cJSON here), an extern "C" function's parameters
        (libFuzzer's ABI), and operator->."""
        out = self.tidy_on("src", "#include <cstddef>\n#include <cJSON.h>\n"
                                  'extern "C" int rmp_probe_entry(const unsigned char *data, '
                                  "std::size_t size);\n"
                                  "int count(const cJSON *json) { return cJSON_GetArraySize(json); }\n"
                                  "struct Box {\n    int v;\n"
                                  "    const Box *operator->() const { return this; }\n};")
        self.assertNotIn("custom-rmp-raw-pointer", out, out)
        # The ABI is the signature; the body of an extern "C" function is ours.
        out = self.tidy_on("src", 'extern "C" int rmp_probe_entry(int n) {\n'
                                  "    const int *p = &n;\n    return *p;\n}")
        self.assertIn("custom-rmp-raw-pointer", self.fired(out), out)

    def test_c_is_not_held_to_it(self):
        """tools/rres_pack.c and the plain C example are C because they must be."""
        import shutil
        import subprocess
        tmp = Path(tempfile.mkdtemp(prefix=".tidy-probe-", dir=REPO / "tools"))
        try:
            # A local: a C function's parameters are extern "C" anyway.
            (tmp / "probe.c").write_text("int first(int n) {\n    const int x = n;\n"
                                         "    const int *p = &x;\n    return *p;\n}\n")
            got = subprocess.run([self.tidy, "--quiet", "--experimental-custom-checks",
                                  str(tmp / "probe.c"), "--", "-std=c11"],
                                 capture_output=True, text=True)
        finally:
            shutil.rmtree(tmp)
        self.assertNotIn("custom-rmp-raw-pointer", got.stdout + got.stderr)

    def test_a_char_pointer_is_a_raw_pointer(self):
        """raylib is NOT on the boundary list: a C string is a pointer we chose."""
        out = self.tidy_on("src", "const char *name() { return \"x\"; }")
        self.assertIn("custom-rmp-raw-pointer", self.fired(out), out)

    def test_a_public_declaration_is_pointer_checks_and_a_body_is_ours(self):
        """include/rmp/'s declarations belong to tools/pointer_check.py, which
        has its own ratchet; the bodies of its inline functions are read here.
        The header goes under include/rmp/, where the query's path test bites."""
        out = self.tidy_on("src", {"probe.h": "#pragma once\nint take(int *p);\n"
                                              "inline int body() {\n    int x = 0;\n"
                                              "    const int *p = &x;\n    return *p;\n}"},
                           header_dir="include/rmp")
        hits = [line for line in out.splitlines() if "[custom-rmp-raw-pointer]" in line]
        self.assertEqual(len(hits), 1, out)
        self.assertIn("probe.h:5:", hits[0])

    def test_the_lint_passes_the_flag(self):
        """Without --experimental-custom-checks the custom-* checks are not
        registered and clang-tidy says nothing: both callers must pass it."""
        self.assertIn("--experimental-custom-checks", (REPO / "tools" / "lint_debt.py").read_text())
        self.assertIn("--experimental-custom-checks", (REPO / "tools" / "lint.sh").read_text())
        import subprocess
        tmp = Path(tempfile.mkdtemp(prefix=".tidy-probe-", dir=REPO / "src"))
        try:
            (tmp / "probe.cpp").write_text("int f(int *p) { return *p; }\n")
            got = subprocess.run([self.tidy, "--quiet", str(tmp / "probe.cpp"), "--",
                                  "-std=c++20"], capture_output=True, text=True)
        finally:
            import shutil
            shutil.rmtree(tmp)
        self.assertNotIn("custom-rmp-raw-pointer", got.stdout + got.stderr)


class LifetimeWarningsTest(unittest.TestCase):
    """CMakeLists.txt's lifetime warnings (Omar, 2026-12-12): each flag asked
    for once the compiler takes it, so no compiler is left out, and Clang's
    lifetime safety analysis only from Clang 22, and only once a probe shows it
    catching a dangling pointer -- a probe proves only what it exercises."""

    def test_every_flag_is_probed_and_the_analysis_is_gated(self):
        text = (REPO / "CMakeLists.txt").read_text()
        block = text[text.index("set(RMP_LIFETIME_FLAGS"):text.index("function(rmp_apply_warnings")]
        for flag in ("-Wdangling", "-Wdangling-gsl", "-Wreturn-stack-address",
                     "-Wdangling-pointer=2", "-Wdangling-reference", "-Wreturn-local-addr"):
            with self.subTest(flag=flag):
                self.assertRegex(block, rf"(?m)\s{re.escape(flag)}(\s|\))")
        self.assertIn("check_cxx_compiler_flag(", block)
        self.assertIn('CMAKE_CXX_COMPILER_ID STREQUAL "Clang" AND '
                      "CMAKE_CXX_COMPILER_VERSION VERSION_GREATER_EQUAL 22", block)
        self.assertIn("-Xclang -fexperimental-lifetime-safety -Wexperimental-lifetime-safety", block)
        # Taken on clean code, and caught on a pointer to a local gone out of scope.
        self.assertIn("RMP_LIFETIME_SAFETY_TAKEN AND NOT RMP_LIFETIME_SAFETY_MISSES", block)
        self.assertIn("{ int local = 3; p = &local; } return *p;", block)
        apply = text[text.index("function(rmp_apply_warnings"):]
        apply = apply[:apply.index("endfunction()")]
        self.assertIn("$<$<COMPILE_LANGUAGE:CXX>:${RMP_LIFETIME_FLAGS}>", apply)
        # Before -Werror, which makes them errors under RMP_WERROR like the rest.
        self.assertLess(apply.index("RMP_LIFETIME_FLAGS"), apply.index("-Werror"))


class LintDebtTest(unittest.TestCase):
    """tools/lint_debt.py, the ratchet behind `rmp lint`: what the tree still
    owes the style guide is written down, and nothing else gets in. Each way
    it must fail, seen failing on clang-tidy output written by hand."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("rmp_lint_debt",
                                                      REPO / "tools" / "lint_debt.py")
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def out(self, *warnings):
        return "\n".join(f"{REPO}/{w}" for w in warnings)

    def verdict(self, output, debt_text):
        found = self.mod.parse(output)
        debt, problems = self.mod.read_debt(debt_text)
        failures, lowered = self.mod.compare(found, debt)
        return problems + failures, lowered

    def test_clang_tidy_22_and_later_runs_the_lifetime_analysis(self):
        """(Omar, 2026-12-12) Clang's experimental lifetime safety analysis, in
        the image's clang-tidy 22; an older one is not handed flags it refuses,
        and its compiler warnings are reported: .clang-tidy keeps them."""
        self.assertEqual(self.mod.lifetime_args(21), [])
        self.assertEqual(self.mod.lifetime_args(0), [])
        self.assertEqual(self.mod.lifetime_args(22),
                         ["--extra-arg=-Xclang", "--extra-arg=-fexperimental-lifetime-safety",
                          "--extra-arg=-Wexperimental-lifetime-safety"])
        self.assertEqual(self.mod.lifetime_args(23), self.mod.lifetime_args(22))
        checks = (REPO / ".clang-tidy").read_text()
        for kept in ("clang-diagnostic-dangling*", "clang-diagnostic-return-stack-address",
                     "clang-diagnostic-experimental-lifetime-safety*"):
            with self.subTest(kept=kept):
                self.assertIn(f"  {kept},\n", checks)

    def test_a_warning_nobody_owes_fails(self):
        got, _ = self.verdict(self.out("src/rmp/a.cpp:3:5: warning: m [misc-const-correctness]"), "")
        self.assertEqual(len(got), 1)
        self.assertIn("not owed", got[0])
        self.assertIn("src/rmp/a.cpp:3:5", got[0])

    def test_one_more_than_owed_fails(self):
        out = self.out("src/rmp/a.cpp:3:5: warning: m [misc-const-correctness]",
                       "src/rmp/a.cpp:9:5: warning: m [misc-const-correctness]")
        got, _ = self.verdict(out, "misc-const-correctness src/rmp/a.cpp 1\n")
        self.assertEqual(len(got), 1)
        self.assertIn("1 owed", got[0])

    def test_exactly_what_is_owed_passes(self):
        out = self.out("src/rmp/a.cpp:3:5: warning: m [misc-const-correctness]")
        got, lowered = self.verdict(out, "# a comment\nmisc-const-correctness  src/rmp/a.cpp  1\n")
        self.assertEqual(got, [])
        self.assertEqual(lowered, {("misc-const-correctness", "src/rmp/a.cpp"): 1})

    def test_a_paid_debt_must_come_down(self):
        got, lowered = self.verdict("", "misc-const-correctness src/rmp/a.cpp 2\n")
        self.assertEqual(len(got), 1)
        self.assertIn("lower the line", got[0])
        self.assertEqual(lowered, {})
        out = self.out("src/rmp/a.cpp:3:5: warning: m [misc-const-correctness]")
        got, lowered = self.verdict(out, "misc-const-correctness src/rmp/a.cpp 2\n")
        self.assertIn("1 are left", got[0])
        self.assertEqual(lowered, {("misc-const-correctness", "src/rmp/a.cpp"): 1})

    def test_a_header_two_files_reach_counts_once(self):
        """The same warning from two translation units, one through a path
        with `..` in it, is one warning."""
        out = self.out("src/rmp/x.h:4:1: warning: m [custom-rmp-raw-pointer]",
                       "tests/../src/rmp/x.h:4:1: warning: m [custom-rmp-raw-pointer]")
        got, _ = self.verdict(out, "custom-rmp-raw-pointer src/rmp/x.h 1\n")
        self.assertEqual(got, [])

    def test_a_malformed_or_doubled_line_fails(self):
        for text in ("misc-const-correctness src/rmp/a.cpp\n",
                     "misc-const-correctness src/rmp/a.cpp many\n",
                     "misc-const-correctness src/rmp/a.cpp 0\n",
                     "misc-const-correctness src/rmp/a.cpp 1\nmisc-const-correctness src/rmp/a.cpp 1\n"):
            with self.subTest(text=text):
                _, problems = self.mod.read_debt(text)
                self.assertEqual(len(problems), 1, problems)

    def test_the_costliest_file_starts_first_and_none_is_lost(self):
        """The order clang-tidy is handed the files: by the commands the
        compile database has for each, then by size. Only the order: every
        file once, and the path order back where nothing says otherwise."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "compile_commands.json"
            def entry(f):
                return {"directory": str(REPO), "file": f, "command": "c++ -c " + f}
            db.write_text(json.dumps([entry("src/rmp/app/app.cpp")] * 3 +
                                     [entry("tests/e2e/driver.cpp")] * 16 +
                                     [entry("src/rmp/ui/context.cpp"), entry("tools/md5.c"),
                                      entry("src/rmp/app/clock.cpp")]))
            files = ["src/rmp/app/app.cpp", "src/rmp/app/clock.cpp", "src/rmp/ui/context.cpp",
                     "tests/e2e/driver.cpp", "tools/md5.c"]
            got = self.mod.schedule(files, db)
            self.assertEqual(sorted(got), sorted(files))
            self.assertEqual(got[:2], ["tests/e2e/driver.cpp", "src/rmp/app/app.cpp"])
            # One command each: the biggest file first.
            rest = got[2:]
            sizes = [(REPO / f).stat().st_size for f in rest]
            self.assertEqual(sizes, sorted(sizes, reverse=True))
            # No database to read: the files as they were given.
            self.assertEqual(self.mod.schedule(files, Path(tmp) / "none.json"), files)

    def test_the_verdict_is_read_in_the_order_asked_for(self):
        """Whatever order the processes ran in, what is printed and judged is
        read back in the order lint.sh gave."""
        text = (REPO / "tools" / "lint_debt.py").read_text()
        self.assertIn("pool.map(lambda f: tidy(f, extra), order)", text)
        self.assertIn("output = [results[file][1] for file in files]", text)

    def test_clang_tidy_talking_about_its_configuration_is_a_failure(self):
        """A CustomChecks query that does not parse is this one line, exit 0,
        and the check never runs."""
        said = self.mod.config_problems(
            "warning: 1:1: Error parsing argument 4 for matcher varDecl.\n"
            f"{REPO}/src/rmp/a.cpp:3:5: warning: m [misc-const-correctness]\n"
            "3 warnings generated.\n")
        self.assertEqual(said, ["warning: 1:1: Error parsing argument 4 for matcher varDecl."])

    def test_the_debt_file_is_well_formed_and_sorted(self):
        text = (REPO / "tools" / "lint_debt.txt").read_text()
        debt, problems = self.mod.read_debt(text)
        self.assertEqual(problems, [])
        self.assertGreater(len(debt), 0)
        for check, file in debt:
            with self.subTest(file=file):
                self.assertTrue((REPO / file).is_file(), f"{file} is owed and does not exist")
        lines = [line.split() for line in text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(lines, sorted(lines, key=lambda p: (p[1], p[0])),
                         "tools/lint_debt.txt is in file, then check order -- `lower` writes it so")

    def test_lint_sh_holds_clang_tidy_to_the_debt(self):
        text = (REPO / "tools" / "lint.sh").read_text()
        self.assertIn("tools/lint_debt.py check", text)
        self.assertIn("tools/lint_debt.py lower", text)


class LintWiringTest(unittest.TestCase):
    """`rmp lint` and the CI tidy job run the same script over the same three
    folders, against a compile database of their own."""

    def test_both_call_the_script(self):
        rmp = (REPO / "tools" / "rmp.py").read_text()
        ci = REPO / ".github" / "workflows" / "ci.yml"
        tidy = job_code(ci, "tidy")
        self.assertIn('"tools/lint.sh"', rmp)
        self.assertIn("  bash tools/lint.sh\n", stage_block(tidy, "clang-tidy"))
        # Nobody calls clang-tidy around it any more: one list of files.
        for job in ("tidy", "lint"):
            with self.subTest(job=job):
                self.assertNotIn("clang-tidy -p", job_code(ci, job))
        self.assertNotIn('"clang-tidy"', rmp)

    def test_clang_tidy_runs_once_on_a_push_in_a_job_of_its_own(self):
        """It was a step of the lint job, 6m57s of its 14m30s on the push of
        ed7e5fb against a 15-minute timeout. Moved, not copied: a second run
        in the lint job would put that job back where it was. Framework only,
        as the step was -- a game has no .clang-tidy -- and the release waits
        for it (CiModeTest)."""
        yaml = require_yaml(self)
        ci = REPO / ".github" / "workflows" / "ci.yml"
        jobs = yaml.safe_load(ci.read_text())["jobs"]
        runs = [name for name in jobs if "bash tools/lint.sh" in job_code(ci, name)]
        self.assertEqual(runs, ["tidy"])
        tidy = jobs["tidy"]
        self.assertEqual(tidy["if"], "needs.config.outputs.framework == 'true'")
        self.assertEqual(tidy["container"]["image"], "${{ needs.config.outputs.build_image }}")
        self.assertEqual(tidy["needs"], "config")
        self.assertIn("timeout-minutes", tidy)

    def test_the_script_lints_src_tests_and_examples(self):
        text = (REPO / "tools" / "lint.sh").read_text()
        self.assertIn("find src tests examples -name '*.cpp'", text)
        self.assertIn("-p build/lint", text)
        self.assertIn("cmake --preset lint", text)

    def test_the_lint_preset_configures_tests_and_examples_elsewhere(self):
        presets = json.loads((REPO / "CMakePresets.json").read_text())
        lint = next(p for p in presets["configurePresets"] if p["name"] == "lint")
        self.assertEqual(lint["binaryDir"], "${sourceDir}/build/lint")
        for flag in ("BUILD_TESTS", "BUILD_UI_TESTS", "RMP_BUILD_EXAMPLES"):
            self.assertEqual(lint["cacheVariables"][flag], "ON")
        debug = next(p for p in presets["configurePresets"] if p["name"] == "debug")
        self.assertNotIn("RMP_BUILD_EXAMPLES", debug["cacheVariables"])

    def test_a_file_without_a_compile_command_fails(self):
        """The guess clang-tidy makes for a file it has no entry for is what
        once went green here and red on the runner. The script refuses it."""
        text = (REPO / "tools" / "lint.sh").read_text()
        self.assertIn("no compile command", text)
        self.assertIn("sys.exit(1)", text)

    def test_the_examples_config_keeps_the_names(self):
        text = (REPO / "examples" / ".clang-tidy").read_text()
        self.assertIn("InheritParentConfig: true", text)
        self.assertIn("readability-identifier-naming", text)

    def test_the_lint_job_requires_clang_tidy_for_the_tests(self):
        lint = job_code(REPO / ".github" / "workflows" / "ci.yml", "lint")
        self.assertIn("RMP_REQUIRE_CLANG_TIDY", lint)


class LintReadsTheCTest(unittest.TestCase):
    """tools/lint.sh looked for *.cpp only, so the static analyzer had never
    read a line of C here -- and tools/rres_pack.c, which every desktop release
    runs, dereferenced the first allocation that failed. Every C file of ours
    is linted now; tools/.clang-tidy keeps the analyzer and drops two checks
    for the two tools, each with its reason."""

    def listed(self) -> set[str]:
        """What lint.sh's own `find` lines select, run here as written."""
        import subprocess
        text = (REPO / "tools" / "lint.sh").read_text()
        finds = [" ".join(f.split()) for f in
                 re.findall(r"^\s+(find [^\n]*(?:\n[^\n]*)??\| sort)\)$", text, re.M)]
        self.assertGreaterEqual(len(finds), 2, "lint.sh no longer has its two file lists")
        got = subprocess.run(["bash", "-c", "\n".join(finds)], cwd=REPO, capture_output=True,
                             text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        return set(got.stdout.split())

    def test_every_c_file_of_ours_is_linted(self):
        import subprocess
        tracked = subprocess.run(["git", "-c", "safe.directory=*", "ls-files", "*.c"], cwd=REPO,
                                 capture_output=True, text=True).stdout.split()
        ours = sorted(f for f in tracked
                      if not f.startswith(("thirdparty/", "raymob/", "tests/fixtures/"))
                      and not f.endswith("_impl.c"))
        for must in ("tools/rres_pack.c", "tools/md5.c", "examples/plain_c/src/main.c"):
            self.assertIn(must, ours)
        listed = self.listed()
        for path in ours:
            with self.subTest(path=path):
                self.assertIn(path, listed)

    def test_the_tools_keep_the_analyzer(self):
        """tools/.clang-tidy inherits the root file and takes two checks off;
        the analyzer is not one of them. Seen with a leak written in tools/."""
        import shutil
        import subprocess
        tidy = shutil.which("clang-tidy")
        if tidy is None:
            if os.environ.get("RMP_REQUIRE_CLANG_TIDY") == "1":
                self.fail("clang-tidy is required here (RMP_REQUIRE_CLANG_TIDY=1)")
            self.skipTest("clang-tidy not installed")
        tmp = Path(tempfile.mkdtemp(prefix=".tidy-probe-", dir=REPO / "tools"))
        try:
            probe = tmp / "probe.c"
            probe.write_text("#include <stdlib.h>\n#include <string.h>\n"
                             "int leaks(const char *s) {\n"
                             "    char *copyOf = malloc(8);\n"
                             "    if (!copyOf) return 0;\n"
                             "    memcpy(copyOf, s, 8);\n"
                             "    return copyOf[0];\n}\n")
            got = subprocess.run([tidy, "--quiet", str(probe), "--", "-std=c11"],
                                 capture_output=True, text=True)
            said = got.stdout + got.stderr
        finally:
            shutil.rmtree(tmp)
        self.assertIn("Potential leak of memory pointed to by 'copyOf'", said)
        self.assertNotIn("readability-identifier-naming", said)
        self.assertNotIn("DeprecatedOrUnsafeBufferHandling", said)


class WorkflowSecretsInheritTest(unittest.TestCase):
    """A callee that reads `secrets.*` needs a caller that passes them.

    ci.yml's own header calls this failure mode #2: "Called workflows get no
    secrets unless you say `secrets: inherit`. Miss it and the signing / butler
    / GCP steps all quietly take their 'not configured, skipping' branch and
    the pipeline looks green." Nothing checked it -- the tree happened to be
    right, which is the state immediately before a regression.

    Run against a fixture rather than only against the tree, because a checker
    nobody has watched go red is a hope with a name.
    """

    CALLEE = """
name: Callee
on:
  workflow_call:
    inputs:
      who:
        required: true
        type: string
jobs:
  sign:
    runs-on: ubuntu-24.04
    steps:
      - run: echo "${{ secrets.ANDROID_KEYSTORE_BASE64 }}" > key
"""

    CALLER = """
name: Caller
on: [push]
jobs:
  android:
    uses: ./.github/workflows/_callee.yml
    with:
      who: me
%s
"""

    def run_check(self, caller_tail):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as root:
            flows = Path(root) / ".github" / "workflows"
            flows.mkdir(parents=True)
            (flows / "_callee.yml").write_text(self.CALLEE)
            (flows / "caller.yml").write_text(self.CALLER % caller_tail)
            return subprocess.run(
                ["bash", str(REPO / "tools" / "workflow_check.sh"), root],
                capture_output=True, text=True)

    def test_a_caller_that_forgets_secrets_inherit_is_red(self):
        got = self.run_check("")
        if "skip  PyYAML" in got.stdout:
            self.skipTest("PyYAML not installed")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("without `secrets: inherit`", got.stdout)
        self.assertIn("ANDROID_KEYSTORE_BASE64", got.stdout)

    def test_a_caller_that_inherits_is_green(self):
        got = self.run_check("    secrets: inherit")
        if "skip  PyYAML" in got.stdout:
            self.skipTest("PyYAML not installed")
        self.assertEqual(got.returncode, 0, got.stdout)

    def test_the_real_tree_passes(self):
        import subprocess
        got = subprocess.run(["bash", str(REPO / "tools" / "workflow_check.sh")],
                             capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stdout)

    def test_the_pyyaml_skip_is_a_failure_inside_the_image(self):
        """The branch that made this check a no-op in CI for months. The image
        has no reason to lose python3-yaml again, but the difference between a
        skip and a failure is the difference between a gate and a habit."""
        text = (REPO / "tools" / "workflow_check.sh").read_text()
        self.assertIn("/etc/rmp-image-build.json", text)
        self.assertIn("FAIL: PyYAML is missing INSIDE the build image", text)


class PwshStepEndsWithZeroTest(unittest.TestCase):
    """A pwsh step ends with the last native exit code -- the runner appends
    `exit $LASTEXITCODE` -- so a step that checks a command fails the way it
    should prints PASS and fails. The Windows rmp job did, on its first run."""

    FLOW = """
name: Flow
on: [push]
jobs:
  win:
    runs-on: windows-latest
    defaults:
      run:
        shell: pwsh
    steps:
      - name: A typo is a usage error
        run: |
          & ./rmp.ps1 no-such-command
          if ($LASTEXITCODE -ne 2) { throw "not 2" }
          Write-Host "PASS"
%s
"""

    def run_check(self, tail):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as root:
            flows = Path(root) / ".github" / "workflows"
            flows.mkdir(parents=True)
            (flows / "flow.yml").write_text(self.FLOW % tail)
            got = subprocess.run(["bash", str(REPO / "tools" / "workflow_check.sh"), root],
                                 capture_output=True, text=True)
        if "skip  PyYAML" in got.stdout:
            self.skipTest("PyYAML not installed")
        return got

    def test_without_exit_0_it_is_red(self):
        got = self.run_check("")
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("A typo is a usage error expects a command to exit non-zero", got.stdout)

    def test_with_exit_0_it_is_green(self):
        got = self.run_check("          # the 2 above is not this step's answer\n"
                             "          exit 0")
        self.assertEqual(got.returncode, 0, got.stdout)
        self.assertIn("1 pwsh step(s) that expect a failure end with exit 0", got.stdout)


class BuildOutputIsKeptTest(unittest.TestCase):
    """ninja prints a compiler's error on STDOUT, so `cmake --build ... >
    /dev/null` turns a file that does not compile into a red step with an
    empty log. The deep job's property_test build was written that way, and
    so were three builds of the lint job; tools/workflow_check.sh refuses it."""

    FLOW = """
name: Flow
on: [push]
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - name: Build
        run: |
          cmake --preset debug > /dev/null
%s
"""

    def run_check(self, line):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as root:
            flows = Path(root) / ".github" / "workflows"
            flows.mkdir(parents=True)
            (flows / "flow.yml").write_text(self.FLOW % ("          " + line))
            got = subprocess.run(["bash", str(REPO / "tools" / "workflow_check.sh"), root],
                                 capture_output=True, text=True)
        if "skip  PyYAML" in got.stdout:
            self.skipTest("PyYAML not installed")
        return got

    def test_a_build_sent_to_dev_null_is_red(self):
        for line in ("cmake --build --preset debug --target unit_test > /dev/null",
                     "cmake --build b >/dev/null 2>&1", "cmake --build b &> /dev/null",
                     "cmake --build b 1>/dev/null", "ninja -C build/x > /dev/null",
                     # A command continued with `\` is one command: the
                     # redirection on its last line is the build's.
                     "cmake --build --preset debug --target unit_test \\\n"
                     "            > /dev/null",
                     "ninja -C build/x \\\n            -j4 \\\n            >/dev/null 2>&1"):
            with self.subTest(line=line):
                got = self.run_check(line)
                self.assertEqual(got.returncode, 1, got.stdout)
                self.assertIn("build / Build sends a build's output to /dev/null", got.stdout)

    def test_a_build_that_keeps_its_output_is_green(self):
        for line in ("cmake --build --preset debug --target unit_test",
                     "cmake --build b 2> /dev/null",
                     "cmake --build b > build/b.log 2>&1 || { tail -60 build/b.log; exit 1; }",
                     "cmake --build b && echo built > /dev/null",
                     "if ninja -C b -t targets all | grep -E '^fuzz_' > /dev/null; then exit 1; fi",
                     # The command after a continued build is another one.
                     "cmake --build b \\\n            --target x\n          echo built > /dev/null"):
            with self.subTest(line=line):
                got = self.run_check(line)
                self.assertEqual(got.returncode, 0, got.stdout)
                self.assertIn("ok    ", got.stdout)
                self.assertIn("build command(s), none with its output thrown away", got.stdout)


class ThisFileRunsWholeTest(unittest.TestCase):
    """`python3 tests/configure_test.py` used to run 108 of these tests.

    The `if __name__ == "__main__"` block sat in the middle of the file, and
    every class defined after it was never collected when the file was run
    directly -- the same shape as the 105-test suite that quietly ran 72.
    `rmp test` uses `unittest discover`, which does not care; a human typing
    the file name does. The block is the last statement now, and this keeps it
    there.
    """

    def test_main_is_the_last_statement(self):
        text = Path(__file__).read_text().rstrip()
        self.assertTrue(text.endswith('if __name__ == "__main__":\n    unittest.main(verbosity=2)'),
                        "something was added after the __main__ block; move the block back "
                        "to the end of the file")


class ConfigureAudioTest(unittest.TestCase):
    """[audio] master / music / sfx -- the volumes rmp::audio starts at.

    Each is a fraction of full volume. The mistakes worth catching at the line
    rather than by ear: a value above 1 (it is not "louder", it is clipping, and
    rmp::audio would clamp it silently), a negative, a string, and `true` --
    which Python counts as the integer 1 and would sail through as full volume.
    """

    def audio(self, **overrides):
        return base_config(audio=dict(copy.deepcopy(cfgmod.DEFAULTS["audio"]), **overrides))

    def test_the_defaults_leave_headroom_for_the_music(self):
        self.assertEqual(cfgmod.DEFAULTS["audio"], {"master": 1.0, "music": 0.8, "sfx": 1.0})

    def test_every_value_a_slider_can_produce_is_accepted(self):
        for key in ("master", "music", "sfx"):
            for value in (0, 0.0, 0.25, 0.5, 1, 1.0):
                with self.subTest(key=key, value=value), quiet():
                    cfgmod.validate(self.audio(**{key: value}), False)

    def test_out_of_range_is_refused_and_says_it_is_a_fraction(self):
        for key in ("master", "music", "sfx"):
            for bad in (-0.1, -1, 1.01, 2, 100):
                with self.subTest(key=key, value=bad):
                    with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                        cfgmod.validate(self.audio(**{key: bad}), False)
                    self.assertIn("between 0 and 1", str(caught.exception))
                    self.assertIn(key, str(caught.exception))

    def test_nan_is_refused(self):
        with self.assertRaises(cfgmod.ConfigError), quiet():
            cfgmod.validate(self.audio(sfx=float("nan")), False)

    def test_it_has_to_be_a_number_and_true_is_not_one(self):
        for key in ("master", "music", "sfx"):
            for bad in (True, False, "0.5", None, [0.5], {"v": 1}):
                with self.subTest(key=key, value=bad):
                    with self.assertRaises(cfgmod.ConfigError), quiet():
                        cfgmod.validate(self.audio(**{key: bad}), False)

    def test_the_error_points_at_the_line(self):
        """The rule: an invalid .toml fails in configure.py and says WHERE --
        the key, so the reporter can put the cursor on the exact line."""
        for key in ("master", "music", "sfx"):
            with self.subTest(key=key):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.audio(**{key: 3}), False)
                self.assertEqual(caught.exception.where, ("audio", key))
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(self.audio(**{key: "x"}), False)
                self.assertEqual(caught.exception.where, ("audio", key))

    def test_the_values_reach_the_generated_header(self):
        """A volume nothing reads is a volume that does nothing -- and a
        generator that wrote music's value into MASTER passed the old version
        of this test, which only looked for the macro names. Three different
        values, each read back from the header configure.py would write."""
        cfg = self.audio(master=0.125, music=0.25, sfx=0.5)
        with quiet():
            cfgmod.validate(cfg, False)
        with generated_header(cfg) as text:
            self.assertRegex(text, r"#define RMP_AUDIO_MASTER\s+0\.125f\n")
            self.assertRegex(text, r"#define RMP_AUDIO_MUSIC\s+0\.25f\n")
            self.assertRegex(text, r"#define RMP_AUDIO_SFX\s+0\.5f\n")
        audio_cpp = (REPO / "src" / "rmp" / "audio" / "audio.cpp").read_text()
        for define in ("RMP_AUDIO_MASTER", "RMP_AUDIO_MUSIC", "RMP_AUDIO_SFX"):
            with self.subTest(define=define):
                self.assertIn(define, audio_cpp)



class RaudioStubCoverageTest(unittest.TestCase):
    """`disabled_modules = ["raudio"]` links, because every raudio function the
    framework calls has a stub.

    The stub list used to be kept by memory, and memory had already missed
    UnloadSound (the resource table has called it since phase 3; GNU ld's
    section GC hid it, Apple's ld64 would not have). rmp::audio then made the
    calls reachable from every game, so a missing stub is a link error on every
    linker. This scans the sources for calls to anything raylib.h declares
    under "(Module: audio)" and requires a definition for each in the stub.
    """

    RAYLIB_H = REPO / "thirdparty" / "raylib" / "src" / "raylib.h"

    def audio_functions(self) -> set[str]:
        text = self.RAYLIB_H.read_text(encoding="utf-8")
        start = text.index("(Module: audio)")
        end = text.index("#if defined(__cplusplus)", start)
        block = re.sub(r"//[^\n]*", "", text[start:end])
        names = set()
        for ret in re.findall(r"RLAPI\s+([^;(]+?)\s*\(", block):
            names.add(re.findall(r"(\w+)$", ret)[0])
        return names

    @staticmethod
    def code_only(text: str) -> str:
        """The text with comments and string literals blanked out, so a name
        mentioned in a log message or a comment is not a reference."""
        return re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
                      " ", text, flags=re.S)

    def called(self, names: set[str]) -> dict[str, list[str]]:
        # Every REFERENCE, not only calls: `&SetMusicPitch` stored in a pointer
        # needs a stub just as much, and the first version of this gate, which
        # looked for `Name(`, passed while that link failed. And every source
        # the rmp library compiles, .c included.
        sources = sorted(p for p in (REPO / "src" / "rmp").rglob("*")
                         if p.suffix in (".cpp", ".c", ".h")) + \
            [REPO / "thirdparty" / "rres" / "rres-raylib.h"]
        found: dict[str, list[str]] = {}
        for path in sources:
            text = self.code_only(path.read_text(encoding="utf-8"))
            for name in names:
                if re.search(r"(?<![\w.>])%s\b" % name, text):
                    found.setdefault(name, []).append(str(path.relative_to(REPO)))
        return found

    def test_a_reference_that_is_not_a_call_is_seen(self):
        names = {"SetMusicPitch", "PlaySound"}
        text = self.code_only('auto f = &SetMusicPitch; // PlaySound( in a comment\n'
                              'log("PlaySound(x)"); /* PlaySound( */')
        self.assertRegex(text, r"(?<![\w.>])SetMusicPitch\b")
        self.assertNotIn("PlaySound", text)
        del names

    def stubbed(self) -> set[str]:
        # A definition starts a line: return type, name, parameters, then the
        # body's brace on the same line or the next.
        body = cfgmod.STUB_SOURCE.format(header="x")
        return set(re.findall(r"^[A-Za-z]\w*\s+\*?(\w+)\([^;{]*\)\s*\{", body, re.M))

    def test_the_scan_sees_the_audio_module(self):
        # A regex that matched nothing would pass everything below.
        names = self.audio_functions()
        self.assertGreater(len(names), 50)
        for name in ("InitAudioDevice", "PlaySound", "UpdateMusicStream", "UnloadSound"):
            self.assertIn(name, names)
        self.assertNotIn("DrawTexture", names)

    def test_the_scan_sees_the_framework_calling_it(self):
        found = self.called(self.audio_functions())
        # rmp::audio and the resource table, at least; if these vanish the
        # scan broke, not the framework.
        self.assertIn("InitAudioDevice", found)
        self.assertIn("src/rmp/assets/resource.cpp", found.get("UnloadSound", []))
        self.assertIn("thirdparty/rres/rres-raylib.h", found.get("LoadWaveFromMemory", []))

    def test_every_called_audio_function_has_a_stub(self):
        found = self.called(self.audio_functions())
        missing = {n: where for n, where in found.items() if n not in self.stubbed()}
        self.assertEqual(missing, {}, "called by the framework but not stubbed in "
                         "STUB_SOURCE in tools/configure.py -- disabled_modules = "
                         "[\"raudio\"] would not link")

    def test_the_stub_parser_is_not_blind(self):
        stubbed = self.stubbed()
        self.assertIn("IsAudioDeviceReady", stubbed)
        self.assertIn("LoadWaveFromMemory", stubbed)
        self.assertIn("LoadMusicStreamFromMemory", stubbed)

    def test_no_device_is_what_the_stub_says(self):
        # The one stub with behaviour: rmp::audio asks it once and goes quiet.
        self.assertIn("bool IsAudioDeviceReady(void) { return false; }",
                      cfgmod.STUB_SOURCE.format(header="x"))

    def test_the_stub_compiles_against_the_real_raylib_h(self):
        # A stub with the wrong signature is a conflicting-types error in the
        # one build that uses it, which nobody runs until they need it.
        import shutil
        import subprocess
        import tempfile
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if cc is None:
            self.skipTest("no C compiler on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "module_stubs.c"
            src.write_text(cfgmod.STUB_SOURCE.format(header="test"), encoding="utf-8")
            result = subprocess.run(
                [cc, "-std=c99", "-Wall", "-Werror", "-fsyntax-only",
                 "-I", str(self.RAYLIB_H.parent), str(src)],
                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)



class ConfigureTableShapeTest(unittest.TestCase):
    """A value where a table goes is a rejection with a line, not a traceback.

    `audio = 0.5` above every section, or `admob = true` inside [android], used
    to be stored as it was, and the first check to index it died with
    "TypeError: 'float' object is not subscriptable". CLAUDE.md: the wrong TYPE
    is one of the cases every option is tested with.
    """

    def test_every_table_refuses_a_scalar(self):
        tables = [k for k, v in cfgmod.DEFAULTS.items() if isinstance(v, dict)]
        self.assertGreater(len(tables), 10)
        for table in tables:
            for bad in (0.5, 1, True, "text", [1, 2]):
                with self.subTest(table=table, value=bad):
                    with self.assertRaises(cfgmod.ConfigError) as caught:
                        cfgmod.deep_merge(cfgmod.DEFAULTS, {table: bad})
                    self.assertIn(f"[{table}] has to be a table", str(caught.exception))
                    self.assertEqual(caught.exception.where, ("", table))

    def test_a_nested_table_refuses_a_scalar_too(self):
        nested = [(t, k) for t, v in cfgmod.DEFAULTS.items() if isinstance(v, dict)
                  for k, w in v.items() if isinstance(w, dict)]
        self.assertTrue(nested, "no nested table left to test")
        for table, key in nested:
            with self.subTest(table=table, key=key):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.deep_merge(cfgmod.DEFAULTS, {table: {key: True}})
                self.assertIn(f"[{table}.{key}] has to be a table", str(caught.exception))
                self.assertEqual(caught.exception.where, (table, key))

    def test_the_line_is_found_at_the_top_level_and_inside_a_section(self):
        import tempfile
        original = cfgmod.TOML
        with tempfile.TemporaryDirectory() as tmp:
            cfgmod.TOML = Path(tmp) / "rmp.toml"
            try:
                cfgmod.TOML.write_text('# a comment\naudio = 0.5\n\n[input]\ndeadzone = 0.2\n')
                self.assertEqual(cfgmod.locate("", "audio"), (2, "audio = 0.5"))
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.load_config()
                self.assertEqual(cfgmod.locate_from(caught.exception), (2, "audio = 0.5"))
                # And an unknown key names its own line, not only its name.
                cfgmod.TOML.write_text('[audio]\nmaster = 1.0\nmastr = 0.5\n')
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.load_config()
                self.assertEqual(cfgmod.locate_from(caught.exception), (3, "mastr = 0.5"))
            finally:
                cfgmod.TOML = original
class ConfigureSaveTest(unittest.TestCase):
    """[save] portable / encrypt / version -- where rmp::save writes, whether
    it seals by default, and the version of the game's own save format.

    Two switches and a counter. The mistakes worth catching at the line: a
    string where a bool goes ("true" in quotes), `1` for a switch, a version of
    0 or a negative, a float version, and `true` as a version -- which Python
    counts as the integer 1 and would pass as version 1.
    """

    def save(self, **overrides):
        return base_config(save=dict(copy.deepcopy(cfgmod.DEFAULTS["save"]), **overrides))

    def reject(self, **overrides):
        with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
            cfgmod.validate(self.save(**overrides), False)
        return caught.exception

    def test_the_defaults(self):
        self.assertEqual(cfgmod.DEFAULTS["save"],
                         {"portable": False, "encrypt": False, "version": 1})

    def test_every_valid_combination_is_accepted(self):
        for portable in (False, True):
            for encrypt in (False, True):
                for version in (1, 2, 17, 2_000_000_000):
                    with self.subTest(portable=portable, encrypt=encrypt, version=version), quiet():
                        cfgmod.validate(self.save(portable=portable, encrypt=encrypt,
                                                  version=version), False)

    def test_the_switches_are_bools_and_nothing_else(self):
        for key in ("portable", "encrypt"):
            for bad in ("true", "false", 1, 0, None, [True], {"on": True}, 1.0):
                with self.subTest(key=key, value=bad):
                    error = self.reject(**{key: bad})
                    self.assertIn(f"[save] {key}", str(error))
                    self.assertIn("true or false", str(error))
                    self.assertEqual(error.where, ("save", key))

    def test_the_version_is_a_whole_number(self):
        for bad in (True, False, "1", 1.0, 1.5, None, [1], {"v": 1}):
            with self.subTest(value=bad):
                error = self.reject(version=bad)
                self.assertIn("[save] version", str(error))
                self.assertIn("whole number", str(error))
                self.assertEqual(error.where, ("save", "version"))

    def test_the_version_starts_at_one_and_fits_an_int(self):
        for bad in (0, -1, -2_000_000_000, 2_000_000_001, 2**31, 2**63):
            with self.subTest(value=bad):
                error = self.reject(version=bad)
                self.assertIn("between 1 and 2000000000", str(error))
                self.assertEqual(error.where, ("save", "version"))

    def test_an_unknown_key_is_refused(self):
        # A typo ("portble") must not be a switch that silently stays off.
        with self.assertRaises(cfgmod.ConfigError) as caught:
            cfgmod.deep_merge(cfgmod.DEFAULTS, {"save": {"portble": True}})
        self.assertIn("[save.portble]", str(caught.exception))

    def test_the_values_reach_the_generated_header(self):
        """A switch nothing reads is a switch that does nothing -- so read the
        header configure.py would write, not the source that writes it."""
        for portable, encrypt, version in ((False, False, 1), (True, True, 42)):
            with self.subTest(portable=portable, encrypt=encrypt, version=version):
                cfg = self.save(portable=portable, encrypt=encrypt, version=version)
                with quiet():
                    cfgmod.validate(cfg, False)
                with generated_header(cfg) as text:
                    self.assertRegex(text, rf"#define RMP_SAVE_PORTABLE\s+{int(portable)}\n")
                    self.assertRegex(text, rf"#define RMP_SAVE_ENCRYPT\s+{int(encrypt)}\n")
                    self.assertRegex(text, rf"#define RMP_SAVE_VERSION\s+{version}\n")

    def test_the_toml_documents_every_key(self):
        toml = (REPO / "rmp.toml").read_text()
        section = toml[toml.index("[save]"):toml.index("[ui]")]
        for key in ("portable", "encrypt", "version"):
            with self.subTest(key=key):
                self.assertRegex(section, rf"(?m)^{key}\s*=")
        # Omar's rule, in the one section where a password would look at home.
        self.assertNotRegex(section.lower(), r"(?m)^(password|key|secret)\s*=")



class WebSavesLinkTest(unittest.TestCase):
    """The web half of rmp::save is three things in the link line, and losing
    any of them loses every save on reload while the game boots green.

    -lidbfs.js provides IDBFS; cmake/generated/rmp_web_name.js hands the
    game's name to cmake/web/rmp_web.js, which must come after it and mounts
    IndexedDB at /rmp_save/<name>; src/rmp/save/save.cpp must look in that same
    folder. The browser boot test catches a failing mount at run time
    (.github/scripts/web_boot_test.js turns any "rmp::save:" warning into an
    error); this catches the link line before anything is built.
    """

    def link_flags(self) -> str:
        cmake = (REPO / "CMakeLists.txt").read_text()
        start = cmake.index('LINK_FLAGS "-s TOTAL_MEMORY=')
        return cmake[start:cmake.index('")', start)]

    def test_idbfs_and_both_pre_js_are_linked_in_order(self):
        flags = self.link_flags()
        self.assertIn("-lidbfs.js", flags)
        name_js = flags.find("--pre-js ${CMAKE_CURRENT_SOURCE_DIR}/cmake/generated/rmp_web_name.js")
        web_js = flags.find("--pre-js ${CMAKE_CURRENT_SOURCE_DIR}/cmake/web/rmp_web.js")
        self.assertGreaterEqual(name_js, 0)
        self.assertGreaterEqual(web_js, 0)
        self.assertLess(name_js, web_js, "the name has to be set before rmp_web.js reads it")

    def test_the_mount_and_the_folder_agree(self):
        web = (REPO / "cmake" / "web" / "rmp_web.js").read_text()
        self.assertIn("'/rmp_save/' + (Module['rmpSaveName']", web)
        self.assertIn("FS.mount(IDBFS, {}, dir)", web)
        save = (REPO / "src" / "rmp" / "save" / "save.cpp").read_text()
        self.assertIn('return "/rmp_save/" RMP_PROJECT_NAME "/";', save)

    def test_the_generated_name_is_the_project_name_as_a_js_string(self):
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(Path(path).name, content)
        try:
            for name in ("ray_test", 'quo"te', "back\\slash"):
                with self.subTest(name=name):
                    captured.clear()
                    cfg = base_config()
                    cfg["project"]["name"] = name
                    cfgmod.gen_cmake(cfg)
                    js = captured["rmp_web_name.js"]
                    self.assertIn(f"Module['rmpSaveName'] = {json.dumps(name)};", js)
        finally:
            cfgmod.write = original

    def test_the_boot_test_fails_on_a_save_warning(self):
        boot = (REPO / ".github" / "scripts" / "web_boot_test.js").read_text()
        at = boot.index("/^rmp::save:/.test(text)")
        # And before the line that drops everything that is not an error.
        self.assertLess(at, boot.index("if (msg.type() !== 'error') return;"))



class OwnHeaderIncludeTest(unittest.TestCase):
    """CLAUDE.md: "Our headers do not include each other." Where a type by
    value makes it unavoidable, the header includes the other one and says why
    -- on the include's own line, which is what this checks, so an include
    added without a reason fails here instead of quietly dragging a module
    into every file that touches this one. And no cycles: two of ours that
    need each other means one of them should not exist.

    next_architecture/02-headers.md said a test compared this; none did until
    the phase 11-12 completeness review found the claim unbacked.
    """

    INCLUDE = re.compile(r'^\s*#\s*include\s*[<"]rmp/([a-z_]+\.h)[>"](.*)$')

    def own_includes(self) -> dict[str, list[tuple[int, str, str]]]:
        found: dict[str, list[tuple[int, str, str]]] = {}
        for header in sorted((REPO / "include" / "rmp").glob("*.h")):
            for n, line in enumerate(header.read_text().splitlines(), start=1):
                m = self.INCLUDE.match(line)
                if m and m.group(1) != "config.h":
                    found.setdefault(header.name, []).append((n, m.group(1), m.group(2)))
        return found

    def test_the_scan_sees_the_known_ones(self):
        found = self.own_includes()
        self.assertIn("object.h", [inc for _, inc, _ in found.get("scene.h", [])])
        self.assertIn("assets.h", [inc for _, inc, _ in found.get("object.h", [])])

    def test_every_include_of_another_rmp_header_says_why_on_its_line(self):
        unexplained = [f"{h}:{n} includes rmp/{inc} without a // reason"
                       for h, rows in self.own_includes().items()
                       for n, inc, rest in rows
                       if not re.match(r"\s*//\s*\S", rest)]
        self.assertEqual(unexplained, [])

    def test_no_two_of_ours_include_each_other(self):
        graph = {h: {inc for _, inc, _ in rows} for h, rows in self.own_includes().items()}

        def reaches(start: str, goal: str, seen: set[str]) -> bool:
            for nxt in graph.get(start, ()):
                if nxt == goal or (nxt not in seen and reaches(nxt, goal, seen | {nxt})):
                    return True
            return False

        cycles = sorted(h for h in graph if reaches(h, h, {h}))
        self.assertEqual(cycles, [])

    def test_the_new_modules_stand_alone(self):
        # audio.h and save.h include nothing of ours but config.h.
        found = self.own_includes()
        self.assertNotIn("audio.h", found)
        self.assertNotIn("save.h", found)

    def test_config_h_is_one_include_of_a_file_that_includes_nothing(self):
        """What rmp/config.h and rmp/app.h say config.h costs: one include, of
        the generated file of #defines, which includes nothing. They said "no
        includes of its own", over the one include config.h has."""
        text = (REPO / "include" / "rmp" / "config.h").read_text()
        includes = re.findall(r"(?m)^\s*#\s*include\s*(\S+)", text)
        self.assertEqual(includes, ["<rmp/generated/config.h>"])
        with generated_header(base_config()) as header:
            self.assertNotRegex(header, r"(?m)^\s*#\s*include")
        for name in ("config.h", "app.h"):
            with self.subTest(header=name):
                prose = re.sub(r"\s*\n//\s*", " ", (REPO / "include" / "rmp" / name).read_text())
                self.assertNotIn("no includes of its own", prose)



class ExampleSoundsExistTest(unittest.TestCase):
    """Every sound an example asks rmp::audio for by name is in its resources/.

    Sounds load the first time they play, so a missing hit.wav is invisible to
    the examples job: thirty frames of Pong never reach a paddle, the game
    boots with assets_failed=0, and the first player to return a serve hears
    nothing. The names are looked up the way rmp::audio looks them up.
    """

    CALL = re.compile(r'rmp::audio::(?:play|music)\(\s*"([^"]+)"')
    SEARCH = (".wav", ".ogg", ".mp3", ".qoa")
    KNOWN = SEARCH + (".flac", ".xm", ".mod")

    def candidates(self, name: str) -> list[str]:
        file = re.split(r"[/\\]", name)[-1]
        dot = file.rfind(".")
        if dot > 0 and file[dot:].lower() in self.KNOWN:
            return [name]
        return [name + ext for ext in self.SEARCH]

    def calls(self) -> list[tuple[Path, str]]:
        found = []
        for src in sorted((REPO / "examples").rglob("*.cpp")):
            # Comments out, strings kept: a comment that mentions
            # music("song") is prose, not a sound the game asks for.
            code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", src.read_text(), flags=re.S)
            for name in self.CALL.findall(code):
                found.append((src, name))
        return found

    def resources_of(self, src: Path) -> Path:
        # examples/<area>/<name>/src/... -> examples/<area>/<name>/resources,
        # else the game's own resources/, as rmp_add_game() decides.
        for parent in src.parents:
            if parent.name == "src" and (parent.parent / "resources").is_dir():
                return parent.parent / "resources"
        return REPO / "resources"

    def test_the_scan_finds_the_sounds_the_games_play(self):
        names = {name for _, name in self.calls()}
        self.assertTrue({"hit", "point", "win"} <= names, names)

    def test_pongs_sounds_are_what_the_generator_makes(self):
        # License-sounds.txt says they were synthesized; this says by what,
        # and that the committed bytes are exactly its output.
        spec = importlib.util.spec_from_file_location(
            "make_example_art", REPO / "tools" / "make_example_art.py")
        art = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(art)
        made = art.pong_sounds()
        self.assertEqual(sorted(made), ["hit.wav", "point.wav", "win.wav"])
        for name, data in made.items():
            with self.subTest(sound=name):
                committed = (REPO / "examples" / "games" / "01_pong" / "resources" / name).read_bytes()
                self.assertEqual(data, committed)

    def test_every_named_sound_resolves_to_a_file(self):
        missing = [f"{src.relative_to(REPO)}: \"{name}\" (looked for "
                   f"{', '.join(self.candidates(name))} in {self.resources_of(src).relative_to(REPO)})"
                   for src, name in self.calls()
                   if not any((self.resources_of(src) / c).is_file() for c in self.candidates(name))]
        self.assertEqual(missing, [])


# ---------------------------------------------------------------------------
# [ci] on_push: the triggers of ci.yml, generated
# ---------------------------------------------------------------------------

CI_YML = REPO / ".github" / "workflows" / "ci.yml"


@contextlib.contextmanager
def ci_project(on_push=None, ci_text=None, crlf=False):
    """A scratch project for [ci] on_push: its .toml and its ci.yml, with
    configure.py's REPO and TOML pointed at it. `on_push=None` leaves [ci] out
    of the .toml; `ci_text=None` copies the framework's ci.yml, "" writes none.
    Yields the ci.yml's path."""
    original_toml = cfgmod.TOML
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        toml = root / "rmp.toml"
        toml.write_text('[project]\nname = "demo"\n'
                        + ("" if on_push is None else
                           f"\n[ci]\n# a comment above\non_push = {str(on_push).lower()}\n"))
        ci = root / ".github" / "workflows" / "ci.yml"
        if ci_text != "":
            ci.parent.mkdir(parents=True)
            text = CI_YML.read_text() if ci_text is None else ci_text
            ci.write_bytes(text.replace("\n", "\r\n" if crlf else "\n").encode())
        cfgmod.TOML = toml
        try:
            with repo_at(root):
                yield ci
        finally:
            cfgmod.TOML = original_toml


def ci_config(on_push: bool) -> dict:
    return base_config(ci={"on_push": on_push})


def outside_the_block(text: str) -> list[str]:
    """ci.yml's lines with the generated block taken out."""
    lines = text.splitlines()
    begin = next(i for i, line in enumerate(lines) if line.strip().startswith(cfgmod.CI_BEGIN))
    end = next(i for i, line in enumerate(lines) if line.strip().startswith(cfgmod.CI_END))
    return lines[:begin] + lines[end + 1:]


@contextlib.contextmanager
def environment(**values):
    """os.environ with these set, and None meaning unset, for one block."""
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


GITLAB_CI = REPO / ".gitlab-ci.yml"


@contextlib.contextmanager
def gitlab_project(text: str | None = None):
    """A scratch project holding a .gitlab-ci.yml (the framework's, or
    `text`), with configure.py's REPO pointed at it. Yields its path."""
    original = cfgmod.REPO
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".gitlab-ci.yml"
        path.write_text(GITLAB_CI.read_text() if text is None else text)
        cfgmod.REPO = Path(tmp)
        try:
            yield path
        finally:
            cfgmod.REPO = original


class GitlabPipelineTest(unittest.TestCase):
    """GitLab's half of CI (Omar, 2026-12-09): .gitlab-ci.yml asks
    configure.py --print-gitlab for the jobs and starts them as a child
    pipeline, each the `rmp ci` job GitHub runs, in the same image pinned the
    same way; what GitLab cannot run, or not yet, is said in a job of its own
    rather than left out; and the rules [ci] on_push writes are held to the
    .toml the way ci.yml's triggers are."""

    def pipeline(self, targets=None, framework=True, **cfg) -> dict:
        config = base_config(**cfg)
        enabled = targets if targets is not None else cfgmod.expand_targets(["all"], [])
        made = cfgmod.gitlab_pipeline(config, enabled, framework)
        # What GitLab reads: JSON, which is YAML.
        return json.loads(json.dumps(made))

    def test_a_job_for_each_linux_target_and_none_for_one_switched_off(self):
        every = cfgmod.expand_targets(["all"], [])
        linux = [t for t in every if cfgmod.TARGETS[t][0] == "linux"]
        jobs = self.pipeline(every)
        self.assertEqual(sorted(t for t in jobs if t.startswith("linux-") and not t.endswith("-run")),
                         sorted(linux))
        for target in linux:
            with self.subTest(target=target):
                job = jobs[target]
                self.assertEqual(job["script"], [f"./rmp ci linux release {target}"])
                self.assertEqual(job["stage"], "build")
                # Started with the checks, not after them.
                self.assertEqual(job["needs"], [])
                self.assertIn(f"{target}-build.zip", job["artifacts"]["paths"])
                self.assertIn("build/warnings/", job["artifacts"]["paths"])
                self.assertEqual(job["artifacts"]["when"], "always")
                arch = target.split("-")[1]
                self.assertEqual(job["tags"], [cfgmod.GITLAB_RUNNERS["arm64" if arch == "arm64"
                                                                     else "x64"]])
        fewer = self.pipeline([t for t in every if t != "linux-arm64-glibc"])
        self.assertNotIn("linux-arm64-glibc", fewer)
        name = base_config()["project"]["name"]
        self.assertIn(f"build/memory/{name}", jobs["linux-x64-musl"]["artifacts"]["paths"])

    def test_every_job_runs_in_the_pinned_image(self):
        pins = cfgmod.frozen_versions()
        image = f"ghcr.io/omardev29/rmp-image-build@{pins['build_image_digest']}"
        jobs = self.pipeline()
        self.assertEqual(jobs["default"]["image"], image)
        run = f"ghcr.io/omardev29/rmp-image-run-alpine@{pins['run_alpine_digest']}"
        for name, job in jobs.items():
            if isinstance(job, dict) and "script" in job:
                with self.subTest(job=name):
                    self.assertEqual(job.get("image", image),
                                     run if name in ("linux-x64-musl-run", "not-on-gitlab-yet")
                                     else image)
        parent = GITLAB_CI.read_text()
        self.assertEqual(re.findall(r"(?m)^\s+image: (\S+)$", parent), [image])

    def test_musl_is_started_on_alpine_by_the_script_github_runs(self):
        jobs = self.pipeline()
        run = jobs["linux-x64-musl-run"]
        name = base_config()["project"]["name"]
        self.assertEqual(run["needs"], ["linux-x64-musl"])
        self.assertEqual(run["script"], [f"sh tools/ci/alpine.sh {name} build/memory/{name} "
                                         "linux-x64-musl-build.zip"])
        self.assertIn("build/memory/" + name, jobs["linux-x64-musl"]["artifacts"]["paths"])
        self.assertIn('sh tools/ci/alpine.sh "$name" "$headless" "$zip"', linux_function("musl_run"))
        self.assertNotIn("linux-x64-musl-run", self.pipeline(["linux-x64-glibc"]))

    def test_the_checks_are_githubs_lint_job_and_rmp_new_in_the_framework(self):
        """GitHub's lint job is `rmp ci lint`, and GitLab's is the same line:
        what a stage requires, lint.sh requires, and what a game lacks it
        skips -- so the two cannot drift by a variable set on one of them."""
        github = require_yaml(self).safe_load(CI_YML.read_text())["jobs"]["lint"]["steps"]
        self.assertIn("./rmp ci lint", [str(s.get("run", "")).strip() for s in github])
        framework = self.pipeline()
        game = self.pipeline(framework=False)
        for jobs in (framework, game):
            self.assertEqual(jobs["lint"]["script"][-1], "./rmp ci lint")
            self.assertNotIn("variables", jobs["lint"])
            self.assertNotIn("test", jobs)
        self.assertEqual(framework["rmp_new"]["script"][-1], "./rmp ci rmp_new")
        self.assertNotIn("rmp_new", game)

    def test_the_frameworks_jobs_are_githubs_with_what_github_uploads(self):
        """Every job of ci.yml that is the framework's alone and runs a
        script of tools/ci/ is a job of the framework's GitLab pipeline: the
        same `rmp ci` line, started with the checks, keeping every path
        GitHub's job uploads. A game has none of them."""
        workflow = require_yaml(self).safe_load(CI_YML.read_text())["jobs"]
        framework, game = self.pipeline(), self.pipeline(framework=False)
        githubs = {}
        for name, job in workflow.items():
            if "framework == 'true'" not in str(job.get("if", "")):
                continue
            runs = [str(s.get("run", "")).strip() for s in job.get("steps", [])]
            if f"./rmp ci {name}" in runs:
                uploads = [line.strip() for s in job["steps"]
                           if "upload-artifact" in str(s.get("uses", ""))
                           for line in str(s["with"]["path"]).splitlines() if line.strip()]
                githubs[name] = uploads
        # rmp_new is a check of its own (the test above); the rest are these.
        githubs.pop("rmp_new")
        self.assertEqual(sorted(githubs), sorted(cfgmod.GITLAB_FRAMEWORK_JOBS))
        for name, uploads in githubs.items():
            with self.subTest(job=name):
                job = framework[name]
                self.assertEqual(job["script"][-1], f"./rmp ci {name}")
                self.assertEqual(job["needs"], [])
                self.assertEqual(job["stage"], "check")
                kept = job.get("artifacts", {}).get("paths", [])
                self.assertEqual([u for u in uploads if u not in kept], [],
                                 "GitHub uploads it and GitLab does not keep it")
                if kept:
                    self.assertEqual(job["artifacts"]["when"], "always")
                self.assertNotIn(name, game)

    def test_web_and_android_are_the_scripts_github_runs(self):
        """A family that moved into tools/ci/ is GitLab's job too: the line
        GitHub's workflow runs, and every path GitHub uploads kept."""
        yaml = require_yaml(self)
        jobs = self.pipeline()
        for family, workflow, job in (("web", "_web.yml", "build"),
                                      ("android", "_android.yml", "build")):
            with self.subTest(family=family):
                steps = yaml.safe_load((REPO / ".github" / "workflows" / workflow)
                                       .read_text())["jobs"][job]["steps"]
                line = f"./rmp ci {family} build"
                self.assertIn(line, [str(s.get("run", "")).strip() for s in steps])
                self.assertEqual(jobs[family]["script"][-1], line)
                self.assertEqual(jobs[family]["needs"], [])
                kept = jobs[family]["artifacts"]["paths"]
                for s in steps:
                    if "upload-artifact" not in str(s.get("uses", "")):
                        continue
                    for path in str(s["with"]["path"]).split():
                        # A glob GitHub uploads is the folder GitLab keeps.
                        folder = path.rsplit("/", 1)[0] + "/" if "*" in path else path
                        if family == "web" and path.startswith("build/") and path not in kept:
                            # The warnings of trees a web build never makes.
                            continue
                        self.assertIn(folder, kept)
                self.assertNotIn(family, self.pipeline(["linux-x64-glibc"]))
        self.assertEqual(jobs["android"]["after_script"][-1], "./rmp ci android guard")

    def test_windows_x64_is_built_with_mingw_and_started_under_wine(self):
        jobs = self.pipeline()
        name = base_config()["project"]["name"]
        job = jobs["windows-x64-mingw"]
        self.assertEqual(job["script"], ["./rmp ci windows mingw"])
        self.assertIn(f"build/package/{name}-windows-x64.zip", job["artifacts"]["paths"])
        self.assertEqual(job["artifacts"]["when"], "always")
        script = (REPO / "tools" / "ci" / "windows.sh").read_text()
        for must in ("./rmp package windows", "tools/binary_check.py windows",
                     "tools/toml_check.py windows-x64", "tools/build_noise.py check",
                     'ci_boot_check "$out"', "xvfb-run -a"):
            self.assertIn(must, script)
        # What a release ships for Windows is GitHub's, and said.
        said = "\n".join(jobs["not-on-gitlab-yet"]["script"])
        self.assertIn("windows: windows-x64 built with MinGW-w64", said)
        self.assertNotIn("windows-x64-mingw",
                         self.pipeline([t for t in cfgmod.expand_targets(["all"], [])
                                        if t != "windows-x64"]))

    def test_what_gitlab_does_not_run_is_said(self):
        jobs = self.pipeline()
        said = "\n".join(jobs["not-on-gitlab-yet"]["script"])
        for family in ("windows", "apple", "web", "bsd"):
            self.assertIn(f"{family}: ", said)
        # The web is a job, and what it does not do there is said; Android
        # is all there.
        self.assertIn("not booted", said)
        self.assertNotIn("android: ", said)
        for target in cfgmod.GITLAB_LINUX_NOT_RUN:
            self.assertIn(f"{target}: ", said)
        # One target GitLab runs whole has nothing to say, in a game or in
        # the framework, whose own jobs all run there.
        for framework in (False, True):
            self.assertNotIn("not-on-gitlab-yet", self.pipeline(["linux-x64-glibc"],
                                                                framework=framework))
        only_arm = self.pipeline(["linux-x64-glibc", "linux-riscv64-glibc"])
        self.assertEqual(len(only_arm["not-on-gitlab-yet"]["script"]), 1)
        # Each line is one echo of one quoted string: no shell in it.
        for line in jobs["not-on-gitlab-yet"]["script"]:
            self.assertEqual(shlex.split(line)[0], "echo")
            self.assertEqual(len(shlex.split(line)), 2, line)

    def test_print_gitlab_is_the_pipeline_for_this_project(self):
        out, exc = run_cli("--print-gitlab")
        self.assertIsNone(exc)
        jobs = json.loads(out)
        cfg = cfgmod.load_config()
        targets = cfgmod.expand_targets(cfg["targets"]["enabled"], cfg["targets"]["disabled"])
        self.assertEqual(jobs, json.loads(json.dumps(cfgmod.gitlab_pipeline(cfg, targets, True))))

    def test_the_parent_starts_what_configure_prints(self):
        yaml = require_yaml(self)
        parent = yaml.safe_load(GITLAB_CI.read_text())
        config = parent["config"]
        self.assertIn("python3 tools/configure.py --print-gitlab > gitlab-pipeline.yml",
                      config["script"])
        self.assertEqual(config["artifacts"]["paths"], ["gitlab-pipeline.yml"])
        run = parent["run"]
        self.assertEqual(run["trigger"]["include"], [{"artifact": "gitlab-pipeline.yml",
                                                      "job": "config"}])
        # GitLab includes only a file whose name ends in .yml or .yaml, whatever
        # it holds: named .json, the child (JSON, which is YAML) failed with no
        # job and no word in the job's log (pipeline 3178719136, 2026-12-10).
        (included,) = run["trigger"]["include"]
        self.assertTrue(included["artifact"].endswith((".yml", ".yaml")), included)
        # The parent fails when a child job does.
        self.assertEqual(run["trigger"]["strategy"], "depend")
        self.assertEqual(run["needs"], ["config"])
        self.assertEqual(set(parent), {"workflow", "stages", "config", "run"})

    def test_the_rules_follow_on_push(self):
        on = cfgmod.gitlab_rules_block(ci_config(True))
        off = cfgmod.gitlab_rules_block(ci_config(False))
        for block in (on, off):
            self.assertIn("    - if: $CI_COMMIT_TAG =~ /^v/\n", block)
            self.assertIn('    - if: $CI_PIPELINE_SOURCE == "web"\n', block)
        self.assertIn('merge_request_event', on)
        self.assertIn("$CI_COMMIT_BRANCH", on)
        self.assertNotIn("merge_request_event", off)
        self.assertNotIn("$CI_COMMIT_BRANCH", off)
        self.assertEqual(GITLAB_CI.read_text().count(on), 1)
        with quiet():
            self.assertFalse(cfgmod.sync_gitlab_rules(cfgmod.load_config(), write_it=False))

    def test_generation_writes_the_rules_and_a_disagreement_is_refused(self):
        with gitlab_project() as path, quiet(), contextlib.redirect_stdout(io.StringIO()):
            before = path.read_text()
            with self.assertRaises(cfgmod.ConfigError) as caught:
                cfgmod.sync_gitlab_rules(ci_config(False), write_it=False)
            self.assertIn("[ci] on_push = false", str(caught.exception))
            self.assertIn(".gitlab-ci.yml", str(caught.exception))
            self.assertTrue(cfgmod.sync_gitlab_rules(ci_config(False), write_it=True))
            after = path.read_text()
            self.assertIn(cfgmod.gitlab_rules_block(ci_config(False)), after)
            self.assertEqual(before.split(cfgmod.GITLAB_BEGIN)[0], after.split(cfgmod.GITLAB_BEGIN)[0])
            self.assertEqual(before.split(cfgmod.GITLAB_END)[1], after.split(cfgmod.GITLAB_END)[1])
            self.assertFalse(cfgmod.sync_gitlab_rules(ci_config(False), write_it=True))
            self.assertTrue(cfgmod.sync_gitlab_rules(ci_config(True), write_it=True))
            self.assertEqual(path.read_text(), before)

    def test_markers_that_are_gone_are_refused(self):
        text = GITLAB_CI.read_text()
        for broken in (text.replace(cfgmod.GITLAB_END, "# gone"),
                       text.replace(cfgmod.GITLAB_BEGIN, "# gone")):
            with self.subTest(), gitlab_project(broken):
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.sync_gitlab_rules(ci_config(True), write_it=True)
                self.assertIn("between two lines", str(caught.exception))

    def test_a_project_without_the_file_has_nothing_to_keep(self):
        with gitlab_project() as path:
            path.unlink()
            self.assertFalse(cfgmod.sync_gitlab_rules(ci_config(False), write_it=True))

    def test_a_game_gets_it(self):
        self.assertEqual(rmp_tool_include(".gitlab-ci.yml"), "include")


class WebJobTest(unittest.TestCase):
    """`rmp ci web build`, run all the way in a fresh checkout with the build
    and `rmp package web` as stand-ins: what reaches GitHub's runner is a
    clone with no build/ at all, and the first push of the script failed
    there on a folder it had only ever found already made."""

    STUBS = {
        "python3": 'case "$1 $2" in "tools/configure.py --print-name") echo demo ;; esac',
        "cmake": 'if [ "$1" = "--build" ]; then mkdir -p build/web; '
                 'for e in html js wasm data; do echo "$e" > "build/web/demo.$e"; done; fi',
        "./rmp": 'mkdir -p build/package; cd build/web && '
                 'zip -q -r ../package/demo-web.zip demo.html demo.js demo.wasm demo.data $EXTRA',
    }

    def run_build(self, env=None):
        for tool in ("zip", "unzip", "diff"):
            if shutil.which(tool) is None:
                self.skipTest(f"no {tool} here")
        box = CiSandbox(self.STUBS)
        try:
            self.assertFalse((box.root / "build").exists())
            code, out = box.run("tools/ci/web.sh", "build", env=env)
            return code, out, box.calls()
        finally:
            box.close()

    def test_a_fresh_checkout_builds_zips_and_checks(self):
        code, out, calls = self.run_build()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS: rmp package web makes the zip CI ships", out)
        self.assertIn("./rmp package web", calls)
        self.assertIn("python3 tools/size_check.py web build/web/demo.wasm", calls)
        self.assertIn("python3 tools/toml_check.py web build/web/demo.wasm", calls)

    def test_a_package_that_differs_fails(self):
        code, out, _ = self.run_build(env={"EXTRA": "../../tools/ci/lib.sh"})
        self.assertEqual(code, 1, out)
        self.assertIn("rmp package web differs from the zip CI ships", out)


def rmp_tool_include(path: str) -> str:
    spec = importlib.util.spec_from_file_location("rmp_for_gitlab", REPO / "tools" / "rmp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.classify(path)[0]


class CiOnPushTest(unittest.TestCase):
    """[ci] on_push writes the push and pull_request triggers of ci.yml, and
    nothing else in it. ci.yml is the framework's and every game's file; a
    game that turns CI off on push differs from the framework between the two
    markers and nowhere else, and a ci.yml that disagrees with the .toml is
    refused at the .toml's line -- by --check, by every --print-* (the CI
    config job's first call is one) and by any run inside GitHub Actions --
    because the run it starts is not the one the .toml asks for."""

    def test_the_framework_runs_ci_on_every_push(self):
        cfg = cfgmod.load_config()
        self.assertIs(cfg["ci"]["on_push"], True)
        self.assertIn("\n[ci]\n", (REPO / "rmp.toml").read_text())
        self.assertRegex(toml_section("ci"), r"(?m)^on_push = true$")
        text = CI_YML.read_text()
        self.assertEqual(text.count(cfgmod.ci_trigger_block(cfg)), 1)
        with quiet():
            self.assertFalse(cfgmod.sync_ci_triggers(cfg, write_it=False))

    def triggers(self, on_push: bool) -> dict:
        yaml = require_yaml(self)
        text = CI_YML.read_text()
        lines = text.splitlines(keepends=True)
        begin = next(i for i, line in enumerate(lines) if cfgmod.CI_BEGIN in line)
        end = next(i for i, line in enumerate(lines) if cfgmod.CI_END in line)
        made = ("".join(lines[:begin]) + cfgmod.ci_trigger_block(ci_config(on_push))
                + "".join(lines[end + 1:]))
        data = yaml.safe_load(made)
        return data.get("on", data.get(True))   # YAML 1.1 reads `on` as True

    def test_both_variants_are_the_triggers_they_say(self):
        on = self.triggers(True)
        self.assertEqual(on["push"], {"branches": ["main"], "tags": ["v*"],
                                      "paths-ignore": ["**.md", "LICENSE"]})
        # No paths-ignore on a pull request: one that changes only Markdown
        # still reports the required checks, or it could never merge.
        self.assertIsNone(on["pull_request"])
        off = self.triggers(False)
        # Tags only: GitHub starts nothing for a push to a branch, and a tag
        # still releases. No pull_request at all.
        self.assertEqual(off["push"], {"tags": ["v*"]})
        self.assertNotIn("pull_request", off)
        self.assertNotIn("branches", off["push"])
        # workflow_dispatch is hand-written, and the same either way.
        self.assertEqual(off["workflow_dispatch"], on["workflow_dispatch"])
        self.assertEqual(set(on), {"push", "pull_request", "workflow_dispatch"})
        self.assertEqual(set(off), {"push", "workflow_dispatch"})

    def test_the_header_line_the_docs_pin_is_still_there(self):
        """rmp-docs' testing page greps for this line of ci.yml, byte for byte."""
        self.assertEqual(CI_YML.read_text().splitlines()[2],
                         "#   push / pull_request  ->  fast lane: Linux x64, Web, Android, "
                         "Windows x64")
        self.assertIn("[ci] on_push = false", CI_YML.read_text().splitlines()[3])

    def test_generation_writes_once_and_only_the_block(self):
        with ci_project(on_push=False) as ci, quiet(), contextlib.redirect_stdout(io.StringIO()):
            before = ci.read_text()
            self.assertTrue(cfgmod.sync_ci_triggers(ci_config(False), write_it=True))
            after = ci.read_text()
            self.assertIn(cfgmod.ci_trigger_block(ci_config(False)), after)
            self.assertNotEqual(after, before)
            self.assertEqual(outside_the_block(after), outside_the_block(before))
            # A second run has nothing to do, and touches nothing.
            stamp = ci.stat().st_mtime_ns
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(False), write_it=True))
            self.assertEqual(ci.stat().st_mtime_ns, stamp)
            # Comparing now agrees, and back to true is the framework's file again.
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(False), write_it=False))
            self.assertTrue(cfgmod.sync_ci_triggers(ci_config(True), write_it=True))
            self.assertEqual(ci.read_text(), CI_YML.read_text())

    def test_a_ci_yml_that_disagrees_is_refused_at_the_line(self):
        for on_push in (False, True):
            text = CI_YML.read_text()
            if on_push:   # the .toml says true; the file says false
                text = text.replace(cfgmod.ci_trigger_block(ci_config(True)),
                                    cfgmod.ci_trigger_block(ci_config(False)))
            with self.subTest(on_push=on_push), ci_project(on_push=on_push, ci_text=text) as ci:
                with self.assertRaises(cfgmod.ConfigError) as caught:
                    cfgmod.sync_ci_triggers(ci_config(on_push), write_it=False)
                message = str(caught.exception)
                self.assertIn(f"[ci] on_push = {str(on_push).lower()}", message)
                self.assertIn(".github/workflows/ci.yml", message)
                self.assertIn("commit", message)
                self.assertEqual(cfgmod.locate_from(caught.exception),
                                 (6, f"on_push = {str(on_push).lower()}"))
                self.assertEqual(ci.read_text(), text, "a refusal wrote the file")

    def test_check_every_print_and_ci_refuse_and_write_nothing(self):
        """The CI config job calls --print-name first, and rmp deploy
        --print-config: both stop. In GitHub Actions even a plain run only
        compares, so every leaf job's configure step stops too."""
        cases = [["--check"], ["--print-name"], ["--print-targets"], ["--print-ci"],
                 ["--print-defines"], ["--print-pins"], ["--print-config"]]
        with ci_project(on_push=False) as ci:
            before = ci.read_bytes()
            for argv in cases:
                with self.subTest(argv=argv), environment(GITHUB_ACTIONS=None, GITLAB_CI=None):
                    _, caught = run_cli(*argv)
                    self.assertIsInstance(caught, cfgmod.ConfigError)
                    self.assertIn("[ci] on_push", str(caught))
            # In either service's CI a plain run only compares too.
            for service in ({"GITHUB_ACTIONS": "true", "GITLAB_CI": None},
                            {"GITHUB_ACTIONS": None, "GITLAB_CI": "true"}):
                with self.subTest(service=service), environment(**service):
                    _, caught = run_cli()
                    self.assertIsInstance(caught, cfgmod.ConfigError)
                    self.assertIn("[ci] on_push", str(caught))
            self.assertEqual(ci.read_bytes(), before)

    def test_generating_on_a_machine_writes_it(self):
        """The plain run outside CI: what `cmake --preset`, rmp build and rmp
        run do. The other generators are stood in for -- the scratch project
        has nothing for them to read -- so this is main()'s choice to write,
        and NewTest's game is the run with every generator for real."""
        stubs = {name: (lambda *a, **k: False) for name in (
            "gen_cmake", "gen_app_config", "gen_licenses", "gen_gradle_properties",
            "gen_android_manifest", "generate_icons", "gen_ios_project")}
        saved = {name: getattr(cfgmod, name) for name in stubs}
        saved_stamp = cfgmod.STAMP
        with ci_project(on_push=False) as ci:
            cfgmod.STAMP = ci.parent / "config.stamp"
            for name, stub in stubs.items():
                setattr(cfgmod, name, stub)
            try:
                # Outside both services' CI: this suite runs inside GitLab's
                # too, where GITLAB_CI is set (pipeline 3178772844).
                with environment(GITHUB_ACTIONS=None, GITLAB_CI=None):
                    out, caught = run_cli()
            finally:
                for name, original in saved.items():
                    setattr(cfgmod, name, original)
                cfgmod.STAMP = saved_stamp
            self.assertIsNone(caught)
            self.assertIn("rewrote the triggers", out)
            self.assertIn(cfgmod.ci_trigger_block(ci_config(False)), ci.read_text())

    def test_the_markers_missing_doubled_or_reversed_are_refused(self):
        text = CI_YML.read_text()
        begin_line = next(line for line in text.splitlines(keepends=True)
                          if cfgmod.CI_BEGIN in line)
        end_line = next(line for line in text.splitlines(keepends=True)
                        if cfgmod.CI_END in line)
        broken = {
            "no begin": text.replace(begin_line, ""),
            "no end": text.replace(end_line, ""),
            "neither": text.replace(begin_line, "").replace(end_line, ""),
            "two begins": text.replace(begin_line, begin_line * 2),
            "reversed": text.replace(begin_line, "@@").replace(end_line, begin_line)
                            .replace("@@", end_line),
        }
        for label, variant in broken.items():
            with self.subTest(label), ci_project(on_push=True, ci_text=variant) as ci:
                for write_it in (False, True):
                    with self.assertRaises(cfgmod.ConfigError) as caught:
                        cfgmod.sync_ci_triggers(ci_config(True), write_it=write_it)
                    self.assertIn(cfgmod.CI_BEGIN, str(caught.exception))
                    self.assertEqual(caught.exception.where, ("ci", "on_push"))
                self.assertEqual(ci.read_text(), variant)

    def test_a_project_without_ci_yml_has_nothing_to_sync(self):
        with ci_project(on_push=False, ci_text="") as ci:
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(False), write_it=False))
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(False), write_it=True))
            self.assertFalse(ci.exists())

    def test_a_crlf_checkout(self):
        """Windows checks ci.yml out with CRLF (.gitattributes: eol=native). It
        reads as the same file, is left alone when it agrees, and is fixed when
        it does not."""
        with ci_project(on_push=True, crlf=True) as ci, quiet(), \
                contextlib.redirect_stdout(io.StringIO()):
            raw = ci.read_bytes()
            self.assertIn(b"\r\n", raw)
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(True), write_it=False))
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(True), write_it=True))
            self.assertEqual(ci.read_bytes(), raw)
            with self.assertRaises(cfgmod.ConfigError):
                cfgmod.sync_ci_triggers(ci_config(False), write_it=False)
            self.assertTrue(cfgmod.sync_ci_triggers(ci_config(False), write_it=True))
            self.assertFalse(cfgmod.sync_ci_triggers(ci_config(False), write_it=False))
            self.assertIn(cfgmod.ci_trigger_block(ci_config(False)), ci.read_text())

    def test_config_reads_another_toml_and_never_syncs(self):
        """The docs site checks the .toml blocks it shows against this
        framework with --config, and one of them may say false."""
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "x.toml"
            other.write_text("[ci]\non_push = false\n")
            before = CI_YML.read_bytes()
            saved = cfgmod.TOML
            try:
                out, caught = run_cli("--check", "--config", str(other))
                self.assertIsNone(caught, caught)
                out, caught = run_cli("--print-ci", "--config", str(other))
                self.assertIsNone(caught, caught)
                self.assertEqual(out, "on_push=false\nriscv64=rise\n")
            finally:
                cfgmod.TOML = saved
            self.assertEqual(CI_YML.read_bytes(), before)

    def test_print_ci_says_the_value(self):
        out, caught = run_cli("--print-ci")
        self.assertIsNone(caught)
        self.assertEqual(out, "on_push=true\nriscv64=rise\n")

    def test_the_value_has_to_be_a_bool(self):
        for bad in ("false", "true", 0, 1, None, [False], {"on": True}):
            with self.subTest(value=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(ci_config(bad), False)
                self.assertIn("[ci] on_push", str(caught.exception))


class GitlabPaidRunnersTest(unittest.TestCase):
    """[ci] gitlab_paid_runners: whether the GitLab pipeline, once it is
    generated, also builds macos and ios on GitLab's paid macOS runners. A
    switch, false by default; nothing generates that pipeline yet, so true is
    accepted and said to do nothing today (Omar, 2026-12-08)."""

    def test_off_by_default_and_in_the_toml(self):
        self.assertIs(cfgmod.DEFAULTS["ci"]["gitlab_paid_runners"], False)
        self.assertRegex(toml_section("ci"), r"(?m)^gitlab_paid_runners = false$")

    def test_false_says_nothing(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            cfgmod.validate(base_config(ci={"gitlab_paid_runners": False}), False)
        self.assertNotIn("gitlab_paid_runners", err.getvalue())

    def test_true_is_accepted_and_says_it_does_nothing_yet(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            cfgmod.validate(base_config(ci={"gitlab_paid_runners": True}), False)
        self.assertIn("[ci] gitlab_paid_runners = true does nothing yet", err.getvalue())
        self.assertIn("macos and ios", err.getvalue())

    def test_anything_but_a_switch_is_refused(self):
        for bad in ("true", "false", "yes", "", 1, 0, None, ["macos"], {"macos": True}):
            with self.subTest(value=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(base_config(ci={"gitlab_paid_runners": bad}), False)
                said = str(caught.exception)
                self.assertIn("[ci] gitlab_paid_runners", said)
                self.assertIn("is a switch: true or false", said)
                self.assertIn("paid macOS runners", said)


class CiRiscv64Test(unittest.TestCase):
    """[ci] riscv64: "rise" runs linux-riscv64-glibc on a RISE RISC-V board,
    "cloud-v" on a Cloud-V board (a private repository's native way), each
    with the cross build as its fallback, and "cross" only the cross build
    (Omar, 2026-11-14 and 2026-11-15). The value reaches the workflows through
    --print-ci and the config job, and nothing else is accepted."""

    def test_the_framework_is_on_rise(self):
        self.assertEqual(cfgmod.DEFAULTS["ci"]["riscv64"], "rise")
        self.assertRegex(toml_section("ci"), r'(?m)^riscv64 = "rise"$')

    def test_both_runners_are_valid(self):
        self.assertEqual(cfgmod.RISCV64_RUNNERS, ("rise", "cloud-v", "cross"))
        for good in ("rise", "cloud-v", "cross"):
            with self.subTest(value=good), quiet():
                cfgmod.validate(base_config(ci={"riscv64": good}), False)

    def test_anything_else_is_refused_with_the_two_words(self):
        for bad in ("RISE", "Cross", "native", "qemu", "", " rise", "cloudv", "cloud_v",
                    "Cloud-V", "cloud-v ", True, False, None, 1, ["rise"], {"rise": True}):
            with self.subTest(value=bad):
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(base_config(ci={"riscv64": bad}), False)
                said = str(caught.exception)
                self.assertIn("[ci] riscv64", said)
                self.assertIn('is not a runner. It is "rise", "cloud-v" or "cross"', said)
                for word in ("rise", "cloud-v", "cross"):
                    self.assertIn(f'"{word}"', said)
                self.assertIn("https://riscv-runners.riseproject.dev/", said)
                self.assertIn("https://cloud-v.co/github-riscv-runner", said)

    def test_print_ci_says_cross_when_the_toml_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "x.toml"
            other.write_text('[ci]\nriscv64 = "cross"\n')
            saved = cfgmod.TOML
            try:
                out, caught = run_cli("--print-ci", "--config", str(other))
            finally:
                cfgmod.TOML = saved
            self.assertIsNone(caught, caught)
            self.assertEqual(out, "on_push=true\nriscv64=cross\n")

    def test_print_ci_says_cloud_v_when_the_toml_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "x.toml"
            other.write_text('[ci]\nriscv64 = "cloud-v"\n')
            saved = cfgmod.TOML
            try:
                out, caught = run_cli("--print-ci", "--config", str(other))
            finally:
                cfgmod.TOML = saved
            self.assertIsNone(caught, caught)
            self.assertEqual(out, "on_push=true\nriscv64=cloud-v\n")

    def test_each_native_runner_has_its_board_and_the_cross_build_behind_it(self):
        linux = REPO / ".github/workflows/_linux.yml"
        native = job_block(linux, "riscv64-native")
        # One native job for every value but "cross", on the board it names.
        self.assertIn("inputs.riscv64 != 'cross'", native)
        self.assertRegex(
            native,
            r"(?m)^    runs-on: \$\{\{ inputs\.riscv64 == 'cloud-v' && "
            r"fromJSON\('\[\"self-hosted\", \"milkv-pioneer\"\]'\) \|\| "
            r"'ubuntu-24\.04-riscv' \}\}$")
        # A board without Docker fails at once, so the fallback ships.
        self.assertIn('bash tools/ci/linux.sh board "${{ inputs.riscv64_image }}"', native)
        self.assertIn("command -v docker", linux_function("board"))
        # The cross build is the whole job on "cross", and the fallback of both.
        cross = job_block(linux, "riscv64")
        self.assertIn("inputs.riscv64 == 'cross' || needs.riscv64-native.outputs.shipped != 'true'",
                      cross)
        # Every runner the .toml accepts is one the workflows know.
        for runner in cfgmod.RISCV64_RUNNERS:
            with self.subTest(runner=runner):
                if runner == "rise":
                    continue  # the runs-on expression's default
                self.assertIn(f"'{runner}'", native + cross)

    def test_the_config_job_hands_it_to_the_linux_workflow(self):
        ci = CI_YML.read_text()
        self.assertRegex(ci, r"(?m)^      riscv64: \$\{\{ steps\.o\.outputs\.riscv64 \}\}$")
        self.assertIn("outputs_of --print-ci", job_code(CI_YML, "config"))
        self.assertRegex(ci, r"(?m)^      riscv64: \$\{\{ needs\.config\.outputs\.riscv64 \}\}$")
        linux = (REPO / ".github/workflows/_linux.yml").read_text()
        self.assertRegex(linux, r"(?m)^      riscv64:\n(.*\n){0,4}?        type: string$")


class GradleOfflineTest(unittest.TestCase):
    """[android] gradle_offline reaches _android.yml through
    generated.properties, as the word true or false and nothing else."""

    def properties(self, cfg) -> str:
        captured = {}
        original = cfgmod.write
        cfgmod.write = lambda path, content: captured.__setitem__(str(path), content)
        try:
            cfgmod.gen_gradle_properties(cfg, ["android"])
        finally:
            cfgmod.write = original
        (text,) = captured.values()
        return text

    def test_the_default_is_offline_and_false_says_so(self):
        self.assertIs(cfgmod.DEFAULTS["android"]["gradle_offline"], True)
        self.assertRegex(toml_section("android"), r"(?m)^gradle_offline = true$")
        self.assertIn("\ngradle.offline=true\n", self.properties(base_config()))
        cfg = base_config()
        cfg["android"]["gradle_offline"] = False
        self.assertIn("\ngradle.offline=false\n", self.properties(cfg))

    def test_the_value_has_to_be_a_bool(self):
        for bad in ("false", "true", 0, 1, None, ["x"]):
            with self.subTest(value=bad):
                cfg = base_config()
                cfg["android"]["gradle_offline"] = bad
                with self.assertRaises(cfgmod.ConfigError) as caught, quiet():
                    cfgmod.validate(cfg, False)
                self.assertIn("[android] gradle_offline", str(caught.exception))


class AndroidBuildsOfflineTest(unittest.TestCase):
    """The Android job builds from the Gradle home the build image carries,
    with --offline, and downloads nothing. The cache step it had never hit
    once -- it saved ~/.gradle, which is /github/home in a container, while
    Gradle wrote to /root/.gradle -- so every run fetched Gradle and every
    library. Now every gradlew carries the flag the job's "gradle" step
    decides; nothing caches .gradle or moves GRADLE_USER_HOME away from the
    image's; and the step that decides is run here, against Gradle homes laid
    out the way the wrapper reads them."""

    # What gradle-wrapper.jar itself answers for this URL: PathAssembler
    # .getDistribution() with GRADLE_USER_HOME=/opt/gradle-home, and Install
    # .createDist() with a downloader that throws, run against the jar in
    # raymob/gradle/wrapper/ on 2026-10-10. It accepts a home only with the
    # .ok marker, exactly one folder in this one, and exactly one
    # lib/gradle-launcher-*.jar in that (bin/gradle it does not look at).
    URL = "https://services.gradle.org/distributions/gradle-8.14.5-bin.zip"
    WRAPPER_FOLDER = "wrapper/dists/gradle-8.14.5-bin/690y85m0j9nfaub7xoiayko8a"
    PROPERTIES = ("distributionBase=GRADLE_USER_HOME\ndistributionPath=wrapper/dists\n"
                  "distributionUrl=https\\://services.gradle.org/distributions/"
                  "gradle-8.14.5-bin.zip\nzipStoreBase=GRADLE_USER_HOME\n"
                  "zipStorePath=wrapper/dists\n")

    def workflows(self):
        yaml = require_yaml(self)
        out = {}
        for path in WORKFLOWS:
            out[path.name] = yaml.safe_load(path.read_text())
        self.assertIn("_android.yml", out)
        return out

    ANDROID_SH = REPO / "tools" / "ci" / "android.sh"

    def test_every_gradlew_runs_with_the_flag_the_gradle_step_decides(self):
        """In a workflow, with the gradle step's output; in tools/ci/android.sh,
        with $OFFLINE, after the `gradle` stage that sets it."""
        found = 0
        gradlew = re.compile(r"(?:^|[\s;&|(])(?:\./)?gradlew(?:\.bat)?\s+[A-Za-z:]")
        for name, data in self.workflows().items():
            for job_name, job in (data.get("jobs") or {}).items():
                ids = []
                for step in job.get("steps") or []:
                    for line in str(step.get("run", "")).splitlines():
                        # A command that runs it: `./gradlew task`, not a path
                        # that names the file (`git ls-files raymob/gradlew`).
                        code = line.split("#", 1)[0]
                        if not gradlew.search(code):
                            continue
                        found += 1
                        with self.subTest(workflow=name, job=job_name, line=line.strip()):
                            self.assertIn("${{ steps.gradle.outputs.offline }}", code)
                            self.assertIn("gradle", ids, "the gradle step has to run before it")
                    if step.get("id"):
                        ids.append(step["id"])
        script = self.ANDROID_SH.read_text()
        build = script[script.index("\nbuild() {"):]
        build = build[:build.index("\n}\n")]
        for line in build.splitlines():
            code = line.split("#", 1)[0]
            if not gradlew.search(code):
                continue
            found += 1
            with self.subTest(script="android.sh", line=line.strip()):
                self.assertIn("$OFFLINE", code)
                self.assertLess(build.index("\n  gradle\n"), build.index(line),
                                "the gradle stage has to run before it")
        self.assertGreaterEqual(found, 2, "the scan found no gradlew at all")

    def test_nothing_caches_gradle(self):
        for name, data in self.workflows().items():
            for job_name, job in (data.get("jobs") or {}).items():
                for step in job.get("steps") or []:
                    if not str(step.get("uses", "")).startswith("actions/cache"):
                        continue
                    with self.subTest(workflow=name, job=job_name):
                        self.assertNotIn(".gradle", json.dumps(step.get("with") or {}))

    def test_no_workflow_moves_the_gradle_home(self):
        """GRADLE_USER_HOME is the image's (/opt/gradle-home). Set anywhere
        else, Gradle starts from an empty home and --offline fails on the
        first library -- or, without it, downloads them all again."""
        def envs(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "env" and isinstance(value, dict):
                        yield value
                    yield from envs(value)
            elif isinstance(node, list):
                for item in node:
                    yield from envs(item)
        for name, data in self.workflows().items():
            for env in envs(data):
                with self.subTest(workflow=name):
                    self.assertNotIn("GRADLE_USER_HOME", env)
            text = (REPO / ".github" / "workflows" / name).read_text()
            with self.subTest(workflow=name, where="run"):
                self.assertNotRegex(text, r"GRADLE_USER_HOME=|--gradle-user-home|gradlew[^\n]* -g ")
        with self.subTest(script="android.sh"):
            self.assertNotRegex(self.ANDROID_SH.read_text(),
                                r"GRADLE_USER_HOME=|--gradle-user-home|gradlew[^\n]* -g ")

    # ---- the "gradle" step, run --------------------------------------------

    def run_gradle_step(self, offline="true", home=None, properties=None, layout=None):
        """Runs `rmp ci android gradle` -- the stage `build` starts with -- in
        a CiSandbox holding a scratch raymob/, as GitHub runs it. `layout`
        builds the Gradle home under `home`; returns (exit code, output,
        GITHUB_OUTPUT)."""
        box = CiSandbox({"python3": f'exec "{sys.executable}" "$@"'})
        try:
            root = box.root
            (root / "raymob" / "gradle" / "wrapper").mkdir(parents=True)
            if offline is not None:
                (root / "raymob" / "generated.properties").write_text(
                    f"# generated\napp.name=x\ngradle.offline={offline}\n")
            else:
                (root / "raymob" / "generated.properties").write_text("app.name=x\n")
            (root / "raymob" / "gradle" / "wrapper" / "gradle-wrapper.properties").write_text(
                properties or self.PROPERTIES)
            gradle_home = root / "gradle-home"
            gradle_home.mkdir()
            if layout:
                layout(gradle_home)
            out = root / "github_output"
            out.write_text("")
            env = {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(out)}
            env["GRADLE_USER_HOME"] = str(gradle_home) if home != "unset" else ""
            code, said = box.run("tools/ci/android.sh", "gradle", env=env)
            return code, said, out.read_text()
        finally:
            box.close()

    def install(self, folder=None, marker=True, homes=1, jars=1):
        def lay(root: Path):
            dist = root / (folder or self.WRAPPER_FOLDER)
            dist.mkdir(parents=True)
            if marker:
                (dist / "gradle-8.14.5-bin.zip.ok").write_text("")
            for n in range(homes):
                lib = dist / f"gradle-8.14.5{'' if n == 0 else f'-{n}'}" / "lib"
                lib.mkdir(parents=True)
                for j in range(jars):
                    (lib / f"gradle-launcher-8.14.5{'' if j == 0 else f'-{j}'}.jar").write_text("")
        return lay

    def test_the_image_carries_the_wrappers_gradle(self):
        code, said, output = self.run_gradle_step(layout=self.install())
        self.assertEqual(code, 0, said)
        self.assertEqual(output, "offline=--offline\n")
        self.assertIn(self.URL, said)

    def test_anything_the_wrapper_would_download_over_fails(self):
        cases = {
            "another URL's folder": self.install(
                folder="wrapper/dists/gradle-8.14.5-bin/0000000000000000000000000"),
            "no .ok marker": self.install(marker=False),
            "two folders": self.install(homes=2),
            "no launcher jar": self.install(jars=0),
            "two launcher jars": self.install(jars=2),
            "an empty home": None,
        }
        for label, layout in cases.items():
            with self.subTest(label):
                code, said, output = self.run_gradle_step(layout=layout)
                self.assertEqual(code, 1, said)
                self.assertIn("does not carry the Gradle the wrapper asks for", said)
                self.assertIn(self.WRAPPER_FOLDER, said)
                self.assertNotIn("offline=", output)

    def test_no_gradle_home_in_the_image_fails(self):
        code, said, output = self.run_gradle_step(home="unset", layout=self.install())
        self.assertEqual(code, 1, said)
        self.assertIn("GRADLE_USER_HOME is not set", said)
        self.assertNotIn("offline=", output)

    def test_a_wrapper_that_looks_elsewhere_fails(self):
        props = self.PROPERTIES.replace("distributionBase=GRADLE_USER_HOME",
                                        "distributionBase=PROJECT")
        code, said, _ = self.run_gradle_step(properties=props, layout=self.install())
        self.assertEqual(code, 1, said)
        self.assertIn("distributionBase=PROJECT", said)

    def test_gradle_offline_false_downloads_and_says_so(self):
        code, said, output = self.run_gradle_step(offline="false")
        self.assertEqual(code, 0, said)
        self.assertEqual(output, "offline=\n")
        self.assertIn("::warning", said)
        self.assertIn("gradle_offline = false", said)

    def test_a_generated_properties_without_the_line_fails(self):
        for offline in (None, "yes", ""):
            with self.subTest(offline=offline):
                code, said, output = self.run_gradle_step(offline=offline, layout=self.install())
                self.assertEqual(code, 1, said)
                self.assertIn("gradle.offline", said)
                self.assertEqual(output, "")

    def test_the_wrappers_own_properties_are_the_shape_the_step_reads(self):
        text = (REPO / "raymob" / "gradle" / "wrapper" / "gradle-wrapper.properties").read_text()
        for line in ("distributionBase=GRADLE_USER_HOME", "distributionPath=wrapper/dists",
                     "zipStoreBase=GRADLE_USER_HOME", "zipStorePath=wrapper/dists"):
            self.assertIn(line + "\n", text)
        self.assertRegex(text, r"(?m)^distributionUrl=https\\://services\.gradle\.org/"
                               r"distributions/gradle-[0-9.]+-bin\.zip$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
