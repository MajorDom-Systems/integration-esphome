import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from aioesphomeapi import (
    APIClient,
    APIConnectionError,
    DeviceInfo,
    EntityInfo,
    EntityState,
    InvalidEncryptionKeyAPIError,
    RequiresEncryptionAPIError,
)
from majordom_integration_sdk import DeviceUnreachableError

logger = logging.getLogger(__name__)


class _HideKeySetting(logging.Filter):
    """The library logs every message it sends at DEBUG: never let the one carrying a new key through."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "NoiseEncryptionSetKeyRequest" not in record.getMessage()


logging.getLogger("aioesphomeapi.connection").addFilter(_HideKeySetting())

ADDRESS_TIMEOUT = 3.0  # seconds, per address: a dead address must not delay the next one
WAIT_READY_TIMEOUT = 30.0
RECONNECT_DELAY_FIRST = 1.0
RECONNECT_DELAY_MAX = 30.0

StateCallback = Callable[[UUID, EntityInfo, EntityState], Awaitable[None]]
AvailabilityCallback = Callable[[UUID, bool, str | None], Awaitable[None]]  # (device id, available, reason if not)
AddressesCallback = Callable[[UUID, list[str]], Awaitable[None]]
ClientCallback = Callable[[UUID, APIClient | None], Awaitable[None]]  # (device id, its client if connected, else None)


class KeyRefusedError(ConnectionError):
    """A keyless node did not take the encryption key it was given."""


def describe_error(exc: BaseException) -> str:
    """Plain-language reason for the user; the technical detail stays in the logs."""
    if isinstance(exc, KeyRefusedError):
        return "The device refused the new encryption key"
    if isinstance(exc, RequiresEncryptionAPIError):
        return "The device requires an encryption key: enter it, or factory reset the device"
    if isinstance(exc, InvalidEncryptionKeyAPIError):
        return "The device rejected the encryption key"
    if isinstance(exc, TimeoutError):
        return "The device did not respond in time"
    return "The device is not reachable"


class ESPhomeDeviceConnection:
    """One device's native-API session: connects, keeps reconnecting with backoff, and feeds states to a callback."""

    def __init__(
        self,
        device_id: UUID,
        addresses: list[str],
        port: int,
        encryption_key: str | None,
        on_state: StateCallback,
        on_availability: AvailabilityCallback | None = None,
        on_addresses: AddressesCallback | None = None,
        on_client: ClientCallback | None = None,
    ):
        self.device_id = device_id
        self.addresses = list(addresses)  # hostname and IPs, tried in order; reordered by what worked
        self.port = port
        self.encryption_key = encryption_key
        self.on_state_callback = on_state
        self.on_availability_callback = on_availability
        self.on_addresses_callback = on_addresses
        self.on_client_callback = on_client

        self.last_error: Exception | None = None
        self._client: APIClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._entities: dict[int, EntityInfo] = {}
        self._states: asyncio.Queue[EntityState] = asyncio.Queue()
        self._delivered: dict[int, EntityState] = {}  # the last state with a value the callback was given, by entity
        self._awaited: dict[int, asyncio.Future[EntityState]] = {}
        self._ready = asyncio.Event()
        self._failed = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._available: bool | None = None  # what the callback was last told
        self._reported_client: APIClient | None = None  # what the client callback was last told

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @property
    def running(self) -> bool:
        """Connected or retrying: started and not stopped since."""
        return self._task is not None and not self._task.done()

    async def start(self):
        self._failed.clear()
        self.last_error = None
        self._consumer = asyncio.create_task(self._consume_states())
        self._task = asyncio.create_task(self._run())

    async def stop(self):
        for task in (self._task, self._consumer):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._task = self._consumer = None
        await self._close_client()
        self._ready.clear()

    async def wait_ready(self, timeout: float = WAIT_READY_TIMEOUT):
        """Wait for the first successful connection; fail as soon as an attempt fails (no endless retrying)."""
        waiters = {asyncio.create_task(self._ready.wait()), asyncio.create_task(self._failed.wait())}
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        if self._ready.is_set():
            return
        if self.last_error is not None:
            raise ConnectionError(describe_error(self.last_error)) from self.last_error
        raise TimeoutError("The device did not respond in time")

    async def provision_key(self, key: str, session_psk: str | None):
        """Give a keyless node its key over a short-lived session (`session_psk`: the zero PSK, or None for plaintext on
        older firmware). The node stores it and accepts only connections with it from then on."""
        error: Exception = ConnectionError("The device has no address")
        for address in self.addresses:
            try:
                accepted = await self._set_key_at(address, key, session_psk)
            except Exception as exc:
                logger.info(f"Device {self.device_id} is not reachable at {address}: {exc!r}")
                error = exc
                continue
            if not accepted:
                raise KeyRefusedError(f"Device {self.device_id} refused the encryption key")
            self.encryption_key = key
            return
        raise error

    async def _set_key_at(self, address: str, key: str, session_psk: str | None) -> bool:
        dropped = asyncio.Event()

        async def on_stop(expected_disconnect: bool):
            dropped.set()

        client = APIClient(address, self.port, None, noise_psk=session_psk)
        accepted = False
        try:
            async with asyncio.timeout(ADDRESS_TIMEOUT):
                await client.connect(login=True, on_stop=on_stop)
                accepted = await client.noise_encryption_set_key(key.encode())
            if accepted:  # the node switches to the key a moment later, then drops every session: connecting
                with contextlib.suppress(TimeoutError):  # before that would still meet the old (zero) PSK
                    async with asyncio.timeout(ADDRESS_TIMEOUT):
                        await dropped.wait()
            return accepted
        finally:
            if accepted:  # the node drops (or is about to drop) this session: a disconnect request would fail
                client.force_disconnect()
            else:
                with contextlib.suppress(Exception):
                    await client.disconnect()

    def get_entities(self) -> dict[int, EntityInfo]:
        return self._entities.copy()

    async def read_device_info(self) -> DeviceInfo:
        if self._client is None or not self.ready:
            raise DeviceUnreachableError("Device not connected")
        return await self._client.device_info()

    async def state_of(self, entity_key: int, timeout: float) -> EntityState | None:
        """The entity's state once the state callback had it (one with a value); None if none came in time."""
        if entity_key in self._delivered:
            return self._delivered[entity_key]
        awaited = self._awaited.setdefault(entity_key, asyncio.get_running_loop().create_future())
        try:
            return await asyncio.wait_for(asyncio.shield(awaited), timeout)
        except TimeoutError:
            return None

    async def send_command(self, entity_key: int, component_type: str, command_args: dict[str, Any]):
        if self._client is None or not self.ready:
            raise DeviceUnreachableError("Device not connected")
        method = getattr(self._client, f"{component_type}_command", None)
        if method is None:
            raise ValueError(f"Unknown component type: {component_type}")
        try:
            method(**command_args)  # fire-and-forget: the device answers with a state update
        except APIConnectionError as exc:
            raise DeviceUnreachableError("Device not connected") from exc

    async def _run(self):
        delay = RECONNECT_DELAY_FIRST
        while True:
            try:
                await self._connect()
                delay = RECONNECT_DELAY_FIRST
                await self._disconnected.wait()
                raise ConnectionError("connection lost")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"Connection to {self.device_id} ({self.addresses}, port {self.port}) failed: {exc!r}")
                self.last_error = exc
                self._ready.clear()
                self._failed.set()
                await self._close_client()
                await self._report_availability(False, describe_error(exc))
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_DELAY_MAX)

    async def _connect(self):
        """Connect through the first address that works; remember what worked for the next connection."""
        self._disconnected.clear()
        failed: list[str] = []
        error: Exception = ConnectionError("The device has no address")
        for address in list(self.addresses):
            try:
                async with asyncio.timeout(ADDRESS_TIMEOUT):
                    await self._connect_to(address)
            except Exception as exc:
                logger.info(f"Device {self.device_id} is not reachable at {address}: {exc!r}")
                error = exc
                failed.append(address)
                await self._close_client()
                continue
            await self._remember(address, failed)
            await self._report_client(self._client)
            return
        raise error

    async def _connect_to(self, address: str):
        client = APIClient(address, self.port, None, noise_psk=self.encryption_key)
        self._client = client
        await client.connect(login=True, on_stop=self._on_stop)
        entities, _services = await client.list_entities_services()
        self._entities = {entity.key: entity for entity in entities}
        client.subscribe_states(self._state_received)
        self.last_error = None
        self._ready.set()
        logger.info(f"Connected to ESPHome device {self.device_id} at {address}:{self.port}")

    async def _remember(self, address: str, failed: list[str]):
        """Working address first, addresses that failed this time last."""
        untried = [a for a in self.addresses if a != address and a not in failed]
        remembered = [address, *untried, *failed]
        if remembered != self.addresses:
            self.addresses = remembered
            if self.on_addresses_callback is not None:
                try:
                    await self.on_addresses_callback(self.device_id, remembered)
                except Exception:
                    logger.exception(f"Error saving the addresses of {self.device_id}")
        await self._report_availability(True, None)

    async def _on_stop(self, expected_disconnect: bool):
        logger.info(f"Device {self.device_id} disconnected (expected={expected_disconnect})")
        self._ready.clear()
        self._disconnected.set()

    def _state_received(self, state: EntityState):
        self._states.put_nowait(state)

    async def _consume_states(self):
        """Deliver states one at a time, in the order the device sent them."""
        while True:
            state = await self._states.get()
            entity = self._entities.get(state.key)
            if entity is None:
                continue
            try:
                await self.on_state_callback(self.device_id, entity, state)
            except Exception:
                logger.exception(f"Error handling state of {entity.name} on {self.device_id}")
            if getattr(state, "missing_state", False):  # a sensor that has not published yet
                continue
            self._delivered[state.key] = state
            if (awaited := self._awaited.pop(state.key, None)) is not None and not awaited.done():
                awaited.set_result(state)

    async def _report_availability(self, available: bool, reason: str | None):
        if self.on_availability_callback is None or self._available == available:
            return
        self._available = available
        try:
            await self.on_availability_callback(self.device_id, available, reason)
        except Exception:
            logger.exception(f"Error reporting availability of {self.device_id}")

    async def report_client(self):
        """Tell the client callback the current client again, as if it had just connected."""
        self._reported_client = None
        await self._report_client(self._client)

    async def _report_client(self, client: APIClient | None):
        if self.on_client_callback is None or self._reported_client is client:
            return
        self._reported_client = client
        try:
            await self.on_client_callback(self.device_id, client)
        except Exception:
            logger.exception(f"Error reporting the client of {self.device_id}")

    async def _close_client(self):
        await self._report_client(None)
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()
