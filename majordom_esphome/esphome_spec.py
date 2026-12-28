from majordom_integration_sdk.schemas.parameter import ParameterUnit

# ESPHome reports a unit string per entity; it is exact, so it wins over the device class.
UNITS_BY_SYMBOL: dict[str, ParameterUnit] = {
    "°c": ParameterUnit.celsius,
    "k": ParameterUnit.kelvin,
    "%": ParameterUnit.percentage,
    "pa": ParameterUnit.pascal,
    "lx": ParameterUnit.lux,
    "w": ParameterUnit.watt,
    "kwh": ParameterUnit.kwh,
    "j": ParameterUnit.joule,
    "a": ParameterUnit.ampere,
    "v": ParameterUnit.volt,
    "hz": ParameterUnit.hertz,
    "ppm": ParameterUnit.ppm,
    "µg/m³": ParameterUnit.ugm3,
    "μg/m³": ParameterUnit.ugm3,
    "ug/m3": ParameterUnit.ugm3,
    "m": ParameterUnit.meters,
    "m/s": ParameterUnit.mps,
    "s": ParameterUnit.second,
    "kg": ParameterUnit.kilogram,
    "rpm": ParameterUnit.rpm,
    "db": ParameterUnit.decibel,
    "dbm": ParameterUnit.dbm,
    "b": ParameterUnit.bytes,
}

# The SDK keeps one unit per quantity: a value in one of these is multiplied by the factor into it.
CONVERTED_UNITS: dict[str, tuple[ParameterUnit, float]] = {
    "hpa": (ParameterUnit.pascal, 100),
    "mm": (ParameterUnit.meters, 0.001),
    "cm": (ParameterUnit.meters, 0.01),
    "ms": (ParameterUnit.second, 0.001),
    "min": (ParameterUnit.second, 60),
    "h": (ParameterUnit.second, 3600),
    "ppb": (ParameterUnit.ppm, 0.001),
}

# Used only when the entity declares no unit of its own.
UNITS_BY_DEVICE_CLASS: dict[str, ParameterUnit] = {
    "temperature": ParameterUnit.celsius,
    "humidity": ParameterUnit.percentage,
    "moisture": ParameterUnit.percentage,
    "battery": ParameterUnit.percentage,
    "illuminance": ParameterUnit.lux,
    "power": ParameterUnit.watt,
    "voltage": ParameterUnit.volt,
    "current": ParameterUnit.ampere,
    "frequency": ParameterUnit.hertz,
    "pm25": ParameterUnit.ugm3,
    "pm10": ParameterUnit.ugm3,
    "carbon_dioxide": ParameterUnit.ppm,
    "carbon_monoxide": ParameterUnit.ppm,
}


def get_unit(device_class: str | None = None, unit_of_measurement: str | None = None) -> ParameterUnit:
    if unit_of_measurement:
        symbol = unit_of_measurement.lower()
        if symbol in CONVERTED_UNITS:
            return CONVERTED_UNITS[symbol][0]
        return UNITS_BY_SYMBOL.get(symbol, ParameterUnit.plain)
    return UNITS_BY_DEVICE_CLASS.get(device_class or "", ParameterUnit.plain)


def scale_of(unit_of_measurement: str | None) -> float:
    """What a value in this unit is multiplied by to be in the one `get_unit` gives."""
    return CONVERTED_UNITS.get((unit_of_measurement or "").lower(), (ParameterUnit.plain, 1.0))[1]
