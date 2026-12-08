"""BlueStacks Air (macOS) setup: the common checks plus BlueStacks-specific hints."""

from __future__ import annotations

from typing import ClassVar

from ccdroid.device.setup.base import CommonSetup
from ccdroid.models import DeviceKind


class BlueStacksAirSetup(CommonSetup):
    kind: ClassVar[DeviceKind] = DeviceKind.BLUESTACKS_AIR
    unreachable_hint: ClassVar[str] = (
        "Start the BlueStacks Air instance and enable ADB (Settings > Advanced > Android Debug "
        'Bridge, or bst.enable_adb_access="1" in bluestacks.conf), then fix to run '
        "`adb connect`. Instances listen on 127.0.0.1:5555, 5565, ..."
    )
