"""What a sketch says about itself for the pairing form, beyond its name.

Stock ESPHome carries the room (``esphome: area:``) and icons (``icon:`` on an entity: the device takes its main
entity's). It has no field for the category, the main entity or what an entity does: a sketch sets them in one template
text sensor named "MajorDom", a ``key: value`` per line (see the README). That sensor is no parameter of the device."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from aioesphomeapi import DeviceInfo, EntityInfo, EntityState, TextSensorInfo, TextSensorState

OBJECT_ID = "majordom"
DESCRIPTION_KEY = "about "  # "about <object id>: what the entity does"


@dataclass(frozen=True)
class Hints:
    category: str | None = None
    main: str | None = None  # the object id of the main entity
    descriptions: dict[str, str] = field(default_factory=dict)  # object id -> what the entity does


@dataclass(frozen=True)
class Suggestions:
    """What the pairing form is filled in with."""

    icon: str | None = None
    category: str | None = None
    main_parameter: UUID | None = None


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
    return Hints(category=values.get("category"), main=values.get("main"), descriptions=descriptions)


def room_of(info: DeviceInfo) -> str | None:
    """``esphome: area:``; older firmware has only ``suggested_area``."""
    return info.area.name or info.suggested_area or None
