"""Repair flows for Private HACS."""
from __future__ import annotations

from homeassistant import data_entry_flow
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant


class RestartFlow(RepairsFlow):
    """Confirm and restart Home Assistant."""

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            await self.hass.services.async_call("homeassistant", "restart")
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="init")


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict | None = None,
) -> RepairsFlow:
    return RestartFlow()
