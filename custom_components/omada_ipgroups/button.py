"""Entidades `button`: disparan las acciones leyendo el estado de los campos
`text`/`select`/`number` de la propia integración (sin depender de helpers
externos)."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import OmadaApiError, OmadaEmptyGroupError
from .const import DEFAULT_TEMP_MINUTES, DOMAIN
from .coordinator import OmadaIPGroupsCoordinator
from .entity import OmadaGroupEntity, async_setup_group_entities, hub_device_info
from .select import parse_ip_from_option
from .util import parse_new_ipv4

if TYPE_CHECKING:
    from . import OmadaConfigEntry

# «Borrar este grupo» pide una segunda pulsación en este plazo (segundos).
CONFIRM_DELETE_SECONDS = 15
_monotonic = time.monotonic  # aparte para que las pruebas puedan mover el reloj


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OmadaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data

    async_add_entities([OmadaCreateGroupButton(entry, coordinator)])

    async_setup_group_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda group_id: (
            OmadaAddIpButton(coordinator, entry, group_id, "add_ip_button"),
            OmadaRemoveIpButton(coordinator, entry, group_id, "remove_ip_button"),
            OmadaTempRemoveIpButton(coordinator, entry, group_id, "temp_remove_button"),
            OmadaRestoreIpsButton(coordinator, entry, group_id, "restore_button"),
            OmadaDeleteGroupButton(coordinator, entry, group_id, "delete_group_button"),
        ),
    )


def _read_state(hass: HomeAssistant, domain: str, unique_id: str) -> str | None:
    """Lee el estado actual de una de nuestras propias entidades por su unique_id."""
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    if entity_id is None:
        return None
    state = hass.states.get(entity_id)
    return state.state if state else None


def _selected_ip(hass: HomeAssistant, entry: ConfigEntry, group_id: str) -> str:
    """IP elegida en el desplegable «IP a quitar» del grupo; error si no hay."""
    option = _read_state(hass, "select", f"{entry.entry_id}_{group_id}_remove_ip_select")
    if not option or option in ("unknown", "unavailable"):
        raise HomeAssistantError("Elige primero una IP en «IP a quitar»")
    return parse_ip_from_option(option)


async def _clear_text(hass: HomeAssistant, unique_id: str) -> None:
    entity_id = er.async_get(hass).async_get_entity_id("text", DOMAIN, unique_id)
    if entity_id:
        await hass.services.async_call(
            "text", "set_value", {"entity_id": entity_id, "value": ""}, blocking=True
        )


class OmadaAddIpButton(OmadaGroupEntity, ButtonEntity):
    _attr_icon = "mdi:plus-network"
    _attr_name = "Añadir IP"

    async def async_press(self) -> None:
        ip_unique = f"{self._entry.entry_id}_{self._group_id}_new_ip"
        desc_unique = f"{self._entry.entry_id}_{self._group_id}_new_ip_desc"
        text = _read_state(self.hass, "text", ip_unique)
        description = _read_state(self.hass, "text", desc_unique) or ""

        if not text:
            raise HomeAssistantError(
                "Escribe primero una IP en el campo 'IP a añadir' de este grupo"
            )
        # Se admite CIDR («10.0.0.0/24»); sin máscara, un solo equipo (/32).
        try:
            ip, mask = parse_new_ipv4(text)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        try:
            await self.coordinator.temporales.async_add_ip(self._group_id, ip, mask, description)
        except OmadaApiError as err:
            raise HomeAssistantError(f"Error añadiendo la IP: {err}") from err

        await _clear_text(self.hass, ip_unique)
        await _clear_text(self.hass, desc_unique)
        await self.coordinator.async_refresh()


class OmadaRemoveIpButton(OmadaGroupEntity, ButtonEntity):
    _attr_icon = "mdi:minus-network"
    _attr_name = "Quitar IP seleccionada"

    async def async_press(self) -> None:
        ip = _selected_ip(self.hass, self._entry, self._group_id)
        try:
            await self.coordinator.temporales.async_remove_for_good(self._group_id, ip)
        except OmadaEmptyGroupError as err:
            raise HomeAssistantError(str(err)) from err
        except OmadaApiError as err:
            raise HomeAssistantError(f"Error quitando la IP: {err}") from err
        await self.coordinator.async_refresh()


class OmadaTempRemoveIpButton(OmadaGroupEntity, ButtonEntity):
    """Quita la IP del desplegable «IP a quitar» y la guarda para devolverla."""

    _attr_icon = "mdi:timer-minus-outline"
    _attr_name = "Quitar temporalmente"

    async def async_press(self) -> None:
        ip = _selected_ip(self.hass, self._entry, self._group_id)
        minutes_unique = f"{self._entry.entry_id}_{self._group_id}_temp_minutes"
        try:
            minutes = int(float(_read_state(self.hass, "number", minutes_unique)))
        except (TypeError, ValueError):
            minutes = DEFAULT_TEMP_MINUTES

        await self.coordinator.temporales.async_remove(self._group_id, ip, minutes or None)
        await self.coordinator.async_refresh()


class OmadaRestoreIpsButton(OmadaGroupEntity, ButtonEntity):
    """Devuelve al grupo todas las IPs quitadas temporalmente de él."""

    _attr_icon = "mdi:restore"
    _attr_name = "Volver a añadir"

    async def async_press(self) -> None:
        await self.coordinator.temporales.async_restore(self._group_id)


class OmadaDeleteGroupButton(OmadaGroupEntity, ButtonEntity):
    _attr_icon = "mdi:folder-remove"
    _attr_name = "Borrar este grupo"

    _armed_until: float | None = None

    async def async_press(self) -> None:
        # Un botón no puede abrir un diálogo: la primera pulsación solo avisa
        # y la segunda, dentro del plazo, borra. El servicio delete_group
        # (automatizaciones) no pide confirmación.
        now = _monotonic()
        if self._armed_until is None or now > self._armed_until:
            self._armed_until = now + CONFIRM_DELETE_SECONDS
            name = (self._group or {}).get("name") or self._group_id
            raise HomeAssistantError(
                f"Para borrar el grupo «{name}», pulsa otra vez «Borrar este grupo» "
                f"antes de {CONFIRM_DELETE_SECONDS} s"
            )
        self._armed_until = None
        try:
            await self.coordinator.client.async_delete_ip_group(self._group_id)
        except OmadaApiError as err:
            raise HomeAssistantError(f"Error borrando el grupo: {err}") from err
        await self.coordinator.async_refresh()


class OmadaCreateGroupButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_icon = "mdi:folder-plus"
    _attr_name = "Crear grupo"

    def __init__(self, entry: ConfigEntry, coordinator: OmadaIPGroupsCoordinator) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_create_group_button"
        self._attr_device_info = hub_device_info(entry)

    async def async_press(self) -> None:
        base = self._entry.entry_id
        name_unique = f"{base}_new_group_name"
        ip_unique = f"{base}_new_group_ip"
        desc_unique = f"{base}_new_group_ip_desc"
        name = _read_state(self.hass, "text", name_unique)
        if not name:
            raise HomeAssistantError("Escribe primero un nombre en 'Nombre del nuevo grupo'")
        # Omada no admite grupos IP vacíos: el grupo se crea con su primera IP.
        text = _read_state(self.hass, "text", ip_unique)
        if not text:
            raise HomeAssistantError(
                "Escribe también una IP en 'IP del nuevo grupo': Omada no admite grupos vacíos"
            )
        try:
            ip, mask = parse_new_ipv4(text)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        description = _read_state(self.hass, "text", desc_unique) or ""

        try:
            await self._coordinator.client.async_create_ip_group(
                name=name,
                ip_list=[{"ip": ip, "mask": mask, "description": description}],
            )
        except OmadaApiError as err:
            raise HomeAssistantError(f"Error creando el grupo: {err}") from err

        for unique_id in (name_unique, ip_unique, desc_unique):
            await _clear_text(self.hass, unique_id)
        await self._coordinator.async_refresh()
