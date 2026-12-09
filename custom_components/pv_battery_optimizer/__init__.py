"""PV Battery Optimizer: price and forecast driven battery control via evcc."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import OptimizerCoordinator

PLATFORMS = [Platform.SENSOR, Platform.SWITCH]

type OptimizerConfigEntry = ConfigEntry[OptimizerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: OptimizerConfigEntry) -> bool:
    coordinator = OptimizerCoordinator(hass, entry)
    await coordinator.async_setup()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start_control_loop()
    # No update listener: the options flow (OptionsFlowWithReload) and the
    # reconfigure flow reload the entry themselves. Having both caused two
    # concurrent reloads, which HA 2026.12 reports and which could leave the
    # entities unavailable.
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OptimizerConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown_control()
    return unloaded

