"""Select entities for Amber SmartShift (Manual Control Mode and Battery Mode/Profile)."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import AmberApiError
from .const import (
    ACTIVITY_LEVELS,
    DOMAIN,
    OVERRIDE_CHARGE,
    OVERRIDE_DISCHARGE,
    OVERRIDE_PRESERVE,
    OVERRIDE_SELF_CONSUME,
    STRATEGY_PROFILES,
)
from .coordinator import AmberSmartShiftCoordinator

OPTION_AUTO = "auto"

MANUAL_CONTROL_MAP: dict[str, str] = {
    "Auto (SmartShift)": OPTION_AUTO,
    "Charge": OVERRIDE_CHARGE,
    "Discharge (Dispatch)": OVERRIDE_DISCHARGE,
    "Preserve Charge": OVERRIDE_PRESERVE,
    "Self-Consume": OVERRIDE_SELF_CONSUME,
}
REVERSE_MANUAL_CONTROL_MAP: dict[str, str] = {
    v: k for k, v in MANUAL_CONTROL_MAP.items()
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Amber SmartShift select entities."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SelectEntity] = [
        SmartShiftManualControlSelect(coordinator),
        SmartShiftModeSelect(coordinator),
    ]
    async_add_entities(entities)


class SmartShiftManualControlSelect(
    CoordinatorEntity[AmberSmartShiftCoordinator], SelectEntity
):
    """Select entity to switch between Auto (SmartShift) and the 4 manual battery overrides."""

    _attr_has_entity_name = True
    _attr_name = "Battery Control Mode"
    _attr_icon = "mdi:battery-sync"
    _attr_options = list(MANUAL_CONTROL_MAP.keys())

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_manual_control"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str:
        eff = self.coordinator.effective_override
        if not eff:
            return "Auto (SmartShift)"
        val = str(eff.get("value") or "")
        return REVERSE_MANUAL_CONTROL_MAP.get(val, "Auto (SmartShift)")

    async def async_select_option(self, option: str) -> None:
        mode = MANUAL_CONTROL_MAP.get(option, OPTION_AUTO)
        if mode == OPTION_AUTO:
            await self.coordinator.async_cancel_override()
        else:
            await self.coordinator.async_trigger_override(mode)


class SmartShiftModeSelect(
    CoordinatorEntity[AmberSmartShiftCoordinator], SelectEntity
):
    """Select entity for SmartShift Automation Activity Level or Strategy Profile."""

    _attr_has_entity_name = True
    _attr_name = "SmartShift Aggressiveness"
    _attr_icon = "mdi:tune-variant"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_aggressiveness"
        self._attr_device_info = coordinator.device_info

    @property
    def _is_migrated(self) -> bool:
        return bool(
            self.coordinator.automation_settings.get("batteryStrategyProfileMigrated")
        )

    @property
    def options(self) -> list[str]:
        if self._is_migrated:
            cur = self.coordinator.automation_settings.get("activityLevel")
            opts = list(ACTIVITY_LEVELS)
            if cur and str(cur) not in opts:
                opts.append(str(cur))
            return opts
        prof = self.coordinator.strategy_config.get("profile")
        opts = list(STRATEGY_PROFILES)
        if prof and str(prof) not in opts:
            opts.append(str(prof))
        return opts

    @property
    def current_option(self) -> str | None:
        if self._is_migrated:
            lvl = self.coordinator.automation_settings.get("activityLevel")
            return str(lvl) if lvl else None
        prof = self.coordinator.strategy_config.get("profile")
        return str(prof) if prof else None

    async def async_select_option(self, option: str) -> None:
        if self._is_migrated:
            auto = self.coordinator.automation_settings
            home_res = int(auto.get("homeReserveLevelPercent") or 0)
            outage = [
                {
                    "entityId": item["entityId"],
                    "valuePercent": int(item["valuePercent"]),
                }
                for item in (
                    auto.get("outageReserveLevels")
                    if isinstance(auto.get("outageReserveLevels"), list)
                    else []
                )
                if isinstance(item, dict)
                and item.get("entityId") is not None
                and item.get("valuePercent") is not None
            ]
            await self.coordinator.api.async_set_automation_settings(
                site_id=self.coordinator.site_id,
                activity_level=option,
                home_reserve_percent=home_res,
                outage_reserve_levels=outage,
            )
        else:
            cid = self.coordinator.config_id
            solver = self.coordinator.strategy_config.get("solverStrategyName")
            if not cid or not solver:
                raise AmberApiError("Missing configId or solverStrategyName")
            await self.coordinator.api.async_set_strategy_profile(
                site_id=self.coordinator.site_id,
                config_id=cid,
                solver_strategy_name=str(solver),
                profile=option,
            )
        await self.coordinator.async_request_refresh()
