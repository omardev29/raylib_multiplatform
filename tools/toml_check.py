#!/usr/bin/env python3
"""The binary is what the .toml says, read out of the binary.

    toml_check.py TARGET BINARY [SHIPPED]

rmp.toml is a promise about what ships: [linux] backend = "rgfw" is a game
that never touches GLFW, [web] memory = 128 a tab that starts with 128 MB,
[android] min_sdk = 26 a store listing hidden from older phones. Between the
file and the binary stand configure.py, CMake, raylib's own CMake, Gradle and
Xcode, and a setting any of them drops or overrides still builds, boots and
passes every other test -- it is only wrong. This reads each setting back out
of what the release job is about to ship, so the .toml is what the player
gets, or the job fails and says which line of it was not.

What is read, by target:

  Linux, the BSDs, Windows, macOS -- BINARY, the release as the linker wrote it:
    the backend raylib was built against ([linux] backend, [windows] backend;
    GLFW where the .toml has no choice, raylib's DRM backend on the -drm
    targets), each one known by the line it logs when it starts; on a
    desktop Linux built with GLFW, the display protocols it can speak
    ([linux] protocol: GLFW opens libX11.so.6 for X11 and
    libwayland-client.so.0 for Wayland, by name, and carries the name only
    when it was built with the protocol); the window's title ([window]
    title); and that a raylib module in [raylib] disabled_modules left
    nothing of itself behind.
    SHIPPED, the copy in the archive: packed by UPX exactly when [upx] packs
    this target.
  web -- BINARY is the .wasm, and the .js beside it is read too:
    [web] backend (GLFW is Emscripten's GLFW shim in the .js and raylib's
    GLFW error callback in the .wasm; "emscripten" is neither), [web] memory
    (the memory the module declares, in 64 KiB pages) and [web] grow (a
    maximum equal to the start, or above it), the title and the modules.
  android -- BINARY is the .aab: the manifest inside it, as Gradle wrote it
    (aapt2's protocol buffers): [android] application_id, min_sdk,
    gl_version, permissions and features, [window] orientation.
  ios -- BINARY is the .app: its Info.plist, as Xcode wrote it: [ios]
    bundle_id and deployment_target, [window] orientation.

Standard library only, like binary_check.py, so it runs in every job.
Exit: 0 = the binary is what the .toml says, 1 = it is not, 2 = a file this
cannot read, or a usage error.
"""

from __future__ import annotations

import plistlib
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The line each raylib backend logs when it starts (thirdparty/raylib/src/
# platforms/rcore_*.c): in the binary exactly when that backend is.
BACKEND_MARKS = {
    "glfw": b"PLATFORM: DESKTOP (GLFW - ",
    "rgfw": b"PLATFORM: DESKTOP (RGFW - ",
    "win32": b"PLATFORM: DESKTOP: WIN32: Initialized successfully",
    "drm": b"PLATFORM: DRM: Initialized successfully",
}
# What GLFW opens for each protocol (glfw/src/x11_init.c, wl_init.c): the
# name is in the binary only when GLFW was built with the protocol.
PROTOCOL_MARKS = {
    "x11": b"libX11.so.6",
    "wayland": b"libwayland-client.so.0",
}
# What a raylib module logs, and nothing else does: none of it may be in a
# binary built without the module. (rmp::audio says "AUDIO: no sound device",
# never "AUDIO: Device ".)
MODULE_MARKS = {
    "raudio": (b"AUDIO: Device ", b"WAVE: ", b"SOUND: ", b"STREAM: "),
    "rmodels": (b"MODEL: ", b"MESH: ", b"MATERIAL: "),
}
# The web: Emscripten's GLFW shim, in the .js, and raylib's GLFW error
# callback (rcore_web.c), in the .wasm.
WEB_GLFW_JS = b"glfwCreateWindow"
WEB_GLFW_WASM = b"GLFW: Error: %i Description: %s"
WASM_PAGE = 64 * 1024
# android:screenOrientation, as aapt2 compiles it (android.R.attr's enum).
ORIENTATION_CODES = {"landscape": 0, "portrait": 1, "unspecified": -1}
GL_VERSION_CODES = {"ES20": 0x00020000, "ES30": 0x00030000}
ANDROID_NS = "http://schemas.android.com/apk/res/android"
# UISupportedInterfaceOrientations, as configure.py's project.yml asks for it.
IOS_ORIENTATIONS = {
    "landscape": {"UIInterfaceOrientationLandscapeLeft", "UIInterfaceOrientationLandscapeRight"},
    "portrait": {"UIInterfaceOrientationPortrait"},
    "unspecified": {"UIInterfaceOrientationPortrait", "UIInterfaceOrientationLandscapeLeft",
                    "UIInterfaceOrientationLandscapeRight"},
}


class NotReadable(Exception):
    """A file that is not what this reads."""


def load_tool(name: str):
    sys.path.insert(0, str(REPO / "tools"))
    try:
        return __import__(name)
    finally:
        sys.path.remove(str(REPO / "tools"))


def project() -> tuple[dict, dict[str, str], list[str], list[str]]:
    """The .toml as configure.py reads it, every target's family, the enabled
    targets and the ones [upx] packs."""
    configure = load_tool("configure")
    cfg = configure.load_config()
    configure.validate(cfg, strict_release=False)
    targets = configure.expand_targets(cfg["targets"]["enabled"], cfg["targets"]["disabled"])
    families = {t: fam for t, (fam, _) in configure.TARGETS.items()}
    return cfg, families, targets, configure.expand_upx(cfg, targets)


Finding = tuple[bool, str]


def expected_backend(target: str, family: str, cfg: dict) -> str:
    if target.endswith("-drm"):
        return "drm"
    if family == "linux":
        return cfg["linux"]["backend"]
    if family == "windows":
        return cfg["windows"]["backend"]
    return "glfw"  # macOS and the BSDs: raylib's desktop backend, no choice


def backend_findings(target: str, family: str, cfg: dict, data: bytes) -> list[Finding]:
    want = expected_backend(target, family, cfg)
    key = ("[linux] backend" if family == "linux" and want != "drm" else
           "[windows] backend" if family == "windows" else "the target")
    out = []
    for name, mark in BACKEND_MARKS.items():
        has = mark in data
        if name == want:
            out.append((has, f"raylib's {name.upper()} backend, as {key} says"
                        if has else f"{key} asks for raylib's {name.upper()} backend, and the "
                        f"binary does not carry it (no \"{mark.decode()}\")"))
        elif has:
            out.append((False, f"the binary carries raylib's {name.upper()} backend too "
                               f"(\"{mark.decode()}\"), and {key} says {want}"))
    return out


def protocol_findings(cfg: dict, data: bytes) -> list[Finding]:
    asked = cfg["linux"]["protocol"]
    out = []
    for name, mark in PROTOCOL_MARKS.items():
        has = mark in data
        if name in asked:
            out.append((has, f"speaks {name}, as [linux] protocol says" if has else
                        f"[linux] protocol names {name}, and GLFW was built without it "
                        f"(no {mark.decode()}): a player on {name} gets no window. Was it left "
                        "out with a warning? rmp-degraded.txt says"))
        else:
            out.append((not has, f"carries no {name}, as [linux] protocol says" if not has else
                        f"[linux] protocol does not name {name}, and GLFW was built with it "
                        f"({mark.decode()})"))
    return out


def title_findings(cfg: dict, data: bytes) -> list[Finding]:
    title = cfg["window"]["title"]
    if not title:
        return []
    has = title.encode("utf-8") in data
    return [(has, f"the window's title is \"{title}\", as [window] title says" if has else
             f"[window] title is \"{title}\", and the binary does not hold it in UTF-8: "
             "the window would be titled something else")]


def module_findings(cfg: dict, data: bytes) -> list[Finding]:
    out = []
    for module in cfg["raylib"]["disabled_modules"]:
        left = [m.decode() for m in MODULE_MARKS.get(module, ()) if m in data]
        out.append((not left, f"nothing of {module}, as [raylib] disabled_modules says"
                    if not left else f"[raylib] disabled_modules names {module}, and the binary "
                    f"still logs what it does ({', '.join(left)})"))
    return out


def upx_findings(target: str, packed: list[str], shipped: Path) -> list[Finding]:
    size_check = load_tool("size_check")
    with shipped.open("rb") as f:
        is_packed = size_check.upx_packed(f.read(4096))
    want = target in packed
    if want:
        return [(is_packed, f"{shipped.name} is packed by UPX, as [upx] says" if is_packed else
                 f"[upx] packs {target}, and {shipped} is not packed")]
    return [(not is_packed, f"{shipped.name} is not packed, as [upx] says" if not is_packed else
             f"[upx] does not pack {target}, and {shipped} is packed by UPX")]


# ---------------------------------------------------------------------------
# WebAssembly: the sections, and the memory the module declares.

def uleb(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if at >= len(data):
            raise NotReadable("cut short inside a number")
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, at


def wasm_memory(data: bytes) -> tuple[int, int | None]:
    """(initial pages, maximum pages or None) of the module's one memory, be
    it defined in the module or imported."""
    if data[:4] != b"\0asm":
        raise NotReadable("not a WebAssembly module (no \\0asm)")
    at = 8
    while at < len(data):
        section, at = data[at], at + 1
        size, at = uleb(data, at)
        body, at = data[at:at + size], at + size
        if section == 5:  # memory
            count, i = uleb(body, 0)
            if count != 1:
                raise NotReadable(f"{count} memories, where Emscripten makes one")
            return limits(body, i)[:2]
        if section == 2:  # import: memory may be imported
            count, i = uleb(body, 0)
            for _ in range(count):
                for _name in range(2):
                    n, i = uleb(body, i)
                    i += n
                kind, i = body[i], i + 1
                if kind == 0:      # function: a type index
                    _, i = uleb(body, i)
                elif kind == 1:    # table: a type and limits
                    _, _, i = limits(body, i + 1)
                elif kind == 2:    # memory
                    return limits(body, i)[:2]
                elif kind == 3:    # global: a type and mutability
                    i += 2
                else:
                    raise NotReadable(f"an import of kind {kind}")
    raise NotReadable("no memory section")


def limits(body: bytes, at: int):
    flags, at = body[at], at + 1
    initial, at = uleb(body, at)
    maximum = None
    if flags & 1:
        maximum, at = uleb(body, at)
    return initial, maximum, at


def web_findings(cfg: dict, wasm: bytes, js: bytes) -> list[Finding]:
    web = cfg["web"]
    out = []
    shim, callback = WEB_GLFW_JS in js, WEB_GLFW_WASM in wasm
    if web["backend"] == "glfw":
        out.append((shim and callback, "raylib through Emscripten's GLFW shim, as [web] backend "
                    "says" if shim and callback else "[web] backend is \"glfw\", and the build "
                    f"has {'no' if not shim else 'the'} GLFW shim in the .js and "
                    f"{'no' if not callback else 'the'} GLFW backend in the .wasm"))
    else:
        out.append((not shim and not callback, "raylib straight to the browser, no GLFW shim, "
                    "as [web] backend says" if not shim and not callback else
                    f"[web] backend is \"{web['backend']}\", and the build still carries GLFW "
                    f"({'the shim in the .js' if shim else 'its backend in the .wasm'})"))
    initial, maximum, *_ = wasm_memory(wasm)
    pages = int(web["memory"]) * 1024 * 1024 // WASM_PAGE
    out.append((initial == pages, f"starts with {web['memory']} MB ({initial} pages), as [web] "
                "memory says" if initial == pages else f"[web] memory is {web['memory']} MB, "
                f"{pages} pages, and the module starts with {initial} ({initial * WASM_PAGE // 2**20} MB)"))
    if web["grow"]:
        grows = maximum is None or maximum > initial
        out.append((grows, "may grow, as [web] grow says" if grows else
                    f"[web] grow = true, and the module's memory stops at {maximum} pages, "
                    "where it starts"))
    else:
        fixed = maximum == initial
        out.append((fixed, "does not grow, as [web] grow says" if fixed else
                    f"[web] grow = false, and the module's memory may grow to "
                    f"{'any size' if maximum is None else f'{maximum} pages'}"))
    return out


# ---------------------------------------------------------------------------
# Android: the manifest in the .aab, in aapt2's protocol buffers
# (frameworks/base/tools/aapt2/Resources.proto: XmlNode, XmlElement,
# XmlAttribute, Item, Primitive).

def fields(data: bytes) -> list[tuple[int, int, object]]:
    """(field number, wire type, value) of one protocol-buffer message."""
    out, at = [], 0
    while at < len(data):
        key, at = uleb(data, at)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, at = uleb(data, at)
        elif wire == 2:
            n, at = uleb(data, at)
            value, at = data[at:at + n], at + n
            if at > len(data):
                raise NotReadable("cut short inside a message")
        elif wire == 5:
            value, at = int.from_bytes(data[at:at + 4], "little"), at + 4
        elif wire == 1:
            value, at = int.from_bytes(data[at:at + 8], "little"), at + 8
        else:
            raise NotReadable(f"wire type {wire}")
        out.append((number, wire, value))
    return out


class Element:
    def __init__(self, name: str, attributes: dict[str, object], children: list["Element"]):
        self.name, self.attributes, self.children = name, attributes, children

    def all(self, name: str) -> list["Element"]:
        found = [self] if self.name == name else []
        for child in self.children:
            found += child.all(name)
        return found


def attribute_value(message: bytes) -> object:
    """An XmlAttribute's value: the number aapt2 compiled it to when it did
    (an int, a boolean, an enum), else its text."""
    text = ""
    for number, _, value in fields(message):
        if number == 3:
            text = value.decode("utf-8")
        elif number == 6:  # compiled_item: Item
            for n, _, v in fields(value):
                if n == 7:  # prim: Primitive
                    for pn, _, pv in fields(v):
                        if pn in (6, 7):  # int_decimal, int_hex: an int32, so a
                            # negative one is ten bytes, sign-extended to 64 bits
                            return pv - (1 << 64) if pv >= 1 << 63 else pv
                        if pn == 8:  # boolean
                            return bool(pv)
                elif n == 2:  # str
                    for sn, _, sv in fields(v):
                        if sn == 1:
                            return sv.decode("utf-8")
    return text


def proto_element(node: bytes) -> Element | None:
    for number, _, value in fields(node):
        if number == 1:  # element
            name, attributes, children = "", {}, []
            for n, _, v in fields(value):
                if n == 3:
                    name = v.decode("utf-8")
                elif n == 4:
                    space = attr = ""
                    for an, _, av in fields(v):
                        if an == 1:
                            space = av.decode("utf-8")
                        elif an == 2:
                            attr = av.decode("utf-8")
                    attributes[("android:" if space == ANDROID_NS else "") + attr] = \
                        attribute_value(v)
                elif n == 5:
                    child = proto_element(v)
                    if child:
                        children.append(child)
            return Element(name, attributes, children)
    return None


def aab_manifest(path: Path) -> Element:
    try:
        with zipfile.ZipFile(path) as z:
            data = z.read("base/manifest/AndroidManifest.xml")
    except (OSError, zipfile.BadZipFile, KeyError) as e:
        raise NotReadable(f"no base/manifest/AndroidManifest.xml in it ({e})") from None
    root = proto_element(data)
    if root is None or root.name != "manifest":
        raise NotReadable("its manifest is not aapt2's <manifest>")
    return root


def number(value: object) -> object:
    """An attribute aapt2 left as text, read as the number it would have
    compiled it to: "24", "0x00020000", "false", "landscape"."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text in ("true", "false"):
        return text == "true"
    if text in ORIENTATION_CODES:
        return ORIENTATION_CODES[text]
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    except ValueError:
        return value


def android_findings(cfg: dict, admob: bool, manifest: Element) -> list[Finding]:
    a = cfg["android"]
    out = []
    package = manifest.attributes.get("package")
    out.append((package == a["application_id"], f"application id {package}, as [android] "
                "application_id says" if package == a["application_id"] else
                f"[android] application_id is {a['application_id']}, and the manifest says {package}"))
    sdks = manifest.all("uses-sdk")
    min_sdk = number(sdks[0].attributes.get("android:minSdkVersion")) if sdks else None
    out.append((min_sdk == a["min_sdk"], f"minimum SDK {min_sdk}, as [android] min_sdk says"
                if min_sdk == a["min_sdk"] else f"[android] min_sdk is {a['min_sdk']}, and the "
                f"manifest asks for {min_sdk}"))
    features = {e.attributes.get("android:name"): e for e in manifest.all("uses-feature")}
    gl = [number(e.attributes["android:glEsVersion"]) for e in manifest.all("uses-feature")
          if "android:glEsVersion" in e.attributes]
    want_gl = GL_VERSION_CODES[a["gl_version"]]
    out.append((gl == [want_gl], f"OpenGL ES {a['gl_version'][2]}.{a['gl_version'][3]}, as "
                "[android] gl_version says" if gl == [want_gl] else f"[android] gl_version is "
                f"{a['gl_version']} ({want_gl:#010x}), and the manifest asks for "
                f"{', '.join(f'{v:#010x}' if isinstance(v, int) else str(v) for v in gl) or 'none'}"))
    for key, feature in (("gyroscope", "android.hardware.sensor.gyroscope"),
                         ("accelerometer", "android.hardware.sensor.accelerometer")):
        want = bool(a["features"][key])
        element = features.get(feature)
        got = None if element is None else number(element.attributes.get("android:required", True))
        out.append((got == want, f"{feature} {'required' if want else 'optional'}, as "
                    f"[android] features.{key} says" if got == want else f"[android] "
                    f"features.{key} = {str(want).lower()}, and the manifest "
                    f"{'does not name ' + feature if got is None else 'says required=' + str(got).lower()}"))
    asked = {e.attributes.get("android:name") for e in manifest.all("uses-permission")}
    for key, permission, also in (("internet", "android.permission.INTERNET", admob),
                                  ("vibration", "android.permission.VIBRATE", False)):
        want = bool(a["permissions"][key]) or also
        has = permission in asked
        why = f"[android] permissions.{key}" + (" (and AdMob, which needs it)" if also else "")
        out.append((has == want, f"{'asks for' if has else 'does not ask for'} {permission}, as "
                    f"{why} says" if has == want else f"{why} says "
                    f"{str(want).lower()}, and the manifest {'asks' if has else 'does not ask'} "
                    f"for {permission}"))
    want_orientation = ORIENTATION_CODES[cfg["window"]["orientation"]]
    launcher = [e for e in manifest.all("activity") if "android:screenOrientation" in e.attributes]
    got = number(launcher[0].attributes["android:screenOrientation"]) if launcher else None
    out.append((got == want_orientation, f"{cfg['window']['orientation']}, as [window] "
                "orientation says" if got == want_orientation else f"[window] orientation is "
                f"{cfg['window']['orientation']} ({want_orientation}), and the activity says {got}"))
    return out


# ---------------------------------------------------------------------------
# iOS: the .app's Info.plist.

def ios_findings(cfg: dict, plist: dict) -> list[Finding]:
    ios = cfg["ios"]
    out = []
    bundle = plist.get("CFBundleIdentifier")
    out.append((bundle == ios["bundle_id"], f"bundle id {bundle}, as [ios] bundle_id says"
                if bundle == ios["bundle_id"] else f"[ios] bundle_id is {ios['bundle_id']}, and "
                f"Info.plist says {bundle}"))
    minimum = plist.get("MinimumOSVersion")
    want = str(ios["deployment_target"])
    out.append((minimum == want, f"iOS {minimum} and later, as [ios] deployment_target says"
                if minimum == want else f"[ios] deployment_target is {want}, and Info.plist "
                f"says MinimumOSVersion {minimum}"))
    orientation = cfg["window"]["orientation"]
    got = set(plist.get("UISupportedInterfaceOrientations", []))
    want_set = IOS_ORIENTATIONS[orientation]
    out.append((got == want_set, f"{orientation}, as [window] orientation says" if got == want_set
                else f"[window] orientation is {orientation} ({', '.join(sorted(want_set))}), and "
                f"Info.plist says {', '.join(sorted(got)) or 'none'}"))
    return out


# ---------------------------------------------------------------------------

def findings_for(target: str, binary: Path, shipped: Path | None) -> list[Finding]:
    cfg, families, targets, packed = project()
    if target not in families:
        raise NotReadable(f"no target called {target}; known: {', '.join(sorted(families))}")
    family = families[target]
    if target == "android":
        configure = load_tool("configure")
        return android_findings(cfg, configure.admob_on(cfg, targets), aab_manifest(binary))
    if target == "ios":
        try:
            with (binary / "Info.plist").open("rb") as f:
                return ios_findings(cfg, plistlib.load(f))
        except (OSError, plistlib.InvalidFileException) as e:
            raise NotReadable(f"no Info.plist it can read ({e})") from None
    data = binary.read_bytes()
    if target == "web":
        js = binary.with_suffix(".js")
        if not js.is_file():
            raise NotReadable(f"no {js.name} beside it, where Emscripten writes it")
        return (web_findings(cfg, data, js.read_bytes()) + title_findings(cfg, data)
                + module_findings(cfg, data))
    out = backend_findings(target, family, cfg, data)
    if family == "linux" and expected_backend(target, family, cfg) == "glfw":
        out += protocol_findings(cfg, data)
    out += title_findings(cfg, data) + module_findings(cfg, data)
    if shipped is not None:
        out += upx_findings(target, packed, shipped)
    return out


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or argv[0].startswith("-"):
        print(__doc__.split("\n\n")[1].strip(), file=sys.stderr)
        return 2
    target, binary = argv[0], Path(argv[1])
    shipped = Path(argv[2]) if len(argv) == 3 else None
    try:
        found = findings_for(target, binary, shipped)
    except (OSError, NotReadable) as e:
        print(f"FAIL: {binary}: {e}")
        return 2
    except load_tool("configure").ConfigError as e:
        print(f"FAIL: rmp.toml: {e}")
        return 2
    print(f"== {binary}, against rmp.toml ({target})")
    for holds, sentence in found:
        print(f"  {'ok  ' if holds else 'FAIL'}  {sentence}")
    if all(holds for holds, _ in found):
        print(f"PASS: {target} ships what rmp.toml says")
        return 0
    print(f"FAIL: {target} does not ship what rmp.toml says. A setting that a step between "
          "the .toml and the binary dropped is a bug in that step -- configure.py, "
          "CMakeLists.txt, the Gradle or Xcode project it writes -- not in the .toml.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
