"""Rooted phone setup: the common checks; the serial is a USB serial or "ip:5555" (adb tcpip)."""

from __future__ import annotations

from typing import ClassVar

from ccdroid.device.setup.base import CommonSetup
from ccdroid.models import DeviceKind


class RootedPhoneSetup(CommonSetup):
    kind: ClassVar[DeviceKind] = DeviceKind.ROOTED_PHONE
    unreachable_hint: ClassVar[str] = (
        "Plug the phone in over USB and accept the RSA prompt, or run `adb tcpip 5555` once "
        "over USB and add it as <phone-ip>:5555."
    )
