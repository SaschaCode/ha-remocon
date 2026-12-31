"""Diagnostics support for elco_remocon."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import async_redact_data

from .const import DOMAIN

TO_REDACT = {CONF_EMAIL, CONF_PASSWORD}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Redacted config-entry diagnostics.

    Includes the opt-in estimated-hourly publisher state (per-kind cursor/sum
    and the redacted last warnings) so fail-closed skips and blocks are visible
    without raising the entry log level.
    """
    coordinator = hass.data[DOMAIN][entry.entry_id]
    publisher = getattr(coordinator, "estimated_hourly_publisher", None)
    return {
        "entry": async_redact_data(entry.data, TO_REDACT),
        "options": dict(entry.options),
        "estimated_hourly": (
            publisher.diagnostics_redacted()
            if publisher is not None
            else {"enabled": False}
        ),
    }
