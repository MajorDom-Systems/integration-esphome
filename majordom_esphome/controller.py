"""ESPHome integration controller for MajorDom."""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import secrets
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from aioesphomeapi import ZERO_NOISE_PSK, APIClient, ButtonInfo, EntityInfo, EntityState
from aioesphomeapi import Event as EventState
from majordom_integration_sdk import (
    AbstractController,
    DeviceIdTakenError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    InvalidCommandError,
    MissingCredentialsError,
    Need,
    PeripheralChange,
    Platform,
    WifiCredentials,
)
from majordom_integration_sdk.capabilities import (
    BLE_ROUTER,
    ZEROCONF,
    BLEDiscoveryInfo,
    BLERouter,
    LESecureConnections,
    SecureChannel,
    Unsecured,
    Zeroconf,
    ZeroconfDiscoveryInfo,
)
from majordom_integration_sdk.peripherals import BLEProxy
from majordom_integration_sdk.schemas import (
    CredentialsType,
    DeviceParameterChange,
    ProvidedCredentials,
)
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import Discovery
from majordom_integration_sdk.schemas.parameter import ParameterState, ParameterVisibility
from pydantic import BaseModel, Field

from . import hints, improv, mapper, thread_provisioning
from .bluetooth import ble_source_of
from .connection import ESPhomeDeviceConnection, KeyRefusedError, describe_error
from .models import (
    ESPhomeDevice,
    ESPhomeDeviceIntegrationData,
    ESPhomeDeviceState,
    ESPhomeParameter,
    ESPhomeParameterIntegrationData,
    ParameterSpec,
)
from .product import product_identity
from .setup_code import RpcService, SetupCode

logger = logging.getLogger(__name__)

UNSAVED_PAIRING_TIMEOUT = 120.0  # seconds a paired node waits for the Hub to save it (and fetch it) before it is let go
FACTORY_RESET_TIMEOUT = 5.0  # seconds unpair waits to reach the node and have the press taken
FACTORY_RESET_GRACE = (
    0.5  # the node erases and reboots on its own; this lets the frame leave before the link is dropped
)
NODE_APPEAR_TIMEOUT = 60.0  # seconds for a node to announce itself over mDNS once it has joined Wi-Fi or Thread
HINTS_TIMEOUT = 6.0  # seconds for the sketch's hints sensor to have a value: it publishes within 5 s of a boot
PROBE_TIMEOUT = 10.0  # seconds to read what an unpaired node says about itself


async def _ignore_state(device_id: UUID, entity: EntityInfo, state: EntityState):
    pass


@dataclass
class _DiscoveryData:
    addresses: list[str]
    port: int
    mac: str | None
    keyless: bool  # encryption is on but no key is set: the integration gives the node one at pairing
    zero_psk: bool  # the keyless node takes its key over the zero PSK (older firmware: only in plaintext)


@dataclass
class _Paired:
    """A node paired but not yet saved by the Hub: its connection reports nothing until `fetch` takes it in."""

    connection: ESPhomeDeviceConnection
    expiry: asyncio.Task[None] | None = None


@dataclass
class _ImprovNode:
    """An unprovisioned node, waiting for its network over BLE: Wi-Fi (Improv) or Thread (`thread_provisioning`)."""

    name: str  # its node name, as far as BLE carries it
    address: str
    thread: bool = False


class ESPhomeController(
    AbstractController[ESPhomeDevice, ESPhomeParameter, "ESPhomeController.Settings", ESPhomeDeviceState]
):
    name = "ESPHome"  # its key, the slug "esphome", scopes its devices
    # Nodes are found over mDNS. Devices on Thread reach the hub through a border router; Wi-Fi devices need nothing.
    # The router sets unprovisioned nodes up over Improv BLE; the nodes that proxy Bluetooth are offered back to it.
    needs = [
        ZEROCONF,
        Need("thread", ["otbr-rest"], is_required=False),
        BLE_ROUTER(is_required=False),
    ]

    class Settings(BaseModel):
        is_bluetooth_proxy_enabled: bool = Field(
            True,
            title="Bluetooth proxies",
            description="Reach Bluetooth devices through ESPHome devices with bluetooth_proxy. A device serves one hub "
            "at a time: turn this off only if another hub needs its Bluetooth proxy.",
        )
        is_unencrypted_provisioning_allowed: bool = Field(
            False,
            title="Unencrypted Bluetooth setup",
            description="Give a device its Wi-Fi password or Thread network key over an unencrypted Bluetooth link "
            "when an encrypted one can't be set up (old firmware, or no Bluetooth radio that can pair). Anyone nearby "
            "could read them: turn this on only for a moment, for such a device.",
        )

    def __init__(self, platform: Platform, *, settings: ESPhomeController.Settings | None = None):
        super().__init__(platform, settings=settings)
        self._connections: dict[UUID, ESPhomeDeviceConnection] = {}
        self._proxies: dict[UUID, BLEProxy] = {}  # the nodes lending their Bluetooth radio to the hub
        self._discoveries: dict[UUID, Discovery] = {}
        self._discovery_data: dict[UUID, _DiscoveryData] = {}
        self._discovery_names: dict[str, UUID] = {}  # mDNS record name -> discovery id, for goodbyes
        # what an unpaired node said about itself, for its discovery: discovery id -> (its config hash, the fields)
        self._probed: dict[UUID, tuple[str | None, dict[str, Any]]] = {}
        self._probing: set[UUID] = set()
        self._zeroconf_cancel: Callable[[], None] | None = None
        self._ble_cancel: Callable[[], None] | None = None
        self._improv_nodes: dict[UUID, _ImprovNode] = {}
        self._ble_names: dict[str, str] = {}  # BLE address -> advertised name: ESPHome sends it in few adverts
        self._joining: dict[str, asyncio.Future[Discovery]] = {}  # BLE name -> the node's mDNS discovery, once seen
        self._paired: set[UUID] = set()
        self._just_paired: dict[UUID, _Paired] = {}
        self._given_keys: set[UUID] = set()  # nodes this run gave a key that no saved device holds yet
        self._tasks: set[asyncio.Task[Any]] = set()
        self._states: dict[UUID, dict[int, EntityState]] = {}
        self._run: object | None = None  # from start() to stop(): a pairing finishing in another run adopts nothing

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return self._discoveries.copy()

    @property
    def provides(self) -> list[BLEProxy]:
        return list(self._proxies.values())

    @property
    def device_type(self) -> type[ESPhomeDevice]:
        return ESPhomeDevice

    @property
    def parameter_type(self) -> type[ESPhomeParameter]:
        return ESPhomeParameter

    @property
    def device_state_type(self) -> type[ESPhomeDeviceState]:
        return ESPhomeDeviceState

    # Lifecycle

    async def settings_did_change(self, before: ESPhomeController.Settings) -> bool:
        # the unencrypted setup setting is read when a node is set up; lending the radios is decided per connection
        return self.settings.is_bluetooth_proxy_enabled == before.is_bluetooth_proxy_enabled

    async def start(self):
        logger.info("Starting ESPHome integration")
        self._run = object()
        await self._load_paired_devices()  # first: DNS-SD tells the nodes in its cache at once, the paired ones too

        if (zeroconf := self.peripherals.instance(ZEROCONF)) is None:
            raise RuntimeError("zeroconf isn't bound")
        self._zeroconf_cancel = zeroconf.register(self, services={"_esphomelib._tcp.local."})
        self._listen_for_improv()

    async def stop(self):
        logger.info("Stopping ESPHome integration")
        self._run = None
        if self._zeroconf_cancel:
            self._zeroconf_cancel()
            self._zeroconf_cancel = None
        if self._ble_cancel:
            self._ble_cancel()
            self._ble_cancel = None

        tasks = list(self._tasks)  # the setups over Bluetooth too
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for connection in list(self._connections.values()):
            await connection.stop()
        self._connections.clear()
        for paired in self._just_paired.values():
            await paired.connection.stop()
        self._just_paired.clear()
        for device_id in list(self._proxies):
            await self._on_client(device_id, None)
        self._states.clear()
        self._paired.clear()
        # heard anew after a start, which reports them again; a node that left meanwhile says no goodbye
        self._discoveries.clear()
        self._discovery_data.clear()
        self._discovery_names.clear()
        self._probed.clear()
        self._improv_nodes.clear()
        self._ble_names.clear()

    async def needed_peripheral_did_change(self, change: PeripheralChange) -> bool:
        """The router is followed in place, and a border router only carries the Thread devices to the hub: neither
        restarts it. Another DNS-SD does."""
        if change.family == "ble":
            await self._let_go_of_router()
            self._listen_for_improv()
        return change.family in ("ble", "thread")

    # Hub -> device

    async def pair_device(
        self, discovery: Discovery, draft: ESPhomeDeviceState, credentials: ProvidedCredentials | None
    ) -> ESPhomeDeviceState:
        run = self._run
        if discovery.id in self._improv_nodes:
            code = credentials.value if credentials and credentials.type == CredentialsType.code else None
            return await self._pair_over_ble(discovery, draft, code, run)
        return await self._pair_over_api(discovery, draft, credentials, run)

    async def unpair(self, device: ESPhomeDevice | ESPhomeDeviceState):
        """Also the rollback of a pairing at any stage, best effort. A reachable node given a key by this pairing, or
        a saved one, is factory reset, so it pairs again keyless (the key lives only in the device record the Hub
        deletes); a node given the network over BLE keeps it."""
        paired = self._unpark(device.physical_id)
        connection = self._connections.pop(device.physical_id, None)
        given_key = device.physical_id in self._given_keys
        self._given_keys.discard(device.physical_id)
        self._states.pop(device.physical_id, None)
        self._paired.discard(device.physical_id)
        live = connection or (paired.connection if paired else None)
        reached = live is not None and live.ready
        if reached:
            await self._factory_reset(device.physical_id, live)
        elif given_key:  # the failed pairing already dropped its connection
            reached = await self._factory_reset_anew(device)
        for conn in (paired.connection if paired else None, connection):
            if conn is not None:
                await conn.stop()
        if not reached and (given_key or isinstance(device, ESPhomeDevice) and device.integration_data.encryption_key):
            raise DeviceUnreachableError(f"{device.physical_id} is unreachable to factory reset")
        # The Hub removes the device record after unpair; the repository protocol
        # intentionally does not expose delete() to integrations.

    async def identify(self, device: ESPhomeDevice, seconds: int = 5):
        # ESPHome has no identify action, so there is nothing to send to the device
        raise InvalidCommandError(f"{device.name or 'This device'} can't identify itself")

    async def fetch(self, device: ESPhomeDevice) -> ESPhomeDeviceState | None:
        """Take a just paired node in, or connect a paired one whose connection is gone; return it as it reads now,
        None while it is not connected. The connection retries by itself: nothing here waits for it."""
        if (paired := self._unpark(device.physical_id)) is not None:
            await self._take_in(device.physical_id, paired)
        elif device.physical_id not in self._connections and device.integration_data.addresses:
            self._paired.add(device.physical_id)
            self._connect(device)
        elif (connection := self._connections.get(device.physical_id)) is not None and not connection.running:
            await connection.start()
        connection = self._connections.get(device.physical_id)
        if connection is None or not connection.ready:
            return None
        return self._read(device, connection)

    async def send_command(
        self,
        command: DeviceCommand,
        device: ESPhomeDevice,
        parameter: ESPhomeParameter,
    ):
        data = parameter.integration_data
        if mapper.is_local(parameter):  # a setting kept here: stored, and echoed so the Hub stores it too
            await self._keep_setting(
                device.physical_id, data.object_id or "", data.sub_field or "", parameter, command.value
            )
            return

        connection = self._connections.get(device.physical_id)
        if connection is None or not connection.ready:
            await self._update_device(
                device.physical_id, last_error=f"{parameter.name} could not be set: device not connected"
            )
            raise DeviceUnreachableError("Device not connected")

        stored = await self._update_device(device.physical_id)
        settings = stored.integration_data.settings.get(data.object_id or "", {}) if stored is not None else {}
        args = mapper.build_command_args(parameter, command.value, self._states.get(device.physical_id, {}), settings)
        try:
            await connection.send_command(args["key"], data.component_type, args)
        except DeviceUnreachableError:
            await self._update_device(
                device.physical_id, last_error=f"{parameter.name} could not be set: device not connected"
            )
            raise
        await self._update_device(device.physical_id, last_error=None)

    # ZeroconfDiscoveryListener: called by the SDK's discovery service

    async def zeroconf_did_discover_service(self, zeroconf: Zeroconf, info: ZeroconfDiscoveryInfo):
        await self._on_zeroconf_service(info)

    async def zeroconf_did_update_service(self, zeroconf: Zeroconf, info: ZeroconfDiscoveryInfo):
        await self._on_zeroconf_service(info)

    async def zeroconf_did_remove_service(self, zeroconf: Zeroconf, type_: str, name: str):
        device_id = self._discovery_names.pop(name, None)
        if device_id is not None and self._discoveries.pop(device_id, None) is not None:
            self._discovery_data.pop(device_id, None)
            await self.output.controller_did_lose_discovery(self, device_id)

    # BLEDiscoveryListener: unprovisioned nodes advertising Improv

    async def ble_did_discover_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        await self._on_improv_advert(info)

    async def ble_did_update_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        await self._on_improv_advert(info)

    async def ble_did_remove_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        if self._ble_names.get(info.device.address) in self._joining:  # set up: it stops advertising once on Wi-Fi
            return
        await self._lose_improv_node(info.device.address)

    # Private: discovery

    async def _on_zeroconf_service(self, service_info: ZeroconfDiscoveryInfo):
        try:
            node_name = service_info.name.removesuffix(f".{service_info.type_}")
            properties = service_info.decoded_properties
            mac = properties.get("mac")
            device_id = self._node_uuid(mac, node_name)
            addresses = self._announced_addresses(service_info, node_name)
            if device_id in self._paired:
                await self._update_device(device_id, product=product_identity(properties))
                await self._refresh_addresses(device_id, addresses)
                self._refuse_setup(node_name, device_id, properties.get("friendly_name") or node_name)
                return
            port = service_info.port or 6053
            # a key is configured: the user's, unless it is one a saved device holds.
            # Even then the user may enter one: the node may have been reflashed with a key of its own since.
            kept_key = await self._kept_key(device_id) if "api_encryption" in properties else None
            if "api_encryption" not in properties:
                credentials_options = [CredentialsType.none]
            elif kept_key is None:
                credentials_options = [CredentialsType.secret]
            else:
                credentials_options = [CredentialsType.none, CredentialsType.secret]

            discovery = Discovery(
                id=device_id,
                integration=self.key,
                transport="tcp",
                device_manufacturer="esphome",
                device_name=properties.get("friendly_name") or node_name,
                device_category=None,  # a node may host anything
                device_icon=None,
                expected_credentials_options=credentials_options,
                product=product_identity(properties),
            )
            keyless = "api_encryption_supported" in properties
            zero_psk = properties.get("api_provisioning") == "zero-psk"
            self._discovery_data[device_id] = _DiscoveryData(addresses, port, mac, keyless, zero_psk)
            config_hash = properties.get("config_hash")
            probed = self._probed.get(device_id)
            if probed is not None:
                discovery = discovery.model_copy(update=probed[1])
            opens = "api_encryption" not in properties or kept_key is not None  # else only the user's key does
            if opens and (probed is None or probed[0] != config_hash) and device_id not in self._probing:
                self._probing.add(device_id)
                psk = kept_key or (ZERO_NOISE_PSK if keyless and zero_psk else None)
                self._spawn(self._probe(device_id, config_hash, psk))
            self._discovery_names[service_info.name] = device_id
            for ble_name, joined in self._joining.items():
                if improv.is_node(ble_name, node_name) and not joined.done():
                    joined.set_result(discovery)
            known = self._discoveries.get(device_id)
            if known == discovery:
                return
            self._discoveries[device_id] = discovery
            if known is None:
                await self.output.controller_did_receive_discovery(self, discovery)
            else:
                await self.output.controller_did_update_discovery(self, discovery)
            logger.debug(f"Discovered ESPHome node {node_name} at {addresses}:{port}")
        except Exception:
            logger.exception("Error handling zeroconf discovery")

    @property
    def _router(self) -> BLERouter | None:
        return self.peripherals.instance(BLE_ROUTER)

    async def _let_go_of_router(self):
        """Stop listening to the router, and lose the nodes it heard: the next one tells what it hears."""
        if self._ble_cancel:
            self._ble_cancel()
            self._ble_cancel = None
        lost = [device_id for device_id in self._improv_nodes if self._discoveries.pop(device_id, None) is not None]
        self._improv_nodes.clear()
        self._ble_names.clear()
        for device_id in lost:
            await self.output.controller_did_lose_discovery(self, device_id)

    def _listen_for_improv(self):
        """Hear unprovisioned nodes through the router bound now, if there is one."""
        router = self._router
        self._ble_cancel = (
            router.register(self, {UUID(improv.SERVICE_UUID), UUID(thread_provisioning.SERVICE_UUID)})
            if router
            else None
        )

    async def _lose_improv_node(self, address: str):
        name = self._ble_names.pop(address, None)
        device_id = self.device_uuid(f"improv:{name}", strip="") if name else None
        if device_id is not None and self._discoveries.pop(device_id, None) is not None:
            self._improv_nodes.pop(device_id, None)
            await self.output.controller_did_lose_discovery(self, device_id)

    async def _on_improv_advert(self, info: BLEDiscoveryInfo):
        """Offer a node waiting for Wi-Fi or Thread. Neither service carries an identity but the node name, so the
        discovery is keyed by it (the BLE address may be random, and differs from the MAC the node is known by once on
        the network)."""
        try:
            name = info.advertisement.local_name or self._ble_names.get(info.device.address)
            thread = thread_provisioning.waits_for_thread(info.advertisement)
            if name is None or not (thread or improv.waits_for_wifi(info.advertisement)):
                return
            self._ble_names[info.device.address] = name
            device_id = self.device_uuid(f"improv:{name}", strip="")
            self._improv_nodes[device_id] = _ImprovNode(name, info.device.address, thread)
            if device_id in self._discoveries:  # adverts repeat all the time: keep the discovery (and its last error)
                return
            discovery = Discovery(
                id=device_id,
                integration=self.key,
                transport="ble",
                device_manufacturer="esphome",
                device_name=name,
                device_category=None,
                device_icon=None,
                # the Hub gives it its own network; a setup code, if it has one, proves the Hub is the one meant to (a
                # Thread node's advert can't say whether it has one)
                expected_credentials_options=[CredentialsType.code, CredentialsType.none]
                if thread or improv.has_setup_code(info.advertisement)
                else [CredentialsType.none],
            )
            self._discoveries[device_id] = discovery
            await self.output.controller_did_receive_discovery(self, discovery)
            logger.debug(f"Discovered unprovisioned ESPHome node {name} over BLE")
        except Exception:
            logger.exception("Error handling BLE discovery")

    def _node_uuid(self, mac: str | None, node_name: str) -> UUID:
        """A node is known by its MAC (raw bytes); one that announces none, by its name (dashes are significant)."""
        if mac:
            try:
                return self.device_uuid(bytes.fromhex(mac.replace(":", "")))
            except ValueError:
                return self.device_uuid(mac)
        return self.device_uuid(node_name, strip="")

    @staticmethod
    def _announced_addresses(info: ZeroconfDiscoveryInfo, node_name: str) -> list[str]:
        """Hostname first (it follows the device through DHCP changes), then the announced IPs."""
        hostname = info.server.rstrip(".") if info.server else None
        addresses = [hostname, *(info.parsed_addresses or [])] if hostname else list(info.parsed_addresses or [])
        return list(dict.fromkeys(addresses)) or [f"{node_name}.local"]

    async def _refresh_addresses(self, device_id: UUID, announced: list[str]):
        """A paired device announced itself again: learn its new addresses, forget the ones it left."""
        device = await self._update_device(device_id)
        if device is None:
            return
        known = device.integration_data.addresses
        refreshed = [a for a in announced if a not in known] + [a for a in known if a in announced]
        if refreshed == known:
            return
        logger.info(f"Addresses of {device_id} changed: {known} -> {refreshed}")
        await self._save_integration_data(device_id, addresses=refreshed)
        if connection := self._connections.get(device_id):
            connection.addresses = refreshed

    def _refuse_setup(self, node_name: str, device_id: UUID, device_name: str):
        """A node set up over BLE announced itself as a paired one (its Wi-Fi was reset): it is back, and its device
        reconnects. Its setup ends with that id, which `_pair_over_ble` refuses rather than replace that device."""
        returned = Discovery(
            id=device_id,
            integration=self.key,
            transport="tcp",
            device_manufacturer="esphome",
            device_name=device_name,
            device_category=None,
            device_icon=None,
            expected_credentials_options=[CredentialsType.none],
        )
        for ble_name, joined in self._joining.items():
            if improv.is_node(ble_name, node_name) and not joined.done():
                joined.set_result(returned)

    # Private: connections and state

    async def _load_paired_devices(self):
        async with self.platform.device_repository(self) as repo:
            devices = await repo.get_all(ESPhomeDevice)
        for device in devices:
            if device.integration_data.addresses:  # else the Hub created it, but its pairing never completed
                self._paired.add(device.physical_id)
                self._connect(device)

    def _connect(self, device: ESPhomeDevice):
        data = device.integration_data
        connection = self._make_connection(device.physical_id, data.addresses, data.port, data.encryption_key)
        self._connections[device.physical_id] = connection
        self._spawn(connection.start())

    def _make_connection(
        self, device_id: UUID, addresses: list[str], port: int, encryption_key: str | None
    ) -> ESPhomeDeviceConnection:
        return ESPhomeDeviceConnection(
            device_id=device_id,
            addresses=addresses,
            port=port,
            encryption_key=encryption_key,
            on_state=self._on_state,
            on_availability=self._on_availability,
            on_addresses=self._on_addresses,
            on_client=self._on_client if self.settings.is_bluetooth_proxy_enabled else None,
        )

    def _spawn[T](self, coroutine: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Run in the background, keeping a reference so the task is neither collected nor left behind on stop()."""
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _on_availability(self, device_id: UUID, available: bool, reason: str | None):
        if device_id not in self._connections:  # still pairing, or already unpaired
            return
        await self._update_device(device_id, available=available, last_error=None if available else reason)
        if available:
            await self.output.controller_did_connect_device(self, physical_id=device_id)
        else:
            await self.output.controller_did_lose_device(self, physical_id=device_id)

    async def _on_client(self, device_id: UUID, client: APIClient | None):
        """A paired node connected: lend its Bluetooth radio, if it has one to lend, as a ``ble/esphome-proxy`` the
        router takes; a node being paired serves no one until it is. A node gone: take the radio back."""
        if client is None:
            if self._proxies.pop(device_id, None):
                await self.output.controller_did_change_provided(self)
        elif device_id in self._connections and (source := await ble_source_of(client)):
            self._proxies[device_id] = BLEProxy(source, name=source.mac)
            await self.output.controller_did_change_provided(self)

    async def _on_addresses(self, device_id: UUID, addresses: list[str]):
        if device_id in self._connections:  # not while pairing: the device is saved with the final order
            await self._save_integration_data(device_id, addresses=addresses)

    async def _update_device(self, device_id: UUID, **changes: Any) -> ESPhomeDevice | None:
        async with self.platform.device_repository(self) as repo:
            device = await repo.get(physical_id=device_id, as_=ESPhomeDevice)
            if device is None:
                return None
            if any(getattr(device, field) != value for field, value in changes.items()):
                device = device.model_copy(update=changes)
                await repo.save(device)
            return device

    async def _save_integration_data(self, device_id: UUID, **changes: Any):
        async with self.platform.device_repository(self) as repo:
            device = await repo.get(physical_id=device_id, as_=ESPhomeDevice)
            if device is not None:
                data = device.integration_data.model_copy(update=changes)
                await repo.save(device.model_copy(update={"integration_data": data}))

    async def _on_state(self, device_id: UUID, entity: EntityInfo, state: EntityState):
        self._states.setdefault(device_id, {})[state.key] = state  # kept while pairing: the snapshot then reports them
        if device_id not in self._connections:  # still pairing, or already unpaired: the Hub does not know the device
            return
        try:
            events = self._events(device_id, entity, state)
            if events:
                await self.output.controller_did_receive_events(self, events)
        except Exception:
            logger.exception(f"Error handling state for {entity.name}")

    def _events(self, device_id: UUID, entity: EntityInfo, state: EntityState) -> list[DeviceParameterChange]:
        component = self._component_of(entity)
        if component is None:
            return []
        exposed = {spec.sub_field: spec for spec in mapper.parameter_specs(entity, component)}
        events = []
        for sub_field, value in mapper.state_values(entity, state).items():
            spec = exposed.get(sub_field)
            if spec is None:
                continue
            if spec.fields:  # a struct value: keyed by the sub-parameter ids, as the SDK specifies
                value = {
                    str(self._parameter_id(device_id, entity, f"{sub_field}.{name}")): v for name, v in value.items()
                }
            parameter_id = self._parameter_id(device_id, entity, sub_field)
            events.append(DeviceParameterChange(physical_id=device_id, parameter_id=parameter_id, value=value))
        return events

    @staticmethod
    def _visibility(entity: EntityInfo, spec: ParameterSpec) -> ParameterVisibility:
        """The entity's own visibility, unless the spec asks for a less prominent one (and the entity allows it)."""
        visibility = mapper.visibility_of(entity)
        if spec.visibility == ParameterVisibility.system:  # infrastructure is hidden whatever the entity says
            return spec.visibility
        return spec.visibility if visibility == ParameterVisibility.user and spec.visibility else visibility

    def _parameter_id(self, device_id: UUID, entity: EntityInfo, sub_field: str) -> UUID:
        return self.parameter_uuid(device_id, f"{entity.object_id}_{sub_field}")

    def _read(self, device: ESPhomeDevice, connection: ESPhomeDeviceConnection) -> ESPhomeDeviceState:
        """The node as it is now: every parameter with the last known value, the kept settings included."""
        device_id = device.physical_id
        entities = connection.get_entities()
        events = [
            event
            for key, state in self._states.get(device_id, {}).items()
            if key in entities and not isinstance(state, EventState)  # a past press is not a current value
            for event in self._events(device_id, entities[key], state)
        ]
        for entity in entities.values():
            for field, value in device.integration_data.settings.get(entity.object_id, {}).items():
                if value is None:  # a cleared setting
                    continue
                parameter_id = self._parameter_id(device_id, entity, field)
                events.append(DeviceParameterChange(physical_id=device_id, parameter_id=parameter_id, value=value))
        values = {event.parameter_id: event.value for event in events}
        hint = hints.entity_of(entities.values())
        found = hints.parse(self._states.get(device_id, {}).get(hint.key) if hint else None)
        parameters = self._parameters(device_id, entities, found)
        main = self._main_of(parameters, found.main)
        main_parameter = device.main_parameter if any(p.id == device.main_parameter for p in parameters) else None
        return ESPhomeDeviceState.model_validate(
            device.model_dump()
            | {
                "parameters": [
                    ParameterState[ESPhomeParameterIntegrationData].model_validate(
                        p.model_dump() | {"value": values.get(p.id)}
                    )
                    for p in parameters
                ],
                "main_parameter": main_parameter or (main.id if main else None),
                "available": True,
                "last_error": None,
            }
        )

    @staticmethod
    def _component_of(entity: EntityInfo) -> str | None:
        return None if hints.is_hints(entity) else mapper.component_type_of(entity)

    def _parameters(
        self, device_id: UUID, entities: dict[int, EntityInfo], found: hints.Hints
    ) -> list[ESPhomeParameter]:
        parameters = []
        for entity in entities.values():
            if (component := self._component_of(entity)) is None:
                continue
            for spec in mapper.parameter_specs(entity, component):
                parameter = self._build_parameter(device_id, entity, component, spec)
                parameter.description = found.descriptions.get(entity.object_id)
                parameters.append(parameter)
        return parameters

    @staticmethod
    def _main_of(parameters: list[ESPhomeParameter], main: str | None) -> ESPhomeParameter | None:
        """The first one-tap control of the sketch's main entity, else the first one-tap control."""
        controls = [p for p in parameters if p.can_be_main_parameter and p.role == "control"]
        return next((p for p in controls if p.integration_data.object_id == main), None) or next(iter(controls), None)

    async def _suggestions(self, device_id: UUID, connection: ESPhomeDeviceConnection) -> hints.Suggestions:
        """What a connected node says about itself for the pairing form. The main parameter only when the sketch names
        one: else the first fetch picks it."""
        entities = connection.get_entities()
        hint = hints.entity_of(entities.values())
        found = hints.parse(await connection.state_of(hint.key, HINTS_TIMEOUT) if hint else None)
        main = self._main_of(self._parameters(device_id, entities, found), found.main)
        icon = next(
            (e.icon for e in entities.values() if main and e.object_id == main.integration_data.object_id and e.icon),
            None,
        )
        main_parameter = main.id if main and found.main else None
        return hints.Suggestions(icon, found.category, main_parameter, found.rooms)

    async def _probe(self, device_id: UUID, config_hash: str | None, psk: str | None):
        """Read what an unpaired node says about itself, which needs no key of the user's, onto its discovery: the
        pairing form starts from it. Once per build of its sketch (its config hash); a node that doesn't answer keeps
        its discovery as it is."""
        data = self._discovery_data.get(device_id)
        if data is None:
            self._probing.discard(device_id)
            return
        connection = ESPhomeDeviceConnection(device_id, data.addresses, data.port, psk, on_state=_ignore_state)
        try:
            await connection.start()
            await connection.wait_ready(PROBE_TIMEOUT)
            said = await self._suggestions(device_id, connection)
            rooms = hints.rooms_of(await connection.read_device_info(), said.rooms)
        except Exception as exc:
            logger.debug(f"Could not read what {device_id} says about itself: {exc!r}")
            return
        finally:
            self._probing.discard(device_id)
            await connection.stop()
        fields = {"device_icon": said.icon, "device_category": said.category, "suggested_rooms": rooms}
        self._probed[device_id] = (config_hash, fields)
        if (known := self._discoveries.get(device_id)) is not None and (
            updated := known.model_copy(update=fields)
        ) != known:
            self._discoveries[device_id] = updated
            await self.output.controller_did_update_discovery(self, updated)

    def _build_parameter(
        self, device_id: UUID, entity: EntityInfo, component: str, spec: ParameterSpec, parent: str | None = None
    ) -> ESPhomeParameter:
        path = (
            f"{parent}.{spec.sub_field}" if parent else spec.sub_field
        )  # a sub-parameter's id is scoped to its parent
        label = spec.sub_field.replace("_", " ")
        name = label.capitalize() if parent else entity.name if spec.sub_field == "state" else f"{entity.name} {label}"
        return ESPhomeParameter(
            id=self._parameter_id(device_id, entity, path),
            name=name,
            data_type=spec.data_type,
            role=spec.role,
            unit=spec.unit,
            min_value=spec.min_value,
            max_value=spec.max_value,
            min_step=spec.min_step,
            valid_values=spec.valid_values,
            visibility=self._visibility(entity, spec),
            fields=[self._build_parameter(device_id, entity, component, child, path) for child in spec.fields] or None,
            integration_data=ESPhomeParameterIntegrationData(
                entity_name=entity.name,
                object_id=entity.object_id,
                component_type=component,
                parameter_type=mapper.PARAMETER_TYPE.get(component, mapper.ESPhomeParameterType.STATE),
                service_key=entity.key,
                sub_field=spec.sub_field,
                scale=spec.scale,
            ),
        )

    async def _keep_setting(self, device_id: UUID, object_id: str, field: str, parameter: ESPhomeParameter, value: Any):
        kept = mapper.local_value(parameter, value)
        async with self.platform.device_repository(self) as repo:
            device = await repo.get(physical_id=device_id, as_=ESPhomeDevice)
            if device is None:
                raise DeviceNotFoundError(f"Unknown device {device_id}")
            settings = {**device.integration_data.settings}
            settings[object_id] = {**settings.get(object_id, {}), field: kept}
            data = device.integration_data.model_copy(update={"settings": settings})
            await repo.save(device.model_copy(update={"integration_data": data}))
        event = DeviceParameterChange(physical_id=device_id, parameter_id=parameter.id, value=kept)
        await self.output.controller_did_receive_events(self, [event])

    # Private: pairing

    async def _pair_over_ble(
        self, discovery: Discovery, draft: ESPhomeDeviceState, code: str | None, run: object | None
    ) -> ESPhomeDeviceState:
        """Give the node the Hub's Wi-Fi or Thread network, wait for it on the network, then pair it like any other
        node. The device takes the node's own identity (from its MAC), which is what it is found by from then on."""
        logger.info(f"Setting up ESPHome device {discovery.device_name} over BLE")
        node = self._improv_nodes[discovery.id]
        try:
            network = self._thread_dataset() if node.thread else self._wifi_credentials()
            if (router := self._router) is None:
                raise LookupError("The Hub has no Bluetooth to set the device up with")
            setup = self._spawn(self._join_network(router, node, network, code, discovery.id))  # stop() ends it at once
            try:
                on_network = await setup
            except asyncio.CancelledError:
                self._refuse_if_stopped(run)  # stop() ended it
                raise  # the Hub's request went away
            self._refuse_if_stopped(run)
            if on_network.id in self._paired:
                await self.check_device_id(on_network.id, draft)  # another record: refused as taken
                raise ValueError("The device is already paired: it is back on the network")
            draft = await self._pair_over_api(on_network, draft, None, run)
        except MissingCredentialsError:
            raise  # the Hub returns it to the app's pairing request
        except Exception as exc:
            logger.exception(f"Setting up {discovery.device_name} over BLE failed")
            reason = (
                str(exc)
                if isinstance(exc, ValueError | LookupError | TimeoutError | improv.SetupError | DeviceIdTakenError)
                else None
            )
            await self._report_error(discovery.id, reason or describe_error(exc.__cause__ or exc))
            router = self._router
            if router is None or node.address not in {info.device.address for info in router.devices()}:
                await self._lose_improv_node(node.address)  # its removal came while it was set up: none comes again
            raise
        self._discoveries.pop(discovery.id, None)
        self._improv_nodes.pop(discovery.id, None)
        # the Hub paired the node through its BLE discovery: the one it announced over mDNS is gone too
        await self.output.controller_did_lose_discovery(self, on_network.id)
        return draft

    async def _join_network(
        self,
        router: BLERouter,
        node: _ImprovNode,
        network: WifiCredentials | bytes,
        code: str | None,
        discovery_id: UUID,
    ) -> Discovery:
        """Give the node the Hub's Wi-Fi over Improv, or its Thread dataset, then wait for it on the network: its mDNS
        discovery."""
        joined = self._joining[node.name] = asyncio.get_running_loop().create_future()
        on_authorization_required = functools.partial(self._report_error, discovery_id, improv.PRESS_BUTTON)
        name = "the Hub's Thread network" if isinstance(network, bytes) else network.ssid
        try:
            if isinstance(network, bytes):
                provision = functools.partial(
                    thread_provisioning.provision, router, node.address, network, on_authorization_required
                )
            else:
                provision = functools.partial(
                    improv.provision, router, node.address, network.ssid, network.password, on_authorization_required
                )
            service = thread_provisioning.RPC_SERVICE if node.thread else improv.RPC_SERVICE
            await self._provision_securely(provision, code, service)
            async with asyncio.timeout(NODE_APPEAR_TIMEOUT):
                return await joined
        except TimeoutError:
            raise TimeoutError(f"The device joined {name} but did not show up on the network") from None
        finally:
            self._joining.pop(node.name, None)

    async def _provision_securely(
        self, provision: Callable[[SecureChannel], Awaitable[None]], code: str | None, service: RpcService
    ):
        """Credentials cross only an encrypted link; an unencrypted one only if the user allowed it, for firmware or
        radios that can't pair. With a setup code they cross sealed by it on top; a failed handshake fails closed."""

        def secured(link: SecureChannel) -> SecureChannel:
            return SetupCode(code, service, link) if code else link

        try:
            await provision(secured(LESecureConnections()))
        except improv.EncryptionError:
            if not self.settings.is_unencrypted_provisioning_allowed:
                raise
            logger.warning("No encrypted Bluetooth link to the device: sending its credentials unencrypted, as allowed")
            await provision(secured(Unsecured()))

    def _wifi_credentials(self) -> WifiCredentials:
        if (wifi := self.platform.wifi) is None:
            raise MissingCredentialsError(MissingCredentialsError.WIFI)
        return wifi

    def _thread_dataset(self) -> bytes:
        """The Hub's active operational dataset; it holds the network key, so it is never logged."""
        if not (dataset := self.platform.thread_dataset):
            raise MissingCredentialsError(MissingCredentialsError.THREAD)
        return bytes.fromhex(dataset)

    async def _report_error(self, discovery_id: UUID, reason: str):
        """Show the user why pairing a discovery failed (or what it waits for), while it is still offered."""
        if (known := self._discoveries.get(discovery_id)) is not None:
            failed = known.model_copy(update={"last_error": reason})
            self._discoveries[discovery_id] = failed
            await self.output.controller_did_update_discovery(self, failed)

    async def _pair_over_api(
        self,
        discovery: Discovery,
        draft: ESPhomeDeviceState,
        credentials: ProvidedCredentials | None,
        run: object | None,
    ) -> ESPhomeDeviceState:
        logger.info(f"Pairing ESPHome device: {discovery.id}")
        known = self._discoveries.get(discovery.id, discovery)
        conn: ESPhomeDeviceConnection | None = None
        try:
            integration_data = self._discovery_data.get(discovery.id)
            if integration_data is None:
                raise ValueError("Unknown device: it is no longer discovered")
            credentials_type = credentials.type if credentials else CredentialsType.none
            if credentials_type not in known.expected_credentials_options:
                raise ValueError(f"Unsupported credentials for this device: {credentials_type}")
            encryption_key = credentials.value if credentials and credentials_type == CredentialsType.secret else None
            if credentials_type == CredentialsType.secret and not encryption_key:
                raise ValueError("The encryption key is required for this device")
            # a picked record of another node holds nothing that fits this one
            kept = draft.integration_data if draft.physical_id == discovery.id else ESPhomeDeviceIntegrationData()
            draft.physical_id = discovery.id  # the discovery id is this node's device_uuid, made in _node_uuid
            await self.check_device_id(draft.physical_id, draft)

            encryption_key = encryption_key or kept.encryption_key
            draft.integration_data = ESPhomeDeviceIntegrationData(
                device_name=discovery.device_name,
                unique_id=integration_data.mac,
                mac_address=integration_data.mac,
                addresses=integration_data.addresses,
                port=integration_data.port,
                encryption_key=encryption_key,
                settings=kept.settings,
            )

            conn = self._make_connection(
                discovery.id, integration_data.addresses, integration_data.port, encryption_key
            )
            if integration_data.keyless:
                await self._provision_key(conn, integration_data, draft)
            elif encryption_key is None:
                logger.warning(
                    f"{discovery.device_name} accepts unencrypted API connections only: "
                    "add `api: encryption:` to its YAML"
                )
            await conn.start()
            await conn.wait_ready()
            # what the user left empty, as the node says (a node read before pairing filled the form with it already)
            said = await self._suggestions(draft.physical_id, conn)
            draft.icon = draft.icon or said.icon
            draft.category = draft.category or said.category
            draft.main_parameter = draft.main_parameter or said.main_parameter

            draft.available = True
            draft.last_error = None
            draft.integration_data.addresses = conn.addresses
            draft.product = known.product

            self._refuse_if_stopped(run)
            previous = self._unpark(discovery.id)  # an earlier attempt the Hub never saved
            if previous is not None:
                await previous.connection.stop()
            paired = _Paired(conn)
            paired.expiry = self._spawn(self._let_go_unless_saved(discovery.id, paired))
            self._just_paired[discovery.id] = paired
            return draft

        except asyncio.CancelledError:  # no one waits for the outcome: let go of the node
            await self._let_go_of_pairing(discovery.id, conn)
            raise
        except Exception as exc:
            await self._let_go_of_pairing(discovery.id, conn)
            logger.exception(f"Pairing {discovery.id} failed")
            if self._is_current(run):  # a stopped controller offers nothing
                reason = (
                    str(exc)
                    if isinstance(exc, ValueError | LookupError | DeviceIdTakenError)
                    else describe_error(exc.__cause__ or exc)
                )
                failed = known.model_copy(update={"last_error": reason})
                self._discoveries[discovery.id] = failed
                await self.output.controller_did_update_discovery(self, failed)
            raise

    def _unpark(self, device_id: UUID) -> _Paired | None:
        paired = self._just_paired.pop(device_id, None)
        if paired is not None and paired.expiry is not None:
            paired.expiry.cancel()
        return paired

    async def _let_go_unless_saved(self, device_id: UUID, paired: _Paired):
        """The Hub may refuse the id after pairing and never call unpair (the id may be another working device's):
        a node no fetch took in is let go of."""
        await asyncio.sleep(UNSAVED_PAIRING_TIMEOUT)
        if self._just_paired.get(device_id) is paired:
            del self._just_paired[device_id]
            self._states.pop(device_id, None)
            if device_id in self._given_keys:  # nothing keeps the key it requires now
                self._given_keys.discard(device_id)
                await self._factory_reset(device_id, paired.connection)
            await paired.connection.stop()

    async def _take_in(self, device_id: UUID, paired: _Paired):
        """The Hub saved a just paired node: its connection reports from now on."""
        self._connections[device_id] = paired.connection
        self._paired.add(device_id)
        self._discoveries.pop(device_id, None)
        self._discovery_data.pop(device_id, None)
        self._given_keys.discard(device_id)
        await paired.connection.report_client()  # paired: its radio may serve the hub now

    async def _let_go_of_pairing(self, device_id: UUID, conn: ESPhomeDeviceConnection | None):
        """Undo a pairing that didn't finish: its node connection goes, also once taken in, so it can be tried again."""
        if conn is not None:
            await conn.stop()
            if self._connections.get(device_id) is conn:
                del self._connections[device_id]
                self._paired.discard(device_id)
        self._states.pop(device_id, None)

    def _refuse_if_stopped(self, run: object | None):
        """A pairing that finishes after stop() takes nothing, also once ESPHome runs again (that run may have other
        settings): the next start() connects what is paired anew. Adopting it into the new run may come later."""
        if not self._is_current(run):
            raise ConnectionError("ESPHome stopped while pairing")

    def _is_current(self, run: object | None) -> bool:
        return run is not None and run is self._run

    # Private: encryption keys

    async def _kept_key(self, device_id: UUID) -> str | None:
        device = await self._update_device(device_id)
        return device.integration_data.encryption_key if device is not None else None

    async def _provision_key(self, conn: ESPhomeDeviceConnection, data: _DiscoveryData, draft: ESPhomeDeviceState):
        """Give a keyless node a key of our own (or the one its saved record holds). It is kept in the draft
        before it is set: from then on the node accepts nothing else, so a pairing that fails is rolled back by a
        factory reset (see `unpair`)."""
        key = draft.integration_data.encryption_key or base64.b64encode(secrets.token_bytes(32)).decode()
        draft.integration_data.encryption_key = key
        self._given_keys.add(draft.physical_id)
        try:
            await conn.provision_key(key, ZERO_NOISE_PSK if data.zero_psk else None)
        except KeyRefusedError:  # it stays keyless: nothing to undo
            self._given_keys.discard(draft.physical_id)
            raise
        data.keyless = False  # whatever mDNS still announces, the node requires the key now

    async def _factory_reset_anew(self, device: ESPhomeDevice | ESPhomeDeviceState) -> bool:
        """Reach the node with the key of a draft whose pairing dropped its connection, to factory reset it; whether
        it was reached."""
        data = device.integration_data
        conn = self._make_connection(device.physical_id, data.addresses, data.port, data.encryption_key)
        try:
            await conn.start()
            await conn.wait_ready(FACTORY_RESET_TIMEOUT)
            await self._factory_reset(device.physical_id, conn)
            return True
        except Exception as exc:
            logger.debug(f"Could not reach {device.physical_id} to factory reset it: {exc}")
            return False
        finally:
            await conn.stop()

    async def _factory_reset(self, device_id: UUID, connection: ESPhomeDeviceConnection):
        """Press the node's Factory Reset button: it forgets Wi-Fi/Thread and the API key and pairs from scratch.
        Best effort: an offline node, a node without the button or a failed press never blocks unpairing."""
        button = next(
            (
                entity
                for entity in connection.get_entities().values()
                if isinstance(entity, ButtonInfo) and entity.object_id == "factory_reset"
            ),
            None,
        )
        if button is None or not connection.ready:
            logger.debug(f"Not resetting {device_id}: offline or no Factory Reset button")
            return
        try:
            await asyncio.wait_for(
                connection.send_command(button.key, "button", {"key": button.key}), FACTORY_RESET_TIMEOUT
            )
            await asyncio.sleep(FACTORY_RESET_GRACE)
        except Exception as exc:
            logger.debug(f"Factory reset of {device_id} failed: {exc}")
