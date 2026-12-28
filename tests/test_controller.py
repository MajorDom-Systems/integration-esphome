"""Controller behavior with the device connection mocked: pairing, commands, unpairing, error paths.

Entities are real `aioesphomeapi` descriptions (what a device actually reports), not hand-made mocks.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from aioesphomeapi import APIConnectionError, CameraInfo, LightInfo, SwitchInfo
from aioesphomeapi import SwitchState as _SwitchState
from majordom_integration_sdk import (
    DeviceIdTakenError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    Endpoint,
    InvalidCommandError,
    PeripheralChange,
    Peripherals,
    Platform,
)
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import Discovery
from majordom_integration_sdk.schemas.parameter import ParameterDataType, ParameterRole
from majordom_integration_sdk.testing import RecordingControllerOutput

import majordom_esphome
from majordom_esphome.connection import ESPhomeDeviceConnection
from majordom_esphome.controller import ESPhomeController
from majordom_esphome.models import ESPhomeDevice, ESPhomeDeviceIntegrationData
from tests.helpers import ROOM, assert_not_paired, draft_of, hub_pairs, param, user_picks
from tests.virtual.mdns import Advert, FakeMDNS, settle

SwitchState: Any = _SwitchState  # the library's cython states are not typed for their keyword arguments
SWITCH_KEY = 7  # deliberately different from every other number in the tests


@pytest.fixture
async def mock_discovery(controller: ESPhomeController, mdns: FakeMDNS) -> Discovery:
    await mdns.announce(Advert())
    (found,) = controller.discoveries.values()
    user_picks(found)
    return found


@pytest.fixture
async def mock_paired(controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any, make_entity: Any):
    _, connection = mock_connection
    connection.get_entities.return_value = {
        SWITCH_KEY: make_entity(SwitchInfo, SWITCH_KEY, "Relay"),
        11: make_entity(LightInfo, 11, "Lamp", supported_color_modes=[3]),
    }
    await hub_pairs(controller, mock_discovery, credentials=None)
    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_discovery.id, as_=ESPhomeDevice)
    assert stored is not None
    return stored


async def test_pairing_stores_a_parameter_per_entity_capability(
    mock_paired: ESPhomeDevice, mock_connection: Any, output: RecordingControllerOutput, controller: ESPhomeController
):
    _, connection = mock_connection

    relay = param(mock_paired, "Relay")
    assert (relay.data_type, relay.role) == (ParameterDataType.bool, ParameterRole.control)
    assert param(mock_paired, "Lamp", "state").data_type == ParameterDataType.bool
    assert param(mock_paired, "Lamp", "brightness").data_type == ParameterDataType.decimal
    assert mock_paired.physical_id in output.connected_devices
    assert mock_paired.id not in controller.discoveries
    connection.start.assert_awaited_once()
    connection.wait_ready.assert_awaited_once()


async def test_pairing_skips_entities_it_cannot_map(
    controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any, make_entity: Any
):
    _, connection = mock_connection
    connection.get_entities.return_value = {
        1: make_entity(CameraInfo, 1, "Cam"),
        2: make_entity(SwitchInfo, 2, "Relay"),
    }

    await hub_pairs(controller, mock_discovery, credentials=None)

    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_discovery.id, as_=ESPhomeDevice)
    assert stored is not None
    assert {p.integration_data.entity_name for p in stored.parameters} == {"Relay"}


async def test_failed_pairing_is_cleaned_up_and_reported(
    controller: ESPhomeController,
    mock_discovery: Discovery,
    mock_connection: Any,
    output: RecordingControllerOutput,
):
    _, connection = mock_connection
    connection.wait_ready.side_effect = TimeoutError("no answer")

    with pytest.raises(TimeoutError):
        await hub_pairs(controller, mock_discovery, credentials=None)

    connection.stop.assert_awaited_once()
    assert mock_discovery.id in controller.discoveries
    await assert_not_paired(controller.platform, mock_discovery.id)
    assert output.updated_discoveries[-1].last_error, "the user must see why pairing failed"
    assert output.connected_devices == []


async def test_command_reaches_the_connection_with_the_entity_key(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection
    relay = param(mock_paired, "Relay")

    await controller.send_command(
        DeviceCommand(device_id=mock_paired.id, parameter_id=relay.id, value=True), mock_paired, relay
    )

    connection.send_command.assert_awaited_once_with(SWITCH_KEY, "switch", {"key": SWITCH_KEY, "state": True})


async def test_command_to_disconnected_device_fails_visibly(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    await controller.unpair(mock_paired)
    relay = param(mock_paired, "Relay")

    with pytest.raises(DeviceUnreachableError):
        await controller.send_command(
            DeviceCommand(device_id=mock_paired.id, parameter_id=relay.id, value=True), mock_paired, relay
        )

    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_paired.physical_id, as_=ESPhomeDevice)
    assert stored is not None
    assert stored.last_error, "a failed command must leave a user-readable last_error on the device"


async def test_a_lost_link_during_a_command_is_unreachable_and_recorded(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection
    connection.send_command.side_effect = DeviceUnreachableError("Device not connected")
    relay = param(mock_paired, "Relay")

    with pytest.raises(DeviceUnreachableError):
        await controller.send_command(
            DeviceCommand(device_id=mock_paired.id, parameter_id=relay.id, value=True), mock_paired, relay
        )

    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_paired.physical_id, as_=ESPhomeDevice)
    assert stored is not None
    assert stored.last_error


async def test_the_connection_wraps_a_library_connection_error_as_unreachable():
    async def ignore_state(*_): ...

    connection = ESPhomeDeviceConnection(UUID(int=1), ["localhost"], 6053, None, ignore_state)
    client = Mock()
    client.switch_command.side_effect = APIConnectionError("socket closed")
    connection._client = client
    connection._ready.set()

    with pytest.raises(DeviceUnreachableError) as raised:
        await connection.send_command(1, "switch", {"key": 1, "state": True})

    assert isinstance(raised.value.__cause__, APIConnectionError)


async def test_a_setting_of_an_unknown_device_is_not_found(controller: ESPhomeController, mock_paired: ESPhomeDevice):
    lamp = param(mock_paired, "Lamp", "state")

    with pytest.raises(DeviceNotFoundError):
        await controller._keep_setting(UUID(int=2), "lamp", "state", lamp, True)


async def test_command_on_read_only_parameter_is_rejected(
    controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any, make_entity: Any
):
    from aioesphomeapi import SensorInfo

    _, connection = mock_connection
    connection.get_entities.return_value = {3: make_entity(SensorInfo, 3, "Temperature")}
    await hub_pairs(controller, mock_discovery, credentials=None)
    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_discovery.id, as_=ESPhomeDevice)
    assert stored is not None
    temperature = param(stored, "Temperature")

    with pytest.raises(InvalidCommandError, match="read-only"):
        await controller.send_command(
            DeviceCommand(device_id=stored.id, parameter_id=temperature.id, value=1.0), stored, temperature
        )

    connection.send_command.assert_not_awaited()


async def test_unpair_closes_the_connection(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection

    await controller.unpair(mock_paired)

    connection.stop.assert_awaited_once()
    assert controller._connections == {}


async def test_identify_keeps_the_connection(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection

    with pytest.raises(InvalidCommandError, match="can't identify itself"):
        await controller.identify(mock_paired)  # ESPHome has no identify action: nothing may break

    connection.stop.assert_not_awaited()
    await controller.fetch(mock_paired)


async def test_pairing_refuses_an_id_another_record_holds_before_connecting(
    controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any
):
    MockConn, _ = mock_connection
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(
            ESPhomeDevice(
                id=UUID(int=9),
                physical_id=mock_discovery.id,
                name="Old relay",
                room_id=ROOM,
                transport="tcp",
                integration=controller.key,
                manufacturer=None,
            )
        )

    with pytest.raises(DeviceIdTakenError) as taken:
        await controller.pair_device(
            mock_discovery, draft_of(mock_discovery).model_copy(update={"physical_id": UUID(int=7)}), None
        )

    assert (taken.value.physical_id, taken.value.device_id, taken.value.name) == (
        mock_discovery.id,
        UUID(int=9),
        "Old relay",
    )
    MockConn.assert_not_called()


async def test_pairing_onto_the_picked_record_keeps_only_what_is_this_nodes(
    controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any
):
    kept = ESPhomeDeviceIntegrationData(encryption_key="its-key", settings={"lamp": {"transition_length": 2.0}})
    same = draft_of(mock_discovery).model_copy(update={"integration_data": kept})
    other = same.model_copy(update={"physical_id": UUID(int=7)})  # a record of another node: its data is stale

    assert (await controller.pair_device(mock_discovery, same, None)).integration_data.settings == kept.settings
    filled = await controller.pair_device(mock_discovery, other, None)

    assert filled.physical_id == mock_discovery.id
    assert filled.id == other.id
    assert (filled.integration_data.settings, filled.integration_data.encryption_key) == ({}, None)


async def test_pairing_leaves_the_parameters_to_fetch(
    controller: ESPhomeController, mock_discovery: Discovery, mock_connection: Any, make_entity: Any
):
    _, connection = mock_connection
    connection.get_entities.return_value = {SWITCH_KEY: make_entity(SwitchInfo, SWITCH_KEY, "Relay")}

    filled = await controller.pair_device(mock_discovery, draft_of(mock_discovery), None)

    assert filled.available
    assert filled.parameters == []  # its entities only tell what the user left empty (icon, category)
    assert filled.icon is None


async def test_fetch_returns_the_read_device_and_saves_nothing(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any, output: RecordingControllerOutput
):
    _, connection = mock_connection
    relay = param(mock_paired, "Relay")
    await controller._on_state(
        mock_paired.physical_id,
        connection.get_entities.return_value[SWITCH_KEY],
        SwitchState(key=SWITCH_KEY, state=True),
    )
    emptied = mock_paired.model_copy(update={"parameters": [], "available": False})
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(emptied)
    output.events.clear()

    read = await controller.fetch(emptied)

    assert read is not None
    assert (read.id, read.physical_id, read.available) == (mock_paired.id, mock_paired.physical_id, True)
    assert {p.id for p in read.parameters} == {p.id for p in mock_paired.parameters}
    assert next(p for p in read.parameters if p.id == relay.id).value is True
    assert read.main_parameter in {p.id for p in read.parameters}
    assert not output.events, "fetch returns what it read: events are for what the device changes by itself"
    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=mock_paired.physical_id, as_=ESPhomeDevice)
    assert stored is not None
    assert (stored.parameters, stored.available) == ([], False)


async def test_fetch_returns_none_while_the_node_does_not_answer(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection
    connection.ready = False

    assert await controller.fetch(mock_paired) is None


async def test_fetch_connects_again_only_once_the_connection_is_gone(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    MockConn, connection = mock_connection
    connection.running = True
    await controller.fetch(mock_paired)
    connection.start.assert_awaited_once()

    connection.running = False
    await controller.fetch(mock_paired)

    assert connection.start.await_count == 2
    MockConn.assert_called_once()  # the same connection: never a second subscription


async def test_unpair_rolls_back_a_draft_that_got_nowhere(controller: ESPhomeController, mock_discovery: Discovery):
    await controller.unpair(draft_of(mock_discovery))

    assert controller._connections == {} and controller._just_paired == {}


async def test_a_paired_node_the_hub_never_saves_is_let_go_of(
    controller: ESPhomeController,
    mock_discovery: Discovery,
    mock_connection: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    _, connection = mock_connection
    monkeypatch.setattr(majordom_esphome.controller, "UNSAVED_PAIRING_TIMEOUT", 0.01)

    await controller.pair_device(mock_discovery, draft_of(mock_discovery), None)
    await asyncio.sleep(0.05)

    assert controller._just_paired == {}
    connection.stop.assert_awaited_once()


async def test_fetch_of_unknown_device_returns_none(controller: ESPhomeController, mock_paired: ESPhomeDevice):
    stranger = mock_paired.model_copy(
        update={"physical_id": UUID(int=1), "integration_data": ESPhomeDeviceIntegrationData()}
    )

    assert await controller.fetch(stranger) is None


def test_it_needs_zeroconf_and_borrows_the_router_never_raw_bluetooth():
    needs = {need.family: need for need in ESPhomeController.needs}
    assert needs["mdns"].dialects == ["zeroconf"] and needs["mdns"].is_required
    assert needs["ble"].accepts(Endpoint("ble", "router")) and not needs["ble"].is_required
    assert not needs["ble"].accepts(Endpoint("ble", "bluez", "hci0"))


def test_the_package_provides_its_controller_alone(platform: Platform):
    (controller,) = majordom_esphome.peripherals(platform)

    assert isinstance(controller, ESPhomeController) and controller.platform is platform
    assert (controller.name, controller.key) == ("ESPHome", "esphome")


async def test_a_border_router_coming_and_going_needs_no_restart(controller: ESPhomeController):
    border_router = Endpoint("thread", "otbr-rest", "http://otbr:8081")

    assert await controller.needed_peripheral_did_change(PeripheralChange("thread", None, border_router))
    assert await controller.needed_peripheral_did_change(PeripheralChange("thread", border_router, None))


async def test_another_zeroconf_restarts_it(controller: ESPhomeController):
    zeroconf = controller.peripherals.endpoint("mdns")
    moved = PeripheralChange("mdns", zeroconf, Endpoint("mdns", "zeroconf", "other", instance=zeroconf.instance))

    assert not await controller.needed_peripheral_did_change(moved)


async def test_a_start_cut_short_stops_cleanly_and_starts_again(
    platform: Platform,
    peripherals: Peripherals,
    output: RecordingControllerOutput,
    mdns: FakeMDNS,
    monkeypatch: pytest.MonkeyPatch,
):
    controller = ESPhomeController(platform)
    controller.peripherals, controller.output = peripherals, output
    monkeypatch.setattr(ESPhomeController, "_load_paired_devices", AsyncMock(side_effect=RuntimeError("no database")))
    with pytest.raises(RuntimeError):
        await controller.start()

    await controller.stop()  # as the runtime does after a failed start, keeping the instance
    await settle()
    assert [browser for browser in mdns.browsers if not browser.cancelled] == []
    monkeypatch.undo()

    await controller.start()
    try:
        await mdns.announce(Advert())
        assert len(controller.discoveries) == 1
    finally:
        await controller.stop()


FACTORY_RESET_KEY = 77


@pytest.fixture
def factory_reset_button(mock_connection: Any, make_entity: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from aioesphomeapi import ButtonInfo

    monkeypatch.setattr("majordom_esphome.controller.FACTORY_RESET_GRACE", 0)
    _, connection = mock_connection
    entities = connection.get_entities.return_value
    connection.get_entities.return_value = {
        **entities,
        FACTORY_RESET_KEY: make_entity(ButtonInfo, FACTORY_RESET_KEY, "Factory Reset"),
    }
    return connection


async def test_unpair_presses_factory_reset_before_dropping_the_connection(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, factory_reset_button: Any
):
    calls: list[str] = []
    factory_reset_button.send_command.side_effect = lambda *_: calls.append("press")
    factory_reset_button.stop.side_effect = lambda: calls.append("stop")

    await controller.unpair(mock_paired)

    factory_reset_button.send_command.assert_awaited_once_with(FACTORY_RESET_KEY, "button", {"key": FACTORY_RESET_KEY})
    assert calls == ["press", "stop"]


async def test_unpair_skips_factory_reset_of_an_offline_node(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, factory_reset_button: Any
):
    factory_reset_button.ready = False

    await controller.unpair(mock_paired)

    factory_reset_button.send_command.assert_not_awaited()
    factory_reset_button.stop.assert_awaited_once()


async def test_unpair_skips_factory_reset_without_the_button(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, mock_connection: Any
):
    _, connection = mock_connection

    await controller.unpair(mock_paired)

    connection.send_command.assert_not_awaited()
    connection.stop.assert_awaited_once()


async def test_unpair_completes_when_the_factory_reset_fails(
    controller: ESPhomeController, mock_paired: ESPhomeDevice, factory_reset_button: Any
):
    factory_reset_button.send_command.side_effect = ConnectionError("Device not connected")

    await controller.unpair(mock_paired)

    factory_reset_button.stop.assert_awaited_once()


async def test_unpair_does_not_wait_forever_for_the_factory_reset(
    controller: ESPhomeController,
    mock_paired: ESPhomeDevice,
    factory_reset_button: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    async def hang(*_: Any):
        await asyncio.sleep(3600)

    monkeypatch.setattr("majordom_esphome.controller.FACTORY_RESET_TIMEOUT", 0.05)
    factory_reset_button.send_command.side_effect = hang

    await controller.unpair(mock_paired)

    factory_reset_button.stop.assert_awaited_once()
