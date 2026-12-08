"""Setup checks and fixes shared by every device kind.

BlueStacks Air and rooted phones differ only in hints (how to make adb reachable);
the checks themselves are identical, because after setup both are driven the same way.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Protocol

from ccdroid.bridge.client import AdbForwardEndpoint, BridgeClient, BridgeError
from ccdroid.config import Settings
from ccdroid.device.adb import Adb, AdbError
from ccdroid.models import DeviceKind, SetupCheck

BRIDGE_SERVICE = "dev.silphmod.bridge.BridgeService"
# "Fix error 12" and "Hide trainer name" early hooks crashed the game at startup on
# BlueStacks Air (game 0.439.0); the game accepts test-provider fixes without them.
# "Skip scenes" runs the appearance bootstrap ~250 ms after launch, which BlueStacks rejects
# (native_initialization_rejected); with it off Enhancer went Active first try on bs2.
SAFE_SETTINGS: dict[str, bool] = {
    "fixLocation": False,
    "enh.fixLocation": False,
    "hunting.fixLocation": False,
    "raid.fixLocation": False,
    "hideTrainerName": False,
    "enh.hideTrainerName": False,
    "hunting.hideTrainerName": False,
    "enh.skipScenes": False,
    "engine.lightGraphics.5": False,  # Enhancer (mode 5)
}
# What SilphMod assumes when a key was never written (NativeSettings defaults).
SAFE_SETTINGS_APP_DEFAULTS: dict[str, bool] = {
    "fixLocation": False,
    "enh.fixLocation": False,
    "hunting.fixLocation": False,
    "raid.fixLocation": False,
    "hideTrainerName": True,
    "enh.hideTrainerName": True,
    "hunting.hideTrainerName": True,
    "enh.skipScenes": True,
    "engine.lightGraphics.5": False,
}

BridgeConnector = Callable[[Adb], AbstractAsyncContextManager[BridgeClient]]


class SetupError(RuntimeError):
    pass


@asynccontextmanager
async def temporary_bridge(adb: Adb, timeout_s: float = 8.0) -> AsyncIterator[BridgeClient]:
    """A short-lived bridge connection over its own adb forward, removed afterwards."""
    client = BridgeClient(AdbForwardEndpoint(adb), name=adb.serial, connect_timeout_s=timeout_s)
    try:
        await client.wait_connected(timeout_s)
        yield client
    finally:
        await client.close()


@dataclass
class SetupReport:
    checks: list[SetupCheck] = field(default_factory=list)
    android_version: str | None = None
    game_version: str | None = None
    bridge_version: str | None = None
    account: str | None = None

    def get(self, check_id: str) -> SetupCheck | None:
        return next((check for check in self.checks if check.id == check_id), None)

    def passed(self, check_id: str) -> bool:
        check = self.get(check_id)
        return check is not None and check.ok


class SetupAdapter(Protocol):
    kind: ClassVar[DeviceKind]

    async def checks(self, adb: Adb) -> list[SetupCheck]: ...

    async def run_checks(self, adb: Adb) -> SetupReport: ...

    async def fix(self, adb: Adb, check_id: str) -> str:
        """Run the automatic fix for one check; returns what was done."""
        ...


CHECK_TITLES: dict[str, str] = {
    "adb": "adb reachable",
    "root": "Root (su)",
    "game": "Pokémon GO installed",
    "bridge_app": "SilphMod Bridge installed",
    "bridge_root": "Bridge app granted root in Magisk",
    "bridge": "Bridge socket reachable",
    "safe_settings": "Fix error 12 / Hide trainer name / Skip scenes off",
    "location": "Test location provider usable",
}


class CommonSetup:
    """Checks and fixes every kind shares; subclasses only change the hints."""

    kind: ClassVar[DeviceKind]
    unreachable_hint: ClassVar[str] = ""

    def __init__(self, settings: Settings, bridge_connector: BridgeConnector = temporary_bridge):
        self.settings = settings
        self.bridge_connector = bridge_connector

    async def checks(self, adb: Adb) -> list[SetupCheck]:
        return (await self.run_checks(adb)).checks

    async def run_checks(self, adb: Adb) -> SetupReport:
        report = SetupReport()

        def add(check_id: str, ok: bool, detail: str = "", fixable: bool = False) -> None:
            report.checks.append(
                SetupCheck(
                    id=check_id,
                    title=CHECK_TITLES[check_id],
                    ok=ok,
                    detail=detail,
                    fixable=fixable and not ok,
                )
            )

        def skip(*check_ids: str, reason: str) -> None:
            for check_id in check_ids:
                add(check_id, False, f"skipped: {reason}")

        if not await adb.is_reachable():
            add(
                "adb",
                False,
                f"adb cannot reach {adb.serial}. {self.unreachable_hint}",
                fixable=adb.is_network_serial,
            )
            skip(*list(CHECK_TITLES)[1:], reason="adb unreachable")
            return report
        add("adb", True, adb.serial)
        report.android_version = (await adb.getprop("ro.build.version.release")) or None

        root_output = await self._root_id(adb)
        root_ok = "uid=0" in root_output
        add(
            "root",
            root_ok,
            root_output.strip()[:200]
            if root_ok
            else f"`su -c id` did not return uid=0 ({root_output.strip()[:120] or 'no output'}); "
            "grant Superuser to Shell in Magisk",
        )

        report.game_version = await adb.package_version(self.settings.game_package)
        add(
            "game",
            report.game_version is not None,
            report.game_version
            or f"{self.settings.game_package} is not installed; install it "
            "manually (ccdroid never installs or updates the game)",
        )

        report.bridge_version = await adb.package_version(self.settings.bridge_package)
        add(
            "bridge_app",
            report.bridge_version is not None,
            report.bridge_version or f"{self.settings.bridge_package} is not installed",
            fixable=True,
        )

        if root_ok and report.bridge_version is not None:
            granted, detail = await self._bridge_root_granted(adb)
            add("bridge_root", granted, detail, fixable=True)
        else:
            skip("bridge_root", reason="needs root and the bridge app")

        if report.bridge_version is None:
            skip("bridge", "safe_settings", reason="bridge app not installed")
        else:
            await self._check_bridge(adb, report, add)

        location_ok, location_detail = await self._location_usable(adb)
        add("location", location_ok, location_detail, fixable=True)
        return report

    async def _root_id(self, adb: Adb) -> str:
        try:
            return await adb.su("id", timeout_s=15, check=False)
        except AdbError as error:
            return str(error)

    async def _bridge_root_granted(self, adb: Adb) -> tuple[bool, str]:
        uid = await adb.package_uid(self.settings.bridge_package)
        if uid is None:
            return False, "could not read the bridge app uid"
        output = await adb.su(
            f'magisk --sqlite "SELECT policy FROM policies WHERE uid={uid}"', check=False
        )
        # Magisk policy 2 = allow; 1 = deny, 0 = interactive (prompt).
        granted = "policy=2" in output.replace(" ", "")
        return granted, f"uid {uid}: {output.strip() or 'no Magisk policy'}"

    async def _check_bridge(self, adb: Adb, report: SetupReport, add: Callable[..., None]) -> None:
        try:
            async with self.bridge_connector(adb) as bridge:
                status = await bridge.status()
                hello = bridge.hello
                report.account = status.account
                version = hello.app_version if hello else "?"
                add(
                    "bridge",
                    True,
                    f"bridge API {hello.bridge if hello else '?'}, app {version}, "
                    f"{'running mode ' + str(status.mode) if status.running else 'idle'}",
                )
                values = (await bridge.settings_get(list(SAFE_SETTINGS))).get("values", {})
                unsafe = [
                    key
                    for key, wanted in SAFE_SETTINGS.items()
                    if values.get(key, SAFE_SETTINGS_APP_DEFAULTS[key]) != wanted
                ]
                add(
                    "safe_settings",
                    not unsafe,
                    "all off" if not unsafe else f"must be off: {', '.join(unsafe)}",
                    fixable=True,
                )
        except (BridgeError, AdbError, OSError) as error:
            add(
                "bridge",
                False,
                f"{error}; start it by opening SilphMod or with the fix",
                fixable=True,
            )
            add("safe_settings", False, "skipped: bridge unreachable")

    async def _location_usable(self, adb: Adb) -> tuple[bool, str]:
        appops = await adb.shell("appops get com.android.shell android:mock_location", check=False)
        enabled = (await adb.shell("cmd location is-location-enabled", check=False)).strip()
        mock_allowed = "allow" in appops.lower()
        location_on = enabled.lower() == "true"
        detail = (
            f"mock_location for shell: {appops.strip() or 'unset'}; location enabled: {enabled}"
        )
        return mock_allowed and location_on, detail

    # --- fixes ---------------------------------------------------------------------

    async def fix(self, adb: Adb, check_id: str) -> str:
        handlers = {
            "adb": self._fix_adb,
            "bridge_app": self._fix_bridge_app,
            "bridge_root": self._fix_bridge_root,
            "bridge": self._fix_bridge,
            "safe_settings": self._fix_safe_settings,
            "location": self._fix_location,
        }
        handler = handlers.get(check_id)
        if handler is None:
            raise SetupError(f"check {check_id!r} has no automatic fix")
        return await handler(adb)

    async def _fix_adb(self, adb: Adb) -> str:
        message = await adb.connect()
        if not await adb.is_reachable():
            raise SetupError(f"{message}. {self.unreachable_hint}")
        return message

    async def _fix_bridge_app(self, adb: Adb) -> str:
        apk = self.settings.bridge_apk
        if apk is not None:
            apk = apk.expanduser()
            if not apk.exists():
                raise SetupError(f"bridge_apk {apk} does not exist")
            await adb.install(apk)
            return f"installed {apk}"
        if shutil.which("gh") is None:
            raise SetupError(
                "set bridge_apk in ccdroid.toml (or CCDROID_BRIDGE_APK), "
                "or install the GitHub CLI `gh` to fetch the latest release"
            )
        with tempfile.TemporaryDirectory(prefix="ccdroid-bridge-") as directory:
            process = await asyncio.create_subprocess_exec(
                "gh",
                "release",
                "download",
                "--repo",
                self.settings.bridge_release_repo,
                "--pattern",
                "*.apk",
                "--dir",
                directory,
                "--clobber",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(process.communicate(), 300)
            apks = sorted(Path(directory).glob("*.apk"))  # noqa: ASYNC240 - a few local entries
            if process.returncode != 0 or not apks:
                raise SetupError(f"gh release download failed: {stderr.decode().strip()}")
            await adb.install(apks[0])
            return f"installed {apks[0].name} from {self.settings.bridge_release_repo}"

    async def _fix_bridge_root(self, adb: Adb) -> str:
        uid = await adb.package_uid(self.settings.bridge_package)
        if uid is None:
            raise SetupError("bridge app is not installed")
        await adb.su(
            'magisk --sqlite "REPLACE INTO policies (uid,policy,until,logging,notification) '
            f'VALUES({uid},2,0,1,1)"'
        )
        return f"granted root to uid {uid}"

    async def _fix_bridge(self, adb: Adb) -> str:
        await adb.shell(
            f"am start-foreground-service -n {self.settings.bridge_package}/{BRIDGE_SERVICE}"
        )
        await asyncio.sleep(2)
        return "started BridgeService"

    async def _fix_safe_settings(self, adb: Adb) -> str:
        async with self.bridge_connector(adb) as bridge:
            await bridge.settings_set(dict(SAFE_SETTINGS))
        return "turned off Fix error 12 and Hide trainer name"

    async def _fix_location(self, adb: Adb) -> str:
        await adb.shell("appops set com.android.shell android:mock_location allow")
        await adb.shell("cmd location set-location-enabled true", check=False)
        return "allowed mock locations for the shell and enabled location"
