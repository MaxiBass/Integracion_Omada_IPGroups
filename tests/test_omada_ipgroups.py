"""Pruebas de la integración Omada IP Groups. Se ejecutan sin pytest:

    /tmp/hav/bin/python tests/test_omada_ipgroups.py

Arrancan un Home Assistant real (el del venv) en un directorio temporal, con
la integración enlazada en `custom_components/`. El controlador Omada es un
doble en memoria que imita la Open API al nivel HTTP (token, errorCode,
PATCH del grupo entero, grupos que no pueden quedar vacíos...), tal como se
comprobó contra el controlador real el 07/12/2026 (DECISIONES §13). Todo
`api.py` —token, renovación, reintentos, leer el grupo, rehacer la lista,
construir el PATCH— es el código real.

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


# ── Controlador Omada falso (Open API, al nivel HTTP) ────────────────

OMADAC = "omadac-prueba"
CLIENT_ID = "cliente-prueba"
SECRETO = "secreto-prueba"


class ControladorFalso:
    """Lo que el cliente ve del controlador por la Open API.

    Imita lo comprobado en el real: errorCode con HTTP 200, el token en la
    cabecera `Authorization: AccessToken=…`, el PATCH que exige el grupo
    entero, los grupos IP que no pueden quedar vacíos ni pasar de 16 IPs, la
    descripción vacía que no se admite y el grupo «Any» que no se puede editar.
    """

    def __init__(self) -> None:
        self.caido = False
        self.clave_mala = False
        self.sites = [{"siteId": "site1", "name": "Casa"}]
        self.grupos: dict[str, dict] = {
            "g1": {
                "groupId": "g1", "name": "Invitados", "type": 0, "count": 1,
                "ipList": [{"ip": "10.0.0.20", "mask": 32, "description": "Tablet"}],
            },
            "g2": {
                "groupId": "g2", "name": "Bloqueados", "type": 0, "count": 1,
                "ipList": [{"ip": "10.0.0.70", "mask": 32, "description": "Consola"}],
            },
            # Un grupo de MACs: la lectura por tipo (/groups/0) no lo trae.
            "m1": {"groupId": "m1", "name": "Por MAC", "type": 2, "macAddressList": []},
        }
        self.tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.pedidos_token: list[str] = []  # grant_type de cada petición de token
        self.peticiones: list[tuple[str, str, dict | None]] = []
        self.clientes: list = []
        self._n = 0
        # Segundos que tarda cada respuesta: con > 0, dos operaciones a la
        # vez se intercalan como en el controlador de verdad.
        self.retardo = 0.0
        # El controlador contesta «OK» al PATCH pero no lo aplica.
        self.ignorar_patch = False
        # Respuestas forzadas (status, cuerpo) o excepciones, para las
        # siguientes peticiones que no son de token.
        self.forzadas: list = []

    def caducar_tokens(self) -> None:
        self.tokens.clear()

    def patches(self) -> list[dict]:
        return [c for m, _p, c in self.peticiones if m == "PATCH"]

    def _nuevo_token(self) -> dict:
        self._n += 1
        token, refresh = f"AT-{self._n}", f"RT-{self._n}"
        self.tokens.add(token)
        self.refresh_tokens.add(refresh)
        return {"errorCode": 0, "msg": "ok", "result": {
            "accessToken": token, "tokenType": "bearer", "expiresIn": 7200, "refreshToken": refresh}}

    def responder(self, method: str, url: str, params: dict | None, cuerpo: dict | None,
                  headers: dict | None):
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        params = params or {}
        if path == "/openapi/authorize/token":
            grant = params.get("grant_type")
            self.pedidos_token.append(grant)
            if self.clave_mala:
                return 200, {"errorCode": -44106, "msg": "The client id or client secret is invalid"}
            if grant == "client_credentials":
                if (cuerpo or {}) != {"omadacId": OMADAC, "client_id": CLIENT_ID, "client_secret": SECRETO}:
                    return 200, {"errorCode": -44106, "msg": "The client id or client secret is invalid"}
                return 200, self._nuevo_token()
            if grant == "refresh_token":
                refresh = params.get("refresh_token")
                if refresh not in self.refresh_tokens:
                    return 200, {"errorCode": -44114, "msg": "The refresh token has expired"}
                self.refresh_tokens.discard(refresh)  # de un solo uso
                return 200, self._nuevo_token()
            return 200, {"errorCode": -44111, "msg": "The Grant Type is Invalid"}

        self.peticiones.append((method, path, copy.deepcopy(cuerpo)))
        if self.forzadas:
            return self.forzadas.pop(0)
        token = (headers or {}).get("Authorization", "").removeprefix("AccessToken=")
        if token not in self.tokens:
            return 200, {"errorCode": -44112, "msg": "The access token has expired"}

        sites = f"/openapi/v1/{OMADAC}/sites"
        grupos = f"{sites}/site1/profiles/groups"
        if method == "GET" and path == sites:
            return 200, {"errorCode": 0, "msg": "Success.", "result": {"data": copy.deepcopy(self.sites)}}
        if method == "GET" and path == f"{grupos}/0":
            lista = [g for g in self.grupos.values() if g.get("type") == 0]
            return 200, {"errorCode": 0, "msg": "Success.", "result": copy.deepcopy(lista)}
        if method == "POST" and path == grupos:
            error = self._validar(cuerpo)
            if error:
                return 200, error
            self._n += 1
            gid = f"n{self._n}"
            self.grupos[gid] = {"groupId": gid, "count": len(cuerpo["ipList"]), **copy.deepcopy(cuerpo)}
            return 200, {"errorCode": 0, "msg": "Success.", "result": {"id": gid}}
        if path.startswith(f"{grupos}/0/"):
            gid = path.rsplit("/", 1)[1]
            if gid not in self.grupos:
                return 200, {"errorCode": -33703, "msg": "This group does not exist."}
            if self.grupos[gid].get("buildIn"):
                return 200, {"errorCode": -33729, "msg": "Default IpGroup not allowed to be edited."}
            if method == "DELETE":
                self.grupos.pop(gid)
                return 200, {"errorCode": 0, "msg": "Success."}
            if method == "PATCH":
                error = self._validar(cuerpo)
                if error:
                    return 200, error
                if not self.ignorar_patch:
                    self.grupos[gid].update({"name": cuerpo["name"], "ipList": copy.deepcopy(cuerpo["ipList"]),
                                             "count": len(cuerpo["ipList"])})
                return 200, {"errorCode": 0, "msg": "Success."}
        raise AssertionError(f"petición inesperada {method} {path}")

    @staticmethod
    def _validar(cuerpo: dict | None) -> dict | None:
        """Lo que el controlador real rechaza con -1001 sin tocar nada."""
        cuerpo = cuerpo or {}
        if not cuerpo.get("name") or "type" not in cuerpo:
            return {"errorCode": -1001, "msg": "Invalid request parameters."}
        if not cuerpo.get("ipList"):
            return {"errorCode": -1001, "msg": "The ipList of group should not be empty."}
        if len(cuerpo["ipList"]) > 16:
            return {"errorCode": -33726, "msg": "The number of Ips has reached the limit of IpGroup."}
        for entrada in cuerpo["ipList"]:
            if "description" in entrada and not entrada["description"]:
                return {"errorCode": -1001, "msg": "Invalid request parameters."}
            if set(entrada) - {"ip", "mask", "description"}:
                return {"errorCode": -1001, "msg": "Invalid request parameters."}
        return None


class _RespuestaFalsa:
    def __init__(self, cuerpo, status: int = 200, retardo: float = 0.0) -> None:
        self.cuerpo, self.status, self.retardo = cuerpo, status, retardo

    async def __aenter__(self):
        if self.retardo:
            await asyncio.sleep(self.retardo)
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def json(self, content_type=None):
        if isinstance(self.cuerpo, str):
            raise ValueError("no es JSON")
        return self.cuerpo


class SesionFalsa:
    """Una sesión propia de aiohttp que habla con el ControladorFalso.

    Como la de verdad: close() cierra también su conector y detach() la da por
    cerrada pero lo deja abierto; cerrada, ya no admite peticiones.
    """

    def __init__(self, controlador: ControladorFalso) -> None:
        self.controlador = controlador
        self.closed = False
        self.conector_abierto = True

    def request(self, method, url, params=None, json=None, headers=None, ssl=None, **_kw):
        import aiohttp

        if self.closed:
            raise RuntimeError("Session is closed")
        c = self.controlador
        if c.caido:
            raise aiohttp.ClientConnectionError("el controlador no responde")
        respuesta = c.responder(method, url, params, json, headers)
        if isinstance(respuesta, Exception):
            raise respuesta
        status, cuerpo = respuesta
        return _RespuestaFalsa(cuerpo, status, c.retardo)

    async def close(self) -> None:
        self.closed = True
        self.conector_abierto = False

    def detach(self) -> None:
        self.closed = True


class SesionDeHA(SesionFalsa):
    """La que da async_create_clientsession: el conector es compartido, close()
    no cierra nada (HA lo cambia por un aviso) y se suelta con detach()."""

    def __init__(self, controlador: ControladorFalso) -> None:
        super().__init__(controlador)
        self.conector_abierto = False  # es de HA: no hay que cerrarlo
        self.cierres = 0

    async def close(self) -> None:
        self.cierres += 1


def instalar_doble(controlador: ControladorFalso) -> None:
    """Hace que la integración hable con el doble en vez de con la red."""
    import custom_components.omada_ipgroups as integracion
    from custom_components.omada_ipgroups import api, config_flow

    class ClienteContado(api.OmadaOpenApiClient):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            controlador.clientes.append(self)

        # Sin session_factory (el formulario), la sesión es del cliente.
        def _new_session(self):
            return SesionFalsa(controlador)

    integracion.OmadaOpenApiClient = ClienteContado
    config_flow.OmadaOpenApiClient = ClienteContado

    # La sesión de HA necesita el componente `network` (resolvedor DNS con
    # zeroconf), que el HA mínimo de estas pruebas no carga.
    def sesion(hass, verify_ssl=True, auto_cleanup=True, **kwargs):
        assert auto_cleanup is False, "la sesión la tiene que soltar el cliente"
        return SesionDeHA(controlador)

    integracion.async_create_clientsession = sesion


# ── Cliente HTTP real (api.py) contra el controlador falso ───────────


def test_cliente_http() -> None:
    try:
        import aiohttp
        from custom_components.omada_ipgroups import api
    except ImportError:
        comprobar(False, "Home Assistant instalado en el venv (hace falta para las pruebas)")
        return

    print("\nCliente de la Open API (token, reintentos y grupos)")

    def cliente(ctrl, secreto=SECRETO, omadac=OMADAC):
        return api.OmadaOpenApiClient(
            "10.0.0.1", omadac, CLIENT_ID, secreto, "Casa",
            session_factory=lambda: SesionFalsa(ctrl),
        )

    async def falla(coro, tipo) -> bool:
        try:
            await coro
        except tipo:
            return True
        return False

    async def recorrido() -> None:
        comprobar(api.normalize_url("10.0.0.1") == "https://10.0.0.1"
                  and api.normalize_url(" https://10.0.0.1:443/ ") == "https://10.0.0.1:443"
                  and api.url_host_port("https://10.0.0.1") == ("10.0.0.1", 443)
                  and api.url_host_port("10.0.0.1:8043") == ("10.0.0.1", 8043),
                  "la URL se normaliza (https://, sin barra final) y se saca host y puerto")

        # Alta: token con client_credentials y site por nombre.
        ctrl = ControladorFalso()
        c = cliente(ctrl)
        await c.async_setup()
        comprobar(ctrl.pedidos_token == ["client_credentials"] and c.site_name == "Casa",
                  "al arrancar pide un token (client_credentials) y encuentra el site")
        grupos = await c.async_get_ip_groups()
        comprobar(sorted(g["groupId"] for g in grupos) == ["g1", "g2"],
                  "lee solo los grupos IP (por tipo), no el de MACs")

        # Credenciales malas: error de autenticación (HA pedirá los datos).
        for que, kwargs in (("secret malo", {"secreto": "otro"}), ("ID de Omada malo", {"omadac": "otro"})):
            c2 = cliente(ControladorFalso(), **kwargs)
            comprobar(await falla(c2.async_setup(), api.OmadaAuthError), f"{que} → OmadaAuthError")
        ctrl_caido = ControladorFalso()
        ctrl_caido.caido = True
        comprobar(await falla(cliente(ctrl_caido).async_setup(), api.OmadaConnectionError),
                  "controlador caído → OmadaConnectionError (HA reintenta solo)")

        # Token rechazado (-44112): pide otro y repite una vez.
        antes = len(ctrl.pedidos_token)
        ctrl.caducar_tokens()
        comprobar(len(await c.async_get_ip_groups()) == 2 and len(ctrl.pedidos_token) == antes + 1,
                  "token caducado (-44112): pide otro y repite la petición")
        comprobar(ctrl.pedidos_token[-1] == "refresh_token",
                  f"y lo pide con el refresh token ({ctrl.pedidos_token[-1]})")

        # Sigue rechazado tras renovarlo: error, sin bucle.
        ctrl.forzadas = [(200, {"errorCode": -44112, "msg": "x"}), (200, {"errorCode": -44112, "msg": "x"})]
        antes = len(ctrl.peticiones)
        comprobar(await falla(c.async_get_ip_groups(), api.OmadaApiError)
                  and len(ctrl.peticiones) == antes + 2,
                  "si el token nuevo también se rechaza, da error (sin bucle)")
        ctrl.forzadas = []

        # HTTP 401: también es token caducado.
        ctrl.forzadas = [(401, {"errorCode": -1, "msg": "no"})]
        comprobar(len(await c.async_get_ip_groups()) == 2, "HTTP 401: pide otro token y repite")

        # Renovación antes de caducar: con el refresh token; si no vale, uno nuevo.
        c._token_expires = 0
        antes = len(ctrl.pedidos_token)
        await c.async_get_ip_groups()
        comprobar(ctrl.pedidos_token[antes:] == ["refresh_token"],
                  "a punto de caducar: lo renueva con el refresh token")
        ctrl.refresh_tokens.clear()
        c._token_expires = 0
        antes = len(ctrl.pedidos_token)
        await c.async_get_ip_groups()
        comprobar(ctrl.pedidos_token[antes:] == ["refresh_token", "client_credentials"],
                  "si el refresh token ya no vale, pide uno nuevo con las credenciales")

        # Varias peticiones con el token caducado a la vez: un solo token nuevo.
        ctrl.retardo = 0.02
        ctrl.caducar_tokens()
        antes = len(ctrl.pedidos_token)
        resultado = await asyncio.gather(*(c.async_get_ip_groups() for _ in range(3)), return_exceptions=True)
        comprobar(all(isinstance(r, list) for r in resultado) and len(ctrl.pedidos_token) == antes + 1,
                  f"tres peticiones con el token caducado a la vez: un solo token nuevo ({len(ctrl.pedidos_token) - antes})")
        ctrl.retardo = 0.0

        # Rechazo normal del controlador: ni renueva ni repite.
        ctrl.forzadas = [(200, {"errorCode": -33717, "msg": "This IP group has been used in the ACL rule."})]
        antes, antes_t = len(ctrl.peticiones), len(ctrl.pedidos_token)
        comprobar(await falla(c.async_delete_ip_group("g1"), api.OmadaApiError)
                  and len(ctrl.peticiones) == antes + 1 and len(ctrl.pedidos_token) == antes_t,
                  "un rechazo (grupo en uso por una ACL, con HTTP 200) no se repite")
        comprobar("g1" in ctrl.grupos, "y el grupo sigue ahí")

        # Fallos de red: POST y DELETE no se repiten; GET y PATCH una vez.
        for metodo, coro in (("POST", lambda: c.async_create_ip_group("X", [{"ip": "10.0.0.90"}])),
                             ("DELETE", lambda: c.async_delete_ip_group("g2"))):
            ctrl.forzadas = [aiohttp.ClientConnectionError("cortado")]
            antes = len(ctrl.peticiones)
            comprobar(await falla(coro(), api.OmadaConnectionError) and len(ctrl.peticiones) == antes + 1,
                      f"fallo de red en un {metodo}: no se repite")
        ctrl.forzadas = [aiohttp.ClientConnectionError("cortado")]
        comprobar(len(await c.async_get_ip_groups()) == 2, "fallo de red en una lectura: se repite una vez")

        # Respuestas raras: error claro, no un KeyError/AttributeError.
        for cuerpo, que in (([1, 2], "una lista"), ({"errorCode": 0}, "sin `result`"),
                            ({"msg": "?"}, "sin errorCode"), ({"errorCode": 0, "result": "x"}, "grupos que no son lista")):
            ctrl.forzadas = [(200, cuerpo)]
            comprobar(await falla(c.async_get_ip_groups(), api.OmadaApiError), f"respuesta con {que}: OmadaApiError")
        ctrl.forzadas = [(500, "<html>error</html>"), (500, "<html>error</html>")]
        comprobar(await falla(c.async_get_ip_groups(), api.OmadaConnectionError),
                  "una página HTML de error: fallo de conexión, no un error raro")

        # El PATCH lleva el grupo entero; sin descripción, sin el campo.
        ctrl.peticiones.clear()
        await c.async_add_ip("g1", "10.0.0.21")
        cuerpo = ctrl.patches()[-1]
        comprobar(cuerpo == {"name": "Invitados", "type": 0, "ipList": [
            {"ip": "10.0.0.20", "mask": 32, "description": "Tablet"}, {"ip": "10.0.0.21", "mask": 32}]},
                  f"añadir una IP manda el grupo entero, sin `description` vacía ({cuerpo})")
        comprobar([e["ip"] for e in ctrl.grupos["g1"]["ipList"]] == ["10.0.0.20", "10.0.0.21"],
                  "y el controlador la guarda")
        antes = len(ctrl.patches())
        await c.async_add_ip("g1", "10.0.0.21")
        comprobar(len(ctrl.patches()) == antes, "añadir una IP que ya está no manda nada")
        antes = len(ctrl.patches())
        await c.async_remove_ip("g1", "10.0.0.99")
        comprobar(len(ctrl.patches()) == antes, "quitar una IP que no está tampoco")

        # Grupo vacío: se rechaza antes de mandar nada.
        antes = len(ctrl.peticiones)
        comprobar(await falla(c.async_remove_ip("g2", "10.0.0.70"), api.OmadaEmptyGroupError)
                  and not any(m == "PATCH" for m, *_ in ctrl.peticiones[antes:])
                  and len(ctrl.grupos["g2"]["ipList"]) == 1,
                  "quitar la última IP de un grupo: error claro, sin mandar el PATCH")
        comprobar(await falla(c.async_create_ip_group("Vacío", []), api.OmadaEmptyGroupError),
                  "crear un grupo sin IPs: error claro")
        comprobar(await falla(c.async_update_ip_group("g1", "Invitados", []), api.OmadaEmptyGroupError),
                  "update_group sin IPs: error claro")

        # El grupo «Any» del controlador no se puede editar.
        ctrl.grupos["any"] = {"groupId": "any", "name": "IPGroup_Any", "type": 0, "buildIn": True,
                              "ipList": [{"ip": "0.0.0.0", "mask": 0}]}
        comprobar(await falla(c.async_add_ip("any", "10.0.0.5"), api.OmadaApiError)
                  and ctrl.grupos["any"]["ipList"] == [{"ip": "0.0.0.0", "mask": 0}],
                  "el grupo «Any» integrado no se toca (-33729)")
        ctrl.grupos.pop("any")

        # Crear: devuelve el id y conserva las IPs.
        resultado = await c.async_create_ip_group("Nuevo", [{"ip": "10.0.0.30", "description": ""}])
        gid = (resultado or {}).get("id")
        comprobar(gid in ctrl.grupos and ctrl.grupos[gid]["ipList"] == [{"ip": "10.0.0.30", "mask": 32}],
                  "crear un grupo devuelve su id y no manda descripciones vacías")

        # Dos add_ip a la vez: el segundo lee después del PATCH del primero.
        ctrl.retardo = 0.02
        await asyncio.gather(c.async_add_ip("g1", "10.0.0.61"), c.async_add_ip("g1", "10.0.0.62"))
        ctrl.retardo = 0.0
        comprobar({"10.0.0.61", "10.0.0.62"} <= {e["ip"] for e in ctrl.grupos["g1"]["ipList"]},
                  "dos add_ip a la vez: entran los dos")

        # PATCH con fallo de red: se relee el grupo y se rehace el cambio.
        ips = lambda: [e["ip"] for e in ctrl.grupos["g1"]["ipList"]]
        normal = ctrl.responder
        averias: list[str] = []

        def con_averia(method, url, params, cuerpo, headers):
            if method != "PATCH" or not averias:
                return normal(method, url, params, cuerpo, headers)
            if averias.pop(0) == "aplicado":
                normal(method, url, params, cuerpo, headers)
            else:  # no llega, y entretanto alguien cambia el grupo en la web
                ctrl.grupos["g1"]["ipList"] = [e for e in ctrl.grupos["g1"]["ipList"] if e["ip"] != "10.0.0.61"]
                ctrl.grupos["g1"]["ipList"].append({"ip": "10.0.0.63", "mask": 32})
            return aiohttp.ClientConnectionError("cortado")

        ctrl.responder = con_averia
        averias[:] = ["perdido"]
        await c.async_add_ip("g1", "10.0.0.64")
        comprobar({"10.0.0.63", "10.0.0.64"} <= set(ips()) and "10.0.0.61" not in ips(),
                  f"al repetir un cambio no deshace lo que se hizo en la web ({ips()})")
        averias[:] = ["aplicado"]
        antes = len(ctrl.patches())
        await c.async_remove_ip("g1", "10.0.0.64")
        comprobar("10.0.0.64" not in ips() and len(ctrl.patches()) == antes + 1,
                  "si el primero sí había entrado, no lo manda otra vez")
        ctrl.responder = normal

        # Orden, espacios y huecos reservados.
        await c.async_add_ip("g1", "10.0.0.9", description=" Tele ")
        comprobar(ips() == sorted(ips(), key=lambda i: int(i.split(".")[-1])) and ips()[0] == "10.0.0.9"
                  and ctrl.grupos["g1"]["ipList"][0]["description"] == "Tele",
                  f"la lista va ordenada por IP y la descripción sin espacios de más ({ips()})")

        # Lo que nunca debe salir en el registro ni en un error.
        raro = api.OmadaOpenApiClient("10.0.0.1", OMADAC, "cli/raro", "se+creto/1", "Casa",
                                      session_factory=lambda: SesionFalsa(ctrl))
        raro._access_token, raro._refresh_token = "AT-x", "RT-x"
        texto = raro._safe(f"/{OMADAC}/token?client_id=cli%2Fraro&client_secret=se%2Bcreto%2F1&refresh_token=RT-x se+creto/1 AT-x")
        comprobar(not any(s in texto for s in (OMADAC, "cli%2Fraro", "se%2Bcreto", "se+creto", "RT-x", "AT-x")),
                  f"las credenciales se tapan también dentro de una URL ({texto})")

        # Lo que nunca debe ir en las peticiones: el secret en la URL de datos.
        comprobar(all(SECRETO not in str(p) for p in ctrl.peticiones),
                  "el Client Secret solo viaja al pedir el token")
        await c.async_close()

    async def sesiones_reales() -> None:
        """Con sesiones de aiohttp de verdad y el close() cambiado por HA."""
        from homeassistant.helpers.frame import warn_use

        c = api.OmadaOpenApiClient("10.0.0.1", OMADAC, CLIENT_ID, SECRETO, "Casa")
        await c.async_close()  # sin abrir: no falla
        propia = c._session = c._session_factory()
        conector = propia.connector
        await c.async_close()
        comprobar(propia.closed and conector.closed, "la sesión propia se cierra, y su conector también")

        compartido = aiohttp.TCPConnector()
        de_ha = aiohttp.ClientSession(connector=compartido)
        de_ha.close = warn_use(de_ha.close, "closes the Home Assistant aiohttp session")
        c = api.OmadaOpenApiClient("10.0.0.1", OMADAC, CLIENT_ID, SECRETO, "Casa",
                                   session_factory=lambda: de_ha)
        c._session = c._session_factory()
        try:
            await c.async_close()
            aviso = None
        except RuntimeError as err:  # fuera de una integración, warn_use lanza
            aviso = err
        comprobar(aviso is None and de_ha.closed and not compartido.closed,
                  f"la de HA se suelta sin close() y sin cerrar el conector compartido ({aviso})")
        de_ha.detach()
        await compartido.close()

    asyncio.run(recorrido())
    asyncio.run(sesiones_reales())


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


def _entrada(version: int = 2):
    """Una entrada como la de casa. La v1 es la de antes de la Open API
    (usuario y contraseña); la 2, la de ahora. Ambas con el site por
    defecto, que el controlador no tiene."""
    from types import MappingProxyType

    from homeassistant.config_entries import ConfigEntry

    if version == 1:
        data = {"host": "10.0.0.1", "port": 443, "username": "usuario", "password": "clave",
                "site_name": "Default", "verify_ssl": False}
    else:
        data = {"url": "https://10.0.0.1", "omadac_id": OMADAC, "client_id": CLIENT_ID,
                "client_secret": SECRETO, "site_name": "Default", "verify_ssl": False}
    return ConfigEntry(
        data=data,
        discovery_keys=MappingProxyType({}),
        domain=DOMINIO,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Omada IP Groups (10.0.0.1)",
        unique_id="10.0.0.1:443:Default",
        version=version,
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


async def _error(coro) -> str | None:
    """El mensaje del HomeAssistantError que da la llamada (None si no falla)."""
    from homeassistant.exceptions import HomeAssistantError

    try:
        await coro
    except HomeAssistantError as err:
        return str(err)
    return None


async def _falla(coro) -> bool:
    """True si la llamada da un HomeAssistantError (error claro para el usuario)."""
    return await _error(coro) is not None


def _sesion_cerrada(cliente) -> bool:
    """Sin sesión, o cerrada como toca (la de HA con detach(), la propia con close())."""
    sesion = cliente._session
    return sesion is None or (
        sesion.closed and not sesion.conector_abierto and not getattr(sesion, "cierres", 0)
    )


async def _poner(hass, unique_id: str, valor: str, plataforma: str = "text") -> None:
    servicio = "set_value" if plataforma in ("text", "number") else "select_option"
    clave = "option" if plataforma == "select" else "value"
    await hass.services.async_call(
        plataforma, servicio, {"entity_id": _entidad(hass, plataforma, unique_id), clave: valor}, blocking=True
    )


async def _recorrido(directorio: Path) -> None:
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    registros = _Registros()
    logging.getLogger().addHandler(registros)
    hass = await _arrancar_hass(directorio)
    controlador = ControladorFalso()
    instalar_doble(controlador)
    import custom_components.omada_ipgroups as integracion
    from custom_components.omada_ipgroups.api import EMPTY_GROUP_MESSAGE

    try:
        # ── Alta y avisos de HA ──
        print("\n  · alta de una entrada")
        entrada = _entrada()
        await hass.config_entries.async_add(entrada)
        await hass.async_block_till_done()
        comprobar(entrada.state is ConfigEntryState.LOADED, f"la entrada carga ({entrada.state})")
        if entrada.state is not ConfigEntryState.LOADED:
            print("\n".join(registros.mensajes[-5:]))
        comprobar(controlador.pedidos_token == ["client_credentials"],
                  f"pide un solo token al arrancar ({controlador.pedidos_token})")

        via = registros.con("omada_ipgroups", "via_device")
        comprobar(not via, f"sin aviso de `via_device` obsoleto ({len(via)} avisos)")
        obsoletos = registros.con("omada_ipgroups", "deprecated")
        comprobar(not obsoletos, f"ningún otro aviso de obsoleto {obsoletos or ''}")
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
        eid = entrada.entry_id
        ip = _entidad(hass, "text", f"{eid}_g1_new_ip")
        desc = _entidad(hass, "text", f"{eid}_g1_new_ip_desc")
        await hass.services.async_call("text", "set_value", {"entity_id": ip, "value": "10.0.0.21"}, blocking=True)
        await hass.services.async_call("text", "set_value", {"entity_id": desc, "value": "Portátil"}, blocking=True)
        await _pulsar(hass, f"{eid}_g1_add_ip_button")
        g1 = controlador.grupos["g1"]
        comprobar([e["ip"] for e in g1["ipList"]] == ["10.0.0.20", "10.0.0.21"], "la IP se añade al grupo")
        comprobar(g1["ipList"][1]["description"] == "Portátil", "con su descripción")
        comprobar(controlador.patches()[-1] == {"name": "Invitados", "type": 0, "ipList": [
            {"ip": "10.0.0.20", "mask": 32, "description": "Tablet"},
            {"ip": "10.0.0.21", "mask": 32, "description": "Portátil"}]},
                  "el PATCH lleva el grupo entero (nombre, tipo y todas las IPs)")
        comprobar(hass.states.get(ip).state == "" and hass.states.get(desc).state == "",
                  "los campos se vacían tras añadir")
        comprobar(hass.states.get(sensor.entity_id).state == "2", "el sensor se refresca")

        seleccion = _entidad(hass, "select", f"{eid}_g1_remove_ip_select")
        quitar = _entidad(hass, "button", f"{eid}_g1_remove_ip_button")
        comprobar(hass.states.get(seleccion).state == "unknown",
                  f"«IP a quitar» empieza sin ninguna IP elegida ({hass.states.get(seleccion).state!r})")
        comprobar(await _falla(hass.services.async_call("button", "press", {"entity_id": quitar}, blocking=True))
                  and len(g1["ipList"]) == 2,
                  "sin elegir una, «Quitar IP seleccionada» da error y no quita nada")
        await hass.services.async_call(
            "select", "select_option", {"entity_id": seleccion, "option": "10.0.0.20 (Tablet)"}, blocking=True
        )
        await _pulsar(hass, f"{eid}_g1_remove_ip_button")
        comprobar([e["ip"] for e in g1["ipList"]] == ["10.0.0.21"], "quita la IP seleccionada, no otra")
        comprobar(hass.states.get(seleccion).state == "unknown",
                  f"después, «IP a quitar» se queda vacía en vez de saltar a otra IP "
                  f"({hass.states.get(seleccion).state!r})")

        # ── Grupos que no pueden quedar vacíos ──
        print("\n  · Omada no admite grupos IP vacíos")
        g2 = controlador.grupos["g2"]
        patches = len(controlador.patches())
        await _poner(hass, f"{eid}_g2_remove_ip_select", "10.0.0.70 (Consola)", "select")
        mensaje = await _error(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g2_remove_ip_button")}, blocking=True))
        comprobar(mensaje == EMPTY_GROUP_MESSAGE and len(g2["ipList"]) == 1
                  and len(controlador.patches()) == patches,
                  f"quitar la última IP: «{mensaje}», sin tocar el grupo ni mandar nada")
        await _poner(hass, f"{eid}_g2_remove_ip_select", "10.0.0.70 (Consola)", "select")
        mensaje = await _error(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g2_temp_remove_button")}, blocking=True))
        fuera_g2 = hass.states.get(_entidad(hass, "sensor", f"{eid}_g2_temp_removed"))
        comprobar(mensaje == EMPTY_GROUP_MESSAGE and len(g2["ipList"]) == 1 and fuera_g2.state == "0",
                  "quitarla temporalmente tampoco: mismo aviso y nada apuntado")
        mensaje = await _error(hass.services.async_call(
            DOMINIO, "remove_ip", {"group_id": "g2", "ip": "10.0.0.70"}, blocking=True))
        comprobar(mensaje == EMPTY_GROUP_MESSAGE and len(g2["ipList"]) == 1,
                  "ni con el servicio remove_ip")

        async def invalida(coro) -> bool:
            # HA 2026.12 sustituye voluptuous por probatio: según qué se
            # importó antes, el error es de uno u otro. Vale cualquier
            # «Invalid» de validación de datos.
            try:
                await coro
            except Exception as err:  # noqa: BLE001
                return any(c.__name__ == "Invalid" for c in type(err).__mro__)
            return False

        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "create_group", {"name": "Vacío", "ips": []}, blocking=True)),
                  "create_group sin IPs se rechaza antes de llegar al controlador")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "update_group", {"group_id": "g1", "name": "Invitados", "ips": []}, blocking=True)),
                  "update_group sin IPs, también")

        # «Crear grupo» con su primera IP.
        await _poner(hass, f"{eid}_new_group_name", "Laboratorio")
        mensaje = await _error(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_create_group_button")}, blocking=True))
        comprobar(mensaje is not None and "IP del nuevo grupo" in mensaje
                  and not any(g["name"] == "Laboratorio" for g in controlador.grupos.values()),
                  f"«Crear grupo» sin IP: pide la primera IP y no crea nada ({mensaje})")
        await _poner(hass, f"{eid}_new_group_ip", "10.0.0.999")
        comprobar(await _falla(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_create_group_button")}, blocking=True)),
                  "con una IP mala, error claro")
        await _poner(hass, f"{eid}_new_group_ip", "10.0.0.80")
        await _poner(hass, f"{eid}_new_group_ip_desc", "Primera")
        await _pulsar(hass, f"{eid}_create_group_button")
        lab = next((g for g in controlador.grupos.values() if g["name"] == "Laboratorio"), None)
        comprobar(lab is not None and lab["ipList"] == [{"ip": "10.0.0.80", "mask": 32, "description": "Primera"}],
                  f"con nombre e IP, crea el grupo con esa IP ({lab and lab['ipList']})")
        comprobar(all(hass.states.get(_entidad(hass, "text", f"{eid}_{s}")).state == ""
                      for s in ("new_group_name", "new_group_ip", "new_group_ip_desc")),
                  "y vacía los tres campos")
        comprobar(lab is not None and registro.async_get_device_by_identifier(
            (DOMINIO, f"{eid}_{lab['groupId']}"), eid) is not None,
                  "el grupo nuevo aparece como dispositivo sin reiniciar")

        # ── Servicios ──
        print("\n  · servicios")
        await hass.services.async_call(
            DOMINIO, "create_group",
            {"name": "Nuevo", "ips": [{"ip": "10.0.0.30"}, {"ip": "10.0.0.31", "description": "Uno"}, {"ip": "10.0.0.32"}]},
            blocking=True,
        )
        await hass.async_block_till_done()
        nuevo = next(g for g in controlador.grupos.values() if g["name"] == "Nuevo")
        comprobar(nuevo["ipList"] == [{"ip": "10.0.0.30", "mask": 32}, {"ip": "10.0.0.31", "mask": 32, "description": "Uno"},
                                      {"ip": "10.0.0.32", "mask": 32}],
                  "create_group crea el grupo con sus IPs (sin `description` vacía)")
        await hass.services.async_call(
            DOMINIO, "update_group", {"group_id": "g1", "name": "Invitados", "ips": [{"ip": "10.0.0.22"}]},
            blocking=True,
        )
        comprobar(g1["ipList"] == [{"ip": "10.0.0.22", "mask": 32}], "update_group reemplaza la lista")
        await hass.services.async_call(
            DOMINIO, "update_group",
            {"group_id": "g1", "name": "Invitados", "ips": [{"ip": "10.0.0.22"}], "description": "Otra"},
            blocking=True,
        )
        comprobar(g1["ipList"] == [{"ip": "10.0.0.22", "mask": 32}] and "description" not in controlador.patches()[-1],
                  "la descripción del grupo se ignora (en la Open API los grupos IP no tienen)")

        # ── Quitar una IP temporalmente (p. ej. dar Internet un rato) ──
        print("\n  · quitar una IP temporalmente")
        from homeassistant.util import dt as dt_util

        from custom_components.omada_ipgroups import temporal

        coord = entrada.runtime_data
        en_g1 = lambda: [e["ip"] for e in controlador.grupos["g1"]["ipList"]]  # noqa: E731
        fuera = lambda: hass.states.get(_entidad(hass, "sensor", f"{eid}_g1_temp_removed"))  # noqa: E731
        fichero = directorio / ".storage" / f"omada_ipgroups.{eid}.temporales"

        minutos = _entidad(hass, "number", f"{eid}_g1_temp_minutes")
        comprobar(float(hass.states.get(minutos).state) == 60, "«Minutos fuera del grupo» empieza en 60")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.40", "description": "Cámara"}, blocking=True
        )
        await hass.services.async_call(
            "select", "select_option", {"entity_id": seleccion, "option": "10.0.0.40 (Cámara)"}, blocking=True
        )
        await hass.services.async_call("number", "set_value", {"entity_id": minutos, "value": 30}, blocking=True)
        antes = dt_util.utcnow()
        await _pulsar(hass, f"{eid}_g1_temp_remove_button")
        comprobar("10.0.0.40" not in en_g1() and "10.0.0.22" in en_g1(),
                  f"«Quitar temporalmente» saca solo la IP seleccionada ({en_g1()})")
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
        comprobar(devuelta == {"ip": "10.0.0.40", "mask": 32, "description": "Cámara"},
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

        # Grupo borrado mientras la IP estaba fuera: el botón da error y el
        # apunte se queda (una lectura suelta sin el grupo no basta, §15).
        gid = nuevo["groupId"]
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": gid, "ip": "10.0.0.30"}, blocking=True
        )
        controlador.grupos.pop(gid)
        comprobar(await _falla(coord.temporales.async_restore(gid)) and coord.temporales.records(gid),
                  "si el grupo no sale, «Volver a añadir» da error y no olvida la IP")
        await hass.services.async_call(DOMINIO, "remove_ip", {"group_id": gid, "ip": "10.0.0.30"}, blocking=True)
        comprobar(not coord.temporales.records(gid), "y remove_ip borra el apunte aunque el grupo ya no exista")
        await coord.async_refresh()
        await hass.async_block_till_done()

        # ── Concurrencia: dos cambios a la vez no se pisan ──
        print("\n  · dos cambios a la vez")
        controlador.retardo = 0.02
        await hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.23"}, blocking=True)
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

        # ── Token y controlador caído en marcha ──
        print("\n  · token y controlador caído")
        controlador.caducar_tokens()
        antes = len(controlador.pedidos_token)
        await coord.async_refresh()
        comprobar(coord.last_update_success and controlador.pedidos_token[antes:] == ["refresh_token"],
                  "token caducado: el sondeo lo renueva solo, sin errores")
        controlador.caido = True
        for _ in range(3):
            await coord.async_refresh()
        await hass.async_block_till_done()
        sensor_g1 = _entidad(hass, "sensor", f"{eid}_g1")
        comprobar(hass.states.get(sensor_g1).state == "unavailable",
                  "controlador caído: las entidades pasan a no disponibles")
        errores = registros.con("Error consultando grupos IP")
        comprobar(len(errores) == 1, f"y avisa una sola vez, no en cada sondeo ({len(errores)})")
        comprobar(not registros.con("Fallo de red"), "ni un aviso de reintento por sondeo")
        controlador.caido = False
        await coord.async_refresh()
        await hass.async_block_till_done()
        comprobar(hass.states.get(sensor_g1).state not in ("unavailable", "unknown"),
                  "cuando vuelve, las entidades vuelven a estar disponibles")

        # Credenciales rechazadas en marcha: a la tercera las pide, sin parar.
        def pide_datos() -> list:
            return [f for f in hass.config_entries.flow.async_progress_by_handler(DOMINIO)
                    if f["context"]["source"] == "reauth"]

        controlador.clave_mala = True
        controlador.caducar_tokens()
        controlador.refresh_tokens.clear()
        for _ in range(2):
            await coord.async_refresh()
        await hass.async_block_till_done()
        comprobar(not pide_datos(), "dos rechazos de las credenciales: aún no pide nada")
        for _ in range(3):
            await coord.async_refresh()
        await hass.async_block_till_done()
        comprobar(len(pide_datos()) == 1, f"a la tercera pide las credenciales, una vez ({len(pide_datos())})")
        controlador.clave_mala = False
        await coord.async_refresh()
        await hass.async_block_till_done()
        comprobar(coord.last_update_success, "y si las vuelve a aceptar, sigue sola")
        for flujo in pide_datos():
            hass.config_entries.flow.async_abort(flujo["flow_id"])

        # Solo administradores (las automatizaciones no llevan usuario).
        from homeassistant.core import Context
        from homeassistant.exceptions import Unauthorized

        # El primero que se crea es el propietario: que sea el administrador.
        jefe = await hass.auth.async_create_user("Jefe", group_ids=["system-admin"])
        normal = await hass.auth.async_create_user("Normal", group_ids=["system-users"])
        for servicio, datos in (("add_ip", {"ip": "10.0.0.77"}), ("restore_ips", {}),
                                ("remove_ip_temporarily", {"ip": "10.0.0.51"}), ("delete_group", {})):
            try:
                await hass.services.async_call(DOMINIO, servicio, {"group_id": "g1", **datos},
                                               blocking=True, context=Context(user_id=normal.id))
                negado = False
            except Unauthorized:
                negado = True
            comprobar(negado and "g1" in controlador.grupos and "10.0.0.77" not in en_g1(),
                      f"{servicio}: un usuario sin permisos de administrador no puede")
        await hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.77"},
                                       blocking=True, context=Context(user_id=jefe.id))
        comprobar("10.0.0.77" in en_g1(), "un administrador sí")

        # ── Validación de IPs en servicios y botones ──
        print("\n  · validación de IPs")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.1.0/24", "description": "Red"}, blocking=True
        )
        red = next((e for e in controlador.grupos["g1"]["ipList"] if e["ip"] == "10.0.1.0"), {})
        comprobar(red.get("mask") == 24, f"una IP en CIDR se guarda con su máscara aparte ({red})")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.2.0.0", "mask": "16"}, blocking=True
        )
        red = next((e for e in controlador.grupos["g1"]["ipList"] if e["ip"] == "10.2.0.0"), {})
        comprobar(red.get("mask") == 16, f"la máscara como texto se convierte a número ({red})")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.300"}, blocking=True)),
                  "una IP imposible se rechaza antes de llegar al controlador")
        comprobar(await invalida(hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.3.0/24", "mask": 16}, blocking=True)),
                  "CIDR y máscara que no coinciden: se rechaza")
        for dato in ({"ip": "10.0.0.50/24"}, {"ip": "10.0.0.50", "mask": 24}, {"ip": "0.0.0.0/0"},
                     {"ip": "10.0.0.0", "mask": 0}):
            comprobar(await invalida(hass.services.async_call(
                DOMINIO, "add_ip", {"group_id": "g1", **dato}, blocking=True)),
                      f"{dato}: se rechaza, metería una red entera")
        await hass.services.async_call("text", "set_value", {"entity_id": ip, "value": "10.0.0.50/24"}, blocking=True)
        mensaje = await _error(hass.services.async_call(
            "button", "press", {"entity_id": _entidad(hass, "button", f"{eid}_g1_add_ip_button")}, blocking=True))
        comprobar("256 direcciones" in (mensaje or "") and "escribe 10.0.0.50" in mensaje and "10.0.0.50" not in en_g1(),
                  f"el botón explica por qué no la añade ({mensaje})")
        await hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": "10.0.0.50"}, blocking=True)
        await hass.services.async_call(DOMINIO, "remove_ip", {"group_id": "g1", "ip": "10.0.0.50/24"}, blocking=True)
        comprobar("10.0.0.50" not in en_g1(), "al quitar sí se admite con la máscara")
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
        datos = diag["entry"]["data"]
        comprobar(all(datos[k] == "**REDACTED**" for k in ("client_secret", "client_id", "omadac_id"))
                  and SECRETO not in texto and OMADAC not in texto and CLIENT_ID not in texto,
                  "el diagnóstico tapa el ID de Omada, el Client ID y el Client Secret")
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
        comprobar(flujo.get("step_id") == "reconfigure" and sugeridos.get("url") == "https://10.0.0.1"
                  and sugeridos.get("client_id") == CLIENT_ID and sugeridos.get("client_secret") is None,
                  "el formulario sale relleno con los datos actuales, sin el Client Secret")
        controlador.clave_mala = True
        mal = await hass.config_entries.flow.async_configure(
            flujo["flow_id"], {"url": "https://10.0.0.5", "omadac_id": OMADAC, "client_id": CLIENT_ID,
                               "client_secret": "otro"}
        )
        comprobar(mal.get("errors") == {"base": "invalid_auth"}, "con credenciales malas, avisa y no cambia nada")
        controlador.clave_mala = False
        bien = await hass.config_entries.flow.async_configure(
            flujo["flow_id"], {"url": "10.0.0.5", "omadac_id": OMADAC, "client_id": CLIENT_ID}
        )
        await hass.async_block_till_done()
        coord = entrada.runtime_data
        ids_despues = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), eid)}
        comprobar(bien.get("reason") == "reconfigure_successful" and entrada.data["url"] == "https://10.0.0.5"
                  and entrada.data["client_secret"] == SECRETO and entrada.unique_id == "10.0.0.5:443:Casa"
                  and entrada.title == "Omada IP Groups (10.0.0.5)",
                  "cambia la URL; con el Client Secret vacío conserva el que había")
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
        from custom_components.omada_ipgroups import button as modulo_boton

        borrar = f"{entrada.entry_id}_g2_delete_group_button"
        reloj = [1000.0]
        reloj_real = modulo_boton._monotonic
        modulo_boton._monotonic = lambda: reloj[0]
        try:
            aviso = await _error(_pulsar(hass, borrar))
            comprobar(aviso is not None and "pulsa otra vez" in aviso and "g2" in controlador.grupos,
                      f"la primera pulsación de «Borrar este grupo» solo avisa ({aviso})")
            reloj[0] += modulo_boton.CONFIRM_DELETE_SECONDS + 1
            aviso = await _error(_pulsar(hass, borrar))
            comprobar(aviso is not None and "g2" in controlador.grupos,
                      "pasado el plazo, la segunda pulsación vuelve a pedir confirmación")
            reloj[0] += 5
            comprobar(await _error(_pulsar(hass, borrar)) is None and "g2" not in controlador.grupos,
                      "la segunda pulsación dentro del plazo borra el grupo en el controlador")
        finally:
            modulo_boton._monotonic = reloj_real
        quitar_dev = getattr(integracion, "async_remove_config_entry_device", None)
        dev_g2 = registro.async_get_device_by_identifier((DOMINIO, f"{entrada.entry_id}_g2"), entrada.entry_id)
        dev_g1 = registro.async_get_device_by_identifier((DOMINIO, f"{entrada.entry_id}_g1"), entrada.entry_id)
        comprobar(quitar_dev is not None and await quitar_dev(hass, entrada, dev_g2),
                  "el dispositivo de un grupo que ya no existe se puede eliminar")
        comprobar(quitar_dev is not None and not await quitar_dev(hass, entrada, dev_g1)
                  and not await quitar_dev(hass, entrada, hub),
                  "el de un grupo vivo o el del controlador, no")

        # ── Fallos al arrancar ──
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
                  f"credenciales rechazadas → error, sin reintentos inútiles ({entrada.state})")
        comprobar(_sesion_cerrada(controlador.clientes[-1]), "y tampoco deja la sesión abierta")
        reauth = [f for f in hass.config_entries.flow.async_progress_by_handler(DOMINIO)
                  if f["context"]["source"] == "reauth"]
        comprobar(len(reauth) == 1 and reauth[0]["step_id"] == "reauth_confirm",
                  "HA pide los datos de la Open API otra vez")
        controlador.clave_mala = False
        if reauth:
            fin = await hass.config_entries.flow.async_configure(
                reauth[0]["flow_id"],
                {"url": "https://10.0.0.5", "omadac_id": OMADAC, "client_id": CLIENT_ID, "client_secret": SECRETO},
            )
            await hass.async_block_till_done()
            comprobar(fin.get("reason") == "reauth_successful" and entrada.state is ConfigEntryState.LOADED
                      and entrada.unique_id == "10.0.0.5:443:Casa",
                      "al darlos, la integración vuelve a cargar (misma entrada)")

        # ── Alta nueva por el formulario ──
        print("\n  · alta por el formulario")
        flujo = await hass.config_entries.flow.async_init(DOMINIO, context={"source": "user"})
        resultado = await hass.config_entries.flow.async_configure(
            flujo["flow_id"],
            {"url": "10.0.0.9", "omadac_id": OMADAC, "client_id": CLIENT_ID, "client_secret": SECRETO,
             "site_name": "", "verify_ssl": False},
        )
        await hass.async_block_till_done()
        comprobar(resultado.get("type") == "create_entry", f"el formulario crea la entrada ({resultado.get('type')})")
        nueva_data = resultado.get("result") and resultado["result"].data
        comprobar(bool(nueva_data) and nueva_data["site_name"] == "Casa" and nueva_data["url"] == "https://10.0.0.9"
                  and resultado["result"].title == "Omada IP Groups (10.0.0.9)",
                  "guarda la URL completa y el site que de verdad se usa")
        comprobar(type(controlador.clientes[-2]._session) is SesionFalsa
                  and _sesion_cerrada(controlador.clientes[-2]),
                  "la sesión de prueba del formulario es propia y se cierra con su conector")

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

        print("\n  · secretos y avisos en todo el recorrido")
        comprobar(not [m for m in registros.mensajes if SECRETO in m or OMADAC in m],
                  "el registro de HA nunca muestra el Client Secret ni el ID de Omada")
        tardios = list(dict.fromkeys(registros.con("Detected that custom integration 'omada_ipgroups'")))
        comprobar(not tardios, f"ningún aviso de HA sobre la integración en todo el recorrido {tardios or ''}")
        cierres = sum(getattr(c._session, "cierres", 0) for c in controlador.clientes)
        comprobar(cierres == 0, f"nunca se llama a close() de una sesión de HA ({cierres})")
    finally:
        await hass.async_stop(force=True)
        logging.getLogger().removeHandler(registros)


async def _recorrido_migracion(directorio: Path) -> None:
    """Una entrada de la v1 (usuario y contraseña) pasa a la Open API sin
    perder el entry_id, y por tanto sin perder sus entidades."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import entity_registry as er

    registros = _Registros()
    logging.getLogger().addHandler(registros)
    hass = await _arrancar_hass(directorio)
    controlador = ControladorFalso()
    instalar_doble(controlador)
    try:
        entrada = _entrada(version=1)
        await hass.config_entries.async_add(entrada)
        await hass.async_block_till_done()
        comprobar(entrada.version == 2 and entrada.data.get("url") == "https://10.0.0.1"
                  and "password" not in entrada.data and "username" not in entrada.data,
                  "la entrada v1 se migra: URL guardada, usuario y contraseña borrados")
        comprobar(entrada.state is ConfigEntryState.SETUP_ERROR and controlador.pedidos_token == [],
                  "sin credenciales de la Open API no arranca ni llama al controlador")
        reauth = [f for f in hass.config_entries.flow.async_progress_by_handler(DOMINIO)
                  if f["context"]["source"] == "reauth"]
        comprobar(len(reauth) == 1, "y HA pide los datos con «Reautenticar»")
        if reauth:
            flujo = await hass.config_entries.flow.async_configure(reauth[0]["flow_id"])
            sugeridos = {str(k): (k.description or {}).get("suggested_value")
                         for k in flujo["data_schema"].schema}
            comprobar(sugeridos.get("url") == "https://10.0.0.1",
                      "el formulario sale con la URL del controlador ya puesta")
            fin = await hass.config_entries.flow.async_configure(
                reauth[0]["flow_id"],
                {"url": "https://10.0.0.1", "omadac_id": OMADAC, "client_id": CLIENT_ID, "client_secret": SECRETO},
            )
            await hass.async_block_till_done()
            comprobar(fin.get("reason") == "reauth_successful" and entrada.state is ConfigEntryState.LOADED,
                      "con los datos de la Open API, carga")
        unicos = {e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entrada.entry_id)}
        comprobar(f"{entrada.entry_id}_g1" in unicos and entrada.unique_id == "10.0.0.1:443:Default",
                  "misma entrada: los unique_id de las entidades no cambian")
    finally:
        await hass.async_stop(force=True)
        logging.getLogger().removeHandler(registros)


async def _recorrido_aviso(directorio: Path) -> None:
    """Una IP quitada un rato que no puede volver a su grupo (DECISIONES §14)."""
    from homeassistant.components import persistent_notification
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util

    registros = _Registros()
    logging.getLogger().addHandler(registros)
    hass = await _arrancar_hass(directorio)
    controlador = ControladorFalso()
    # «Invitados», lleno: 16 IPs. La descripción lleva un guion bajo a
    # propósito: Telegram rechaza el mensaje entero si queda uno suelto.
    controlador.grupos["g1"]["ipList"] = [
        {"ip": "10.0.0.20", "mask": 32, "description": "Equipo_prueba"},
        *({"ip": f"10.0.0.{n}", "mask": 32} for n in range(101, 116)),
    ]
    instalar_doble(controlador)
    una = "10.0.0.20"
    mensajes: list[str] = []
    fallo: list[Exception] = []

    async def notificar(llamada) -> None:
        if fallo:
            raise fallo[0]
        mensajes.append(llamada.data["message"])

    hass.services.async_register("notify", "send_message", notificar)
    hass.states.async_set("notify.prueba", "unknown")

    try:
        entrada = _entrada()
        await hass.config_entries.async_add(entrada)
        await hass.async_block_till_done()
        eid = entrada.entry_id
        clase = type(entrada.runtime_data.temporales)

        def gestor():
            return entrada.runtime_data.temporales

        def dentro() -> bool:
            return una in [e["ip"] for e in controlador.grupos["g1"]["ipList"]]

        def notificacion(sufijo: str = "no_vuelven") -> str | None:
            avisos = persistent_notification._async_get_or_create_notifications(hass)
            return avisos.get(f"omada_ipgroups_{eid}_{sufijo}", {}).get("message")

        async def quitar(minutos_tarde: float) -> None:
            """La quita 10 minutos y hace que su hora fuera hace `minutos_tarde`."""
            await hass.services.async_call(
                DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": una, "minutes": 10}, blocking=True
            )
            await poner_hora(minutos_tarde)

        async def poner_hora(minutos_tarde: float) -> None:
            gestor()._data["g1"][una]["restore_at"] = (
                dt_util.utcnow() - timedelta(minutes=minutos_tarde)
            ).isoformat()
            await gestor()._async_save()

        async def reintentar() -> None:
            """Lo que hace el temporizador cada minuto."""
            if cancelar := gestor()._timers.pop(("g1", una), None):
                cancelar()
            await gestor()._async_expired("g1", una, dt_util.utcnow())

        async def recargar() -> None:
            await hass.config_entries.async_reload(eid)
            await hass.async_block_till_done()
            await asyncio.sleep(0.1)  # la vuelta que ya tocaba
            await hass.async_block_till_done()

        async def anadir(ip: str) -> None:
            await hass.services.async_call(DOMINIO, "add_ip", {"group_id": "g1", "ip": ip}, blocking=True)

        async def sacar(ip: str) -> None:
            await hass.services.async_call(DOMINIO, "remove_ip", {"group_id": "g1", "ip": ip}, blocking=True)

        # ── Configurar ──
        print("\n  · a quién avisar, en Configurar")
        flujo = await hass.config_entries.options.async_init(eid)
        fin = await hass.config_entries.options.async_configure(
            flujo["flow_id"], {"notify_entity": "notify.prueba"}
        )
        await hass.async_block_till_done()
        comprobar(flujo.get("step_id") == "init" and fin.get("type") == "create_entry"
                  and dict(entrada.options) == {"notify_entity": "notify.prueba"},
                  "se elige la entidad y se guarda")
        flujo = await hass.config_entries.options.async_init(eid)
        sugeridos = {str(k): (k.description or {}).get("suggested_value") for k in flujo["data_schema"].schema}
        comprobar(sugeridos == {"notify_entity": "notify.prueba"}, "al volver a entrar sale la elegida")
        hass.config_entries.options.async_abort(flujo["flow_id"])

        # ── Alguien ocupa su hueco ──
        print("\n  · el grupo se llena mientras está fuera")
        async def ocupar(ip: str) -> None:
            """Como si la añadieran en la web de Omada."""
            controlador.grupos["g1"]["ipList"].append({"ip": ip, "mask": 32})

        await quitar(4)
        mensaje = await _error(anadir("10.0.0.99")) or ""
        comprobar("quitadas temporalmente" in mensaje and len(controlador.grupos["g1"]["ipList"]) == 15,
                  f"desde HA no se puede ocupar su hueco ({mensaje})")
        await ocupar("10.0.0.99")
        await reintentar()
        comprobar(not dentro() and notificacion() is None and not mensajes,
                  "4 minutos tarde: se reintenta, aún sin avisar")
        await poner_hora(6)
        await reintentar()
        texto = notificacion() or ""
        comprobar("10.0.0.20 (Equipo_prueba) tenía que volver a «Invitados»" in texto and "está lleno" in texto,
                  f"6 minutos tarde: notificación con la IP, el grupo y el motivo ({texto[:150]!r})")
        comprobar(len(mensajes) == 1 and "10.0.0.20 (Equipo prueba)" in mensajes[0] and "_" not in mensajes[0],
                  f"y un mensaje sin caracteres que Telegram rechace ({mensajes})")
        persistent_notification.async_dismiss(hass, f"omada_ipgroups_{eid}_no_vuelven")
        await reintentar()
        comprobar(notificacion() is None and len(mensajes) == 1,
                  "si se descarta, el reintento siguiente no la vuelve a poner ni repite el mensaje")
        await recargar()
        comprobar(notificacion() is not None and len(mensajes) == 1,
                  "tras recargar vuelve a salir la notificación, pero no se repite el mensaje")
        await sacar("10.0.0.99")
        await reintentar()
        comprobar(dentro() and notificacion() is None, "al hacerle sitio vuelve, y la notificación se quita sola")
        comprobar(len(mensajes) == 2 and "ya ha vuelto" in mensajes[1], f"y lo dice ({mensajes[1:]})")

        # Alguien la devuelve a mano y la quita otro rato antes del reintento.
        await quitar(6)
        await ocupar("10.0.0.99")
        await reintentar()
        atascada = notificacion() is not None
        await sacar("10.0.0.99")
        await anadir(una)
        await quitar(-10)
        comprobar(atascada and notificacion() is None, "si se quita otro rato, el aviso de antes ya no vale")
        await hass.services.async_call(DOMINIO, "restore_ips", {"group_id": "g1", "ip": una}, blocking=True)

        # ── El controlador no responde al arrancar ──
        print("\n  · la integración no puede arrancar")
        mensajes.clear()
        await quitar(-10)
        controlador.caido = True
        await recargar()
        comprobar(entrada.state is ConfigEntryState.SETUP_RETRY and notificacion() is None,
                  "controlador caído y la IP aún en plazo: sin aviso")
        controlador.caido = False
        await recargar()
        await poner_hora(20)
        controlador.caido = True
        await recargar()
        comprobar("no responde" in (notificacion() or "") and len(mensajes) == 1,
                  f"controlador caído y la IP con retraso: avisa aunque no arranque ({mensajes})")
        await recargar()
        comprobar(entrada.state is ConfigEntryState.SETUP_RETRY and len(mensajes) == 1,
                  "HA sigue reintentando el arranque y el mensaje no se repite")
        original = clase._async_report_stuck

        async def roto(self) -> None:
            raise KeyError("fallo en el aviso")

        clase._async_report_stuck = roto
        await recargar()
        clase._async_report_stuck = original
        comprobar(entrada.state is ConfigEntryState.SETUP_RETRY
                  and bool(registros.con("Error inesperado avisando", "fallo en el aviso")),
                  "un fallo en el propio aviso no impide que HA reintente")
        controlador.caido = False
        await recargar()
        comprobar(dentro() and notificacion() is None and "ya ha vuelto" in mensajes[-1],
                  "cuando responde, la IP vuelve y el aviso se quita")

        mensajes.clear()
        await quitar(-10)
        controlador.clave_mala = True
        await recargar()
        texto = notificacion() or ""
        comprobar(entrada.state is ConfigEntryState.SETUP_ERROR and "tiene que volver" in texto
                  and "no podrá" in texto and "credenciales" in texto and len(mensajes) == 1,
                  f"credenciales rechazadas: avisa ya, porque HA no lo va a reintentar ({texto[:150]!r})")
        controlador.clave_mala = False
        await recargar()
        comprobar(entrada.state is ConfigEntryState.LOADED and notificacion() is None
                  and gestor().records("g1") and not dentro(),
                  "con las buenas se quita el aviso, y la IP sigue fuera hasta su hora")

        # ── El aviso no sale a la primera ──
        print("\n  · Telegram no está o falla")
        mensajes.clear()
        gestor()._data["g1"][una].pop("notified")
        controlador.caido = True
        await poner_hora(6)
        hass.states.async_set("notify.prueba", "unavailable")
        await reintentar()
        comprobar(not mensajes and notificacion() is not None, "sin la entidad, queda la notificación de HA")
        hass.states.async_set("notify.prueba", "unknown")
        fallo.append(HomeAssistantError("sin conexión"))
        await reintentar()
        comprobar(not mensajes and ("g1", una) in gestor()._timers,
                  "si el envío falla, la vuelta se sigue reintentando")
        fallo.clear()
        await reintentar()
        comprobar(len(mensajes) == 1, "y el mensaje sale en cuanto se puede")

        # ── Recargar con una vuelta a medias ──
        print("\n  · recargar con una vuelta a medias")
        viejo = gestor()
        controlador.caido, controlador.retardo = False, 0.1
        viejo._cancel("g1", una)
        vuelta = asyncio.create_task(viejo._async_expired("g1", una, dt_util.utcnow()))
        await asyncio.sleep(0.05)
        viejo.async_unload()
        controlador.caido = True
        await vuelta
        comprobar(not viejo._timers, "lo que quedaba de la carga anterior no se reprograma")
        controlador.caido, controlador.retardo = False, 0.0
        await recargar()
        comprobar(dentro() and notificacion() is None, "y la carga nueva la devuelve")

        # ── Cambiar de idea con la IP fuera ──
        print("\n  · cambiar el plazo o quitarla del todo")
        await quitar(-10)
        antes = gestor().records("g1")[0]["description"]
        await hass.services.async_call(
            DOMINIO, "remove_ip_temporarily", {"group_id": "g1", "ip": una, "minutes": 120}, blocking=True)
        falta = dt_util.parse_datetime(gestor().records("g1")[0]["restore_at"]) - dt_util.utcnow()
        comprobar(timedelta(minutes=119) < falta < timedelta(minutes=121) and not dentro()
                  and gestor().records("g1")[0]["description"] == antes,
                  f"quitarla otra vez cambia el plazo ({falta})")
        await sacar(una)
        comprobar(not gestor().records("g1") and ("g1", una) not in gestor()._timers and not dentro(),
                  "remove_ip cancela la vuelta")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": una, "description": "Equipo_prueba"}, blocking=True)
        # Quitarla del todo mientras está volviendo: gana lo último.
        await quitar(0)
        gestor()._cancel("g1", una)
        controlador.retardo = 0.02
        await asyncio.gather(gestor()._async_expired("g1", una, dt_util.utcnow()), sacar(una))
        controlador.retardo = 0.0
        comprobar(not dentro() and not gestor().records("g1"), "también si justo estaba volviendo")
        await hass.services.async_call(
            DOMINIO, "add_ip", {"group_id": "g1", "ip": una, "description": "Equipo_prueba"}, blocking=True)

        # ── Se pierde la respuesta al quitarla ──
        print("\n  · se pierde la respuesta al quitarla")
        normal = controlador.responder

        def averia(aplicar: bool, luego_caido: bool):
            def responder(method, url, params, cuerpo, headers):
                import aiohttp

                if method != "PATCH":
                    return normal(method, url, params, cuerpo, headers)
                if aplicar:
                    normal(method, url, params, cuerpo, headers)
                controlador.caido = luego_caido
                return aiohttp.ClientConnectionError("cortado")
            return responder

        def pedir(minutos: int):
            return hass.services.async_call(DOMINIO, "remove_ip_temporarily",
                                            {"group_id": "g1", "ip": una, "minutes": minutos}, blocking=True)

        for aplicar, caido, minutos, queda, que in (
            (True, True, 10, True, "aplicada y sin respuesta: queda apuntada y volverá"),
            (False, True, 0, True, "sin saber si salió y sin plazo: queda apuntada"),
            (False, False, 10, True, "sigue dentro pero podría aplicarse: queda apuntada"),
            (False, False, 0, False, "sigue dentro y sin plazo: no se apunta"),
        ):
            controlador.responder = averia(aplicar, caido)
            mensaje = await _error(pedir(minutos)) or ""
            controlador.responder, controlador.caido = normal, False
            comprobar(bool(mensaje) and bool(gestor().records("g1")) is queda
                      and ((("g1", una) in gestor()._timers) is (queda and minutos > 0)), f"{que} ({mensaje[:70]!r})")
            if queda:
                await hass.services.async_call(DOMINIO, "restore_ips", {"group_id": "g1", "ip": una}, blocking=True)
            dentro_veces = [e["ip"] for e in controlador.grupos["g1"]["ipList"]].count(una)
            comprobar(dentro_veces == 1 and not gestor().records("g1"), "  y acaba en el grupo, una sola vez")

        # ── El sensor sigue a la vista con el controlador caído ──
        await quitar(-10)
        controlador.caido = True
        await entrada.runtime_data.async_refresh()
        await hass.async_block_till_done()
        fuera = hass.states.get(_entidad(hass, "sensor", f"{eid}_g1_temp_removed"))
        comprobar(fuera.state == "1", f"controlador caído: «Quitadas temporalmente» sigue diciendo 1 ({fuera.state})")
        controlador.caido = False
        await hass.services.async_call(DOMINIO, "restore_ips", {"group_id": "g1", "ip": una}, blocking=True)

        # ── El grupo ya no existe ──
        print("\n  · el grupo ya no existe")
        mensajes.clear()
        await quitar(0)
        grupo = controlador.grupos.pop("g1")
        await reintentar()
        comprobar(bool(gestor().records("g1")) and not mensajes, "una lectura sin el grupo no basta para olvidar la IP")
        await poner_hora(6)
        otros = {g: controlador.grupos.pop(g) for g in list(controlador.grupos)}
        await reintentar()
        comprobar(bool(gestor().records("g1")), "ni una lista vacía, por mucho retraso que lleve")
        controlador.grupos.update(otros)
        mensajes.clear()
        await reintentar()
        texto = notificacion(f"sin_grupo_{una}") or ""
        comprobar("«Invitados» ya no existe" in texto and una in texto and len(mensajes) == 1
                  and not gestor().records("g1"),
                  f"se olvida como antes, pero ahora avisa ({texto[:90]!r})")
        controlador.grupos["g1"] = grupo

        # ── Borrar la integración con una atascada ──
        print("\n  · borrar la integración con una IP atascada")
        await anadir(una)
        await quitar(6)
        await ocupar("10.0.0.99")
        await reintentar()
        comprobar(notificacion() is not None, "atascada otra vez")
        await hass.config_entries.async_remove(eid)
        await hass.async_block_till_done()
        comprobar(notificacion() is None and una in (notificacion("temporales") or ""),
                  "la notificación de que se reintenta se cambia por la de que ya no volverá sola")

        tardios = list(dict.fromkeys(registros.con("Detected that custom integration 'omada_ipgroups'")))
        comprobar(not tardios, f"ningún aviso de HA sobre la integración {tardios or ''}")
        comprobar(len(registros.con("Error inesperado")) == 1, "ni más errores inesperados que el provocado")
    finally:
        await hass.async_stop(force=True)
        logging.getLogger().removeHandler(registros)


def test_home_assistant() -> None:
    try:
        import homeassistant  # noqa: F401
    except ImportError:
        comprobar(False, "Home Assistant instalado en el venv (hace falta para las pruebas)")
        return

    for titulo, recorrido in (("Integración en un Home Assistant real", _recorrido),
                              ("Paso de la v1 (usuario y contraseña) a la Open API", _recorrido_migracion),
                              ("Aviso si una IP no puede volver a su grupo", _recorrido_aviso)):
        print(f"\n{titulo}")
        directorio = Path(tempfile.mkdtemp(prefix="omada_ipgroups_"))
        try:
            (directorio / "custom_components").mkdir()
            (directorio / "custom_components" / DOMINIO).symlink_to(BASE)
            asyncio.run(recorrido(directorio))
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
    # os._exit y no sys.exit: con HA 2026.9+ y el Python 3.14 del venv, el
    # intérprete da un segfault al cerrarse si hay cualquier entrada de
    # configuración cargada (lo mismo pasa en Integracion_Matriculas).
    sys.stdout.flush()
    sys.stderr.flush()
    import os

    os._exit(1 if fallos else 0)
