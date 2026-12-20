"""Sensor entities for Amber SmartShift (24h Plan, Active Override, and Live Telemetry)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AmberSmartShiftCoordinator


def summarize_action_blocks(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group consecutive forecast intervals with the same action into readable schedule blocks."""
    blocks: list[dict[str, Any]] = []
    for iv in intervals:
        action = (
            iv.get("battery_action")
            or (iv["action_descriptions"][0] if iv.get("action_descriptions") else None)
            or "SELF_CONSUME"
        )
        reason = iv.get("battery_reason") or ""
        solar_action = iv.get("solar_action")
        if (
            blocks
            and blocks[-1]["battery_action"] == action
            and blocks[-1]["solar_action"] == solar_action
        ):
            blocks[-1]["end"] = iv.get("period_end")
            blocks[-1]["end_soc_pct"] = iv.get("projected_soc_pct")
            blocks[-1]["intervals"] += 1
        else:
            blocks.append(
                {
                    "start": iv.get("period_start"),
                    "end": iv.get("period_end"),
                    "battery_action": action,
                    "reason": reason,
                    "solar_action": solar_action,
                    "start_soc_pct": iv.get("projected_soc_pct"),
                    "end_soc_pct": iv.get("projected_soc_pct"),
                    "general_price_cents": iv.get("general_price_cents"),
                    "feed_in_price_cents": iv.get("feed_in_price_cents"),
                    "intervals": 1,
                }
            )
    return blocks


@dataclass(frozen=True, kw_only=True)
class SmartShiftTelemetrySensorDescription(SensorEntityDescription):
    """Describe a live telemetry sensor from smartshift.live."""

    value_fn: Callable[[AmberSmartShiftCoordinator], Any]


TELEMETRY_SENSORS: tuple[SmartShiftTelemetrySensorDescription, ...] = (
    SmartShiftTelemetrySensorDescription(
        key="battery_soc",
        name="Battery State of Charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda c: c.live.get("stateOfChargePercentage"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="battery_energy",
        name="Battery Stored Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda c: c.live.get("batteryEnergyWh"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="battery_power",
        name="Battery Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-charging",
        value_fn=lambda c: c.live.get("batteryPowerW"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="solar_power",
        name="Solar Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-power",
        value_fn=lambda c: c.live.get("solarPowerW"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="load_power",
        name="Household Load Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:home-lightning-bolt",
        value_fn=lambda c: c.live.get("fixedLoadPowerW"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="site_power",
        name="Grid Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:transmission-tower",
        value_fn=lambda c: c.live.get("sitePowerW"),
    ),
    SmartShiftTelemetrySensorDescription(
        key="general_price",
        name="Current Import Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:currency-usd",
        value_fn=lambda c: (
            round(float(c.live["currentGeneralUsagePrice"]), 2)
            if c.live.get("currentGeneralUsagePrice") is not None
            else None
        ),
    ),
    SmartShiftTelemetrySensorDescription(
        key="feed_in_price",
        name="Current Feed-In Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-panel",
        value_fn=lambda c: (
            round(float(c.live["currentFeedInPrice"]), 2)
            if c.live.get("currentFeedInPrice") is not None
            else None
        ),
    ),
    SmartShiftTelemetrySensorDescription(
        key="renewables",
        name="Grid Renewables",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:leaf",
        value_fn=lambda c: (
            round(float(c.live["currentRenewablePercentage"]), 1)
            if c.live.get("currentRenewablePercentage") is not None
            else None
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Amber SmartShift sensors."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        SmartShiftPlanSensor(coordinator),
        SmartShiftPowerStateSensor(coordinator),
        SmartShiftActiveOverrideSensor(coordinator),
    ]
    entities.extend(
        SmartShiftTelemetrySensor(coordinator, desc) for desc in TELEMETRY_SENSORS
    )
    async_add_entities(entities)


class SmartShiftBaseSensor(CoordinatorEntity[AmberSmartShiftCoordinator], SensorEntity):
    """Base sensor entity for Amber SmartShift."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AmberSmartShiftCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_{key}"
        self._attr_device_info = coordinator.device_info


class SmartShiftPlanSensor(SmartShiftBaseSensor):
    """Sensor exposing SmartShift's 24h planned actions and projected battery trajectory."""

    _attr_name = "SmartShift Plan"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "plan")

    @property
    def native_value(self) -> str:
        forecast = self.coordinator.normalized_forecast_plan
        if forecast:
            first = forecast[0]
            if first.get("battery_action"):
                return str(first["battery_action"])
            if first.get("action_descriptions"):
                return str(first["action_descriptions"][0])
        plan = self.coordinator.plan
        return (
            plan.get("powerStateAction")
            or plan.get("powerStateActionTitle")
            or plan.get("powerState")
            or "unknown"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan = self.coordinator.plan
        fdata = plan.get("forecastData") or {}
        forecast = self.coordinator.normalized_forecast_plan
        past = self.coordinator.normalized_past_plan
        return {
            "power_state": plan.get("powerState"),
            "power_state_description": plan.get("powerStateDescription"),
            "action": plan.get("powerStateAction"),
            "action_title": plan.get("powerStateActionTitle"),
            "action_description": plan.get("powerStateActionDescription"),
            "battery_max_energy_wh": self.coordinator.live.get("batteryMaxEnergyWh"),
            "forecast_intervals_count": len(forecast),
            "schedule_blocks": summarize_action_blocks(forecast),
            "forecast": forecast,
            "past": past[-12:],  # Keep recent 12 intervals to stay well below HA's 16KB state attr warning if needed
            "forecast_error": fdata.get("forecastError")
            if fdata.get("__typename") == "PastAndForecastData"
            else (fdata if fdata.get("__typename") == "SmartShiftDataError" else None),
        }


class SmartShiftPowerStateSensor(SmartShiftBaseSensor):
    """Sensor exposing SmartShift's live operating state and explanation."""

    _attr_name = "Operating State"
    _attr_icon = "mdi:lightning-bolt-circle"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "operating_state")

    @property
    def native_value(self) -> str:
        live = self.coordinator.live
        return (
            live.get("powerStateActionTitle")
            or live.get("powerState")
            or "unknown"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        live = self.coordinator.live
        cfg = self.coordinator.strategy_config
        auto = self.coordinator.automation_settings
        return {
            "power_state": live.get("powerState"),
            "power_state_description": live.get("powerStateDescription"),
            "power_state_action": live.get("powerStateAction"),
            "power_state_action_title": live.get("powerStateActionTitle"),
            "power_state_action_description": live.get("powerStateActionDescription"),
            "strategy_status": cfg.get("status"),
            "solver_strategy": cfg.get("solverStrategyName"),
            "strategy_profile": cfg.get("profile"),
            "activity_level": auto.get("activityLevel"),
            "home_reserve_percent": auto.get("homeReserveLevelPercent"),
            "global_killswitch": cfg.get("globalKillswitchEnabled"),
            "config_id": self.coordinator.config_id,
        }


class SmartShiftActiveOverrideSensor(SmartShiftBaseSensor):
    """Sensor showing any active manual or EV SmartShift battery override."""

    _attr_name = "Active Override"
    _attr_icon = "mdi:hand-back-right"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "active_override")

    @property
    def native_value(self) -> str:
        eff = self.coordinator.effective_override
        if not eff:
            return "none"
        return str(eff.get("value") or "active")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        eff = self.coordinator.effective_override
        if not eff:
            return {"active": False}
        return {
            "active": True,
            "override_id": eff.get("overrideId"),
            "value": eff.get("value"),
            "state": eff.get("state"),
            "valid_from": eff.get("validFrom"),
            "valid_to": eff.get("validTo"),
            "estimated_start": eff.get("estimatedStartDate"),
            "estimated_end": eff.get("estimatedEndDate"),
            "is_ev_override": eff.get("isEvOverride"),
        }


class SmartShiftTelemetrySensor(SmartShiftBaseSensor):
    """Live telemetry sensor backed by smartshift.live."""

    entity_description: SmartShiftTelemetrySensorDescription

    def __init__(
        self,
        coordinator: AmberSmartShiftCoordinator,
        description: SmartShiftTelemetrySensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)
