"""Convert Home Assistant control values into controller register words."""

from decimal import Decimal

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN
from .parameters import ControllerEntityMetadata, FanSettings, scale_value
from .protocol import fan_register_value, fan_setting

type ControlValue = float | str | bool | None


def invalid_control(key: str, **placeholders: object) -> ServiceValidationError:
    """Build a translated error for a rejected control request."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()} or None,
    )


def requested_word(item: ControllerEntityMetadata, value: ControlValue) -> int | None:
    """Validate the requested value before opening a transaction."""
    if item.platform == "button":
        return None  # Buttons supply their own command sequence.
    if item.platform == "number":
        return _number_word(item, value)
    if item.platform == "select":
        for code, option in (item.value_map or {}).items():
            if option == value:
                return code
        raise invalid_control("unsupported_option", option=value)
    assert value is not None
    return int(value)


def _number_word(item: ControllerEntityMetadata, value: ControlValue) -> int:
    """Require a finite, in-range setting on an exact register step."""
    minimum, maximum = item.raw_limits
    if type(value) not in (int, float):
        raise invalid_control("number_not_finite")
    numeric = Decimal(str(value))
    if not numeric.is_finite():
        raise invalid_control("number_not_finite")
    word = numeric / Decimal(str(item.scale))
    if not minimum <= word <= maximum:
        raise invalid_control(
            "number_out_of_range",
            minimum=scale_value(minimum, item.scale),
            maximum=scale_value(maximum, item.scale),
        )
    if word != word.to_integral_value():
        raise invalid_control("number_step_mismatch", step=f"{item.scale:g}")
    return int(word)


def air_control_word(
    item: ControllerEntityMetadata, value: int, current: int, settings: FanSettings
) -> int:
    """Apply a requested position or mode to a valid live air-control setting."""
    setting = fan_setting(current, settings)
    if setting is None:
        raise invalid_control("invalid_air_setting", value=current)
    if item.platform == "number":
        return fan_register_value(value, settings)
    if not value and settings["preserve_position_when_automatic"]:
        return max(setting[1], settings["minimum_position"])
    return fan_register_value(0, settings, automatic=bool(value))
