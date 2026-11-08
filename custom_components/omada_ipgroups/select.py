"""Entidad `select`: elige qué IP quitar de un grupo, listando las actuales."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import OmadaGroupEntity, async_setup_group_entities

if TYPE_CHECKING:
    from . import OmadaConfigEntry


def format_ip_option(entry: dict[str, Any]) -> str:
    """Da formato 'ip (descripción)' a una entrada de ipList, para mostrar en el desplegable."""
    ip = entry.get("ip", "")
    description = entry.get("description")
    return f"{ip} ({description})" if description else ip


def parse_ip_from_option(option: str) -> str:
    """Extrae la IP pura de una opción con el formato de format_ip_option."""
    return option.split(" (", 1)[0]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OmadaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_setup_group_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda group_id: (OmadaGroupRemoveIpSelect(coordinator, entry, group_id, "remove_ip_select"),),
    )


class OmadaGroupRemoveIpSelect(OmadaGroupEntity, SelectEntity):
    _attr_icon = "mdi:ip-network-outline"
    _attr_name = "IP a quitar"

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._selected: str | None = None

    @property
    def available(self) -> bool:
        return super().available and self._group is not None

    @property
    def options(self) -> list[str]:
        group = self._group
        if not group:
            return []
        return [format_ip_option(entry) for entry in (group.get("ipList") or [])]

    @property
    def current_option(self) -> str | None:
        # Sin elegir, no hay opción (antes salía la primera IP del grupo, y los
        # botones la quitaban sin que nadie la hubiera elegido).
        return self._selected if self._selected in self.options else None

    @callback
    def _handle_coordinator_update(self) -> None:
        # Si la IP elegida ya no está en el grupo (se acaba de quitar), se
        # olvida: no se salta a otra, ni vuelve a quedar elegida si regresa.
        if self._selected not in self.options:
            self._selected = None
        super()._handle_coordinator_update()

    async def async_select_option(self, option: str) -> None:
        self._selected = option
        self.async_write_ha_state()
