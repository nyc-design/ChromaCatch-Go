"""Async wrapper around the adb binary for one device serial.

Every device command in the core goes through `Adb.exec`, so tests replace that one
method (see tests/core/fakes.py) and can assert the exact commands sent.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TIMEOUT_S = 30.0
VERSION_NAME_PATTERN = re.compile(r"versionName=(\S+)")
PACKAGE_UID_PATTERN = re.compile(r"uid:(\d+)")


class AdbError(RuntimeError):
    pass


@dataclass
class AdbResult:
    returncode: int
    stdout: bytes
    stderr: bytes = b""

    @property
    def text(self) -> str:
        return self.stdout.decode(errors="replace")

    @property
    def error_text(self) -> str:
        return self.stderr.decode(errors="replace").strip()


class Adb:
    """Runs adb commands against one device serial, e.g. "127.0.0.1:5555"."""

    def __init__(
        self, serial: str, adb_path: str = "adb", timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> None:
        self.serial = serial
        self.adb_path = adb_path
        self.timeout_s = timeout_s

    @property
    def is_network_serial(self) -> bool:
        """True for "host:port" serials, which need `adb connect` (BlueStacks, adb tcpip)."""
        return ":" in self.serial

    async def exec(
        self, *arguments: str, timeout_s: float | None = None, with_serial: bool = True
    ) -> AdbResult:
        """Run one adb invocation and return its raw result; never raises for a non-zero exit."""
        command = [self.adb_path, *(["-s", self.serial] if with_serial else []), *arguments]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                # adb shell forwards stdin to the device; detach it so nothing is swallowed.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as error:
            raise AdbError(f"adb binary not found: {self.adb_path}") from error
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout_s or self.timeout_s
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise AdbError(f"adb {' '.join(arguments)} timed out") from None
        return AdbResult(process.returncode or 0, stdout, stderr)

    async def run(self, *arguments: str, timeout_s: float | None = None) -> str:
        result = await self.exec(*arguments, timeout_s=timeout_s)
        if result.returncode != 0:
            detail = result.error_text or result.text.strip()
            raise AdbError(f"adb {' '.join(arguments)} failed ({result.returncode}): {detail}")
        return result.text

    async def shell(self, command: str, timeout_s: float | None = None, check: bool = True) -> str:
        """Run a command as the shell user (uid 2000). Returns stdout."""
        result = await self.exec("shell", command, timeout_s=timeout_s)
        if check and result.returncode != 0:
            detail = result.error_text or result.text.strip()
            raise AdbError(f"shell {command!r} failed ({result.returncode}): {detail}")
        return result.text

    async def su(self, command: str, timeout_s: float | None = None, check: bool = True) -> str:
        """Run a command as root through `su -c`.

        adb joins its arguments into one string that the device shell parses again, so the
        command is quoted once more; otherwise quotes inside it arrive broken.
        """
        result = await self.exec("shell", f"su -c {shlex.quote(command)}", timeout_s=timeout_s)
        if check and result.returncode != 0:
            detail = result.error_text or result.text.strip()
            raise AdbError(f"su {command!r} failed ({result.returncode}): {detail}")
        return result.text

    # --- connection --------------------------------------------------------

    async def connect(self) -> str:
        """`adb connect <serial>` for network serials; returns adb's message."""
        if not self.is_network_serial:
            return "usb device"
        result = await self.exec("connect", self.serial, with_serial=False, timeout_s=15)
        return (result.text + result.error_text).strip()

    async def is_reachable(self) -> bool:
        try:
            result = await self.exec("get-state", timeout_s=10)
        except AdbError:
            return False
        return result.returncode == 0 and result.text.strip() == "device"

    async def forward(self, local_port: int, remote: str) -> None:
        await self.run("forward", f"tcp:{local_port}", remote)

    async def forward_remove(self, local_port: int) -> None:
        await self.exec("forward", "--remove", f"tcp:{local_port}")

    # --- files and apps ------------------------------------------------------

    async def install(self, apk_path: Path, timeout_s: float = 180) -> str:
        return await self.run("install", "-r", str(apk_path), timeout_s=timeout_s)

    async def pull(self, remote_path: str, local_path: Path) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        await self.run("pull", remote_path, str(local_path), timeout_s=120)

    async def screencap(self) -> bytes:
        """A PNG screenshot of the current screen."""
        result = await self.exec("exec-out", "screencap", "-p", timeout_s=30)
        if result.returncode != 0 or not result.stdout.startswith(b"\x89PNG"):
            raise AdbError(f"screencap failed: {result.error_text}")
        return result.stdout

    async def getprop(self, name: str) -> str:
        return (await self.shell(f"getprop {shlex.quote(name)}")).strip()

    async def package_version(self, package: str) -> str | None:
        """versionName of an installed package, or None when it is not installed."""
        output = await self.shell(
            f"dumpsys package {shlex.quote(package)} | grep versionName", check=False
        )
        match = VERSION_NAME_PATTERN.search(output)
        return match.group(1) if match else None

    async def package_uid(self, package: str) -> int | None:
        """The app uid, from `pm list packages -U` (e.g. "package:x uid:10123")."""
        output = await self.shell(f"pm list packages -U {shlex.quote(package)}", check=False)
        for line in output.splitlines():
            name = line.split()[0].removeprefix("package:") if line.strip() else ""
            if name == package:
                match = PACKAGE_UID_PATTERN.search(line)
                return int(match.group(1)) if match else None
        return None

    async def start_app(self, package: str) -> None:
        await self.shell(
            f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1", check=False
        )

    async def stop_app(self, package: str) -> None:
        await self.shell(f"am force-stop {shlex.quote(package)}")
