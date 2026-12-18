"""Runs a compiled virtual ESPHome device (host platform) as a subprocess, for end-to-end tests.

Adapted from the integration drafts' `ESPHomeRunner`: same idea (compiled binary + log buffer), reshaped as an
async, typed helper that can be killed and restarted mid-test. It never touches mDNS: see `mdns.py`.
"""

import asyncio
import contextlib
import fcntl
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SKETCHES_DIR = Path(__file__).parent / "sketches"


@dataclass(frozen=True)
class Sketch:
    yaml: str
    name: str  # `esphome.name` inside the yaml; also the build directory name
    port: int
    mac: str  # as advertised in mDNS TXT: lowercase hex, no separators
    encryption_key: str | None = None
    directory: Path = SKETCHES_DIR  # where the yaml lives; esphome builds next to it

    @property
    def binary(self) -> Path:
        return self.directory / ".esphome" / "build" / self.name / ".pioenvs" / self.name / "program"


ENCRYPTION_KEY = "kiO8WgmbyiIdaQ9fAFcZCdFTzRj6dzmfG/Pu3pbU9JI="  # `api.encryption.key` of encrypted.yaml

PLAIN = Sketch("virtual.yaml", "test_node", 6053, "983569abf679")
ENCRYPTED = Sketch("encrypted.yaml", "test_node_enc", 6054, "983569abf679", ENCRYPTION_KEY)
EXTRAS = Sketch("extras.yaml", "test_node_extras", 6055, "983569abf680")  # entities without a hand-written mapping
KEYLESS = Sketch("keyless.yaml", "test_node_keyless", 6056, "983569abf679")  # encryption on, key set at pairing
HINTS = Sketch("hints.yaml", "test_node_hints", 6057, "983569abf681")  # says its room, icon, category, main entity
SKETCHES = (PLAIN, ENCRYPTED, EXTRAS, KEYLESS, HINTS)


def build(sketch: Sketch):
    """Compile the sketch to a native binary (needs the `esphome` CLI on PATH). Takes a minute or two."""
    if shutil.which("esphome") is None:
        raise RuntimeError("`esphome` CLI not found: install it (e.g. `pipx install esphome`) to build virtual devices")
    subprocess.run(["esphome", "compile", str(sketch.directory / sketch.yaml)], check=True)


# The API port is compiled into each binary (ESPHome host builds read no port override at runtime), so two test runs
# on one machine (worktrees, a dev and an agent) would bind the same ports and talk to each other's nodes. A run takes
# this machine-wide lock when a test starts its first virtual device and keeps it until the test ends (`release_ports`),
# also across a device's stop/start: parallel runs take turns per test instead of colliding. One lock for all ports, so
# two runs can never deadlock on a test with two devices.
_LOCK_PATH = Path(tempfile.gettempdir()) / "majordom-esphome-virtual-devices.lock"
_lock_fd: int | None = None


async def _acquire_ports():
    global _lock_fd
    if _lock_fd is None:
        fd = os.open(_LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o666)
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        _lock_fd = fd


def release_ports():
    global _lock_fd
    if _lock_fd is not None:
        os.close(_lock_fd)  # closing drops the flock
        _lock_fd = None


class VirtualDevice:
    def __init__(self, sketch: Sketch = PLAIN):
        self.sketch = sketch
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._workdir = Path(tempfile.mkdtemp(prefix="virtual-esphome-"))
        self._lines: list[str] = []

    @property
    def address(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        return self.sketch.port

    @property
    def log(self) -> str:
        return "".join(self._lines)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def start(self, timeout: float = 10.0):
        if not self.sketch.binary.exists():
            raise FileNotFoundError(
                f"{self.sketch.binary} is not built: run `poetry run python -m tests.virtual.build`"
            )
        await _acquire_ports()
        line_buffered = shutil.which("stdbuf") or shutil.which("gstdbuf")  # piped stdout is block-buffered otherwise
        cmd = [line_buffered, "-oL", str(self.sketch.binary)] if line_buffered else [str(self.sketch.binary)]
        # the node's flash (a provisioned key) lives in its own workdir: kept across restarts, never across tests
        env = {**os.environ, "ESPHOME_PREFDIR": str(self._workdir)}
        self._proc = subprocess.Popen(
            cmd, cwd=self._workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        self._reader = threading.Thread(target=self._read_output, args=(self._proc,), daemon=True)
        self._reader.start()
        await self._wait_for_port(timeout)

    async def stop(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(proc.wait, 5)
                if proc.poll() is None:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
            if self._reader is not None:
                self._reader.join(timeout=2)
                self._reader = None
            if proc.stdout is not None:
                proc.stdout.close()

    async def restart(self):
        await self.stop()
        await self.start()

    async def wait_log(self, text: str, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.log:
                return
            await asyncio.sleep(0.05)
        raise TimeoutError(f"{text!r} not found in device log:\n{self.log[-2000:]}")

    def _read_output(self, proc: subprocess.Popen[str]):
        assert proc.stdout is not None
        for line in proc.stdout:
            self._lines.append(line)

    async def _wait_for_port(self, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.running:
                raise RuntimeError(f"virtual device exited early:\n{self.log}")
            with contextlib.suppress(OSError), socket.create_connection((self.address, self.port), timeout=0.2):
                return
            await asyncio.sleep(0.1)
        raise TimeoutError(f"virtual device did not open port {self.port}:\n{self.log}")
