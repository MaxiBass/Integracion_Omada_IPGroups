"""Coordinator para sondear los grupos IP del controlador Omada."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import OmadaApiError, OmadaAuthError, OmadaOpenApiClient
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN

if TYPE_CHECKING:
    from .temporal import TemporaryRemovals

_LOGGER = logging.getLogger(__name__)

# Sondeos seguidos con las credenciales rechazadas antes de pedir otras: uno
# suelto puede ser el controlador arrancando.
AUTH_FAILURES_TO_REAUTH = 3


class OmadaIPGroupsCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Mantiene en caché los grupos IP, indexados por id de grupo."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: OmadaOpenApiClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        # Lo crea async_setup_entry tras el primer sondeo (ver temporal.py).
        self.temporales: TemporaryRemovals | None = None
        self._auth_failures = 0

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            groups = await self.client.async_get_ip_groups()
        except OmadaAuthError as err:
            # No se da ConfigEntryAuthFailed: pararía el sondeo, y si el
            # controlador vuelve a aceptarlas no se arreglaría solo.
            self._auth_failures += 1
            if self._auth_failures == AUTH_FAILURES_TO_REAUTH:
                self.config_entry.async_start_reauth(self.hass)
            raise UpdateFailed(f"Error consultando grupos IP: {err}") from err
        except OmadaApiError as err:
            raise UpdateFailed(f"Error consultando grupos IP: {err}") from err
        self._auth_failures = 0
        return {group["groupId"]: group for group in groups}
