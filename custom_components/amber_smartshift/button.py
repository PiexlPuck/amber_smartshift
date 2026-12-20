"""Button entities for one-tap SmartShift manual battery control in Home Assistant."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    OVERRIDE_CHARGE,
    OVERRIDE_DISCHARGE,
    OVERRIDE_PRESERVE,
    OVERRIDE_SELF_CONSUME,
)
from .coordinator import AmberSmartShiftCoordinator


@dataclass(frozen=True, kw_only=True)
class SmartShiftActionButtonDescription(ButtonEntityDescription):
    """Describe a SmartShift manual control button."""

    override_value: str | None  # None = cancel override


BUTTON_DESCRIPTIONS: tuple[SmartShiftActionButtonDescription, ...] = (
    SmartShiftActionButtonDescription(
        key="charge_now",
        name="Charge Battery Now",
        icon="mdi:battery-arrow-up",
        override_value=OVERRIDE_CHARGE,
    ),
    SmartShiftActionButtonDescription(
        key="discharge_now",
        name="Dispatch Battery Now",
        icon="mdi:battery-arrow-down",
        override_value=OVERRIDE_DISCHARGE,
    ),
    SmartShiftActionButtonDescription(
        key="preserve_now",
        name="Preserve Battery Charge",
        icon="mdi:battery-lock-open",
        override_value=OVERRIDE_PRESERVE,
    ),
    SmartShiftActionButtonDescription(
        key="self_consume_now",
        name="Self-Consume Battery",
        icon="mdi:home-battery",
        override_value=OVERRIDE_SELF_CONSUME,
    ),
    SmartShiftActionButtonDescription(
        key="cancel_override",
        name="Cancel Battery Override",
        icon="mdi:restore",
        override_value=None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Amber SmartShift button entities."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        SmartShiftActionButton(coordinator, desc) for desc in BUTTON_DESCRIPTIONS
    )


class SmartShiftActionButton(
    CoordinatorEntity[AmberSmartShiftCoordinator], ButtonEntity
):
    """One-tap button to trigger or cancel a SmartShift manual battery override."""

    _attr_has_entity_name = True
    entity_description: SmartShiftActionButtonDescription

    def __init__(
        self,
        coordinator: AmberSmartShiftCoordinator,
        description: SmartShiftActionButtonDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.site_id}_{description.key}"
        self._attr_device_info = coordinator.device_info

    async def async_press(self) -> None:
        if self.entity_description.override_value is None:
            await self.coordinator.async_cancel_override()
        else:
            await self.coordinator.async_trigger_override(
                self.entity_description.override_value
            )
