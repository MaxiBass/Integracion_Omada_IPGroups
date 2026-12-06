"""Lo común a las entidades: DeviceInfo del controlador y de cada grupo, la
clase base de las entidades de un grupo y su alta según aparecen grupos."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

if TYPE_CHECKING:
    from .coordinator import OmadaIPGroupsCoordinator

from .api import url_host_port
from .const import DEFAULT_PORT, DOMAIN


def hub_device_info(entry: ConfigEntry) -> DeviceInfo:
    # Desde la v0.5.0 la entrada guarda la URL; el nombre y el enlace salen
    # igual que antes («Omada IP Groups (<host>)», https://<host>[:puerto]).
    host, port = url_host_port(entry.data.get(CONF_URL, ""))
    host = host or None
    url = None
    if host:
        url = f"https://{host}" if port == DEFAULT_PORT else f"https://{host}:{port}"
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"Omada IP Groups ({host})",
        manufacturer="TP-Link Omada",
        model="Controlador Omada (grupos IP)",
        configuration_url=url,
    )


def group_device_info(
    hass: HomeAssistant, entry: ConfigEntry, group_id: str, group_name: str
) -> DeviceInfo:
    # Desde HA 2026.9 el dispositivo padre se indica por su id en el registro
    # (via_device_id) y no por su identificador (via_device, que deja de
    # funcionar en 2027.8). El del controlador lo registra async_setup_entry
    # antes de crear ninguna entidad, así que aquí ya existe.
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{group_id}")},
        name=group_name,
        manufacturer="TP-Link Omada",
        model="Grupo IP",
        via_device_id=dr.async_get_device_id_by_identifier(
            hass, (DOMAIN, entry.entry_id), config_entry_id=entry.entry_id
        ),
    )


class OmadaGroupEntity(CoordinatorEntity["OmadaIPGroupsCoordinator"]):
    """Base de las entidades de un grupo: unique_id, grupo y dispositivo.

    `suffix` vacío es el sensor principal del grupo (`{entry_id}_{groupId}`);
    los unique_id no cambian respecto a versiones anteriores (DECISIONES §3).
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: OmadaIPGroupsCoordinator,
        entry: ConfigEntry,
        group_id: str,
        suffix: str,
    ) -> None:
        super().__init__(coordinator)
        self._group_id = group_id
        self._entry = entry
        base = f"{entry.entry_id}_{group_id}"
        self._attr_unique_id = f"{base}_{suffix}" if suffix else base

    @property
    def _group(self) -> dict[str, Any] | None:
        return (self.coordinator.data or {}).get(self._group_id)

    @property
    def device_info(self) -> DeviceInfo:
        group = self._group
        name = group["name"] if group else self._group_id
        return group_device_info(self.hass, self._entry, self._group_id, name)


def async_setup_group_entities(
    entry: ConfigEntry,
    coordinator: OmadaIPGroupsCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[str], Iterable[Entity]],
) -> None:
    """Crea las entidades de cada grupo, también de los que aparezcan luego.

    Los grupos borrados no se quitan: sus entidades pasan a no disponibles y
    el dispositivo se puede eliminar a mano (DECISIONES §4.7).
    """
    known_group_ids: set[str] = set()

    @callback
    def _async_sync_entities() -> None:
        new_ids = set(coordinator.data or {}) - known_group_ids
        if new_ids:
            known_group_ids.update(new_ids)
            async_add_entities(entity for group_id in new_ids for entity in factory(group_id))

    _async_sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_async_sync_entities))
