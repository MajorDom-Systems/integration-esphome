"""Visibility by entity category, units that used to show as plain numbers, and event entities (library objects)."""

from typing import Any
from uuid import uuid4

import pytest
from aioesphomeapi import EntityCategory, EventInfo, NumberInfo, NumberState, SensorInfo, SensorState
from aioesphomeapi import Event as EventState
from majordom_integration_sdk.schemas.parameter import (
    ParameterDataType,
    ParameterRole,
    ParameterUnit,
    ParameterVisibility,
)

from majordom_esphome import mapper
from majordom_esphome.esphome_spec import get_unit
from majordom_esphome.models import ESPhomeParameter, ESPhomeParameterIntegrationData, ESPhomeParameterType

Sensor: Any = SensorInfo
Event: Any = EventInfo
Pressed: Any = EventState
Number: Any = NumberInfo
Reading: Any = SensorState
NumberReading: Any = NumberState


@pytest.mark.parametrize(
    ("category", "visibility"),
    [
        (EntityCategory.NONE, ParameterVisibility.user),
        (EntityCategory.CONFIG, ParameterVisibility.setting),
        (EntityCategory.DIAGNOSTIC, ParameterVisibility.system),
    ],
)
def test_the_entity_category_decides_the_visibility(category: EntityCategory, visibility: ParameterVisibility):
    entity = Sensor(object_id="uptime", key=1, name="Uptime", entity_category=category)

    assert mapper.visibility_of(entity) == visibility


@pytest.mark.parametrize(
    ("symbol", "unit"),
    [
        ("hPa", ParameterUnit.pascal),
        ("ppb", ParameterUnit.ppm),
        ("mm", ParameterUnit.meters),
        ("cm", ParameterUnit.meters),
        ("ms", ParameterUnit.second),
        ("min", ParameterUnit.second),
        ("h", ParameterUnit.second),
        ("dB", ParameterUnit.decibel),
        ("dBm", ParameterUnit.dbm),
        ("B", ParameterUnit.bytes),
    ],
)
def test_units_that_were_plain_numbers_are_mapped(symbol: str, unit: ParameterUnit):
    assert get_unit(None, symbol) == unit


def test_a_reading_in_another_unit_of_the_quantity_is_converted():
    entity = Sensor(object_id="pressure", key=1, name="Pressure", unit_of_measurement="hPa")
    reading = Reading(key=1, state=1013.25)

    assert mapper.state_values(entity, reading) == {"state": 101325.0}


def test_a_number_in_another_unit_is_offered_and_set_in_the_sdk_one():
    entity = Number(object_id="gap", key=2, name="Gap", min_value=0, max_value=500, step=1, unit_of_measurement="mm")
    (spec,) = mapper.parameter_specs(entity, "number")
    parameter = ESPhomeParameter(
        id=uuid4(),
        name="Gap",
        data_type=spec.data_type,
        role=spec.role,
        unit=spec.unit,
        min_value=spec.min_value,
        max_value=spec.max_value,
        min_step=spec.min_step,
        visibility=ParameterVisibility.user,
        integration_data=ESPhomeParameterIntegrationData(
            entity_name="Gap",
            component_type="number",
            parameter_type=ESPhomeParameterType.STATE,
            service_key=2,
            sub_field="state",
            scale=spec.scale,
        ),
    )
    reading = NumberReading(key=2, state=250)

    assert (spec.unit, spec.min_value, spec.max_value, spec.min_step) == (ParameterUnit.meters, 0, 0.5, 0.001)
    assert mapper.state_values(entity, reading) == {"state": 0.25}
    assert mapper.build_command_args(parameter, 0.3, {}) == {"key": 2, "state": 300}


@pytest.fixture
def doorbell() -> EventInfo:
    return Event(object_id="doorbell", key=5, name="Doorbell", event_types=["ring", "long_ring"])


def test_an_event_entity_is_an_event_parameter_labelled_with_its_types(doorbell: EventInfo):
    component = mapper.component_type_of(doorbell)
    assert component is not None

    (spec,) = mapper.parameter_specs(doorbell, component)

    assert (spec.sub_field, spec.data_type, spec.role) == ("state", ParameterDataType.enum, ParameterRole.event)
    assert spec.valid_values == {0: "ring", 1: "long_ring"}


def test_an_event_is_reported_as_the_index_of_its_type(doorbell: EventInfo):
    assert mapper.state_values(doorbell, Pressed(key=5, event_type="long_ring")) == {"state": 1}
    assert mapper.state_values(doorbell, Pressed(key=5, event_type="unknown")) == {}
