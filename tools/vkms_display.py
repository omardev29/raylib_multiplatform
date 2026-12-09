#!/usr/bin/env python3
"""The vkms card, found by what it is and given a mode, for drm-x64-run.

    sudo python3 tools/vkms_display.py [--github-env FILE]

drm-x64-run starts the DRM release on vkms, the kernel's virtual display. Two
things about the runner it is on are not ours to choose, and GitHub changed
both on 2026-12 when the runners moved from Azure to AWS:

- WHICH card vkms is. The runner has a display of its own -- Hyper-V's on
  Azure, another on AWS -- and vkms is numbered after or before it as the
  kernel pleases: card0 on Azure, card1 on AWS. raylib tries card1 first, so
  on Azure it took Hyper-V's card and the job never touched vkms at all.
- Whether vkms's connector has an encoder. raylib's DRM backend draws with
  the GPU only on a connector that has one (rcore_drm.c, "For hardware
  rendering, an encoder_id is needed"), and a connector gets one when
  something sets a mode on it. Hyper-V's console set one on its card; nothing
  sets one on vkms, so on AWS raylib found vkms, no encoder, and "No suitable
  DRM connector found".

So this finds vkms by its device's name, never by its number; gives its
connector a mode through the framebuffer the kernel made for it (DRM's fbdev
emulation: putting the framebuffer's own screen info back with
FB_ACTIVATE_FORCE makes the kernel commit the mode it chose for vkms, and the
mode stays when the file is closed, because the kernel holds it, not this
process); reads back that the connector is enabled; and says which card it
is, for the job to hand the container that card and no other, as
/dev/dri/card0. No download, nothing of raylib's changed, and the same on any
provider that loads vkms. Every step prints what it found, so a red one says
which half of the runner moved.

--sys and --dev name other roots, for the tests. Exit: 0 = vkms has a mode and
its card is named; 1 = not, and why.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import sys
import time
from pathlib import Path

FBIOGET_VSCREENINFO = 0x4600
FBIOPUT_VSCREENINFO = 0x4601
# struct fb_var_screeninfo: 40 u32s; `activate` is the 22nd.
SCREENINFO_SIZE = 160
ACTIVATE_AT = 84
FB_ACTIVATE_NOW = 0
FB_ACTIVATE_FORCE = 128
WAIT_SECONDS = 10.0


class Card:
    def __init__(self, sysfs: Path):
        self.sysfs = sysfs
        self.name = sysfs.name
        self.device = Path(os.path.realpath(sysfs / "device"))
        driver = sysfs / "device" / "driver"
        self.driver = Path(os.path.realpath(driver)).name if driver.exists() else ""

    def is_vkms(self) -> bool:
        # A platform device before 6.15, a faux one after: its own folder is
        # "vkms" either way, and only vkms is.
        return self.device.name == "vkms"

    def connectors(self) -> list[Path]:
        return sorted(p for p in self.sysfs.parent.glob(f"{self.name}-*") if p.is_dir())


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def cards(sys_root: Path) -> list[Card]:
    drm = sys_root / "class" / "drm"
    found = [p for p in drm.glob("card*") if re.fullmatch(r"card\d+", p.name)] if drm.is_dir() else []
    return [Card(p) for p in sorted(found, key=lambda p: int(p.name[4:]))]


def describe(card: Card) -> str:
    parts = []
    for c in card.connectors():
        parts.append(f"{c.name.split('-', 1)[1]} {read(c / 'status') or '?'}, "
                     f"{read(c / 'enabled') or '?'}")
    return (f"{card.name}: {card.device.name}"
            + (f" ({card.driver})" if card.driver and card.driver != card.device.name else "")
            + (f"; {'; '.join(parts)}" if parts else "; no connector"))


def enabled(card: Card) -> list[Path]:
    """Its connected connectors that have an encoder."""
    return [c for c in card.connectors()
            if read(c / "status") == "connected" and read(c / "enabled") == "enabled"]


def framebuffer(sys_root: Path, card: Card) -> str | None:
    """The fbN the kernel's fbdev emulation made for this card."""
    graphics = sys_root / "class" / "graphics"
    if not graphics.is_dir():
        return None
    for fb in sorted(graphics.glob("fb*")):
        if not re.fullmatch(r"fb\d+", fb.name):
            continue
        if (fb / "device").exists() and Path(os.path.realpath(fb / "device")) == card.device:
            return fb.name
    for fb in sorted(graphics.glob("fb*")):
        if "vkms" in read(fb / "name"):
            return fb.name
    return None


def force_mode(node: Path, ioctl=fcntl.ioctl) -> None:
    """The framebuffer's screen info, put back as it is with FB_ACTIVATE_FORCE:
    fb_set_var() calls the driver's set_par, and DRM's fbdev emulation commits
    its mode on the card."""
    fd = os.open(node, os.O_RDWR | os.O_CLOEXEC)
    try:
        info = bytearray(SCREENINFO_SIZE)
        ioctl(fd, FBIOGET_VSCREENINFO, info)
        info[ACTIVATE_AT:ACTIVATE_AT + 4] = (FB_ACTIVATE_NOW | FB_ACTIVATE_FORCE).to_bytes(
            4, sys.byteorder)
        ioctl(fd, FBIOPUT_VSCREENINFO, info)
    finally:
        os.close(fd)


def find_vkms(sys_root: Path, wait: float, sleep=time.sleep) -> tuple[list[Card], Card | None]:
    """Every card, and vkms's, once udev has made it (it takes a moment)."""
    waited = 0.0
    while True:
        found = cards(sys_root)
        vkms = next((c for c in found if c.is_vkms()), None)
        if vkms or waited >= wait:
            return found, vkms
        sleep(0.5)
        waited += 0.5


def run(sys_root: Path, dev_root: Path, github_env: Path | None, ioctl=fcntl.ioctl,
        sleep=time.sleep, wait: float = WAIT_SECONDS) -> int:
    found, vkms = find_vkms(sys_root, wait, sleep)
    print("DRM cards on this runner:")
    for card in found:
        print(f"  {describe(card)}")
    if not found:
        print("  (none)")
    if vkms is None:
        print("FAIL: vkms is loaded and no DRM card is it: no card's device is called vkms "
              f"under {sys_root}/class/drm")
        return 1
    node = dev_root / "dri" / vkms.name
    if not enabled(vkms):
        fb = framebuffer(sys_root, vkms)
        if fb is None:
            print(f"FAIL: {vkms.name} is vkms and no connector of it has an encoder, and the kernel "
                  "made it no framebuffer to set a mode through (no fbdev emulation: "
                  "CONFIG_DRM_FBDEV_EMULATION or CONFIG_FB_DEVICE is off in this kernel)")
            return 1
        try:
            force_mode(dev_root / fb, ioctl)
        except OSError as e:
            print(f"FAIL: {dev_root / fb}, vkms's framebuffer, took no mode: {e.strerror or e}")
            return 1
        for _ in range(20):
            if enabled(vkms):
                break
            sleep(0.1)
        print(f"  set a mode through {dev_root / fb}")
        print(f"  {describe(vkms)}")
        if not enabled(vkms):
            print(f"FAIL: {vkms.name}'s connector is still without an encoder after its "
                  "framebuffer was given its mode: raylib would say \"No suitable DRM "
                  "connector found\"")
            return 1
    connector = enabled(vkms)[0]
    modes = read(connector / "modes").splitlines()
    print(f"PASS: vkms is {node}, {connector.name.split('-', 1)[1]} enabled"
          + (f" at {modes[0]}" if modes else ""))
    if github_env is not None:
        with github_env.open("a", encoding="utf-8") as f:
            f.write(f"VKMS_CARD={node}\n")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="vkms_display.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--github-env", type=Path, help="append VKMS_CARD=/dev/dri/cardN to this file")
    ap.add_argument("--sys", type=Path, default=Path("/sys"))
    ap.add_argument("--dev", type=Path, default=Path("/dev"))
    args = ap.parse_args(argv)
    return run(args.sys, args.dev, args.github_env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
