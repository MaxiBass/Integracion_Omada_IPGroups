"""Sensores por grupo IP: el del grupo (nº de IPs, con la lista como
atributo) y el de las IPs quitadas temporalmente (ver temporal.py)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import OmadaGroupEntity, async_setup_group_entities

if TYPE_CHECKING:
    from . import OmadaConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OmadaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Crea las entidades iniciales y se suscribe a altas de grupos."""
    coordinator = entry.runtime_data
    async_setup_group_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda group_id: (
            OmadaIPGroupSensor(coordinator, entry, group_id, ""),
            OmadaTempRemovedSensor(coordinator, entry, group_id, "temp_removed"),
        ),
    )


class OmadaIPGroupSensor(OmadaGroupEntity, SensorEntity):
    """Representa un grupo IP: el estado es el nº de IPs, atributos = detalle.

    Es la entidad principal del dispositivo del grupo, así que no va como
    diagnóstico (hasta la v0.3.2 lo era y quedaba escondida).
    """

    # Sin nombre propio: toma el del dispositivo del grupo. Si repitiera el
    # del grupo, HA mostraría "X X".
    _attr_name = None
    _attr_icon = "mdi:ip-network"

    @property
    def available(self) -> bool:
        return super().available and self._group is not None

    @property
    def native_value(self) -> int | None:
        group = self._group
        if group is None:
            return None
        return len(group.get("ipList") or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        group = self._group
        if group is None:
            return {}
        return {
            "group_id": group.get("groupId"),
            "description": group.get("description"),
            "ips": [
                {
                    "ip": entry.get("ip"),
                    "mask": entry.get("mask"),
                    "description": entry.get("description"),
                }
                for entry in (group.get("ipList") or [])
            ],
        }


class OmadaTempRemovedSensor(OmadaGroupEntity, SensorEntity):
    """Nº de IPs quitadas temporalmente del grupo, con cuándo vuelve cada una."""

    _attr_icon = "mdi:timer-sand"
    _attr_name = "Quitadas temporalmente"

    @property
    def available(self) -> bool:
        # El dato es de HA: con el controlador caído, que es cuando una IP
        # puede no volver, tiene que seguir viéndose.
        return self._group is not None or bool(self._records)

    @property
    def _records(self) -> list[dict[str, Any]]:
        return self.coordinator.temporales.records(self._group_id)

    @property
    def native_value(self) -> int:
        return len(self._records)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        records = self._records
        # restore_at None = no vuelve sola, hasta pulsar «Volver a añadir».
        pending = sorted(r["restore_at"] for r in records if r["restore_at"])
        return {
            "ips": [
                {k: r[k] for k in ("ip", "mask", "description", "removed_at", "restore_at")}
                for r in records
            ],
            "next_restore": pending[0] if pending else None,
        }
