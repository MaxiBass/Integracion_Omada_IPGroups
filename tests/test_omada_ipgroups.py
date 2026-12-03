"""Pruebas de la integración Omada IP Groups. Se ejecutan sin pytest:

    /tmp/hav/bin/python tests/test_omada_ipgroups.py

Arrancan un Home Assistant real (el del venv) en un directorio temporal, con
la integración enlazada en `custom_components/`. El controlador Omada es un
doble en memoria: se sustituye solo la capa HTTP del cliente
(`_async_request`, login y calentamiento de sesión), así que la lógica de
`api.py` —leer el grupo, rehacer la lista, construir el PATCH— es la real.

Todas las IPs, nombres y descripciones son inventados: este repositorio es
público.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
BASE = RAIZ / "custom_components" / "omada_ipgroups"
DOMINIO = "omada_ipgroups"

fallos: list[str] = []


def comprobar(condicion: bool, etiqueta: str) -> None:
    if condicion:
        print(f"  OK    {etiqueta}")
    else:
        print(f"  FALLO {etiqueta}")
        fallos.append(etiqueta)


# ── Ficheros estáticos ───────────────────────────────────────────────


def test_manifest_y_traducciones() -> None:
    print("\nManifest y traducciones")

    manifest = json.loads((BASE / "manifest.json").read_text("utf-8"))
    comprobar(
        "github.com/MaxiBass/" in manifest.get("documentation", "")
        and "issue_tracker" in manifest,
        "manifest apunta al repo (documentation, issue_tracker)",
    )
    comprobar(
        "aiohttp" not in manifest.get("requirements", []),
        "manifest no pide aiohttp (ya viene con Home Assistant)",
    )

    es = json.loads((BASE / "translations" / "es.json").read_text("utf-8"))
    en = json.loads((BASE / "translations" / "en.json").read_text("utf-8"))
    cadenas = json.loads((BASE / "strings.json").read_text("utf-8"))

    def claves(d: dict, prefijo: str = "") -> set[str]:
        salida = set()
        for k, v in d.items():
            salida |= claves(v, f"{prefijo}{k}.") if isinstance(v, dict) else {f"{prefijo}{k}"}
        return salida

    comprobar(claves(es) == claves(en), "es.json y en.json tienen las mismas claves")
    comprobar(es == cadenas, "strings.json coincide con es.json")
    comprobar(es != en, "en.json no es una copia de es.json")

    from PIL import Image

    tamanos = {}
    for nombre in ("icon.png", "icon@2x.png"):
        ruta = BASE / "brand" / nombre
        tamanos[nombre] = Image.open(ruta).size if ruta.exists() else None
    comprobar(tamanos == {"icon.png": (256, 256), "icon@2x.png": (512, 512)},
              f"icono propio en brand/ con los tamaños de HA {tamanos}")


# ── Controlador Omada falso ──────────────────────────────────────────


class ControladorFalso:
    """Lo que el cliente ve del controlador: sites, grupos y fallos a demanda."""

    def __init__(self) -> None:
        self.caido = False
        self.clave_mala = False
        self.sites = [{"id": "site1", "name": "Casa"}]
        self.grupos: dict[str, dict] = {
            "g1": {
                "groupId": "g1",
                "name": "Invitados",
                "type": 0,
                "description": "Red de invitados",
                "ipList": [{"ip": "10.0.0.20", "mask": 32, "description": "Tablet", "key": 1}],
            },
            "g2": {"groupId": "g2", "name": "Bloqueados", "type": 0, "description": None, "ipList": []},
            # Un grupo de MACs: la integración solo gestiona los de IP.
            "m1": {"groupId": "m1", "name": "Por MAC", "type": 2, "macAddressList": []},
        }
        self.clientes: list = []
        self._siguiente = 1
        # Segundos que tarda cada respuesta: con > 0, dos operaciones a la
        # vez se intercalan como en el controlador de verdad.
        self.retardo = 0.0
        # El controlador contesta «OK» al PATCH pero no lo aplica.
        self.ignorar_patch = False

    def responder(self, method: str, path: str, cuerpo: dict | None):
        sites = "/c1/api/v2/sites"
        grupos = f"{sites}/site1/setting/profiles/groups"
        if method == "GET" and path == sites:
            return {"data": copy.deepcopy(self.sites)}
        if path == grupos and method == "GET":
            return {"data": copy.deepcopy(list(self.grupos.values()))}
        if path == grupos and method == "POST":
            gid = f"n{self._siguiente}"
            self._siguiente += 1
            self.grupos[gid] = {"groupId": gid, **copy.deepcopy(cuerpo)}
            return None
        if path.startswith(f"{grupos}/0/"):
            gid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                self.grupos.pop(gid)
                return None
            if method == "PATCH":
                if self.ignorar_patch:
                    return None
                self.grupos[gid].update(
                    {k: copy.deepcopy(cuerpo[k]) for k in ("name", "ipList", "description")}
                )
                return None
        raise AssertionError(f"petición inesperada {method} {path}")


def instalar_doble(controlador: ControladorFalso) -> None:
    """Sustituye OmadaLocalClient por una subclase que habla con el doble."""
    import custom_components.omada_ipgroups as integracion
    from custom_components.omada_ipgroups import api, config_flow

    class ClienteFalso(api.OmadaLocalClient):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            controlador.clientes.append(self)

        async def _async_warm_up_session(self) -> None:
            if controlador.caido:
                raise api.OmadaConnectionError("el controlador no responde")

        async def _async_login(self) -> None:
            if controlador.clave_mala:
                raise api.OmadaAuthError("Invalid username or password")
            self._token, self._omadac_id = "tok", "c1"

        async def _async_request(self, method, path, json_body=None, params=None, _retry=True):
            if controlador.caido:
                raise api.OmadaConnectionError("el controlador no responde")
            if controlador.retardo:
                await asyncio.sleep(controlador.retardo)
            return controlador.responder(method, path, json_body)

    integracion.OmadaLocalClient = ClienteFalso
    config_flow.OmadaLocalClient = ClienteFalso

    # La sesión de HA necesita el componente `network` (resolvedor DNS con
    # zeroconf), que el HA mínimo de estas pruebas no carga. Aquí basta una
    # sesión de aiohttp con los mismos parámetros.
    import aiohttp

    def sesion(hass, verify_ssl=True, auto_cleanup=True, **kwargs):
        assert auto_cleanup is False and kwargs["cookie_jar"]._unsafe, "sesión mal configurada"
        return aiohttp.ClientSession(**kwargs)

    integracion.async_create_clientsession = sesion


# ── Cliente HTTP real (api.py) contra una sesión falsa ───────────────


class _RespuestaFalsa:
    def __init__(self, cuerpo, status: int = 200, retardo: float = 0.0) -> None:
        self.cuerpo, self.status, self.retardo = cuerpo, status, retardo

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def json(self, content_type=None):
        if self.retardo:
            await asyncio.sleep(self.retardo)
        if isinstance(self.cuerpo, str):
            raise ValueError("no es JSON")
        return self.cuerpo

    async def read(self) -> bytes:
        return b""


class _SesionFalsa:
    """Contesta con `responder(método, url)`: una respuesta o una excepción."""

    def __init__(self, responder) -> None:
        self.responder = responder
        self.peticiones: list[tuple[str, str]] = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.peticiones.append((method, url))
        respuesta = self.responder(method, url)
        if isinstance(respuesta, Exception):
            raise respuesta
        return respuesta

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    async def close(self) -> None:
        self.closed = True


def test_cliente_http() -> None:
    try:
        import aiohttp
        from custom_components.omada_ipgroups import api
    except ImportError:
        comprobar(False, "Home Assistant instalado en el venv (hace falta para las pruebas)")
        return

    print("\nCliente HTTP (reintentos y sesión)")

    class Cliente(api.OmadaLocalClient):
        """El cliente real; solo el login y el site, contados y sin red."""

        def __init__(self, responder, retardo: float = 0.0) -> None:
            self.sesiones: list[_SesionFalsa] = []
            self.logins = 0
            self._responder = responder

            def fabrica():
                sesion = _SesionFalsa(responder)
                self.sesiones.append(sesion)
                return sesion

            super().__init__("10.0.0.1", 443, "u", "p", "Casa", session_factory=fabrica)
            self._session = fabrica()
            self._token, self._omadac_id, self._site_id = "tok", "c1", "site1"

        async def _async_warm_up_session(self) -> None:
            pass

        async def _async_login(self) -> None:
            self.logins += 1
            self._token = f"tok{self.logins}"

        async def _async_resolve_site_id(self, _retry: bool = False) -> None:
            pass

        @property
        def peticiones(self) -> list:
            return [p for s in self.sesiones for p in s.peticiones]

    ok = _RespuestaFalsa({"errorCode": 0, "result": {"data": []}})

    async def falla(coro, tipo) -> bool:
        try:
            await coro
        except tipo:
            return True
        return False

    async def recorrido() -> None:
        # Rechazo normal del controlador: ni reconecta ni repite.
        c = Cliente(lambda m, u: _RespuestaFalsa({"errorCode": -33004, "msg": "grupo en uso"}))
        comprobar(await falla(c.async_delete_ip_group("g1"), api.OmadaApiError)
                  and c.logins == 0 and len(c.peticiones) == 1,
                  f"un rechazo (grupo en uso por una ACL) no reconecta ni repite ({len(c.peticiones)} peticiones)")

        # Sesión caducada (-1200): reconecta y repite una vez.
        respuestas = [_RespuestaFalsa({"errorCode": -1200, "msg": "logged out"}), ok]
        c = Cliente(lambda m, u: respuestas.pop(0))
        comprobar(await c.async_get_ip_groups() == [] and c.logins == 1 and len(c.peticiones) == 2,
                  "sesión caducada (-1200): rehace el login y repite")
        comprobar(c.sesiones[0].closed, "y cierra la sesión vieja")

        # Página de login en HTML con un 200: también es sesión caducada.
        respuestas = [_RespuestaFalsa("<html>login</html>"), ok]
        c = Cliente(lambda m, u: respuestas.pop(0))
        comprobar(await c.async_get_ip_groups() == [] and c.logins == 1,
                  "respuesta HTML con 200 (sesión caducada): rehace el login")

        # Sigue caducada tras reconectar: error, sin bucle.
        c = Cliente(lambda m, u: _RespuestaFalsa({"errorCode": -1200}))
        comprobar(await falla(c.async_get_ip_groups(), api.OmadaApiError)
                  and c.logins == 1 and len(c.peticiones) == 2,
                  "si sigue caducada tras reconectar, da error (sin bucle)")

        # Fallo de red en un POST: no se repite (podría crear dos grupos).
        c = Cliente(lambda m, u: aiohttp.ClientConnectionError("cortado"))
        comprobar(await falla(c.async_create_ip_group("Nuevo", []), api.OmadaConnectionError)
                  and len(c.peticiones) == 1 and c.logins == 0,
                  "fallo de red en el POST de crear grupo: no se repite")
        c = Cliente(lambda m, u: aiohttp.ClientConnectionError("cortado"))
        comprobar(await falla(c.async_delete_ip_group("g1"), api.OmadaConnectionError)
                  and len(c.peticiones) == 1,
                  "ni el DELETE")

        # Fallo de red en un GET: reconecta y repite.
        respuestas = [aiohttp.ClientConnectionError("cortado"), ok]
        c = Cliente(lambda m, u: respuestas.pop(0))
        comprobar(await c.async_get_ip_groups() == [] and c.logins == 1 and len(c.peticiones) == 2,
                  "fallo de red en una lectura: reconecta y repite")

        # Respuestas raras: error claro, no un KeyError/AttributeError.
        for cuerpo, que in (([1, 2], "una lista"), ({"errorCode": 0}, "sin `result`"),
                            ({"msg": "?"}, "sin errorCode"),
                            ({"errorCode": 0, "result": {"data": "x"}}, "grupos que no son lista")):
            c = Cliente(lambda m, u, cuerpo=cuerpo: _RespuestaFalsa(cuerpo))
            comprobar(await falla(c.async_get_ip_groups(), api.OmadaApiError) and c.logins == 0,
                      f"respuesta con {que}: OmadaApiError sin reintentar")

        # Dos peticiones fallan a la vez: una sola reconexión.
        c = Cliente(lambda m, u: None)
        c._responder = None
        estado = {"c": c}

        def responder(m, u):
            if estado["c"].logins == 0:
                return _RespuestaFalsa({"errorCode": -1200}, retardo=0.02)
            return _RespuestaFalsa({"errorCode": 0, "result": {"data": []}}, retardo=0.02)

        for sesion in c.sesiones:
            sesion.responder = responder
        c._session_factory = lambda: (c.sesiones.append(_SesionFalsa(responder)) or c.sesiones[-1])
        resultado = await asyncio.gather(c.async_get_ip_groups(), c.async_get_ip_groups(),
                                         c.async_get_ip_groups(), return_exceptions=True)
        comprobar(resultado == [[], [], []] and c.logins == 1,
                  f"tres peticiones con la sesión caducada a la vez: un solo login ({c.logins}, {resultado})")

        # Dos add_ip a la vez en el cliente: el segundo lee después del PATCH del primero.
        grupo = {"groupId": "g1", "name": "G", "type": 0, "description": "D", "ipList": []}

        def controlador(m, u):
            if m == "PATCH":
                cuerpo = c2.ultimo
                grupo["ipList"] = copy.deepcopy(cuerpo["ipList"])
                return _RespuestaFalsa({"errorCode": 0, "msg": "ok"}, retardo=0.02)
            return _RespuestaFalsa({"errorCode": 0, "result": {"data": [copy.deepcopy(grupo)]}}, retardo=0.02)

        c2 = Cliente(controlador)
        original = c2._async_patch_group

        async def patch(group_id, name, ip_list, description):
            c2.ultimo = {"ipList": ip_list}
            return await original(group_id, name, ip_list, description)

        c2._async_patch_group = patch
        await asyncio.gather(c2.async_add_ip("g1", "10.0.0.61"), c2.async_add_ip("g1", "10.0.0.62"))
        comprobar(sorted(e["ip"] for e in grupo["ipList"]) == ["10.0.0.61", "10.0.0.62"],
                  f"dos add_ip a la vez en el cliente: entran las dos ({grupo['ipList']})")

        # Login: solo usuario/contraseña mala es error de autenticación.
        for codigo, tipo, que in ((-30109, api.OmadaAuthError, "usuario o contraseña mala"),
                                  (-1, api.OmadaConnectionError, "otro rechazo del login")):
            c = Cliente(lambda m, u, codigo=codigo: _RespuestaFalsa({"errorCode": codigo, "msg": "x"}))
            excepcion = None
            try:
                await api.OmadaLocalClient._async_login(c)
            except api.OmadaApiError as err:
                excepcion = err
            comprobar(type(excepcion) is tipo, f"login con {codigo} ({que}) → {type(excepcion).__name__}")
        c = Cliente(lambda m, u: _RespuestaFalsa({"errorCode": 0, "result": {}}))
        comprobar(await falla(api.OmadaLocalClient._async_login(c), api.OmadaConnectionError),
                  "login sin token: error de conexión claro")

    asyncio.run(recorrido())


# ── Home Assistant real ──────────────────────────────────────────────


class _Registros(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.mensajes: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        mensaje = record.getMessage()
        if record.exc_info:
            mensaje += "\n" + logging.Formatter().formatException(record.exc_info)
        self.mensajes.append(mensaje)

    def con(self, *trozos: str) -> list[str]:
        return [m for m in self.mensajes if all(t in m for t in trozos)]


async def _arrancar_hass(directorio: Path):
    from homeassistant import bootstrap, config_entries, core, loader
    from homeassistant.core_config import async_process_ha_core_config
    from homeassistant.setup import async_setup_component

    hass = core.HomeAssistant(str(directorio))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await loader.async_get_custom_components(hass)
    assert await bootstrap.async_load_base_functionality(hass)
    for dominio in bootstrap.CORE_INTEGRATIONS:
        assert await async_setup_component(hass, dominio, {}), dominio
    await async_process_ha_core_config(hass, {"time_zone": "Europe/Madrid"})
    hass.set_state(core.CoreState.running)
    return hass


def _entrada_antigua():
    """Una entrada como la de casa: dada de alta con el site por defecto."""
    from types import MappingProxyType

    from homeassistant.config_entries import ConfigEntry

    return ConfigEntry(
        data={
            "host": "10.0.0.1",
            "port": 443,
            "username": "usuario",
            "password": "clave",
            "site_name": "Default",
            "verify_ssl": False,
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMINIO,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Omada IP Groups (10.0.0.1)",
        unique_id="10.0.0.1:443:Default",
        version=1,
    )


def _entidad(hass, plataforma: str, unique_id: str) -> str:
    from homeassistant.helpers import entity_registry as er

    entity_id = er.async_get(hass).async_get_entity_id(plataforma, DOMINIO, unique_id)
    assert entity_id, f"no existe {plataforma} {unique_id}"
    return entity_id


async def _pulsar(hass, unique_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": _entidad(hass, "button", unique_id)}, blocking=True
    )
    await hass.async_block_till_done()


async def _falla(coro) -> bool:
    """True si la llamada da un HomeAssistantError (error claro para el usuario)."""
    from homeassistant.exceptions import HomeAssistantError

    try:
        await coro
    except HomeAssistantError:
        return True
    return False


def _sesion_cerrada(cliente) -> bool:
    return cliente._session is None or cliente._session.closed


async def _recorrido(directorio: Path) -> None:
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    registros = _Registros()
    logging.getLogger().addHandler(registros)
    hass = await _arrancar_hass(directorio)
    controlador = ControladorFalso()
    instalar_doble(controlador)
    import custom_components.omada_ipgroups as integracion

    try:
        # ── Alta y avisos de HA ──
        print("\n  · alta de una entrada existente")
        entrada = _entrada_antigua()
        await hass.config_entries.async_add(entrada)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.LOADED, f"la entrada carga ({entrada.state})")
        if entrada.state is not ConfigEntryState.LOADED:
            print("\n".join(registros.mensajes[-5:]))

        via = registros.con("omada_ipgroups", "via_device")
        comprobar(not via, f"sin aviso de `via_device` obsoleto ({len(via)} avisos)")
        obsoletos = registros.con("omada_ipgroups", "deprecated")
        comprobar(not obsoletos, f"ningún otro aviso de obsoleto {obsoletos or ''}")
        # HA 2026.12: DeviceInfo es una dataclass y tratarlo como diccionario
        # (**info, keys(), info[...]) avisa y deja de funcionar en 2027.12.
        como_dict = registros.con("omada_ipgroups", "DeviceInfo")
        comprobar(not como_dict, f"no trata DeviceInfo como un diccionario {como_dict or ''}")

        registro = dr.async_get(hass)
        dispositivos = dr.async_entries_for_config_entry(registro, entrada.entry_id)
        hub = registro.async_get_device_by_identifier((DOMINIO, entrada.entry_id), entrada.entry_id)
        grupos = [d for d in dispositivos if d.model == "Grupo IP"]
        comprobar(hub is not None and len(dispositivos) == 3,
                  f"controlador + 2 grupos IP (el de MACs no) → {len(dispositivos)} dispositivos")
        comprobar(bool(grupos) and all(d.via_device_id == hub.id for d in grupos),
                  "cada grupo cuelga del controlador (via_device_id)")
        comprobar(hub is not None and hub.configuration_url == "https://10.0.0.1",
                  f"enlace al controlador ({hub and hub.configuration_url})")
        campos_hub = hub and (hub.name, hub.manufacturer, hub.model)
        comprobar(campos_hub == ("Omada IP Groups (10.0.0.1)", "TP-Link Omada", "Controlador Omada (grupos IP)"),
                  f"el controlador se registra con su nombre, fabricante y modelo {campos_hub}")

        sensor = hass.states.get(_entidad(hass, "sensor", f"{entrada.entry_id}_g1"))
        comprobar(sensor.attributes.get("friendly_name") == "Invitados",
                  f"el sensor no repite el nombre del grupo ({sensor.attributes.get('friendly_name')!r})")
        comprobar(sensor.state == "1" and sensor.attributes["ips"][0]["ip"] == "10.0.0.20",
                  "el sensor cuenta las IPs y las lista")

        sitio = registros.con("no encontrado")
        comprobar(entrada.data["site_name"] == "Casa",
                  f"se guarda el site real en la entrada ({entrada.data['site_name']!r})")

        # ── Añadir una IP desde las entidades, como en el panel ──
        print("\n  · añadir y quitar IPs desde las entidades")
        ip = _entidad(hass, "text", f"{entrada.entry_id}_g1_new_ip")
        desc = _entidad(hass, "text", f"{entrada.entry_id}_g1_new_ip_desc")
        await hass.services.async_call("text", "set_value", {"entity_id": ip, "value": "10.0.0.21"}, blocking=True)
        await hass.services.async_call("text", "set_value", {"entity_id": desc, "value": "Portátil"}, blocking=True)
        await hass.services.async_call(
            "button", "press",
            {"entity_id": _entidad(hass, "button", f"{entrada.entry_id}_g1_add_ip_button")},
            blocking=True,
        )
        await hass.async_block_till_done()
        g1 = controlador.grupos["g1"]
        comprobar([e["ip"] for e in g1["ipList"]] == ["10.0.0.20", "10.0.0.21"], "la IP se añade al grupo")
        comprobar(g1["ipList"][1]["description"] == "Portátil", "con su descripción")
        comprobar(g1["description"] == "Red de invitados",
                  f"añadir una IP no borra la descripción del grupo ({g1['description']!r})")
        comprobar(hass.states.get(ip).state == "" and hass.states.get(desc).state == "",
                  "los campos se vacían tras añadir")
        comprobar(hass.states.get(sensor.entity_id).state == "2", "el sensor se refresca")

        seleccion = _entidad(hass, "select", f"{entrada.entry_id}_g1_remove_ip_select")
        quitar = _entidad(hass, "button", f"{entrada.entry_id}_g1_remove_ip_button")
        comprobar(hass.states.get(seleccion).state == "unknown",
                  f"«IP a quitar» empieza sin ninguna IP elegida ({hass.states.get(seleccion).state!r})")
        comprobar(await _falla(hass.services.async_call("button", "press", {"entity_id": quitar}, blocking=True))
                  and len(g1["ipList"]) == 2,
                  "sin elegir una, «Quitar IP seleccionada» da error y no quita nada")
        await hass.services.async_call(
            "select", "select_option", {"entity_id": seleccion, "option": "10.0.0.20 (Tablet)"}, blocking=True
        )
        await hass.services.async_call(
            "button", "press",
            {"entity_id": _entidad(hass, "button", f"{entrada.entry_id}_g1_remove_ip_button")},
            blocking=True,
        )
        await hass.async_block_till_done()
        comprobar([e["ip"] for e in g1["ipList"]] == ["10.0.0.21"], "quita la IP seleccionada, no otra")
        comprobar(hass.states.get(seleccion).state == "unknown",
                  f"después, «IP a quitar» se queda vacía en vez de saltar a otra IP "
                  f"({hass.states.get(seleccion).state!r})")
        comprobar(g1["description"] == "Red de invitados", "quitar una IP tampoco borra la descripción")

        # ── Servicios ──
        print("\n  · servicios")
        await hass.services.async_call(
            DOMINIO, "create_group",
            {"name": "Nuevo", "ips": [{"ip": "10.0.0.30"}, {"ip": "10.0.0.31"}, {"ip": "10.0.0.32"}]},
            blocking=True,
        )
        await hass.async_block_till_done()
        nuevo = next(g for g in controlador.grupos.values() if g["name"] == "Nuevo")
        claves = [e["key"] for e in nuevo["ipList"]]
        comprobar(len(set(claves)) == 3, f"cada IP de un grupo nuevo lleva su propio `key` {claves}")
        comprobar(registro.async_get_device_by_identifier((DOMINIO, f"{entrada.entry_id}_{nuevo['groupId']}"), entrada.entry_id) is not None,
                  "el grupo nuevo aparece como dispositivo sin reiniciar")

        await hass.services.async_call(
            DOMINIO, "update_group", {"group_id": "g1", "name": "Invitados", "ips": [{"ip": "10.0.0.22"}]},
            blocking=True,
        )
        comprobar(g1["description"] == "Red de invitados",
                  "update_group sin descripción conserva la que había")
        await hass.services.async_call(
            DOMINIO, "update_group",
            {"group_id": "g1", "name": "Invitados", "ips": [{"ip": "10.0.0.22"}], "description": "Otra"},
            blocking=True,
        )
        comprobar(g1["description"] == "Otra", "update_group con descripción la cambia")

        # ── Quitar una IP temporalmente (p. ej. dar Internet un rato) ──
        print("\n  · quitar una IP temporalmente")
        from homeassistant.util import dt as dt_util

        from custom_components.omada_ipgroups import temporal

        eid = entrada.entry_id
        coord = entrada.runtime_data
        en_g1 = lambda: [e["ip"] for e in controlador.grupos["g1"]["ipList"]]  # noqa: E731
        fuera = lambda: hass.states.get(_entidad(hass, "sensor", f"{eid}_g1_temp_removed"))  # noqa: E731
        fichero = directorio / ".storage" / f"omada_ipgroups.{eid}.temporales"

        minutos = _entidad(hass, "number", f"{eid}_g1_temp_minutes")
        comprobar(float(hass.states.get(minutos).state) == 60, "«Minutos fuera del grupo» empieza en 60")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.40", "description": "Cámara"}, blocking=True
        )
        await coord.async_refresh()
        await hass.services.async_call(
            "select", "select_option", {"entity_id": seleccion, "option": "10.0.0.40 (Cámara)"}, blocking=True
        )
        await hass.services.async_call("number", "set_value", {"entity_id": minutos, "value": 30}, blocking=True)
        antes = dt_util.utcnow()
        await _pulsar(hass, f"{eid}_g1_temp_remove_button")
        comprobar("10.0.0.40" not in en_g1() and "10.0.0.22" in en_g1(),
                  f"«Quitar temporalmente» saca solo la IP seleccionada ({en_g1()})")
        # Lo que pasó en casa el 05/10: tras quitar la elegida, el desplegable
        # saltaba a la primera del grupo y parecía que la quitada era esa.
        comprobar(hass.states.get(seleccion).state == "unknown",
                  f"el desplegable no salta a la primera IP del grupo ({hass.states.get(seleccion).state!r})")
        comprobar(await _falla(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g1_temp_remove_button")}, blocking=True
        )) and "10.0.0.22" in en_g1(),
                  "pulsar otra vez sin elegir da error y no toca la primera IP")
        estado = fuera()
        apunte = (estado.attributes.get("ips") or [{}])[0]
        vuelve = dt_util.parse_datetime(apunte.get("restore_at") or "2000-01-01T00:00:00+00:00")
        comprobar(estado.state == "1" and apunte.get("description") == "Cámara",
                  f"«Quitadas temporalmente» la muestra con su descripción ({estado.state}, {apunte})")
        comprobar(abs((vuelve - antes).total_seconds() - 30 * 60) < 60
                  and estado.attributes.get("next_restore") == apunte.get("restore_at"),
                  "y vuelve sola dentro de 30 minutos")
        comprobar(fichero.exists() and "10.0.0.40" in fichero.read_text("utf-8"), "queda guardada en disco")

        await _pulsar(hass, f"{eid}_g1_restore_button")
        devuelta = next((e for e in controlador.grupos["g1"]["ipList"] if e["ip"] == "10.0.0.40"), {})
        comprobar(devuelta.get("description") == "Cámara" and devuelta.get("mask") == 32,
                  f"«Volver a añadir» la devuelve tal como estaba ({devuelta})")
        comprobar(fuera().state == "0" and "10.0.0.40" not in fichero.read_text("utf-8"),
                  "y se borra el apunte")
        comprobar(hass.states.get(seleccion).state == "unknown",
                  "al volver, no queda elegida otra vez (habría que elegirla a propósito)")
        comprobar(await _falla(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g1_restore_button")}, blocking=True
        )), "«Volver a añadir» sin nada quitado da un error claro")

        # Sin límite de tiempo, y HA reiniciado entretanto: sigue fuera.
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": "10.0.0.40"}, blocking=True
        )
        comprobar(fuera().attributes["ips"][0]["restore_at"] is None, "por servicio sin minutos: no vuelve sola")
        await hass.config_entries.async_reload(eid)
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        comprobar(fuera().state == "1" and "10.0.0.40" not in en_g1(),
                  "tras reiniciar, sigue fuera y apuntada")
        await hass.services.async_call(
            DOMINIO, "restore_ips", {"group_id": "g1", "ip": "10.0.0.40"}, blocking=True
        )
        comprobar("10.0.0.40" in en_g1() and fuera().state == "0", "restore_ips con una IP la devuelve")
        comprobar(await _falla(hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": "10.0.0.99"}, blocking=True
        )), "quitar una IP que no está en el grupo da un error claro")

        # El tiempo se cumplió con HA apagado: al arrancar, vuelve.
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": "10.0.0.40", "minutes": 30}, blocking=True
        )
        apuntes = coord.temporales._data["g1"]["10.0.0.40"]
        apuntes["restore_at"] = (dt_util.utcnow() - timedelta(minutes=1)).isoformat()
        await coord.temporales._async_save()
        await hass.config_entries.async_reload(eid)
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        # El temporizador vencido se dispara en la siguiente vuelta del bucle,
        # justo después de cargar la entrada.
        await asyncio.sleep(0.2)
        await hass.async_block_till_done()
        comprobar("10.0.0.40" in en_g1() and fuera().state == "0",
                  "si el plazo venció con HA apagado, vuelve al arrancar")

        # Con HA en marcha: vuelve sola al cumplirse el plazo.
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": "10.0.0.40", "minutes": 30}, blocking=True
        )
        coord.temporales._data["g1"]["10.0.0.40"]["restore_at"] = (
            dt_util.utcnow() + timedelta(seconds=1)
        ).isoformat()
        coord.temporales._schedule("g1", "10.0.0.40")
        await asyncio.sleep(0.3)
        comprobar("10.0.0.40" not in en_g1(), "antes del plazo sigue fuera")
        await asyncio.sleep(1.2)
        await hass.async_block_till_done()
        comprobar("10.0.0.40" in en_g1() and fuera().state == "0", "al cumplirse el plazo vuelve sola")

        # Controlador caído justo al cumplirse: reintenta hasta que entra.
        temporal.RETRY_DELAY = 0.5
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": "10.0.0.40", "minutes": 30}, blocking=True
        )
        coord.temporales._data["g1"]["10.0.0.40"]["restore_at"] = dt_util.utcnow().isoformat()
        controlador.caido = True
        coord.temporales._schedule("g1", "10.0.0.40")
        await asyncio.sleep(0.3)
        await hass.async_block_till_done()
        comprobar(bool(registros.con("10.0.0.40", "se reintenta"))
                  and "10.0.0.40" in str(coord.temporales.records("g1")),
                  "controlador caído al cumplirse: avisa y no pierde el apunte")
        controlador.caido = False
        await asyncio.sleep(0.8)
        await hass.async_block_till_done()
        comprobar("10.0.0.40" in en_g1() and not coord.temporales.records("g1"),
                  "cuando vuelve el controlador, la IP entra")
        temporal.RETRY_DELAY = 60

        # Grupo borrado mientras la IP estaba fuera: se olvida sin error.
        gid = nuevo["groupId"]
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": gid, "ip": "10.0.0.30"}, blocking=True
        )
        controlador.grupos.pop(gid)
        await coord.temporales.async_restore(gid)
        comprobar(not coord.temporales.records(gid) and bool(registros.con("ya no existe", "10.0.0.30")),
                  "si el grupo ya no existe, se olvida el apunte con un aviso")
        await coord.async_refresh()
        await hass.async_block_till_done()


        # ── Concurrencia: dos cambios a la vez no se pisan ──
        print("\n  · dos cambios a la vez")
        controlador.retardo = 0.02
        # Dos temporizadores que vencen juntos al arrancar (p. ej. tras un
        # reinicio largo): antes, el segundo PATCH pisaba al primero y una de
        # las dos IPs se quedaba fuera para siempre, con el apunte borrado.
        for una in ("10.0.0.22", "10.0.0.40"):
            await coord.temporales.async_remove("g1", una, 30)
            coord.temporales._data["g1"][una]["restore_at"] = (
                dt_util.utcnow() - timedelta(minutes=1)
            ).isoformat()
        await coord.temporales._async_save()
        comprobar(not {"10.0.0.22", "10.0.0.40"} & set(en_g1()), "las dos IPs están fuera")
        await hass.config_entries.async_reload(eid)
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        for _ in range(20):
            await asyncio.sleep(0.05)
            await hass.async_block_till_done()
            if not coord.temporales.records("g1"):
                break
        comprobar({"10.0.0.22", "10.0.0.40"} <= set(en_g1()) and not coord.temporales.records("g1"),
                  f"dos temporizadores que vencen juntos devuelven las dos IPs ({en_g1()})")

        await asyncio.gather(
            hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.51"}, blocking=True),
            hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.52"}, blocking=True),
            hass.services.async_call(DOMINIO, "remove_ip", {"group_id": "g1", "ip": "10.0.0.22"}, blocking=True),
        )
        comprobar({"10.0.0.51", "10.0.0.52"} <= set(en_g1()) and "10.0.0.22" not in en_g1(),
                  f"tres servicios a la vez: se aplican los tres ({en_g1()})")
        controlador.retardo = 0.0

        # El PATCH «sale bien» pero la IP no entra: el apunte no se borra.
        temporal.RETRY_DELAY = 0.3
        await coord.temporales.async_remove("g1", "10.0.0.51", 30)
        coord.temporales._data["g1"]["10.0.0.51"]["restore_at"] = dt_util.utcnow().isoformat()
        controlador.ignorar_patch = True
        coord.temporales._schedule("g1", "10.0.0.51")
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()
        comprobar("10.0.0.51" not in en_g1() and "10.0.0.51" in str(coord.temporales.records("g1"))
                  and bool(registros.con("10.0.0.51", "no consta")),
                  "si la IP no consta tras devolverla, se conserva el apunte y se reintenta")
        controlador.ignorar_patch = False
        await asyncio.sleep(0.5)
        await hass.async_block_till_done()
        comprobar("10.0.0.51" in en_g1() and not coord.temporales.records("g1"),
                  "y en el reintento entra")
        temporal.RETRY_DELAY = 60

        # Un fallo inesperado (no del controlador) tampoco pierde el reintento.
        temporal.RETRY_DELAY = 0.3
        await coord.temporales.async_remove("g1", "10.0.0.51", 30)
        coord.temporales._data["g1"]["10.0.0.51"]["restore_at"] = dt_util.utcnow().isoformat()
        original = coord.client.async_add_ip

        async def roto(*args, **kwargs):
            raise KeyError("campo que falta")

        coord.client.async_add_ip = roto
        coord.temporales._schedule("g1", "10.0.0.51")
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()
        comprobar(bool(registros.con("Error inesperado", "10.0.0.51"))
                  and ("g1", "10.0.0.51") in coord.temporales._timers,
                  "un error inesperado se registra con traza y se vuelve a programar")
        coord.client.async_add_ip = original
        await asyncio.sleep(0.5)
        await hass.async_block_till_done()
        comprobar("10.0.0.51" in en_g1(), "y luego entra")
        temporal.RETRY_DELAY = 60

        # Fichero con una hora de vuelta rota: la integración carga igual.
        await coord.temporales.async_remove("g1", "10.0.0.51", 30)
        coord.temporales._data["g1"]["10.0.0.51"]["restore_at"] = "no-es-una-fecha"
        await coord.temporales._async_save()
        await hass.config_entries.async_reload(eid)
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        await asyncio.sleep(0.2)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.LOADED and "10.0.0.51" in en_g1()
                  and bool(registros.con("no válida", "10.0.0.51")),
                  "un `restore_at` roto no impide cargar: avisa y devuelve la IP")

        # ── Validación de IPs en servicios y botones ──
        print("\n  · validación de IPs")
        import voluptuous as vol

        async def invalida(coro) -> bool:
            try:
                await coro
            except vol.Invalid:
                return True
            return False

        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.1.0/24", "description": "Red"}, blocking=True
        )
        red = next((e for e in controlador.grupos["g1"]["ipList"] if e["ip"] == "10.0.1.0"), {})
        comprobar(red.get("mask") == 24, f"una IP en CIDR se guarda con su máscara aparte ({red})")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.2.0", "mask": "16"}, blocking=True
        )
        red = next((e for e in controlador.grupos["g1"]["ipList"] if e["ip"] == "10.0.2.0"), {})
        comprobar(red.get("mask") == 16, f"la máscara como texto se convierte a número ({red})")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.300"}, blocking=True)),
                  "una IP imposible se rechaza antes de llegar al controlador")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.3.0/24", "mask": 16}, blocking=True)),
                  "CIDR y máscara que no coinciden: se rechaza")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "create_group", {"name": "X", "ips": [{"ip": "hola"}]}, blocking=True)),
                  "create_group con una IP mala: se rechaza")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "remove_ip", {"group_id": "g1", "ip": "no"}, blocking=True)),
                  "remove_ip con una IP mala: se rechaza")
        await hass.services.async_call(
            "text", "set_value", {"entity_id": ip, "value": "10.0.0.999"}, blocking=True
        )
        comprobar(await _falla(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g1_add_ip_button")}, blocking=True
        )) and "10.0.0.999" not in en_g1(), "el botón «Añadir IP» rechaza una IP mala con un error claro")
        await hass.services.async_call("text", "set_value", {"entity_id": ip, "value": ""}, blocking=True)

        # ── Icono y diagnóstico ──
        print("\n  · icono y diagnóstico")
        from homeassistant import loader

        integ = await loader.async_get_integration(hass, DOMINIO)
        comprobar(integ.has_branding, "HA ve el icono propio (carpeta brand/)")

        from custom_components.omada_ipgroups import diagnostics

        await coord.temporales.async_remove("g1", "10.0.0.40", 30)
        diag = await diagnostics.async_get_config_entry_diagnostics(hass, entrada)
        texto = json.dumps(diag, default=str)
        comprobar(diag["entry"]["data"]["password"] == "**REDACTED**"
                  and diag["entry"]["data"]["username"] == "**REDACTED**"
                  and '"clave"' not in texto and '"usuario"' not in texto,
                  "el diagnóstico tapa el usuario y la contraseña")
        comprobar({g["groupId"] for g in diag["groups"]} >= {"g1", "g2"}
                  and diag["controller"]["site_name"] == "Casa"
                  and diag["temporarily_removed"]["g1"][0]["ip"] == "10.0.0.40",
                  "y trae los grupos, el site y las IPs quitadas temporalmente")
        await coord.temporales.async_restore("g1")

        # ── Reconfigurar sin borrar la entrada ──
        print("\n  · reconfigurar")
        ids_antes = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), eid)}
        flujo = await hass.config_entries.flow.async_init(
            DOMINIO, context={"source": "reconfigure", "entry_id": eid}
        )
        sugeridos = {
            str(k): (k.description or {}).get("suggested_value") for k in flujo["data_schema"].schema
        }
        comprobar(flujo.get("step_id") == "reconfigure" and sugeridos.get("host") == "10.0.0.1"
                  and sugeridos.get("password") is None,
                  f"el formulario sale relleno con los datos actuales, sin la contraseña {sugeridos}")
        controlador.clave_mala = True
        mal = await hass.config_entries.flow.async_configure(
            flujo["flow_id"], {"host": "10.0.0.5", "port": 443, "username": "usuario", "password": "otra"}
        )
        comprobar(mal.get("errors") == {"base": "invalid_auth"}, "con una contraseña mala, avisa y no cambia nada")
        controlador.clave_mala = False
        bien = await hass.config_entries.flow.async_configure(
            flujo["flow_id"], {"host": "10.0.0.5", "port": 443, "username": "usuario"}
        )
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        ids_despues = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), eid)}
        comprobar(bien.get("reason") == "reconfigure_successful" and entrada.data["host"] == "10.0.0.5"
                  and entrada.data["password"] == "clave" and entrada.unique_id == "10.0.0.5:443:Casa"
                  and entrada.title == "Omada IP Groups (10.0.0.5)",
                  "cambia la IP; con la contraseña vacía conserva la que había")
        comprobar(entrada.state is ConfigEntryState.LOADED and ids_antes == ids_despues,
                  "se recarga sola y conserva todas las entidades")
        hub_nuevo = dr.async_get(hass).async_get_device_by_identifier((DOMINIO, eid), eid)
        comprobar(hub_nuevo is not None and hub is not None and hub_nuevo.id == hub.id
                  and hub_nuevo.name == "Omada IP Groups (10.0.0.5)"
                  and hub_nuevo.configuration_url == "https://10.0.0.5",
                  "el dispositivo del controlador se actualiza (nombre y enlace) sin duplicarse")

        # ── Recarga: nada duplicado, sin repetir el aviso del site ──
        print("\n  · recarga")
        antes = {d.id for d in dr.async_entries_for_config_entry(registro, entrada.entry_id)}
        await hass.config_entries.async_reload(entrada.entry_id)
        await hass.async_block_till_done()
        despues = {d.id for d in dr.async_entries_for_config_entry(registro, entrada.entry_id)}
        comprobar(entrada.state is ConfigEntryState.LOADED and antes == despues,
                  "tras recargar, los mismos dispositivos")
        sitio_despues = registros.con("no encontrado")
        comprobar(len(sitio_despues) == len(sitio) <= 1,
                  f"el aviso del site no se repite en cada arranque ({len(sitio)} → {len(sitio_despues)})")
        comprobar(_sesion_cerrada(controlador.clientes[-2]), "la sesión anterior se cierra al descargar")

        # ── Grupo borrado: su dispositivo se puede eliminar desde HA ──
        print("\n  · grupo borrado")
        await hass.services.async_call(
            "button", "press",
            {"entity_id": _entidad(hass, "button", f"{entrada.entry_id}_g2_delete_group_button")},
            blocking=True,
        )
        await hass.async_block_till_done()
        comprobar("g2" not in controlador.grupos, "el botón borra el grupo en el controlador")
        quitar = getattr(integracion, "async_remove_config_entry_device", None)
        dev_g2 = registro.async_get_device_by_identifier((DOMINIO, f"{entrada.entry_id}_g2"), entrada.entry_id)
        dev_g1 = registro.async_get_device_by_identifier((DOMINIO, f"{entrada.entry_id}_g1"), entrada.entry_id)
        comprobar(quitar is not None and await quitar(hass, entrada, dev_g2),
                  "el dispositivo de un grupo que ya no existe se puede eliminar")
        comprobar(quitar is not None and not await quitar(hass, entrada, dev_g1)
                  and not await quitar(hass, entrada, hub),
                  "el de un grupo vivo o el del controlador, no")

        # ── Controlador caído al arrancar HA ──
        print("\n  · fallos al arrancar")
        controlador.caido = True
        await hass.config_entries.async_reload(entrada.entry_id)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.SETUP_RETRY,
                  f"controlador caído → HA reintenta solo ({entrada.state})")
        comprobar(_sesion_cerrada(controlador.clientes[-1]), "y no deja la sesión HTTP abierta")

        controlador.caido = False
        await hass.config_entries.async_reload(entrada.entry_id)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.LOADED, "cuando vuelve, carga")

        controlador.clave_mala = True
        await hass.config_entries.async_reload(entrada.entry_id)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.SETUP_ERROR,
                  f"contraseña mala → error, sin reintentos inútiles ({entrada.state})")
        comprobar(_sesion_cerrada(controlador.clientes[-1]), "y tampoco deja la sesión abierta")
        reauth = [f for f in hass.config_entries.flow.async_progress_by_handler(DOMINIO)
                  if f["context"]["source"] == "reauth"]
        comprobar(len(reauth) == 1 and reauth[0]["step_id"] == "reauth_confirm",
                  "HA pide el usuario y la contraseña nuevos")
        controlador.clave_mala = False
        if reauth:
            fin = await hass.config_entries.flow.async_configure(
                reauth[0]["flow_id"], {"username": "usuario", "password": "nueva"}
            )
            await hass.async_block_till_done()
            comprobar(fin.get("reason") == "reauth_successful" and entrada.data["password"] == "nueva"
                      and entrada.state is ConfigEntryState.LOADED,
                      "al darlos, se guardan y la integración vuelve a cargar")

        # ── Alta nueva por el formulario ──
        print("\n  · alta por el formulario")
        flujo = await hass.config_entries.flow.async_init(DOMINIO, context={"source": "user"})
        resultado = await hass.config_entries.flow.async_configure(
            flujo["flow_id"],
            {"host": "10.0.0.9", "port": 443, "username": "u", "password": "p",
             "site_name": "Default", "verify_ssl": False},
        )
        await hass.async_block_till_done()
        comprobar(resultado.get("type") == "create_entry", f"el formulario crea la entrada ({resultado.get('type')})")
        comprobar(resultado.get("result") is not None and resultado["result"].data["site_name"] == "Casa",
                  "el formulario guarda el site que de verdad se usa")
        comprobar(_sesion_cerrada(controlador.clientes[-2]), "la sesión de prueba del formulario se cierra")

        # ── Borrar la integración con una IP fuera ──
        print("\n  · borrar la integración con una IP fuera")
        from homeassistant.components import persistent_notification

        nueva = resultado["result"]
        await nueva.runtime_data.temporales.async_remove("g1", "10.0.0.40", 30)
        fichero_nueva = directorio / ".storage" / f"omada_ipgroups.{nueva.entry_id}.temporales"
        comprobar(fichero_nueva.exists(), "la entrada nueva tiene su propio registro")
        await hass.config_entries.async_remove(nueva.entry_id)
        await hass.async_block_till_done()
        avisos = persistent_notification._async_get_or_create_notifications(hass)
        aviso = avisos.get(f"omada_ipgroups_{nueva.entry_id}_temporales", {})
        comprobar("10.0.0.40" in aviso.get("message", "") and "Cámara" in aviso.get("message", ""),
                  "avisa con una notificación de las IPs que se quedan fuera")
        comprobar(not fichero_nueva.exists(), "y borra su registro")

        print("\n  · avisos de obsoleto en todo el recorrido")
        # Cualquier report_usage de HA sobre la integración, lleve o no fecha de retirada.
        tardios = list(dict.fromkeys(registros.con("Detected that custom integration 'omada_ipgroups'")))
        comprobar(not tardios, f"ninguno en todo el recorrido (altas, recargas, grupos nuevos y borrados) {tardios or ''}")
    finally:
        await hass.async_stop(force=True)
        logging.getLogger().removeHandler(registros)


def test_home_assistant() -> None:
    try:
        import homeassistant  # noqa: F401
    except ImportError:
        comprobar(False, "Home Assistant instalado en el venv (hace falta para las pruebas)")
        return

    print("\nIntegración en un Home Assistant real")
    directorio = Path(tempfile.mkdtemp(prefix="omada_ipgroups_"))
    try:
        (directorio / "custom_components").mkdir()
        (directorio / "custom_components" / DOMINIO).symlink_to(BASE)
        asyncio.run(_recorrido(directorio))
    finally:
        shutil.rmtree(directorio, ignore_errors=True)


if __name__ == "__main__":
    test_manifest_y_traducciones()
    test_cliente_http()
    test_home_assistant()
    print()
    if fallos:
        print(f"{len(fallos)} FALLOS:")
        for f in fallos:
            print(f"  - {f}")
    else:
        print("Todo OK")
    # os._exit y no sys.exit: con HA 2026.9.2 y el Python 3.14.7 del venv, el
    # intérprete da un segfault al cerrarse si hay cualquier entrada de
    # configuración cargada (lo mismo pasa en Integracion_Matriculas).
    sys.stdout.flush()
    sys.stderr.flush()
    import os

    os._exit(1 if fallos else 0)
