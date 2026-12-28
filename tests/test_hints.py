"""What a sketch says about itself for the pairing form: room, icon, category, main parameter and descriptions."""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aioesphomeapi import DeviceInfo, TextSensorState
from majordom_integration_sdk.schemas.device import DeviceCategory, Discovery
from majordom_integration_sdk.testing import RecordingControllerOutput

from majordom_esphome import hints
from majordom_esphome.controller import ESPhomeController
from majordom_esphome.models import ESPhomeDevice
from tests.helpers import draft_of, hub_pairs, param, wait_until
from tests.virtual.mdns import Advert, FakeMDNS
from tests.virtual.runner import HINTS, VirtualDevice

pytestmark = pytest.mark.probe

# what the hints node's sketch says
SAID = {"device_icon": "mdi:power-socket-eu", "device_category": "light", "suggested_rooms": ["Kitchen", "Hall"]}
ADVERT = Advert(name=HINTS.name, mac=HINTS.mac, port=HINTS.port)


@pytest_asyncio.fixture
async def hints_device() -> AsyncIterator[VirtualDevice]:
    virtual = VirtualDevice(HINTS)
    await virtual.start()
    yield virtual
    await virtual.stop()


@pytest_asyncio.fixture
async def discovery(controller: ESPhomeController, mdns: FakeMDNS, hints_device: VirtualDevice) -> Discovery:
    await mdns.announce(ADVERT)
    (found,) = controller.discoveries.values()
    return found


@pytest_asyncio.fixture
async def paired(controller: ESPhomeController, discovery: Discovery) -> ESPhomeDevice:
    await hub_pairs(controller, discovery)
    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=discovery.id, as_=ESPhomeDevice)
    assert stored is not None
    return stored


def test_the_hints_are_a_key_and_value_per_line():
    text = (
        "rooms: Bathroom, , Kitchen\ncategory: light\nmain: relay\nabout relay: Switches the socket: the left one\n"
        "\nnonsense\nmain:\n"
    )

    found = hints.parse(TextSensorState.from_dict({"key": 1, "state": text}))

    assert found == hints.Hints(
        ("Bathroom", "Kitchen"), DeviceCategory.light, "relay", {"relay": "Switches the socket: the left one"}
    )


def test_a_sensor_without_a_state_says_nothing():
    assert hints.parse(TextSensorState.from_dict({"key": 1, "missing_state": True})) == hints.Hints()
    assert hints.parse(None) == hints.Hints()


def test_the_rooms_are_the_area_else_the_older_suggested_area_then_the_sketch_s_own():
    both = DeviceInfo.from_dict({"area": {"name": "Kitchen"}, "suggested_area": "Hall"})
    assert hints.rooms_of(both, ("Bathroom", "Kitchen")) == ["Kitchen", "Bathroom"]
    assert hints.rooms_of(DeviceInfo.from_dict({"suggested_area": "Hall"}), ()) == ["Hall"]
    assert hints.rooms_of(DeviceInfo.from_dict({}), ("Bathroom",)) == ["Bathroom"]
    assert hints.rooms_of(DeviceInfo.from_dict({}), ()) == []


async def test_a_node_that_needs_no_key_tells_its_discovery_what_it_says(
    controller: ESPhomeController, discovery: Discovery, output: RecordingControllerOutput
):
    await wait_until(lambda: output.updated_discoveries, message="the discovery to be updated")

    (updated,) = controller.discoveries.values()
    assert {field: getattr(updated, field) for field in SAID} == SAID


async def test_what_it_said_stays_when_it_announces_itself_again(
    controller: ESPhomeController, mdns: FakeMDNS, discovery: Discovery, output: RecordingControllerOutput
):
    await wait_until(lambda: output.updated_discoveries, message="the discovery to be updated")

    await mdns.announce(Advert(name=HINTS.name, mac=HINTS.mac, port=HINTS.port, friendly_name="Socket"))

    (updated,) = controller.discoveries.values()
    assert (updated.device_name, updated.suggested_rooms) == ("Socket", ["Kitchen", "Hall"])


async def test_a_node_only_the_user_s_key_opens_is_not_read_before_pairing(
    controller: ESPhomeController, mdns: FakeMDNS
):
    await mdns.announce(Advert(encrypted=True))

    assert controller._probing == set()
    (discovery,) = controller.discoveries.values()
    assert (discovery.device_icon, discovery.device_category, discovery.suggested_rooms) == (None, None, [])


async def test_pairing_fills_in_what_the_user_left_empty(paired: ESPhomeDevice):
    assert (paired.icon, paired.category) == ("mdi:power-socket-eu", "light")
    assert paired.main_parameter == param(paired, "Relay").id  # not the first switch


async def test_what_the_user_picked_is_kept(controller: ESPhomeController, discovery: Discovery):
    draft = draft_of(discovery).model_copy(update={"icon": "mdi:lamp", "category": "climate"})

    await hub_pairs(controller, discovery, draft=draft)

    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=discovery.id, as_=ESPhomeDevice)
    assert stored is not None
    assert (stored.icon, stored.category) == ("mdi:lamp", "climate")


async def test_an_entity_has_the_description_its_sketch_gives(paired: ESPhomeDevice):
    assert param(paired, "Relay").description == "Switches the kitchen socket"
    assert param(paired, "Fan").description is None


async def test_the_hints_sensor_is_no_parameter(paired: ESPhomeDevice):
    assert [p.integration_data.object_id for p in paired.parameters] == ["fan", "relay"]
