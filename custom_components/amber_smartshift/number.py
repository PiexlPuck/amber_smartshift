"""Number entities for Amber SmartShift (Override Duration and Home Reserve Level)."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTime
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
    """Set up Amber SmartShift number entities."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[NumberEntity] = [
        SmartShiftOverrideDurationNumber(coordinator),
        SmartShiftReserveLevelNumber(coordinator),
    ]
    async_add_entities(entities)


class SmartShiftOverrideDurationNumber(
    CoordinatorEntity[AmberSmartShiftCoordinator], NumberEntity
):
    """Configures duration (minutes) used when pressing quick override buttons or select."""

    _attr_has_entity_name = True
    _attr_name = "Manual Override Duration"
    _attr_icon = "mdi:timer-outline"
    _attr_native_min_value = 15
    _attr_native_max_value = 720
    _attr_native_step = 15
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_override_duration"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> float:
        return float(self.coordinator.override_duration_minutes)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.override_duration_minutes = int(value)
        self.async_write_ha_state()


class SmartShiftReserveLevelNumber(
    CoordinatorEntity[AmberSmartShiftCoordinator], NumberEntity
):
    """Number entity to view/adjust SmartShift home/minimum battery reserve percentage."""

    _attr_has_entity_name = True
    _attr_name = "Battery Reserve Level"
    _attr_icon = "mdi:battery-lock"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_reserve_level"
        self._attr_device_info = coordinator.device_info

    @property
    def _is_migrated(self) -> bool:
        return bool(
            self.coordinator.automation_settings.get("batteryStrategyProfileMigrated")
        )

    @property
    def native_value(self) -> float | None:
        if self._is_migrated:
            val = self.coordinator.automation_settings.get("homeReserveLevelPercent")
            return float(val) if val is not None else None
        raw_batt = self.coordinator.user_settings.get("battery")
        raw_min = raw_batt.get("minReserveLevel") if isinstance(raw_batt, dict) else None
        batt = raw_min if isinstance(raw_min, dict) else {}
        val = batt.get("value")
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        pct = int(round(value))
        if self._is_migrated:
            auto = self.coordinator.automation_settings
            lvl = str(auto.get("activityLevel") or "balanced")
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
                activity_level=lvl,
                home_reserve_percent=pct,
                outage_reserve_levels=outage,
            )
        else:
            cid = self.coordinator.config_id
            batt = self.coordinator.user_settings.get("battery") or {}
            entity_id = batt.get("entityId")
            if not cid or not entity_id:
                raise AmberApiError("Missing configId or battery entityId")
            await self.coordinator.api.async_set_min_reserve_level(
                site_id=self.coordinator.site_id,
                config_id=cid,
                entity_id=str(entity_id),
                min_reserve_level=pct,
            )
        await self.coordinator.async_request_refresh()
