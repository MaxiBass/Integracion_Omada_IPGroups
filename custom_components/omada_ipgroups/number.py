"""Entidad `number`: minutos que pasa una IP fuera de su grupo al quitarla
temporalmente. Lo lee el botón «Quitar temporalmente» de cada grupo."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DEFAULT_TEMP_MINUTES, MAX_TEMP_MINUTES
from .entity import OmadaGroupEntity, async_setup_group_entities

if TYPE_CHECKING:
    from . import OmadaConfigEntry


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
        lambda group_id: (OmadaTempMinutesNumber(coordinator, entry, group_id, "temp_minutes"),),
    )


class OmadaTempMinutesNumber(OmadaGroupEntity, RestoreNumber):
    """0 = la IP no vuelve sola; hay que pulsar «Volver a añadir»."""

    _attr_icon = "mdi:timer-outline"
    _attr_name = "Minutos fuera del grupo"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_TEMP_MINUTES
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_value = DEFAULT_TEMP_MINUTES

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) and last.native_value is not None:
            self._attr_native_value = last.native_value

    @property
    def available(self) -> bool:
        return super().available and self._group is not None

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
