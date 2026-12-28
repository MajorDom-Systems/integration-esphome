"""What a sketch says about itself for the pairing form, beyond its name.

Stock ESPHome carries one room (``esphome: area:``) and icons (``icon:`` on an entity: the device takes its main
entity's). It has no field for more rooms, the category, the main entity or what an entity does: a sketch sets them
in one template text sensor named "MajorDom", a ``key: value`` per line (see the README). That sensor is no
parameter of the device."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from aioesphomeapi import DeviceInfo, EntityInfo, EntityState, TextSensorInfo, TextSensorState
from majordom_integration_sdk.schemas.device import DeviceCategory

OBJECT_ID = "majordom"
DESCRIPTION_KEY = "about "  # "about <object id>: what the entity does"


@dataclass(frozen=True)
class Hints:
    rooms: tuple[str, ...] = ()
    category: DeviceCategory | None = None
    main: str | None = None  # the object id of the main entity
    descriptions: dict[str, str] = field(default_factory=dict)  # object id -> what the entity does


@dataclass(frozen=True)
class Suggestions:
    """What the pairing form is filled in with."""

    icon: str | None = None
    category: DeviceCategory | None = None
    main_parameter: UUID | None = None
    rooms: tuple[str, ...] = ()


def is_hints(entity: EntityInfo) -> bool:
    return isinstance(entity, TextSensorInfo) and entity.object_id == OBJECT_ID


def entity_of(entities: Iterable[EntityInfo]) -> EntityInfo | None:
    return next((entity for entity in entities if is_hints(entity)), None)


def parse(state: EntityState | None) -> Hints:
    if not isinstance(state, TextSensorState) or state.missing_state:
        return Hints()
    values: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    for line in state.state.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not key or not value:
            continue
        if key.startswith(DESCRIPTION_KEY):
            descriptions[key.removeprefix(DESCRIPTION_KEY).strip()] = value
        else:
            values[key] = value
    rooms = tuple(room.strip() for room in values.get("rooms", "").split(",") if room.strip())
    category = next((category for category in DeviceCategory if category == values.get("category")), None)
    return Hints(rooms=rooms, category=category, main=values.get("main"), descriptions=descriptions)


def rooms_of(info: DeviceInfo, said: Iterable[str]) -> list[str]:
    """``esphome: area:`` (older firmware has only ``suggested_area``) first, then the sketch's own ``rooms``."""
    return list(dict.fromkeys(room for room in (info.area.name or info.suggested_area, *said) if room))
