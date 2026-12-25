"""Cliente de la Open API oficial del controlador Omada (local, sin nube).

Credencial: una aplicación del controlador en modo cliente («client
credentials»), con un rol que pueda modificar la configuración de red del
sitio. Nada de usuario y contraseña. Rutas, todas comprobadas el 07/12/2026
contra un OC220 con firmware 6.3 (DECISIONES §13):

    POST /openapi/authorize/token?grant_type=client_credentials   -> accessToken (2 h) + refreshToken
    POST /openapi/authorize/token?grant_type=refresh_token        -> renovar (sin probar en real)
    GET  /openapi/v1/{omadacId}/sites?page=1&pageSize=100          -> siteId por nombre
    GET  /openapi/v1/{omadacId}/sites/{siteId}/profiles/groups/0   -> solo los grupos IP
    POST /openapi/v1/{omadacId}/sites/{siteId}/profiles/groups     -> crea (result.id)
    PATCH  .../profiles/groups/0/{groupId}                         -> modifica, conserva el id
    DELETE .../profiles/groups/0/{groupId}                         -> borra

Lo que no es evidente:
- Las respuestas son {"errorCode", "msg", "result"}; un errorCode distinto de
  0 es un error aunque el HTTP sea 200.
- El PATCH exige el grupo ENTERO (nombre, tipo y lista completa de IPs): uno
  parcial lo rechaza con -1001 sin tocar nada. Por eso cada cambio lee el
  grupo, lo modifica y lo reenvía, con un candado para que dos cambios a la
  vez no se pisen.
- Un grupo IP no puede quedarse vacío (-1001 «ipList should not be empty»):
  se rechaza aquí antes de mandarlo, con un mensaje claro.
- Una IP sin descripción se manda sin el campo `description` (vacío no vale:
  la especificación pide 1-512 caracteres).
- Los grupos IP no tienen descripción propia en la Open API.
- El certificado del controlador es autofirmado: SSL sin verificar por
  defecto (configurable).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import ipaddress
import logging
import time
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from .const import GROUP_TYPE_IP

_LOGGER = logging.getLogger(__name__)

# Sin límite propio, aiohttp espera hasta 5 minutos: con el controlador
# colgado, cada sondeo y cada botón se quedaban bloqueados ese tiempo.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

# Lo que puede fallar al hablar con el controlador: red o tiempo agotado.
_NETWORK_ERRORS = (aiohttp.ClientError, TimeoutError)

# El token dura 2 h (expiresIn); se renueva 5 min antes de que caduque.
TOKEN_MARGIN = 300

# errorCode de la Open API que significan «el token ya no vale»: se pide uno
# nuevo y se repite la petición una vez. Cualquier otro errorCode es un
# rechazo de la petición (grupo en uso por una ACL, nombre repetido, IP no
# válida...) y repetirla no sirve de nada.
TOKEN_ERROR_CODES = frozenset({-44112, -44113})
# Al pedir el token: client id o secret no válidos (-44106), u omadacId u
# otro parámetro no válido (-44116). Son datos mal puestos, no un fallo
# pasajero: HA pide los datos otra vez.
BAD_CREDENTIALS_CODES = frozenset({-44106, -44116})
# «The number of Ips has reached the limit of IpGroup»: ya tiene 16 IPs.
GROUP_FULL_CODE = -33726
MAX_IPS = 16

# Tras un fallo de red solo se repite tal cual una lectura. Un POST repetido
# podría crear dos grupos, y un DELETE daría error aunque el primero hubiera
# borrado el grupo. El PATCH lo repite _async_modify_group, volviendo a leer el
# grupo: la lista de antes desharía lo que se hubiera cambiado en la web.
_IDEMPOTENT_METHODS = frozenset({"GET"})

EMPTY_GROUP_MESSAGE = "No se puede dejar un grupo vacío: bórralo o añade otra IP antes"


class OmadaApiError(Exception):
    """Error genérico devuelto por la API de Omada."""


class OmadaAuthError(OmadaApiError):
    """Credenciales de la Open API (omadacId, client id o secret) no válidas."""


class OmadaConnectionError(OmadaApiError):
    """Error de red/conexión con el controlador."""


class OmadaGroupNotFoundError(OmadaApiError):
    """El grupo pedido no sale en la lista del controlador.

    `others`: si han salido otros. Una lista vacía puede ser un fallo pasajero.
    """

    def __init__(self, message: str, others: bool = True) -> None:
        super().__init__(message)
        self.others = others


class OmadaEmptyGroupError(OmadaApiError):
    """El cambio dejaría un grupo IP sin ninguna IP, y Omada no lo admite."""


class OmadaGroupFullError(OmadaApiError):
    """El grupo ya tiene todas las IPs que admite Omada (16)."""


class _OmadaTokenExpired(OmadaApiError):
    """El token ya no vale: hay que pedir otro (uso interno)."""


def _ip_order(entry: dict[str, Any]) -> tuple[int, int]:
    try:
        return int(ipaddress.IPv4Address(entry["ip"])), entry["mask"] or 0
    except ValueError:
        return 1 << 32, 0  # lo que no se entienda, al final y como estaba


def normalize_url(url: str) -> str:
    """'10.0.0.2' o 'https://10.0.0.2:443/' -> 'https://10.0.0.2:443'."""
    text = url.strip().rstrip("/")
    if "://" not in text:
        text = f"https://{text}"
    return text


def url_host_port(url: str) -> tuple[str, int]:
    """Host y puerto de la URL del controlador (443 si no lo lleva)."""
    parts = urlsplit(normalize_url(url))
    return parts.hostname or "", parts.port or 443


class OmadaOpenApiClient:
    """Cliente async para gestionar los grupos IP de un controlador Omada."""

    def __init__(
        self,
        url: str,
        omadac_id: str,
        client_id: str,
        client_secret: str,
        site_name: str,
        verify_ssl: bool = False,
        session_factory: Callable[[], aiohttp.ClientSession] | None = None,
    ) -> None:
        self._base_url = normalize_url(url)
        self._omadac_id = omadac_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._site_name = site_name
        self._verify_ssl = verify_ssl

        self._site_id: str | None = None
        self._resolved_site_name: str | None = None

        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires = 0.0  # time.monotonic() en que caduca

        self._session_factory = session_factory or self._new_session
        # Propia (la del formulario) o de HA: se sueltan distinto (async_close).
        self._own_session = session_factory is None
        self._session: aiohttp.ClientSession | None = None

        # Cambios de grupo (leer + PATCH): de uno en uno. El PATCH reemplaza
        # el grupo entero, así que dos a la vez (dos temporizadores que vencen
        # juntos, dos servicios) harían que el último pisara al otro.
        self._write_lock = asyncio.Lock()
        # Pedir token: de uno en uno, para que varias peticiones con el token
        # caducado no pidan cada una el suyo.
        self._token_lock = asyncio.Lock()
        # Sube con cada token nuevo: si al ir a renovarlo ya ha cambiado, otra
        # petición lo ha hecho entretanto y basta con repetir.
        self._token_generation = 0

    @property
    def site_name(self) -> str | None:
        """Nombre del site que se está usando de verdad (tras async_setup)."""
        return self._resolved_site_name

    def _new_session(self) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(ssl=self._verify_ssl)
        return aiohttp.ClientSession(connector=connector, timeout=REQUEST_TIMEOUT)

    async def async_setup(self) -> None:
        """Abre la sesión HTTP, pide el token y resuelve el site."""
        if self._session is None:
            self._session = self._session_factory()
        await self._async_ensure_token()
        await self._async_resolve_site_id()

    async def async_close(self) -> None:
        """Suelta la sesión HTTP.

        La de HA (`session_factory`) comparte conector con el resto de HA: su
        close() no cierra nada, solo avisa en el registro, y hay que soltarla
        con detach(). La propia sí se cierra, y con ella su conector.
        """
        if self._session is None:
            return
        if self._own_session:
            await self._session.close()
        else:
            self._session.detach()

    # ------------------------------------------------------------------
    # Token
    # ------------------------------------------------------------------

    async def _async_ensure_token(self, failed_generation: int | None = None) -> None:
        """Deja un token válido: el que hay, uno renovado o uno nuevo.

        Con `failed_generation`, el token de esa generación ha sido rechazado
        y hay que cambiarlo aunque no haya caducado (salvo que otra petición
        ya lo haya cambiado mientras esta esperaba).
        """
        async with self._token_lock:
            if failed_generation is not None:
                if self._token_generation != failed_generation:
                    return
            elif self._access_token and time.monotonic() < self._token_expires - TOKEN_MARGIN:
                return

            if self._refresh_token:
                try:
                    await self._async_fetch_token(
                        "refresh_token", {"refresh_token": self._refresh_token}
                    )
                    return
                except OmadaApiError as err:
                    # El refresh token es de un solo uso y dura 14 días; si
                    # no vale, se pide uno nuevo con las credenciales.
                    _LOGGER.debug("No se pudo renovar el token (%s); se pide uno nuevo", err)
                    self._refresh_token = None
            await self._async_fetch_token("client_credentials", {})

    async def _async_fetch_token(self, grant_type: str, extra_params: dict[str, str]) -> None:
        url = f"{self._base_url}/openapi/authorize/token"
        credentials = {"client_id": self._client_id, "client_secret": self._client_secret}
        if grant_type == "client_credentials":
            params = {"grant_type": grant_type}
            body: dict[str, str] = {"omadacId": self._omadac_id, **credentials}
        else:
            # La documentación pone client_id y client_secret en el cuerpo,
            # pero su ejemplo los lleva en la URL: van en los dos sitios.
            params = {"grant_type": grant_type, **extra_params, **credentials}
            body = credentials
        try:
            async with self._session.request(
                "POST", url, params=params, json=body, ssl=self._verify_ssl
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except ValueError as err:
                    raise OmadaConnectionError(f"HTTP {status} al pedir el token") from err
        except _NETWORK_ERRORS as err:
            raise OmadaConnectionError(
                f"No se pudo conectar a {self._base_url}: {self._safe(str(err))}"
            ) from err

        if not isinstance(data, dict) or "errorCode" not in data:
            raise OmadaConnectionError(f"Respuesta inesperada al pedir el token (HTTP {status})")
        error_code = data["errorCode"]
        if error_code in BAD_CREDENTIALS_CODES:
            raise OmadaAuthError(data.get("msg") or "Credenciales de la Open API no válidas")
        if error_code != 0:
            raise OmadaConnectionError(f"Token rechazado [{error_code}] {data.get('msg')}")
        result = data.get("result")
        if not isinstance(result, dict) or not result.get("accessToken"):
            raise OmadaConnectionError("El controlador no devolvió ningún token")

        self._access_token = result["accessToken"]
        self._refresh_token = result.get("refreshToken")
        try:
            expires_in = float(result.get("expiresIn") or 7200)
        except (TypeError, ValueError):
            expires_in = 7200.0
        self._token_expires = time.monotonic() + expires_in
        self._token_generation += 1

    # ------------------------------------------------------------------
    # Núcleo de peticiones
    # ------------------------------------------------------------------

    async def _async_resolve_site_id(self) -> None:
        result = await self._async_request(
            "GET", f"/openapi/v1/{self._omadac_id}/sites", params={"page": 1, "pageSize": 100}
        )
        sites = result.get("data") if isinstance(result, dict) else result
        if not isinstance(sites, list) or not sites:
            raise OmadaApiError("El controlador no devolvió ningún site")

        match = next((s for s in sites if s.get("name") == self._site_name), None)
        if match is None:
            if self._site_name:
                _LOGGER.warning(
                    "Site '%s' no encontrado, usando el primero disponible ('%s')",
                    self._site_name,
                    sites[0].get("name"),
                )
            match = sites[0]
        self._site_id = match.get("siteId") or match.get("id")
        self._resolved_site_name = match.get("name")
        if not self._site_id:
            raise OmadaApiError("El site no trae siteId")

    async def _async_request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        _retry: bool = True,
    ) -> Any:
        """Hace una petición; con el token caducado pide otro y la repite una vez.

        Tras un fallo de red solo se repite un GET (ver _IDEMPOTENT_METHODS).
        Un rechazo del controlador no se repite.
        """
        await self._async_ensure_token()
        generation = self._token_generation
        try:
            return await self._async_send(method, path, json_body, params)
        except _OmadaTokenExpired as err:
            if not _retry:
                raise OmadaApiError(f"Token rechazado tras renovarlo: {err}") from err
            _LOGGER.debug("Token rechazado (%s), se pide otro y se repite", err)
            await self._async_ensure_token(failed_generation=generation)
        except OmadaConnectionError as err:
            if not _retry or method not in _IDEMPOTENT_METHODS:
                raise
            # En DEBUG: si el segundo intento también falla, ya lo dice el error.
            _LOGGER.debug(
                "Fallo de red hablando con el controlador Omada (%s), se repite una vez", err
            )
        return await self._async_request(
            method, path, json_body=json_body, params=params, _retry=False
        )

    async def _async_send(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> Any:
        """Una petición, sin reintentos. Devuelve `result` de la respuesta."""
        try:
            async with self._session.request(
                method,
                f"{self._base_url}{path}",
                params=params,
                json=json_body,
                headers={"Authorization": f"AccessToken={self._access_token}"},
                ssl=self._verify_ssl,
            ) as resp:
                status = resp.status
                if status == 401:
                    raise _OmadaTokenExpired("HTTP 401")
                try:
                    data = await resp.json(content_type=None)
                except ValueError as err:
                    raise OmadaConnectionError(
                        f"HTTP {status} en {method} {self._safe(path)}"
                    ) from err
        except _NETWORK_ERRORS as err:
            raise OmadaConnectionError(
                f"Error de red en {method} {self._safe(path)}: {self._safe(str(err))}"
            ) from err

        if not isinstance(data, dict) or "errorCode" not in data:
            raise OmadaApiError(
                f"Respuesta inesperada en {method} {self._safe(path)}: {self._safe(str(data)[:200])}"
            )
        error_code = data["errorCode"]
        if error_code in TOKEN_ERROR_CODES:
            raise _OmadaTokenExpired(f"[{error_code}] {data.get('msg')}")
        if error_code == GROUP_FULL_CODE:
            raise OmadaGroupFullError(f"[{error_code}] {data.get('msg')}")
        if error_code != 0:
            raise OmadaApiError(f"[{error_code}] {data.get('msg')}")
        # Las lecturas traen siempre `result`; las escrituras pueden no traerlo.
        if method == "GET" and "result" not in data:
            raise OmadaApiError(f"Respuesta sin `result` en {method} {self._safe(path)}")
        return data.get("result")

    def _safe(self, path: str) -> str:
        """Un texto para mensajes de error y registro: sin el omadacId ni
        credenciales (al renovar el token van en la URL, y aiohttp la cita)."""
        for secret, name in (
            (self._omadac_id, "omadacId"),
            (self._client_secret, "client_secret"),
            (self._client_id, "client_id"),
            (self._refresh_token, "refresh_token"),
            (self._access_token, "access_token"),
        ):
            if secret:
                for form in (secret, quote(secret, safe="")):
                    path = path.replace(form, f"{{{name}}}")
        return path

    def _groups_path(self, suffix: str = "") -> str:
        return f"/openapi/v1/{self._omadac_id}/sites/{self._site_id}/profiles/groups{suffix}"

    # ------------------------------------------------------------------
    # Grupos IP
    # ------------------------------------------------------------------

    async def async_get_ip_groups(self) -> list[dict[str, Any]]:
        """Devuelve todos los grupos de tipo IP del site configurado."""
        result = await self._async_request("GET", self._groups_path(f"/{GROUP_TYPE_IP}"))
        groups = result.get("data", result) if isinstance(result, dict) else result
        if not isinstance(groups, list):
            raise OmadaApiError(f"Lista de grupos inesperada: {str(groups)[:200]}")
        return [g for g in groups if isinstance(g, dict) and g.get("type") == GROUP_TYPE_IP]

    async def async_get_ip_group(self, group_id: str) -> dict[str, Any]:
        groups = await self.async_get_ip_groups()
        for group in groups:
            if group.get("groupId") == group_id:
                return group
        raise OmadaGroupNotFoundError(
            f"El controlador no muestra el grupo IP con id '{group_id}'", others=bool(groups)
        )

    # Todas las escrituras van con self._write_lock: así una no lee el grupo
    # mientras otra lo está cambiando (ver __init__).

    async def async_create_ip_group(
        self,
        name: str,
        ip_list: list[dict[str, Any]],
        description: str = "",
    ) -> Any:
        """Crea un grupo IP nuevo con al menos una IP.

        ip_list: lista de dicts con al menos "ip", opcionalmente "mask" (32
        por defecto) y "description". `description` del grupo se ignora: en
        la Open API los grupos IP no tienen.
        """
        payload = self._build_group_payload(name, ip_list)
        async with self._write_lock:
            return await self._async_request("POST", self._groups_path(), json_body=payload)

    async def async_update_ip_group(
        self,
        group_id: str,
        name: str,
        ip_list: list[dict[str, Any]],
        description: str | None = None,
    ) -> Any:
        """Reemplaza el nombre y la lista completa de IPs de un grupo existente.

        `description` se ignora: en la Open API los grupos IP no tienen.
        """
        async with self._write_lock:
            return await self._async_modify_group(group_id, lambda _group: ip_list, name)

    async def async_delete_ip_group(self, group_id: str) -> Any:
        async with self._write_lock:
            return await self._async_request(
                "DELETE", self._groups_path(f"/{GROUP_TYPE_IP}/{group_id}")
            )

    async def async_add_ip(
        self, group_id: str, ip: str, mask: int = 32, description: str = "", reserved: int = 0
    ) -> Any:
        """Añade una IP a un grupo existente (lee + reenvía el grupo entero).

        `reserved`: huecos que hay que dejar libres, los de las IPs que están
        fuera un rato y tienen que volver (temporal.py).
        """

        def change(group: dict[str, Any]) -> list[dict[str, Any]] | None:
            ip_list = list(group.get("ipList") or [])
            if any(entry.get("ip") == ip for entry in ip_list):
                _LOGGER.debug("La IP %s ya está en el grupo %s, no se duplica", ip, group_id)
                return None
            if reserved and len(ip_list) < MAX_IPS <= len(ip_list) + reserved:
                raise OmadaGroupFullError(
                    f"los huecos que quedan en el grupo ({MAX_IPS - len(ip_list)}) son de IPs "
                    "quitadas temporalmente que tienen que volver"
                )
            return [*ip_list, {"ip": ip, "mask": mask, "description": description}]

        async with self._write_lock:
            return await self._async_modify_group(group_id, change)

    async def async_remove_ip(self, group_id: str, ip: str) -> Any:
        """Quita una IP de un grupo existente (lee + reenvía el grupo entero).

        Si era la última, no se toca nada: Omada no admite grupos IP vacíos.
        """

        def change(group: dict[str, Any]) -> list[dict[str, Any]] | None:
            current = group.get("ipList") or []
            ip_list = [entry for entry in current if entry.get("ip") != ip]
            if len(ip_list) == len(current):
                _LOGGER.debug("La IP %s no está en el grupo %s: nada que quitar", ip, group_id)
                return None
            return ip_list

        async with self._write_lock:
            return await self._async_modify_group(group_id, change)

    async def _async_modify_group(
        self,
        group_id: str,
        change: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
        name: str | None = None,
    ) -> Any:
        """Lee el grupo, le aplica `change` y lo manda entero.

        `change` devuelve la lista nueva de IPs, o None si no hay nada que
        cambiar. Tras un fallo de red se repite todo una vez, leyendo otra vez:
        si el primer PATCH sí había entrado, ya no queda nada que hacer. Quien
        llama ya tiene self._write_lock.
        """
        retry = True
        while True:
            group = await self.async_get_ip_group(group_id)
            ip_list = change(group)
            if ip_list is None:
                return group
            payload = self._build_group_payload(name or group["name"], ip_list)
            try:
                return await self._async_request(
                    "PATCH", self._groups_path(f"/{GROUP_TYPE_IP}/{group_id}"), json_body=payload
                )
            except OmadaConnectionError as err:
                if not retry:
                    raise
                retry = False
                _LOGGER.debug("Fallo de red al cambiar el grupo (%s), se lee y se repite", err)

    @staticmethod
    def _build_group_payload(name: str, ip_list: list[dict[str, Any]]) -> dict[str, Any]:
        """El grupo entero, como lo pide la Open API, con las IPs en orden."""
        if not ip_list:
            raise OmadaEmptyGroupError(EMPTY_GROUP_MESSAGE)
        normalized = []
        for entry in ip_list:
            item: dict[str, Any] = {"ip": entry["ip"], "mask": entry.get("mask", 32)}
            # Sin descripción, sin el campo: vacía no la admite. Los espacios
            # de los extremos (los añade el teclado del móvil), fuera.
            if description := (entry.get("description") or "").strip():
                item["description"] = description
            normalized.append(item)
        normalized.sort(key=_ip_order)
        return {"name": name, "type": GROUP_TYPE_IP, "ipList": normalized}
