"""Base entity for Body Chief."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import BodyChiefCoordinator


class BodyChiefEntity(CoordinatorEntity[BodyChiefCoordinator]):
    """Common device info and availability handling."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BodyChiefCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
            manufacturer="Body Chief",
            name="Body Chief",
            configuration_url="https://bodychief.pl/panel",
        )

    @property
    def available(self) -> bool:
        """Entities carry no meaning while no order is running."""
        return super().available and self.coordinator.data is not None
