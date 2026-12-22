"""IPs quitadas de un grupo temporalmente, para volver a añadirlas después.

Caso de uso: un grupo que bloquea Internet (por una regla ACL de Omada) y un
dispositivo que necesita salir un rato, p. ej. para actualizar su firmware.
Se le saca del grupo y luego se le vuelve a meter tal como estaba.

Cada IP quitada se guarda en disco con su máscara y su descripción, así que
un reinicio de HA no hace perder qué hay que devolver. Si se quitó con
límite de tiempo, vuelve sola al cumplirse; si en ese momento no puede (el
controlador no responde, el grupo está lleno...), se reintenta cada minuto
hasta que entre y, a los 5 minutos, se avisa (DECISIONES §14).

Añadir o quitar una IP del todo también pasa por aquí: lo primero no puede
ocupar el hueco de una que tiene que volver, y lo segundo cancela su vuelta.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api import (
    EMPTY_GROUP_MESSAGE,
    OmadaApiError,
    OmadaAuthError,
    OmadaConnectionError,
    OmadaGroupFullError,
    OmadaGroupNotFoundError,
)
from .const import CONF_NOTIFY_ENTITY, DOMAIN

if TYPE_CHECKING:
    from .coordinator import OmadaIPGroupsCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
RETRY_DELAY = 60  # segundos entre reintentos si el controlador no responde
# Cuánto se espera, pasada la hora de volver, antes de avisar: un reinicio del
# controlador dura un par de minutos y se arregla solo con los reintentos.
LATE_MARGIN = timedelta(minutes=5)

# Por entrada, el texto de la notificación que está puesta. Solo se vuelve a
# crear si cambia: quien la descarte no la ve volver con cada reintento.
_NOTIFICATIONS: HassKey[dict[str, str]] = HassKey(f"{DOMAIN}_no_vuelven")


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.temporales"


def _restore_time(record: dict[str, Any]) -> datetime | None:
    """Cuándo tiene que volver; None si no vuelve sola o no se entiende."""
    try:
        when = dt_util.parse_datetime(record.get("restore_at") or "")
    except ValueError:
        return None
    return when if when is not None and when.tzinfo is not None else None


def _is_late(record: dict[str, Any]) -> bool:
    when = _restore_time(record)
    return when is not None and dt_util.utcnow() - when >= LATE_MARGIN


def _name(record: dict[str, Any]) -> str:
    description = record.get("description")
    return f"{record['ip']} ({description})" if description else record["ip"]


def _reason(err: BaseException) -> str:
    """Por qué no puede volver, dicho para el aviso."""
    while err.__cause__ is not None and not isinstance(err, OmadaApiError):
        err = err.__cause__
    if isinstance(err, (OmadaAuthError, ConfigEntryAuthFailed)):
        return "el controlador no acepta las credenciales de la integración, hay que cambiarlas"
    if isinstance(err, OmadaConnectionError):
        return "el controlador no responde"
    if isinstance(err, OmadaGroupFullError):
        return "el grupo está lleno (Omada admite 16 IPs por grupo). Quita una y volverá sola"
    if isinstance(err, OmadaGroupNotFoundError):
        return "el controlador no muestra ese grupo"
    if isinstance(err, OmadaApiError):
        return f"el controlador no lo acepta: {err}"
    return f"error inesperado ({type(err).__name__}), el detalle está en el registro"


def _plain(text: str) -> str:
    """Sin los caracteres que Telegram toma por formato: rechaza el mensaje
    entero si uno se queda sin pareja, y las descripciones los suelen llevar."""
    for char, other in (("_", " "), ("*", ""), ("`", "'"), ("[", "("), ("]", ")")):
        text = text.replace(char, other)
    return text


@callback
def async_dismiss_notification(hass: HomeAssistant, entry_id: str) -> None:
    """Quita la notificación de IPs que no pueden volver, si está puesta."""
    if hass.data.setdefault(_NOTIFICATIONS, {}).pop(entry_id, None):
        persistent_notification.async_dismiss(hass, f"{DOMAIN}_{entry_id}_no_vuelven")


class TemporaryRemovals:
    """Registro de las IPs que están fuera de su grupo temporalmente."""

    _coordinator: OmadaIPGroupsCoordinator  # lo pone async_start

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, storage_key(entry.entry_id))
        # group_id -> ip -> {ip, mask, description, group_name, removed_at,
        # restore_at} y `notified` si ya se avisó de que no podía volver
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._timers: dict[tuple[str, str], CALLBACK_TYPE] = {}
        # (group_id, ip) que no pueden volver -> por qué
        self._stuck: dict[tuple[str, str], str] = {}
        self._unloaded = False
        # Quitar, devolver y olvidar una IP, de uno en uno: si no, quitarla del
        # todo mientras está volviendo la dejaría dentro.
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Lee el registro. No programa ninguna vuelta: eso es async_start."""
        stored = await self._store.async_load() or {}
        self._data = stored.get("groups", {})

    @callback
    def async_start(self, coordinator: OmadaIPGroupsCoordinator) -> None:
        """Con el controlador ya conectado, programa las vueltas pendientes."""
        self._coordinator = coordinator
        # La que pusiera un arranque fallido: si alguna sigue sin poder
        # volver, el reintento de ahora la pone otra vez.
        async_dismiss_notification(self._hass, self._entry.entry_id)
        for group_id, records in self._data.items():
            for ip in records:
                self._schedule(group_id, ip)

    @callback
    def async_unload(self) -> None:
        """Cancela los temporizadores; lo guardado en disco se queda."""
        self._unloaded = True
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()

    def records(self, group_id: str) -> list[dict[str, Any]]:
        return list(self._data.get(group_id, {}).values())

    def all_records(self) -> dict[str, list[dict[str, Any]]]:
        """Todas, también las de grupos que ya no existen."""
        return {group_id: list(records.values()) for group_id, records in self._data.items()}

    # ------------------------------------------------------------------

    async def async_remove(self, group_id: str, ip: str, minutes: int | None) -> None:
        """Saca una IP del grupo y la apunta para devolverla después.

        Con `minutes` (> 0) vuelve sola pasado ese tiempo; sin él, solo al
        llamar a async_restore. Si ya estaba fuera, cambia el plazo.
        """
        async with self._lock:
            await self._async_remove_locked(group_id, ip, minutes)

    async def _async_remove_locked(self, group_id: str, ip: str, minutes: int | None) -> None:
        client = self._coordinator.client
        try:
            group = await client.async_get_ip_group(group_id)
        except OmadaApiError as err:
            raise HomeAssistantError(f"Error leyendo el grupo: {err}") from err
        entry = next((e for e in group.get("ipList") or [] if e.get("ip") == ip), None)
        now = dt_util.utcnow()
        restore_at = (now + timedelta(minutes=minutes)).isoformat() if minutes else None
        if entry is None and (record := self._data.get(group_id, {}).get(ip)):
            record["restore_at"] = restore_at
            record.pop("notified", None)
            await self._async_save()
            self._schedule(group_id, ip)
            self._coordinator.async_update_listeners()
            return
        if entry is None:
            raise HomeAssistantError(f"La IP {ip} no está en el grupo {group.get('name')}")
        if len(group.get("ipList") or []) <= 1:
            # Omada no admite grupos IP vacíos: ni se apunta ni se pide nada.
            raise HomeAssistantError(EMPTY_GROUP_MESSAGE)

        record = {
            "ip": ip,
            "mask": entry.get("mask", 32),
            "description": entry.get("description") or "",
            "group_name": group.get("name") or group_id,
            "removed_at": now.isoformat(),
            "restore_at": restore_at,
        }
        # Se apunta antes de quitarla: si HA se cayera justo después de la
        # petición, la IP seguiría constando como pendiente de devolver.
        self._data.setdefault(group_id, {})[ip] = record
        await self._async_save()
        try:
            await client.async_remove_ip(group_id, ip)
        except OmadaApiError as err:
            if not await self._async_is_out(group_id, ip, err, bool(minutes)):
                await self._async_forget(group_id, ip)
                raise HomeAssistantError(f"Error quitando la IP: {err}") from err
            # Puede haber salido aunque la respuesta se perdiera: el apunte se
            # queda y la vuelta se programa. Si no salió, volver no hace nada.
            self._schedule(group_id, ip)
            self._coordinator.async_update_listeners()
            raise HomeAssistantError(
                f"No se sabe si {ip} ha salido del grupo ({err}). Por si acaso queda apuntada"
                + (" y volverá a su hora" if minutes else ": pulsa «Volver a añadir» al acabar")
            ) from err

        self._schedule(group_id, ip)
        self._coordinator.async_update_listeners()

    async def _async_is_out(
        self, group_id: str, ip: str, err: OmadaApiError, comes_back: bool
    ) -> bool:
        """Tras un error al quitarla, si está fuera del grupo o puede estarlo."""
        try:
            group = await self._coordinator.client.async_get_ip_group(group_id)
        except OmadaApiError:
            return True
        if not any(e.get("ip") == ip for e in group.get("ipList") or []):
            return True
        # Sigue dentro, pero sin respuesta aún podría aplicarse. Con hora de
        # volver el apunte no estorba; sin ella se quedaría para siempre.
        return comes_back and isinstance(err, OmadaConnectionError)

    async def async_add_ip(
        self, group_id: str, ip: str, mask: int = 32, description: str = ""
    ) -> None:
        """Añade una IP al grupo sin ocupar el hueco de las que van a volver."""
        pending = self._data.get(group_id, {})
        reserved = 0 if ip in pending else sum(1 for r in pending.values() if r.get("restore_at"))
        await self._coordinator.client.async_add_ip(
            group_id, ip, mask=mask, description=description, reserved=reserved
        )

    async def async_remove_for_good(self, group_id: str, ip: str) -> None:
        """Quita una IP del grupo del todo: si estaba fuera un rato, ya no vuelve."""
        async with self._lock:
            pending = ip in self._data.get(group_id, {})
            try:
                await self._coordinator.client.async_remove_ip(group_id, ip)
            except OmadaGroupNotFoundError:
                if not pending:
                    raise
            if pending:
                await self._async_forget(group_id, ip)
                self._coordinator.async_update_listeners()

    async def async_restore(self, group_id: str, ip: str | None = None) -> None:
        """Devuelve al grupo una IP quitada temporalmente, o todas las del grupo."""
        pending = self._data.get(group_id, {})
        if ip is not None and ip not in pending:
            raise HomeAssistantError(f"La IP {ip} no está quitada temporalmente de este grupo")
        if not pending:
            raise HomeAssistantError("No hay ninguna IP quitada temporalmente en este grupo")
        for one in [ip] if ip is not None else list(pending):
            try:
                await self._async_restore_one(group_id, one)
            except OmadaApiError as err:
                raise HomeAssistantError(f"Error volviendo a añadir {one}: {err}") from err

    # ------------------------------------------------------------------

    async def _async_restore_one(self, group_id: str, ip: str) -> None:
        async with self._lock:
            record = self._data.get(group_id, {}).get(ip)
            if record is None:
                return  # la han quitado del todo mientras esperaba
            client = self._coordinator.client
            # async_add_ip no duplica: si alguien la volvió a añadir a mano,
            # no hace nada y aquí solo se borra el apunte.
            await client.async_add_ip(
                group_id, ip, mask=record["mask"], description=record["description"]
            )
            # El apunte solo se borra si la IP consta de verdad en el grupo:
            # si no, se perdería para siempre (lo que pasaba cuando dos
            # cambios a la vez se pisaban).
            group = await client.async_get_ip_group(group_id)
            if not any(e.get("ip") == ip for e in group.get("ipList") or []):
                raise OmadaApiError(f"la IP {ip} no consta en el grupo tras añadirla")
            await self._async_forget(group_id, ip)
        self._coordinator.async_update_listeners()
        await self._coordinator.async_refresh()
        if record.get("notified"):
            await self._async_send(f"✅ Omada: {_name(record)} ya ha vuelto a su grupo.")

    @callback
    def _schedule(self, group_id: str, ip: str) -> None:
        self._cancel(group_id, ip)
        record = self._data[group_id][ip]
        restore_at = record.get("restore_at")
        if not restore_at:
            return
        when = _restore_time(record)
        if when is None:
            # Fichero tocado a mano o roto: no debe impedir cargar la
            # integración. Se descarta la hora (no la IP) y se devuelve ya,
            # que es lo prudente si el grupo bloquea Internet.
            _LOGGER.warning(
                "Hora de vuelta no válida para la IP %s (%r): se devuelve ya", ip, restore_at
            )
            when = dt_util.utcnow()
            record["restore_at"] = when.isoformat()
        # Si ya pasó (HA estaba apagado), se dispara enseguida.
        self._timers[(group_id, ip)] = async_track_point_in_utc_time(
            self._hass, partial(self._async_expired, group_id, ip), when
        )

    async def _async_expired(self, group_id: str, ip: str, _now: datetime) -> None:
        self._timers.pop((group_id, ip), None)
        if ip not in self._data.get(group_id, {}):
            return
        try:
            await self._async_restore_one(group_id, ip)
        except Exception as err:  # noqa: BLE001 - nunca perder el reintento
            if self._unloaded:
                # Recargada a medias: de esta IP ya se encarga la carga nueva.
                return
            if (
                isinstance(err, OmadaGroupNotFoundError)
                and err.others
                and _is_late(self._data.get(group_id, {}).get(ip, {}))
            ):
                # Salen los demás grupos y este lleva 5 minutos sin salir: lo
                # han borrado. Una lectura suelta sin él no basta (§15).
                _LOGGER.warning(
                    "El grupo %s ya no existe: no se puede devolver la IP %s, se olvida",
                    group_id,
                    ip,
                )
                record = self._data[group_id][ip]
                await self._async_forget(group_id, ip)
                self._coordinator.async_update_listeners()
                await self._async_report_lost(group_id, record)
                return
            if isinstance(err, OmadaApiError):
                _LOGGER.warning(
                    "No se pudo devolver la IP %s a su grupo (%s); se reintenta en %s s",
                    ip,
                    err,
                    RETRY_DELAY,
                )
            else:
                _LOGGER.exception(
                    "Error inesperado devolviendo la IP %s a su grupo; se reintenta en %s s",
                    ip,
                    RETRY_DELAY,
                )
            if ip in self._data.get(group_id, {}):
                self._timers[(group_id, ip)] = async_call_later(
                    self._hass, RETRY_DELAY, partial(self._async_expired, group_id, ip)
                )
                if _is_late(self._data[group_id][ip]):
                    self._stuck[(group_id, ip)] = _reason(err)
                    await self._async_report_stuck()
        else:
            _LOGGER.info("IP %s devuelta a su grupo al acabar el tiempo", ip)

    # ------------------------------------------------------------------
    # Avisos: una notificación en HA, que se quita sola cuando todas han
    # vuelto, y un mensaje por la entidad elegida en Configurar, si la hay.

    async def async_report_setup_failed(self, err: Exception) -> None:
        """La integración no ha podido arrancar: avisa de las IPs que deja fuera.

        Si el controlador no responde, HA lo vuelve a intentar solo y basta
        con las que ya van con retraso. Si lo que no vale son las
        credenciales no hay más intentos hasta que alguien las cambie, así que
        cuentan todas las que tienen hora de volver.
        """
        try:
            stopped = isinstance(err, ConfigEntryAuthFailed)
            for group_id, records in self._data.items():
                for ip, record in records.items():
                    if _is_late(record) or (stopped and _restore_time(record)):
                        self._stuck[(group_id, ip)] = _reason(err)
            if self._stuck:
                await self._async_report_stuck()
        except Exception:  # noqa: BLE001 - sin esto HA no reintentaría el arranque
            _LOGGER.exception("Error inesperado avisando de las IPs que siguen fuera de su grupo")

    async def _async_report_stuck(self) -> None:
        self._update_notification()
        pending = [
            (group_id, ip)
            for group_id, ip in self._stuck
            if not self._data[group_id][ip].get("notified")
        ]
        if not pending or not self._entry.options.get(CONF_NOTIFY_ENTITY):
            return
        records = [self._data[group_id][ip] for group_id, ip in pending]
        message = (
            "\n".join(f"⚠️ Omada: {self._describe(*key)}" for key in pending)
            + "\nMientras tanto, si ese grupo corta Internet, lo tiene."
        )
        # Se marcan antes de mandarlo, por si otra falla mientras tanto.
        for record in records:
            record["notified"] = True
        if await self._async_send(message):
            await self._async_save()  # tras un reinicio no se repite
        else:  # otra vez en el próximo reintento
            for record in records:
                record.pop("notified", None)

    async def _async_report_lost(self, group_id: str, record: dict[str, Any]) -> None:
        """El grupo ya no existe: la IP no vuelve, y ya no se reintenta."""
        message = (
            f"El grupo «{record.get('group_name') or group_id}» ya no existe, así que "
            f"{_name(record)}, que estaba fuera temporalmente, no ha vuelto. "
            "Si hace falta, añádela a mano a otro grupo."
        )
        persistent_notification.async_create(
            self._hass,
            message,
            title="Omada IP Groups: una IP se ha quedado sin grupo",
            notification_id=f"{DOMAIN}_{self._entry.entry_id}_sin_grupo_{record['ip']}",
        )
        await self._async_send(f"⚠️ Omada: {message}")

    def _describe(self, group_id: str, ip: str) -> str:
        record = self._data[group_id][ip]
        group = f"«{record.get('group_name') or group_id}»"
        when = dt_util.as_local(_restore_time(record) or dt_util.utcnow())
        date = f"el {when:%d/%m} a las {when:%H:%M}"
        if when <= dt_util.now():
            text = f"tenía que volver a {group} {date} y sigue fuera"
        else:
            text = f"tiene que volver a {group} {date} y no podrá"
        return f"{_name(record)} {text}: {self._stuck[(group_id, ip)]}."

    @callback
    def _update_notification(self) -> None:
        """Una por entrada, con todas las IPs que no pueden volver."""
        entry_id = self._entry.entry_id
        if not self._stuck:
            async_dismiss_notification(self._hass, entry_id)
            return
        message = (
            "\n".join(f"- {self._describe(*key)}" for key in self._stuck)
            + "\n\nMientras estén fuera, lo que haga su grupo no les afecta: si corta "
            "Internet, lo tienen. Este aviso se quitará solo cuando vuelvan."
        )
        shown = self._hass.data.setdefault(_NOTIFICATIONS, {})
        if shown.get(entry_id) == message:
            return
        shown[entry_id] = message
        persistent_notification.async_create(
            self._hass,
            message,
            title="Omada IP Groups: IPs que no pueden volver a su grupo",
            notification_id=f"{DOMAIN}_{entry_id}_no_vuelven",
        )

    async def _async_send(self, message: str) -> bool:
        """Manda un aviso por la entidad elegida en Configurar. False si no sale."""
        entity_id = self._entry.options.get(CONF_NOTIFY_ENTITY)
        if not entity_id:
            return False
        state = self._hass.states.get(entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            # HA no da error si la entidad no está (p. ej. arrancando, antes
            # que Telegram): el mensaje se perdería sin que nadie lo supiera.
            _LOGGER.warning("No se puede avisar por %s: no está disponible", entity_id)
            return False
        try:
            await self._hass.services.async_call(
                "notify",
                "send_message",
                {"entity_id": entity_id, "message": _plain(message)},
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - un aviso que falla no para los reintentos
            _LOGGER.warning("No se pudo avisar por %s", entity_id, exc_info=True)
            return False
        return True

    # ------------------------------------------------------------------

    @callback
    def _cancel(self, group_id: str, ip: str) -> None:
        """Olvida la vuelta que tenía programada y, si no podía volver, su aviso."""
        if cancel := self._timers.pop((group_id, ip), None):
            cancel()
        if self._stuck.pop((group_id, ip), None):
            self._update_notification()

    async def _async_forget(self, group_id: str, ip: str) -> None:
        self._cancel(group_id, ip)
        records = self._data.get(group_id, {})
        records.pop(ip, None)
        if not records:
            self._data.pop(group_id, None)
        await self._async_save()

    async def _async_save(self) -> None:
        await self._store.async_save({"groups": self._data})
