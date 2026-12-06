"""Entidades `text`: campos editables en memoria, sin necesidad de helpers.

Por grupo: "IP a añadir" y "Descripción de la IP a añadir".
Globales (bajo el propio controlador): "Nombre del nuevo grupo" y, como
Omada no admite grupos IP vacíos, "IP del nuevo grupo" y "Descripción de esa
IP" (DECISIONES §13).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OmadaIPGroupsCoordinator
from .entity import OmadaGroupEntity, async_setup_group_entities, hub_device_info

if TYPE_CHECKING:
    from . import OmadaConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OmadaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data

    # Entidades globales: el próximo grupo a crear y su primera IP.
    async_add_entities(
        [
            OmadaNewGroupNameText(entry),
            _OmadaHubText(entry, "new_group_ip", "IP del nuevo grupo", "mdi:ip-network"),
            _OmadaHubText(entry, "new_group_ip_desc", "Descripción de esa IP", "mdi:text"),
        ]
    )

    async_setup_group_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda group_id: (
            OmadaGroupNewIpText(coordinator, entry, group_id),
            OmadaGroupNewIpDescriptionText(coordinator, entry, group_id),
        ),
    )


class _OmadaGroupTextBase(OmadaGroupEntity, TextEntity):
    """Campo de texto simple en memoria, ligado a un grupo IP concreto."""

    _attr_mode = TextMode.TEXT
    _attr_native_max = 100
    _attr_native_value = ""

    def __init__(
        self,
        coordinator: OmadaIPGroupsCoordinator,
        entry: ConfigEntry,
        group_id: str,
        suffix: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator, entry, group_id, suffix)
        self._attr_name = name
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return super().available and self._group is not None

    async def async_set_value(self, value: str) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()


class OmadaGroupNewIpText(_OmadaGroupTextBase):
    def __init__(self, coordinator: OmadaIPGroupsCoordinator, entry: ConfigEntry, group_id: str) -> None:
        super().__init__(coordinator, entry, group_id, "new_ip", "IP a añadir", "mdi:ip-network")


class OmadaGroupNewIpDescriptionText(_OmadaGroupTextBase):
    def __init__(self, coordinator: OmadaIPGroupsCoordinator, entry: ConfigEntry, group_id: str) -> None:
        super().__init__(
            coordinator, entry, group_id, "new_ip_desc", "Descripción de la IP a añadir", "mdi:text"
        )


class OmadaNewGroupNameText(TextEntity):
    """Entidad global (no ligada a un grupo existente): nombre del grupo a crear."""

    _attr_has_entity_name = True
    _attr_mode = TextMode.TEXT
    _attr_native_max = 100
    _attr_icon = "mdi:folder-plus"
    _attr_name = "Nombre del nuevo grupo"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_new_group_name"
        self._attr_native_value = ""
        self._attr_device_info = hub_device_info(entry)

    async def async_set_value(self, value: str) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()


class _OmadaHubText(TextEntity):
    """Campo global en memoria (bajo el controlador), como el del nombre."""

    _attr_has_entity_name = True
    _attr_mode = TextMode.TEXT
    _attr_native_max = 100

    def __init__(self, entry: ConfigEntry, suffix: str, name: str, icon: str) -> None:
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_value = ""
        self._attr_device_info = hub_device_info(entry)

    async def async_set_value(self, value: str) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
