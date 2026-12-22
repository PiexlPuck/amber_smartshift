"""Switch entities for Amber SmartShift (Automation On/Off and Solar Curtailment)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import AmberApiError
from .const import DOMAIN
from .coordinator import AmberSmartShiftCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Amber SmartShift switches."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SwitchEntity] = [SmartShiftAutomationSwitch(coordinator)]

    raw_curtail = coordinator.user_settings.get("solarCurtailment")
    curtail = raw_curtail if isinstance(raw_curtail, dict) else {}
    if curtail.get("supported"):
        entities.append(SmartShiftSolarCurtailmentSwitch(coordinator))

    async_add_entities(entities)


class SmartShiftAutomationSwitch(
    CoordinatorEntity[AmberSmartShiftCoordinator], SwitchEntity
):
    """Switch to toggle SmartShift automatic battery optimisation on or off."""

    _attr_has_entity_name = True
    _attr_name = "SmartShift Automation"
    _attr_icon = "mdi:auto-fix"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_automation"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        return self.coordinator.is_optimisation_enabled

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.config_id is not None
            and not bool(
                self.coordinator.strategy_config.get("globalKillswitchEnabled")
            )
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        cid = self.coordinator.config_id
        if not cid:
            raise AmberApiError("Missing SmartShift configId")
        await self.coordinator.api.async_set_optimisation_enabled(
            self.coordinator.site_id, cid, True
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        cid = self.coordinator.config_id
        if not cid:
            raise AmberApiError("Missing SmartShift configId")
        await self.coordinator.api.async_set_optimisation_enabled(
            self.coordinator.site_id, cid, False
        )
        await self.coordinator.async_request_refresh()


class SmartShiftSolarCurtailmentSwitch(
    CoordinatorEntity[AmberSmartShiftCoordinator], SwitchEntity
):
    """Switch to toggle SmartShift solar curtailment during negative feed-in prices."""

    _attr_has_entity_name = True
    _attr_name = "Solar Curtailment"
    _attr_icon = "mdi:solar-power-variant-outline"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_solar_curtailment"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        raw_curtail = self.coordinator.user_settings.get("solarCurtailment")
        curtail = raw_curtail if isinstance(raw_curtail, dict) else {}
        return bool(curtail.get("enabled"))

    @property
    def available(self) -> bool:
        raw_curtail = self.coordinator.user_settings.get("solarCurtailment")
        curtail = raw_curtail if isinstance(raw_curtail, dict) else {}
        return (
            super().available
            and bool(curtail.get("supported"))
            and self.coordinator.config_id is not None
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        cid = self.coordinator.config_id
        if not cid:
            raise AmberApiError("Missing SmartShift configId")
        await self.coordinator.api.async_set_solar_curtailment(
            self.coordinator.site_id, cid, True
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        cid = self.coordinator.config_id
        if not cid:
            raise AmberApiError("Missing SmartShift configId")
        await self.coordinator.api.async_set_solar_curtailment(
            self.coordinator.site_id, cid, False
        )
        await self.coordinator.async_request_refresh()
