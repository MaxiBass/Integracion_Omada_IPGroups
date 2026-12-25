"""Integración Omada IP Groups: gestión de grupos IP del controlador Omada local."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_HOST,
    CONF_PORT,
    CONF_URL,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .api import (
    REQUEST_TIMEOUT,
    OmadaApiError,
    OmadaAuthError,
    OmadaEmptyGroupError,
    OmadaOpenApiClient,
)
from .coordinator import OmadaIPGroupsCoordinator
from .const import (
    ATTR_DESCRIPTION,
    ATTR_GROUP_ID,
    ATTR_IP,
    ATTR_IPS,
    ATTR_MASK,
    ATTR_MINUTES,
    ATTR_NAME,
    CONF_OMADAC_ID,
    CONF_SITE_NAME,
    CONF_VERIFY_SSL,
    DOMAIN,
    MAX_TEMP_MINUTES,
    SERVICE_ADD_IP,
    SERVICE_CREATE_GROUP,
    SERVICE_DELETE_GROUP,
    SERVICE_REMOVE_IP,
    SERVICE_REMOVE_IP_TEMPORARILY,
    SERVICE_RESTORE_IPS,
    SERVICE_UPDATE_GROUP,
)
from .entity import hub_device_info
from .temporal import (
    STORAGE_VERSION,
    TemporaryRemovals,
    async_dismiss_notification,
    storage_key,
)
from .util import ip_only, ip_with_mask

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "text", "select", "number", "button"]

type OmadaConfigEntry = ConfigEntry[OmadaIPGroupsCoordinator]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_MASK = vol.All(vol.Coerce(int), vol.Range(min=1, max=32))

# La IP admite CIDR («10.0.0.0/24»): ip_with_mask separa la máscara.
IP_ENTRY_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_IP): cv.string,
            vol.Optional(ATTR_MASK): _MASK,
            vol.Optional(ATTR_DESCRIPTION, default=""): cv.string,
        }
    ),
    ip_with_mask,
)

# Omada no admite grupos IP vacíos (DECISIONES §13).
_AL_MENOS_UNA_IP = vol.Length(min=1, msg="Un grupo IP necesita al menos una IP")

SERVICE_CREATE_GROUP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_NAME): cv.string,
        vol.Required(ATTR_IPS): vol.All(cv.ensure_list, [IP_ENTRY_SCHEMA], _AL_MENOS_UNA_IP),
        vol.Optional(ATTR_DESCRIPTION, default=""): cv.string,
    }
)

SERVICE_UPDATE_GROUP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_GROUP_ID): cv.string,
        vol.Required(ATTR_NAME): cv.string,
        vol.Required(ATTR_IPS): vol.All(cv.ensure_list, [IP_ENTRY_SCHEMA], _AL_MENOS_UNA_IP),
        # Sin valor por defecto: si no se indica, se conserva la del grupo.
        vol.Optional(ATTR_DESCRIPTION): cv.string,
    }
)

SERVICE_DELETE_GROUP_SCHEMA = vol.Schema({vol.Required(ATTR_GROUP_ID): cv.string})

SERVICE_ADD_IP_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_GROUP_ID): cv.string,
            vol.Required(ATTR_IP): cv.string,
            vol.Optional(ATTR_MASK): _MASK,
            vol.Optional(ATTR_DESCRIPTION, default=""): cv.string,
        }
    ),
    ip_with_mask,
)

SERVICE_REMOVE_IP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_GROUP_ID): cv.string,
        vol.Required(ATTR_IP): ip_only,
    }
)

SERVICE_REMOVE_IP_TEMPORARILY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_GROUP_ID): cv.string,
        vol.Required(ATTR_IP): ip_only,
        # Sin minutos (o 0), la IP no vuelve sola: hay que llamar a restore_ips.
        vol.Optional(ATTR_MINUTES, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=MAX_TEMP_MINUTES)
        ),
    }
)

SERVICE_RESTORE_IPS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_GROUP_ID): cv.string,
        vol.Optional(ATTR_IP): ip_only,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Registra los servicios una sola vez, haya o no entradas cargadas."""
    _async_register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: OmadaConfigEntry) -> bool:
    """v1 (API interna con usuario y contraseña) -> v2 (Open API).

    Se conserva la MISMA entrada: los unique_id de las entidades llevan su
    entry_id, así que borrarla y darla de alta otra vez las duplicaría. Se
    quedan la URL, el site y el SSL; el usuario y la contraseña se borran
    (ya no sirven). Faltan el omadacId, el client id y el secret: al
    arrancar, async_setup_entry los pide con el formulario de reautenticar.
    """
    if entry.version > 2:
        return False  # una versión más nueva: no se sabe bajar
    if entry.version == 1:
        old = entry.data
        port = old.get(CONF_PORT, 443)
        url = f"https://{old[CONF_HOST]}" + ("" if port == 443 else f":{port}")
        hass.config_entries.async_update_entry(
            entry,
            data={
                CONF_URL: url,
                CONF_SITE_NAME: old.get(CONF_SITE_NAME, ""),
                CONF_VERIFY_SSL: old.get(CONF_VERIFY_SSL, False),
            },
            version=2,
        )
        _LOGGER.info("Entrada migrada a la Open API: faltan las credenciales")
    return True


async def _async_connect(hass: HomeAssistant, entry: OmadaConfigEntry) -> OmadaIPGroupsCoordinator:
    """Conecta con el controlador y hace el primer sondeo."""
    data = entry.data
    if not all(data.get(key) for key in (CONF_OMADAC_ID, CONF_CLIENT_ID, CONF_CLIENT_SECRET)):
        # Recién migrada desde la v1 (o datos incompletos): HA muestra
        # «Reautenticar» y pide los datos de la Open API.
        raise ConfigEntryAuthFailed("Faltan los datos de la Open API de Omada")

    def session_factory() -> aiohttp.ClientSession:
        # La suelta el cliente con detach() (async_close): auto_cleanup=False.
        return async_create_clientsession(
            hass,
            verify_ssl=data[CONF_VERIFY_SSL],
            auto_cleanup=False,
            timeout=REQUEST_TIMEOUT,
        )

    client = OmadaOpenApiClient(
        url=data[CONF_URL],
        omadac_id=data[CONF_OMADAC_ID],
        client_id=data[CONF_CLIENT_ID],
        client_secret=data[CONF_CLIENT_SECRET],
        site_name=data.get(CONF_SITE_NAME, ""),
        verify_ssl=data[CONF_VERIFY_SSL],
        session_factory=session_factory,
    )

    try:
        await client.async_setup()
    except OmadaAuthError as err:
        await client.async_close()
        # Sin reintentos (acumularían intentos fallidos en el controlador); HA
        # avisa y pide los datos nuevos (config_flow, reauth).
        raise ConfigEntryAuthFailed(f"El controlador Omada rechaza las credenciales: {err}") from err
    except OmadaApiError as err:
        # Controlador apagado, reiniciándose o aún arrancando (p. ej. si tras
        # un corte de luz HA arranca antes que él): HA reintenta solo.
        await client.async_close()
        raise ConfigEntryNotReady(f"No se pudo conectar al controlador Omada: {err}") from err

    if client.site_name and client.site_name != data.get(CONF_SITE_NAME):
        # El site configurado no existe y el cliente ha usado el primero. Se
        # fija el real: así no se avisa en cada arranque y, si algún día se
        # crea otro site, la integración no cambia de site sin avisar.
        _LOGGER.info("Se guarda el site '%s' en lugar de '%s'", client.site_name, data.get(CONF_SITE_NAME))
        hass.config_entries.async_update_entry(
            entry, data={**data, CONF_SITE_NAME: client.site_name}
        )

    coordinator = OmadaIPGroupsCoordinator(hass, entry, client)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await client.async_close()
        raise
    return coordinator


async def async_setup_entry(hass: HomeAssistant, entry: OmadaConfigEntry) -> bool:
    """Configura una entrada de Omada IP Groups."""
    # Las IPs quitadas temporalmente se leen antes de conectar: si no se puede,
    # hay que avisar de las que se quedan fuera de su grupo.
    temporales = TemporaryRemovals(hass, entry)
    await temporales.async_load()
    try:
        coordinator = await _async_connect(hass, entry)
    except (ConfigEntryAuthFailed, ConfigEntryNotReady) as err:
        await temporales.async_report_setup_failed(err)
        raise

    # Si alguna debía haber vuelto mientras HA estaba apagado, vuelve ahora.
    coordinator.temporales = temporales
    temporales.async_start(coordinator)

    entry.runtime_data = coordinator

    # El dispositivo del controlador va antes que las entidades: los de cada
    # grupo lo referencian por su id de registro (ver entity.py). Se pasa el
    # DeviceInfo tal cual: desde HA 2026.12 desempaquetarlo (**info) está
    # obsoleto, porque es una dataclass (DECISIONES §12).
    dr.async_get(hass).async_get_or_create_from_info(
        config_entry_id=entry.entry_id, device_info=hub_device_info(entry)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OmadaConfigEntry) -> bool:
    """Descarga una entrada de Omada IP Groups."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = entry.runtime_data
        coordinator.temporales.async_unload()
        await coordinator.client.async_close()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: OmadaConfigEntry) -> None:
    """Al borrar la integración, avisa de las IPs que se quedan fuera de su grupo.

    Ya no habrá quien las devuelva (una entrada nueva no hereda el registro),
    así que hay que volver a añadirlas a mano.
    """
    async_dismiss_notification(hass, entry.entry_id)
    store: Store[dict] = Store(hass, STORAGE_VERSION, storage_key(entry.entry_id))
    stored = await store.async_load() or {}
    pending = [
        f"- {record['ip']}" + (f" ({record['description']})" if record.get("description") else "")
        for records in stored.get("groups", {}).values()
        for record in records.values()
    ]
    if pending:
        persistent_notification.async_create(
            hass,
            "Se ha borrado la integración con estas IPs quitadas temporalmente de "
            "su grupo, y ya no volverán solas. Añádelas a mano si hace falta:\n"
            + "\n".join(pending),
            title="Omada IP Groups: IPs fuera de su grupo",
            notification_id=f"{DOMAIN}_{entry.entry_id}_temporales",
        )
    await store.async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: OmadaConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Deja eliminar desde HA el dispositivo de un grupo que ya no existe.

    Al borrar un grupo, su dispositivo y sus entidades se quedan como no
    disponibles; sin esto no había forma de quitarlos.
    """
    coordinator: OmadaIPGroupsCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return False
    alive = {(DOMAIN, entry.entry_id)} | {
        (DOMAIN, f"{entry.entry_id}_{group_id}") for group_id in coordinator.data or {}
    }
    return not device.identifiers & alive


def _get_first_coordinator(hass: HomeAssistant) -> OmadaIPGroupsCoordinator:
    """Devuelve el coordinator de la (única) entrada cargada.

    Si en el futuro se soporta más de un controlador, los servicios deberán
    aceptar un selector de config_entry; por ahora se asume uno solo.
    """
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError("No hay ninguna entrada de Omada IP Groups cargada")
    return entries[0].runtime_data


def _client_service(
    action: Callable[[OmadaIPGroupsCoordinator, dict[str, Any]], Awaitable[Any]], error: str
) -> Callable[[ServiceCall], Awaitable[None]]:
    """Manejador de servicio: hace la acción, traduce el error y refresca."""

    async def handler(call: ServiceCall) -> None:
        coordinator = _get_first_coordinator(call.hass)
        try:
            await action(coordinator, dict(call.data))
        except OmadaEmptyGroupError as err:
            raise HomeAssistantError(str(err)) from err
        except OmadaApiError as err:
            raise HomeAssistantError(f"{error}: {err}") from err
        await coordinator.async_refresh()

    return handler


def _async_register_services(hass: HomeAssistant) -> None:
    """Solo para administradores: cambian quién tiene Internet. A las
    automatizaciones no les afecta (sus llamadas no llevan usuario)."""
    client_services = {
        SERVICE_CREATE_GROUP: (
            lambda c, d: c.client.async_create_ip_group(
                name=d[ATTR_NAME], ip_list=d[ATTR_IPS], description=d.get(ATTR_DESCRIPTION, "")
            ),
            "Error creando grupo IP",
            SERVICE_CREATE_GROUP_SCHEMA,
        ),
        SERVICE_UPDATE_GROUP: (
            lambda c, d: c.client.async_update_ip_group(
                group_id=d[ATTR_GROUP_ID],
                name=d[ATTR_NAME],
                ip_list=d[ATTR_IPS],
                description=d.get(ATTR_DESCRIPTION),
            ),
            "Error actualizando grupo IP",
            SERVICE_UPDATE_GROUP_SCHEMA,
        ),
        SERVICE_DELETE_GROUP: (
            lambda c, d: c.client.async_delete_ip_group(d[ATTR_GROUP_ID]),
            "Error borrando grupo IP",
            SERVICE_DELETE_GROUP_SCHEMA,
        ),
        SERVICE_ADD_IP: (
            lambda c, d: c.temporales.async_add_ip(
                d[ATTR_GROUP_ID], d[ATTR_IP], d[ATTR_MASK], d.get(ATTR_DESCRIPTION, "")
            ),
            "Error añadiendo IP al grupo",
            SERVICE_ADD_IP_SCHEMA,
        ),
        SERVICE_REMOVE_IP: (
            lambda c, d: c.temporales.async_remove_for_good(d[ATTR_GROUP_ID], d[ATTR_IP]),
            "Error quitando IP del grupo",
            SERVICE_REMOVE_IP_SCHEMA,
        ),
    }
    for service, (action, error, schema) in client_services.items():
        async_register_admin_service(
            hass, DOMAIN, service, _client_service(action, error), schema=schema
        )

    # Estos dos ya dan HomeAssistantError claros (temporal.py).
    async def handle_remove_ip_temporarily(call: ServiceCall) -> None:
        coordinator = _get_first_coordinator(hass)
        await coordinator.temporales.async_remove(
            call.data[ATTR_GROUP_ID], call.data[ATTR_IP], call.data[ATTR_MINUTES] or None
        )
        await coordinator.async_refresh()

    async def handle_restore_ips(call: ServiceCall) -> None:
        coordinator = _get_first_coordinator(hass)
        await coordinator.temporales.async_restore(
            call.data[ATTR_GROUP_ID], call.data.get(ATTR_IP)
        )

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_IP_TEMPORARILY,
        handle_remove_ip_temporarily,
        schema=SERVICE_REMOVE_IP_TEMPORARILY_SCHEMA,
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_RESTORE_IPS, handle_restore_ips, schema=SERVICE_RESTORE_IPS_SCHEMA
    )
