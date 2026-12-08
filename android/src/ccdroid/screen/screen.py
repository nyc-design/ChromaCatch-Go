"""Screen access: input, uiautomator UI lookup, pixel probes and simple macro playback.

Pokémon GO is one opaque Unity surface, but SilphMod, Magisk, the launcher and system
dialogs are ordinary Android UI that `uiautomator` can read, so those are tapped by label.
For the game itself, a few raw framebuffer pixels identify a screen cheaply.
Ported from PGO-Automation droidmacro uinav.py, probe.py, macro.py and play.py.
"""

from __future__ import annotations

import asyncio
import math
import re
import shlex
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from ccdroid.device.adb import Adb, AdbError

UI_DUMP_PATH = "/sdcard/ccdroid_window_dump.xml"
RAW_SCREEN_PATH = "/data/local/tmp/ccdroid_screen.raw"
# screencap's raw header is four 32-bit ints: width, height, format, colorspace.
RAW_HEADER_PIXELS = 4
NODE_PATTERN = re.compile(r"<node[^>]*>")
BOUNDS_PATTERN = re.compile(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"')
SIZE_PATTERN = re.compile(r"(\d+)x(\d+)")


def _attribute(node: str, name: str) -> str:
    match = re.search(rf'{name}="([^"]*)"', node)
    return match.group(1) if match else ""


@dataclass(frozen=True)
class UiElement:
    text: str
    description: str
    resource_id: str
    clickable: bool
    left: int
    top: int
    right: int
    bottom: int

    @property
    def label(self) -> str:
        return self.text or self.description

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2


@dataclass(frozen=True)
class Rgb:
    red: int
    green: int
    blue: int

    def distance(self, other: Rgb) -> float:
        return math.dist((self.red, self.green, self.blue), (other.red, other.green, other.blue))


@dataclass(frozen=True)
class Spot:
    """A named point to sample, in normalised 0-1 screen coordinates."""

    name: str
    x: float
    y: float


@dataclass(frozen=True)
class ColorCheck:
    spot: Spot
    expect: Rgb
    tolerance: float = 40.0


@dataclass(frozen=True)
class ScreenSignature:
    """Colour checks that together identify one game screen."""

    name: str
    checks: tuple[ColorCheck, ...]

    def matches(self, sample: dict[str, Rgb]) -> bool:
        return all(
            check.expect.distance(sample[check.spot.name]) <= check.tolerance
            for check in self.checks
            if check.spot.name in sample
        )


class Screen:
    def __init__(self, adb: Adb) -> None:
        self.adb = adb
        self._size: tuple[int, int] | None = None

    async def size(self) -> tuple[int, int]:
        if self._size is None:
            output = await self.adb.shell("wm size")
            override = re.search(r"Override size:\s*(\d+)x(\d+)", output)
            match = override or SIZE_PATTERN.search(output)
            if not match:
                raise AdbError(f"could not parse screen size from {output!r}")
            self._size = (int(match.group(1)), int(match.group(2)))
        return self._size

    # --- input --------------------------------------------------------------------

    async def tap(self, x: int, y: int) -> None:
        await self.adb.shell(f"input tap {x} {y}")

    async def tap_relative(self, x: float, y: float) -> None:
        width, height = await self.size()
        await self.tap(round(x * width), round(y * height))

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        await self.adb.shell(f"input swipe {x1} {y1} {x2} {y2} {duration_ms}")

    async def keyevent(self, key: str | int) -> None:
        await self.adb.shell(f"input keyevent {shlex.quote(str(key))}")

    async def type_text(self, value: str) -> None:
        await self.adb.shell(f"input text {shlex.quote(value.replace(' ', '%s'))}")

    async def screenshot(self) -> bytes:
        return await self.adb.screencap()

    # --- uiautomator -----------------------------------------------------------------

    async def dump_ui(self) -> list[UiElement]:
        """Every node that has a label or a resource id."""
        output = await self.adb.shell(
            f"uiautomator dump {UI_DUMP_PATH} >/dev/null && cat {UI_DUMP_PATH}", check=False
        )
        elements: list[UiElement] = []
        for match in NODE_PATTERN.finditer(output):
            node = match.group(0)
            bounds = BOUNDS_PATTERN.search(node)
            if not bounds:
                continue
            left, top, right, bottom = (int(value) for value in bounds.groups())
            element = UiElement(
                text=_attribute(node, "text"),
                description=_attribute(node, "content-desc"),
                resource_id=_attribute(node, "resource-id"),
                clickable=_attribute(node, "clickable") == "true",
                left=left,
                top=top,
                right=right,
                bottom=bottom,
            )
            if element.label or element.resource_id:
                elements.append(element)
        return elements

    async def find_text(self, label: str, exact: bool = False) -> UiElement | None:
        """First element whose text, description or id contains (or equals) `label`."""
        wanted = label.casefold()
        for element in await self.dump_ui():
            for value in (element.text, element.description, element.resource_id):
                if value and ((value == label) if exact else (wanted in value.casefold())):
                    return element
        return None

    async def wait_for_text(
        self, label: str, timeout_s: float = 20.0, interval_s: float = 1.0, exact: bool = False
    ) -> UiElement | None:
        deadline = time.monotonic() + timeout_s
        while True:
            element = await self.find_text(label, exact)
            if element is not None or time.monotonic() >= deadline:
                return element
            await asyncio.sleep(interval_s)

    async def tap_text(self, label: str, timeout_s: float = 20.0, exact: bool = False) -> bool:
        """Tap the element with this label; False if it never appeared."""
        element = await self.wait_for_text(label, timeout_s, exact=exact)
        if element is None:
            return False
        await self.tap(*element.center)
        return True

    # --- pixel probes -------------------------------------------------------------------

    async def probe(self, spots: Sequence[Spot], capture: bool = True) -> dict[str, Rgb]:
        """Sample each spot from one raw screencap kept on the device (~200 bytes over adb)."""
        if not spots:
            return {}
        width, height = await self.size()

        def pixel_offset(spot: Spot) -> int:
            column = min(width - 1, max(0, round(spot.x * width)))
            row = min(height - 1, max(0, round(spot.y * height)))
            return RAW_HEADER_PIXELS + row * width + column

        offsets = " ".join(str(pixel_offset(spot)) for spot in spots)
        script = (
            f"for i in {offsets}; do "
            f"dd if={RAW_SCREEN_PATH} bs=4 skip=$i count=1 2>/dev/null | od -An -tu1; done"
        )
        if capture:
            script = f"screencap {RAW_SCREEN_PATH}; {script}"
        rows = [line for line in (await self.adb.shell(script)).splitlines() if line.strip()]
        if len(rows) != len(spots):
            raise AdbError(f"expected {len(spots)} pixels, got {len(rows)}")
        sample: dict[str, Rgb] = {}
        for spot, row in zip(spots, rows, strict=True):
            values = [int(value) for value in row.split()]
            if len(values) < 3:
                raise AdbError(f"unreadable pixel for {spot.name}: {row!r}")
            sample[spot.name] = Rgb(values[0], values[1], values[2])
        return sample

    async def identify(self, signatures: Sequence[ScreenSignature]) -> str | None:
        """Name of the first signature that matches the current screen."""
        spots = {check.spot.name: check.spot for sig in signatures for check in sig.checks}
        sample = await self.probe(list(spots.values()))
        return next((sig.name for sig in signatures if sig.matches(sample)), None)


# --- macros: hand-editable JSON, coordinates normalised to 0..1 -----------------------


class MacroTap(BaseModel):
    type: Literal["tap"] = "tap"
    x: float
    y: float
    delay_before: float = 0.0


class MacroSwipe(BaseModel):
    type: Literal["swipe"] = "swipe"
    x: float
    y: float
    x2: float
    y2: float
    duration_ms: int = 300
    delay_before: float = 0.0


class MacroWait(BaseModel):
    type: Literal["wait"] = "wait"
    seconds: float


class MacroKey(BaseModel):
    type: Literal["key"] = "key"
    keycode: str
    delay_before: float = 0.0


class Macro(BaseModel):
    name: str
    actions: list[MacroTap | MacroSwipe | MacroWait | MacroKey] = Field(default_factory=list)


async def play_macro(screen: Screen, macro: Macro, speed: float = 1.0) -> None:
    width, height = await screen.size()
    for action in macro.actions:
        if isinstance(action, MacroWait):
            await asyncio.sleep(action.seconds / speed)
            continue
        await asyncio.sleep(action.delay_before / speed)
        if isinstance(action, MacroTap):
            await screen.tap(round(action.x * width), round(action.y * height))
        elif isinstance(action, MacroSwipe):
            await screen.swipe(
                round(action.x * width),
                round(action.y * height),
                round(action.x2 * width),
                round(action.y2 * height),
                action.duration_ms,
            )
        else:
            await screen.keyevent(action.keycode)
