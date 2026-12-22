"""Config flow para Omada IP Groups (Open API oficial del controlador)."""
from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from .api import (
    OmadaAuthError,
    OmadaConnectionError,
    OmadaOpenApiClient,
    normalize_url,
    url_host_port,
)
from .const import (
    CONF_NOTIFY_ENTITY,
    CONF_OMADAC_ID,
    CONF_SITE_NAME,
    CONF_VERIFY_SSL,
    DEFAULT_SITE_NAME,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL, default="https://"): str,
        vol.Required(CONF_OMADAC_ID): str,
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): str,
        vol.Optional(CONF_SITE_NAME, default=DEFAULT_SITE_NAME): str,
        vol.Optional(CONF_VERIFY_SSL, default=DEFAULT_VERIFY_SSL): bool,
    }
)

# Como el alta, pero sin valores por defecto (el formulario sale relleno con
# los actuales, y lo que no se mande se conserva) y con el secret opcional:
# vacío, se mantiene el que había.
STEP_RECONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): str,
        vol.Required(CONF_OMADAC_ID): str,
        vol.Required(CONF_CLIENT_ID): str,
        vol.Optional(CONF_CLIENT_SECRET): str,
        vol.Optional(CONF_SITE_NAME): str,
        vol.Optional(CONF_VERIFY_SSL): bool,
    }
)

# Reautenticar: también al pasar de la v1 (usuario y contraseña) a la Open
# API, así que pide los cuatro datos de conexión.
STEP_REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): str,
        vol.Required(CONF_OMADAC_ID): str,
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): str,
    }
)

# Configurar: a quién avisar si una IP no puede volver a su grupo.
OPTIONS_SCHEMA = vol.Schema(
    {vol.Optional(CONF_NOTIFY_ENTITY): EntitySelector(EntitySelectorConfig(domain="notify"))}
)

# Lo que nunca se sugiere en un formulario ya relleno.
_SECRETS = {CONF_CLIENT_SECRET}


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    """Quita espacios y deja la URL como https://host[:puerto]."""
    cleaned = {k: v.strip() if isinstance(v, str) else v for k, v in data.items()}
    if cleaned.get(CONF_URL):
        cleaned[CONF_URL] = normalize_url(cleaned[CONF_URL])
    return cleaned


def _unique_id(url: str, site_name: str) -> str:
    # Mismo formato que la v1 («host:puerto:site»): la entrada de casa
    # conserva el suyo.
    host, port = url_host_port(url)
    return f"{host}:{port}:{site_name}"


def _title(url: str) -> str:
    return f"Omada IP Groups ({url_host_port(url)[0]})"


async def _validate_input(data: dict[str, Any]) -> str:
    """Pide un token y resuelve el site contra el controlador real.

    Devuelve el nombre del site que se usará: si el indicado no existe (o no
    se indicó), el cliente usa el primero, y es ese el que hay que guardar.
    """
    client = OmadaOpenApiClient(
        url=data[CONF_URL],
        omadac_id=data[CONF_OMADAC_ID],
        client_id=data[CONF_CLIENT_ID],
        client_secret=data[CONF_CLIENT_SECRET],
        site_name=data.get(CONF_SITE_NAME, ""),
        verify_ssl=data.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
    )
    try:
        await client.async_setup()
    finally:
        await client.async_close()
    return client.site_name or data.get(CONF_SITE_NAME, "")


class OmadaIPGroupsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow de Omada IP Groups."""

    # 2 = Open API (v0.5.0). Las entradas de la 1 (usuario y contraseña) se
    # migran en async_migrate_entry y piden los datos nuevos al arrancar.
    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OmadaIPGroupsOptionsFlow:
        return OmadaIPGroupsOptionsFlow()

    async def _async_validate(self, data: dict[str, Any]) -> tuple[str | None, dict[str, str]]:
        """Prueba los datos contra el controlador: (site real, errores)."""
        try:
            return await _validate_input(data), {}
        except OmadaAuthError:
            return None, {"base": "invalid_auth"}
        except OmadaConnectionError:
            return None, {"base": "cannot_connect"}
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Error inesperado validando la configuración")
            return None, {"base": "unknown"}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _clean(user_input)
            site_name, errors = await self._async_validate(user_input)
            if not errors:
                user_input = {**user_input, CONF_SITE_NAME: site_name}
                self._async_abort_entries_match(
                    {CONF_URL: user_input[CONF_URL], CONF_SITE_NAME: site_name}
                )
                await self.async_set_unique_id(_unique_id(user_input[CONF_URL], site_name))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=_title(user_input[CONF_URL]), data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cambia los datos de conexión sin borrar la entrada (ni sus entidades)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _clean(user_input)
            data = {**entry.data, **user_input}
            if not user_input.get(CONF_CLIENT_SECRET):
                data[CONF_CLIENT_SECRET] = entry.data.get(CONF_CLIENT_SECRET, "")
            site_name, errors = await self._async_validate(data)
            if not errors:
                data[CONF_SITE_NAME] = site_name
                unique_id = _unique_id(data[CONF_URL], site_name)
                if any(
                    other.unique_id == unique_id
                    for other in self._async_current_entries(include_ignore=False)
                    if other.entry_id != entry.entry_id
                ):
                    return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry, unique_id=unique_id, title=_title(data[CONF_URL]), data=data
                )

        suggested = {k: v for k, v in entry.data.items() if k not in _SECRETS}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(STEP_RECONFIGURE_SCHEMA, suggested),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """El controlador rechaza las credenciales, o faltan (entrada de la v1)."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _clean(user_input)
            data = {**entry.data, **user_input}
            site_name, errors = await self._async_validate(data)
            if not errors:
                # El unique_id no se toca: es el de la entrada de siempre.
                return self.async_update_reload_and_abort(
                    entry, data={**data, CONF_SITE_NAME: site_name}
                )

        suggested = {k: v for k, v in entry.data.items() if k not in _SECRETS}
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(STEP_REAUTH_SCHEMA, suggested),
            errors=errors,
            description_placeholders={"url": entry.data.get(CONF_URL, "")},
        )


class OmadaIPGroupsOptionsFlow(config_entries.OptionsFlow):
    """Configurar: los avisos. No recarga nada, se leen al ir a avisar."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
