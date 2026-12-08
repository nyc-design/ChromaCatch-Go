"""Per-kind setup adapters. Only setup differs between device kinds."""

from __future__ import annotations

from ccdroid.config import Settings
from ccdroid.device.setup.base import (
    BridgeConnector,
    CommonSetup,
    SetupAdapter,
    SetupError,
    SetupReport,
    temporary_bridge,
)
from ccdroid.device.setup.bluestacks_air import BlueStacksAirSetup
from ccdroid.device.setup.rooted_phone import RootedPhoneSetup
from ccdroid.models import DeviceKind

ADAPTERS: dict[DeviceKind, type[CommonSetup]] = {
    DeviceKind.BLUESTACKS_AIR: BlueStacksAirSetup,
    DeviceKind.ROOTED_PHONE: RootedPhoneSetup,
}


def adapter_for(
    kind: DeviceKind, settings: Settings, bridge_connector: BridgeConnector = temporary_bridge
) -> SetupAdapter:
    return ADAPTERS[kind](settings, bridge_connector)


__all__ = [
    "ADAPTERS",
    "BlueStacksAirSetup",
    "BridgeConnector",
    "CommonSetup",
    "RootedPhoneSetup",
    "SetupAdapter",
    "SetupError",
    "SetupReport",
    "adapter_for",
]
