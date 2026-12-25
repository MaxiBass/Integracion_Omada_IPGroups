# Omada IP Groups — Registro de decisiones y problemas resueltos

Este documento no explica qué hace el código (para eso están los docstrings
de cada fichero). Recoge por qué se hizo así, qué se probó y qué queda
pendiente.

---

## 1. Cómo se habla con el controlador

> Desde la v0.5.0 la integración usa la Open API oficial (§13). Lo que
> sigue describe la API interna de las versiones anteriores.

La integración se escribió a principios de agosto de 2026 a partir de las
peticiones que hace el propio panel web del controlador (un OC220 con
firmware 5.x), capturadas con las DevTools del navegador. No usa la API
"Open API" de Omada ni la nube de TP-Link.

Lo que no es evidente y costó descubrir (detalle en el docstring de `api.py`):

- **El login es el único endpoint sin el prefijo `/{omadacId}/`.** La propia
  respuesta del login trae ese `omadacId` para el resto.
- **Sin un GET previo (a `/api/info`) el login devuelve 500.** El
  controlador necesita que exista la sesión Java antes del login, igual que
  cuando el navegador carga la página.
- **aiohttp tira la cookie de sesión si el host es una IP**, salvo con
  `CookieJar(unsafe=True)`.
- **El PATCH de un grupo reemplaza el grupo entero**: la lista de IPs y
  también la descripción. Por eso `add_ip` y `remove_ip` leen el grupo, lo
  modifican y lo reenvían completo. Ver §4.4.
- Cada entrada de `ipList` lleva un `key` (en las capturas, un epoch en ms).
- El id del grupo viene en `groupId`, no en `id`.
- El certificado es autofirmado: la verificación SSL va desactivada por
  defecto.

Si la sesión caducó (o el controlador se reinició), el cliente rehace
sesión y login y repite la petición una vez; si vuelve a fallar, da error.
Así se recupera solo sin recargar la integración. Hasta la v0.3.2 lo hacía
con **cualquier** fallo, también con los rechazos normales del controlador y
repitiendo escrituras tras un fallo de red; desde la v0.4.0 solo en los
casos de §11.

## 2. Por qué entidades `text` / `select` / `button`

Para poder añadir y quitar IPs desde un panel sin depender de ayudantes
(`input_text`, scripts) creados a mano: cada grupo trae sus propios campos
y botones. Los campos de texto viven en memoria (se vacían al reiniciar).

El desplegable «IP a quitar» empieza sin ninguna IP elegida, y los botones
«Quitar IP seleccionada» y «Quitar temporalmente» no hacen nada (dan error)
hasta que se elige una. Hasta la v0.3.1 mostraba la primera IP del grupo por
defecto; ver §9.

## 3. Identificadores que no se deben cambiar

Las entidades de casa ya existen con estos `unique_id`, y los dispositivos
con estos identificadores. Cambiarlos crearía entidades nuevas y dejaría
las viejas huérfanas:

- Sensor de un grupo: `{entry_id}_{groupId}`
- Por grupo: `{entry_id}_{groupId}_new_ip`, `_new_ip_desc`,
  `_remove_ip_select`, `_add_ip_button`, `_remove_ip_button`,
  `_delete_group_button`; desde v0.3.0 también `_temp_remove_button`,
  `_restore_button`, `_temp_minutes` y `_temp_removed`
- Del controlador: `{entry_id}_new_group_name`, `{entry_id}_create_group_button`
- Dispositivos: `(omada_ipgroups, {entry_id})` el controlador y
  `(omada_ipgroups, {entry_id}_{groupId})` cada grupo.

## 4. Revisión de septiembre de 2026 (v0.2.0)

Al pasar la integración a este repositorio (27/09/2026) se revisó entera.
Cada fallo se reprodujo primero con el código original en
`tests/test_omada_ipgroups.py` (con el código original fallan 17
comprobaciones) y después se
arregló. Además se simuló la actualización en casa: HA con el código viejo,
parada, y el mismo directorio de configuración con el nuevo. Mismas
entidades, mismos dispositivos y mismos enlaces entre ellos.

### 4.1. Aviso de `via_device` obsoleto

El registro de HA mostraba, en cada arranque:

> Detected that custom integration 'omada_ipgroups' calls
> `device_registry.async_get_or_create` with a deprecated `via_device`
> parameter; use `via_device_id` instead … This will stop working in Home
> Assistant 2027.8.0

Desde HA 2026.9 el dispositivo padre ya no se indica con su identificador
(`via_device=(dominio, id)`), porque los identificadores dejaron de ser
únicos entre entradas. Se indica con el id del dispositivo en el registro
(`via_device_id`).

Arreglo, siguiendo el patrón de las integraciones oficiales (p. ej.
`bsblan`): `async_setup_entry` registra el dispositivo del controlador
**antes** de crear las entidades, y cada grupo obtiene su id con
`dr.async_get_device_id_by_identifier`. Los dispositivos de casa ya
estaban enlazados al controlador, así que no cambia nada visible.

### 4.2. El sensor repetía el nombre del grupo

El sensor de cada grupo se llamaba igual que su dispositivo, y con
`has_entity_name` HA los concatena: se veía «X X». Ahora el sensor no tiene
nombre propio (es la entidad principal del dispositivo) y se ve «X». El
`entity_id` no cambia: lo guarda el registro.

Efecto secundario aceptado: si se renombra un grupo en Omada, el nombre
nuevo aparece al reiniciar o recargar, no en el siguiente sondeo.

### 4.3. Controlador caído al arrancar HA → integración muerta

Si el controlador no respondía cuando arrancaba HA (p. ej. tras un corte de
luz, si HA arranca antes), `async_setup_entry` lanzaba `HomeAssistantError`
y la entrada se quedaba en error hasta recargarla a mano. Ahora:

- controlador inalcanzable → `ConfigEntryNotReady`: HA reintenta solo;
- usuario o contraseña mal → `ConfigEntryError`: error claro y sin
  reintentos (reintentar con una contraseña mala solo acumula intentos de
  login fallidos en el controlador). Desde v0.3.1 es `ConfigEntryAuthFailed`,
  que tampoco reintenta pero además pide los datos nuevos (§8).

En los dos casos, y si falla el primer sondeo, se cierra la sesión HTTP; antes
se quedaba abierta.

También se puso un límite de 30 s a cada petición: sin él, aiohttp espera
hasta 5 minutos, y con el controlador colgado cada sondeo y cada botón se
quedaban bloqueados ese tiempo. Una respuesta que no es JSON (la página de
error de un 500) cuenta ahora como fallo de conexión, en vez de un error
inesperado con traza.

### 4.4. Añadir o quitar una IP borraba la descripción del grupo

`add_ip` y `remove_ip` reenviaban el grupo con `description=""`, y como el
PATCH reemplaza el grupo entero, la descripción se perdía. Ahora conservan
la que tenía. El servicio `update_group` sin `description` también la
conserva (antes la borraba); con `description`, la cambia.

En casa ningún grupo tenía descripción, así que no se había perdido nada.

### 4.5. `key` repetidos al crear un grupo con varias IPs

Todas las entradas nuevas recibían el mismo `key` (el milisegundo actual).
Ahora cada una lleva uno distinto. No se llegó a ver un fallo en el panel de
Omada por esto, pero en las capturas del navegador cada fila tiene el suyo.

### 4.6. Aviso del site en cada arranque

La entrada de casa se dio de alta con el site por defecto, «Default», pero
el site del controlador se llama de otra forma. En cada arranque salía «Site
'Default' no encontrado, usando el primero disponible». Aparte del ruido, si
algún día se crea otro site en Omada, «el primero» podría pasar a ser otro y
la integración cambiaría de site sin avisar.

Ahora, la primera vez que se da el caso, se guarda en la entrada el site
real. El formulario de alta hace lo mismo. El `unique_id` de la entrada no
se toca. Para no dar de alta dos veces el mismo controlador, el formulario
también compara host, puerto y site.

### 4.7. Grupos borrados: dispositivos imposibles de quitar

Al borrar un grupo (también con el propio botón «Borrar este grupo»), su
dispositivo y sus 7 entidades se quedaban como «no disponible» para siempre:
HA no ofrecía eliminarlos. Ahora `async_remove_config_entry_device` permite
eliminar desde la ficha del dispositivo los grupos que ya no existen (no los
vivos ni el controlador).

No se borran automáticamente a propósito: con un fallo puntual en el que la
API devolviera la lista vacía se perderían todas las entidades.

### 4.8. Menores

- `translations/en.json` era una copia del español (el mismo fallo que tenía
  Cointra). Traducido.
- `manifest.json`: la documentación apuntaba a `https://github.com/`, faltaba
  `issue_tracker` y pedía `aiohttp` como requisito (ya viene con HA).
- El enlace al controlador en la ficha del dispositivo ignoraba el puerto
  si no era 443.
- El coordinator recibe la entrada explícitamente, y el formulario usa
  `ConfigFlowResult` en lugar del antiguo `FlowResult`.
- El formulario ya no monta su propia sesión HTTP: usa la del cliente y la
  cierra al terminar.

## 5. Paso a repositorio y HACS

Hasta septiembre de 2026 el código solo existía en
`/config/custom_components/omada_ipgroups` (v0.1.0). El primer commit de este
repo es esa copia exacta, para que el historial muestre qué se cambió. Se
instala con HACS igual que las demás integraciones de Maxi (ver README):
HACS sobrescribe la carpeta, y la entrada, los dispositivos y las entidades
existentes se mantienen.

## 6. Pendiente y decisiones abiertas

- **`IPGroup_Any` se queda como está (decisión de Maxi, 27/09/2026).** El
  controlador tiene un grupo con ese nombre y una sola entrada, `0.0.0.0/0`
  (parece el que crea Omada para «cualquier IP»). La integración le crea, como
  a cualquier grupo, los botones de añadir, quitar y **borrar**. Se planteó
  excluirlo y Maxi prefirió mantenerlo. No se ha probado si Omada deja
  borrarlo: si lo usa alguna regla, cuidado con ese botón.
- `remove_ip` quita todas las entradas con esa IP, sea cual sea la máscara.
- Los servicios actúan siempre sobre la primera entrada configurada; con un
  solo controlador no importa.

## 7. Quitar una IP temporalmente (v0.3.0, octubre de 2026)

Lo pidió Maxi para el grupo que corta Internet en casa: poder darle Internet
un rato a un dispositivo, sobre todo para actualizar su firmware, y luego
volver a bloquearlo.

Cómo funciona (código en `temporal.py`):

- **«Quitar temporalmente»** saca del grupo la IP elegida en el desplegable
  «IP a quitar» (el mismo que usa «Quitar IP seleccionada») y guarda su
  máscara y su descripción.
- **«Volver a añadir»** devuelve al grupo todas las IPs quitadas
  temporalmente de él, tal como estaban.
- **«Minutos fuera del grupo»**: pasado ese tiempo la IP vuelve sola. Es una
  red de seguridad que no estaba en la petición original: si a uno se le
  olvida pulsar «Volver a añadir», el dispositivo no se queda con Internet
  para siempre. Por defecto 60 minutos; 0 = no vuelve sola. El valor se
  recuerda tras reiniciar.
- **«Quitadas temporalmente»**: cuántas IPs están fuera, y en los atributos
  cuáles y cuándo vuelve cada una (`restore_at`, `next_restore`).
- Servicios `remove_ip_temporarily` (sin `minutes`, o 0, no vuelve sola) y
  `restore_ips` (una IP o todas las del grupo), para scripts.

Decisiones:

- **Se guarda en disco** (`.storage/omada_ipgroups.<entry_id>.temporales`).
  Un reinicio de HA no hace perder qué hay que devolver, y si el plazo
  venció con HA apagado, la IP vuelve nada más arrancar.
- **Se apunta antes de quitarla.** Si HA se cayera justo después de la
  petición al controlador, la IP seguiría constando como pendiente. Si la
  petición falla, se borra el apunte solo si consta que la IP sigue dentro
  (desde la v0.7.0, §15).
- **Si el controlador no responde al cumplirse el plazo, se reintenta cada
  minuto** hasta que entra; el apunte no se pierde. Desde la v0.6.0, a los 5
  minutos además se avisa (§14).
- Si alguien vuelve a añadir la IP a mano entretanto, al devolverla no se
  duplica (`add_ip` ya lo evitaba); solo se borra el apunte. El sensor la
  sigue contando como fuera hasta entonces.
- Si se borra el grupo mientras la IP está fuera, se olvida el apunte con un
  aviso en el registro y, desde la v0.6.0, una notificación (§14). Desde la
  v0.7.0 no basta una lectura en la que el grupo no salga (§15).
- **Si se borra la integración con IPs fuera, sale una notificación** con
  cuáles son: una entrada nueva no hereda el registro, así que habría que
  volver a añadirlas a mano. (El 27/09 se borró y se volvió a dar de alta
  la entrada; de haber habido una IP fuera, se habría perdido sin aviso.)
- Si una IP está en el grupo dos veces con distinta máscara, se quitan las
  dos y solo se devuelve la primera (así funcionaba ya `remove_ip`).

## 8. Icono, diagnóstico y reconfigurar (v0.3.1, octubre de 2026)

Ideas sacadas de revisar
[bullitt186/ha-omada-open-api](https://github.com/bullitt186/ha-omada-open-api),
otra integración de Omada (de monitorización, sin grupos IP).

- **Icono propio** en `custom_components/omada_ipgroups/brand/`
  (`icon.png` 256×256 e `icon@2x.png` 512×512). Desde HA 2026.9 el
  componente `brands` sirve las imágenes de una integración custom desde esa
  carpeta; antes no había icono. Es un diseño propio (un grupo con tres
  equipos conectados), no el logo de TP-Link: el repo es público. Se dibuja
  con `docs/icono/generar.py` (Pillow, que ya trae HA). En la raíz del repo no
  sirve: Cointra y Bomba de calor tienen ahí su `icon.png` y HA no lo ve.
- **Diagnóstico descargable** (`diagnostics.py`): la entrada (sin usuario ni
  contraseña), el site en uso, el estado del último sondeo, los grupos tal
  como los devuelve el controlador y las IPs quitadas temporalmente.
- **Reconfigurar** (`async_step_reconfigure`): cambia IP, puerto, usuario,
  contraseña (vacía = la actual) o site sin borrar la entrada. Se valida
  contra el controlador antes de guardar y la entrada se recarga sola. Si
  cambia el controlador o el site, se actualizan el `unique_id` y el título;
  se rechaza si ya hay otra entrada con esos datos. El formulario no tiene
  valores por defecto: lo que no se mande se conserva (con valores por
  defecto, un campo vacío volvía al site «Default»; lo cazó la prueba).
- **Volver a pedir la contraseña** (`async_step_reauth`): si al arrancar el
  controlador rechaza el usuario o la contraseña, HA lo avisa y los pide. El
  27/09 la entrada se borró y se dio de alta otra vez; con esto ya no
  hace falta.
- Durante el funcionamiento normal, un login rechazado sigue contando como
  fallo del sondeo y se reintenta (no se pide la contraseña): un rechazo
  puntual del controlador no debe dejar la integración parada.

Lo que se descartó de aquella integración:

- **Pasar a la Open API oficial** (OAuth con client ID y secret). Está
  documentada, no guarda la contraseña de administrador y el controlador de
  casa (6.3.0.45) la soporta; tiene lectura de grupos
  (`GET /openapi/v1/{omadacId}/sites/{siteId}/profiles/groups`), pero no se
  pudo confirmar que permita modificarlos. Es un cambio grande y la API web
  funciona con la 6.3: se queda como plan B si una actualización la rompe.
  Si pasa, lo primero que probar es la cabecera
  `Omada-Request-Source: web-local`, que esa integración manda en el login
  web.
- **Bloquear clientes** (`clients/{mac}/block`): los saca de toda la red, no
  solo de Internet. Para dispositivos que deben seguir en la red local, lo
  correcto es grupo IP + regla ACL.

## 9. El desplegable saltaba a la primera IP (v0.3.2, octubre de 2026)

El 05/10, al probar «Quitar temporalmente» en el grupo «Sin Internet», Maxi
vio que «siempre deshabilita la primera de la lista». El historial de HA
mostró otra cosa: la IP que salió del grupo fue la elegida, y la primera de
la lista no se movió. Lo que fallaba era lo que se veía y lo que podía pasar
después:

- **El desplegable saltaba a la primera IP.** Al quitar la elegida, ya no
  estaba entre las opciones y `current_option` devolvía la primera del
  grupo. Parecía que la afectada era esa.
- **Y era peligroso.** Con la primera IP «elegida» sin que nadie la eligiera,
  pulsar otra vez «Quitar temporalmente» o «Quitar IP seleccionada» la
  quitaba de verdad. Lo mismo nada más arrancar HA: el desplegable salía con
  la primera IP puesta.
- **Si la IP volvía**, quedaba elegida otra vez sola.

Arreglo: el desplegable no tiene opción mientras no se elija una; si la
elegida desaparece del grupo, se olvida; y los dos botones dan «Elige primero
una IP en «IP a quitar»» si no hay ninguna. Las 7 comprobaciones nuevas
fallaban con la v0.3.1 (una de ellas quitaba la primera IP) y pasan ahora.

De paso, tras cada botón o servicio se refresca al momento
(`async_refresh`) en vez de con `async_request_refresh`, que agrupa los
refrescos de 10 s en 10 s: con dos acciones seguidas, la segunda tardaba en
verse y el desplegable podía seguir mostrando una IP ya quitada.

## 10. Nota sobre las pruebas

Con HA 2026.9 y el Python 3.14.7 del venv, el intérprete da un segfault
al cerrarse si hay una entrada de configuración cargada (pasa igual en
`Integracion_Matriculas`). Por eso la prueba termina con `os._exit`.

Desde diciembre de 2026 se prueban con `homeassistant==2026.12.0` (el de
casa) y, por compatibilidad, con `2026.11.0` (el mínimo de `hacs.json`).
Con 2026.11 no basta: los avisos de obsoleto que trae una versión nueva solo
salen con esa versión (§12). Si falta Home Assistant en el venv, la prueba
**falla** (antes se saltaba y decía «Todo OK»).

La integración crea su sesión HTTP con `async_create_clientsession` de HA,
que necesita el componente `network`; el HA mínimo de las pruebas no lo
carga, así que ahí se sustituye por una sesión de aiohttp con los mismos
parámetros (y se comprueba que lleva la cookie «unsafe»).

## 11. Revisión de noviembre de 2026 (v0.4.0)

Revisión de las siete integraciones del 08/11/2026. Lo de esta:

### 11.1. Dos cambios a la vez se pisaban (crítico)

Añadir o quitar una IP es leer el grupo, cambiar la lista y mandarla entera
con el PATCH (§1). Sin nada que lo ordenara, dos operaciones a la vez leían
el mismo grupo y el último PATCH borraba lo que había hecho el otro. Podía
pasar con dos IPs quitadas temporalmente que vencen a la vez (sobre todo
tras un reinicio largo, porque las dos vuelven nada más arrancar) o con dos
servicios lanzados juntos. Y en `temporal.py` el apunte se borraba igual, así
que la IP perdida se quedaba **fuera del grupo para siempre**: con el grupo
que corta Internet, un dispositivo con Internet sin que nadie lo sepa.

Arreglo:

- El cliente tiene un `asyncio.Lock` (`_write_lock`) para todas las
  escrituras: crear, cambiar, borrar, añadir y quitar. Cubre la lectura y el
  PATCH juntos.
- Otro candado (`_session_lock`) para la reconexión, con un contador de
  sesiones: si tres peticiones encuentran la sesión caducada a la vez, se
  reconecta una vez y las otras dos solo repiten. Antes cada una reconectaba
  y cerraba la sesión de las demás. Son dos candados y no uno porque una
  escritura (con el primero cogido) puede necesitar reconectar.
- Al devolver una IP, el apunte solo se borra si después **consta** en el
  grupo (se vuelve a leer). Si no, se reintenta cada minuto como cuando el
  controlador no responde.
- Cualquier error al devolverla, no solo los del controlador, se registra
  (con traza si es inesperado) y se vuelve a programar. Antes, un error raro
  dejaba la IP fuera sin más reintentos hasta reiniciar.
- Un `restore_at` ilegible en el fichero ya no impide cargar la integración:
  se avisa en el registro y la IP se devuelve en ese momento (lo prudente si
  el grupo bloquea Internet). No se olvida la IP.

Las pruebas lanzan dos temporizadores vencidos y tres servicios a la vez con
un controlador lento; sin los candados, fallan (comprobado quitándolos).

### 11.2. Cuándo se reconecta y se repite (crítico)

Antes, cualquier `errorCode` distinto de 0 hacía reconectar y repetir, y
cualquier fallo de red repetía la petición. Problemas:

- Un rechazo normal (grupo usado por una regla ACL, nombre repetido, IP no
  válida) costaba un login más y salía igual de rechazado.
- Tras un fallo de red no se sabe si el controlador aplicó la petición: un
  POST de «crear grupo» repetido podía crear **dos grupos**.

Ahora:

- **Sesión caducada → reconecta y repite una vez**: `errorCode` -1200 («You
  have been logged out of the controller»), una respuesta HTML con 200 (la
  página de login, como la detecta `tplink-omada-client`, la librería de la
  integración oficial de Omada), o un HTTP 401/403.
- **Fallo de red → reconecta y repite solo GET y PATCH**. El PATCH manda el
  grupo entero, así que repetirlo deja lo mismo. POST y DELETE no se repiten
  (un DELETE repetido daría «no existe» aunque el primero hubiera borrado).
- **Cualquier otro `errorCode` → error al momento**, con el mensaje del
  controlador.
- **Login**: solo -30109 (usuario o contraseña incorrectos, el mismo código
  que usa `tplink-omada-client`) es `OmadaAuthError`, que al arrancar pide
  la contraseña otra vez. Cualquier otro rechazo del login (controlador
  arrancando...) es error de conexión y HA reintenta solo.
- Las respuestas se validan: si no es un dict con `errorCode`, si una
  lectura viene sin `result` o la lista de grupos no es una lista, es
  `OmadaApiError` con un trozo de la respuesta, no un `KeyError`. Las
  escrituras pueden venir sin `result` (no se ha visto qué devuelve el
  controlador de casa), así que ahí no se exige.

No se ha visto en casa un -1200 de verdad: el código sale de foros de
TP-Link. Si alguna vez la integración deja de recuperarse sola tras
reiniciar el controlador, mirar en el registro qué `errorCode` da y añadirlo
a `SESSION_ERROR_CODES` en `api.py`.

### 11.3. Validación y menores

- Las IPs de servicios y del campo «IP a añadir» se validan (IPv4) antes de
  llegar al controlador. Admiten CIDR: «10.0.0.0/24» se guarda como IP
  10.0.0.0 y máscara 24. Si se da CIDR y `mask` y no coinciden, error.
  `mask` admite texto («24»), como manda la interfaz de servicios.
- El puerto del formulario se valida (1-65535).
- Los servicios se registran en `async_setup` (una vez, aunque no haya
  entradas cargadas: dan un error claro) y la entrada guarda el coordinator
  en `entry.runtime_data` en vez de `hass.data`.
- La sesión HTTP la crea HA (`async_create_clientsession`, con la cookie
  «unsafe» y el límite de 30 s); el cliente la suelta con `detach()` al
  descargar o si no puede arrancar. Hasta la v0.7.1 llamaba a `close()`, que
  en las sesiones de HA no cierra nada (§17).
- Clase base `OmadaGroupEntity` y alta común de entidades en `entity.py`
  (antes, el mismo `device_info` en 9 clases y el mismo alta en 5 ficheros).
  Los `unique_id` no cambian; las pruebas comprueban que tras recargar
  siguen las mismas entidades.
- El sensor principal de cada grupo ya no es de diagnóstico: es la entidad
  principal de su dispositivo y quedaba escondida.
- Los servicios tienen nombre y descripción en `strings.json` y en las
  traducciones (antes solo en `services.yaml`, así que en inglés salían en
  español).
- `hacs.json` pide HA 2026.9.0 o posterior (2026.11.0 desde la v0.4.1, §12).

Se dejó como estaba:

- **El token sigue yendo también en la URL** (`?token=`), además de la
  cabecera `Csrf-Token`. La librería de la integración oficial lo manda solo
  en la cabecera, pero no se ha probado con el controlador de casa y, si no
  lo aceptara, la integración dejaría de funcionar entera. Probarlo un día a
  mano antes de quitarlo.

## 12. DeviceInfo es una dataclass (v0.4.1, diciembre de 2026)

Tras actualizar a HA 2026.12.0, el registro avisaba en cada arranque:

> Detected that custom integration 'omada_ipgroups' calls
> `DeviceInfo.keys()` or unpacks it; use `as_dict()` instead, which is
> deprecated as device infos are dataclasses at
> custom_components/omada_ipgroups/__init__.py, line 196 … This will stop
> working in Home Assistant 2027.12.0

Qué cambió en HA:

- En 2026.9, `DeviceInfo` aún era un `TypedDict`, es decir, un diccionario
  (2026.10 no se pudo comprobar).
- En 2026.11 pasó a ser una dataclass que seguía aceptando las operaciones de
  diccionario sin avisar (`_DeviceInfoMapping` en
  `helpers/device_registry.py`). Esa versión ya trae `as_dict()` y
  `async_get_or_create_from_info`.
- En 2026.12 esas operaciones avisan, y en 2027.12 desaparecen: `**info`,
  `keys()`, `items()`, `info[...]`, `get()`, `"x" in info`, comparar con un
  dict y `update()`.

**El único sitio afectado** era el alta del dispositivo del controlador en
`async_setup_entry`, que desempaquetaba el DeviceInfo:
`async_get_or_create(config_entry_id=…, **hub_device_info(entry))`. Se
revisaron también todos los demás usos: el resto del código crea los
DeviceInfo con argumentos por nombre y los devuelve en `device_info` /
`_attr_device_info`, que HA 2026.12 consume como dataclass sin avisar. Los
otros `**`, `.get()` e `.items()` del código son sobre diccionarios normales
(`entry.data`, los datos de los servicios, las IPs del controlador).

**Arreglo:** `async_get_or_create_from_info(config_entry_id=…,
device_info=hub_device_info(entry))`. Es el método de HA para registrar un
dispositivo desde un DeviceInfo, el mismo que usa HA para las entidades y
que usan unas 60 integraciones oficiales (58 en 2026.12.0, con 72 llamadas) (p. ej. `netgear` y `freebox`, que
también registran el router antes que sus dispositivos hijos). Se descartó
`**hub_device_info(entry).as_dict()`, que también funciona sin avisar, pero
no lo usa ninguna integración oficial.

**Requisito mínimo: HA 2026.11.** Ese método no existe en 2026.9, cuando
`DeviceInfo` aún era un diccionario, y 2026.10 no se pudo comprobar, así que
`hacs.json` pasa a pedir 2026.11.0 en vez de mantener un camino alternativo
sin probar. En casa corre 2026.12.0.

Cuidado para el futuro: `as_dict()` incluye los campos puestos a `None`, que
**borran** ese dato en el registro; un campo que no se quiera tocar no se
pasa. `dataclasses.asdict()` no sirve: devuelve todos los campos, con el
centinela `Undefined` en los que no se pusieron.

**Pruebas:** con la v0.4.0 y HA 2026.12.0 fallaban 3 comprobaciones, todas
con el aviso de casa. Con 2026.11.0 pasaban, porque esa versión aún no
avisa. Comprobaciones nuevas:

- «no trata DeviceInfo como un diccionario», justo tras el alta;
- que el controlador conserva nombre, fabricante y modelo con el método
  nuevo;
- un barrido final de avisos de obsoleto de todo el recorrido. HA solo avisa
  la primera vez de cada línea, y antes solo se miraba tras el alta.

Con la v0.4.1, 111 comprobaciones OK en 2026.12.0 y en 2026.11.0.

En el HA real el aviso sale **una sola vez por arranque**: recargar la
integración no lo repite. Para comprobar que ha desaparecido hay que
reiniciar HA tras instalar la versión nueva y buscar «omada_ipgroups» en el
registro.

## 13. Paso a la Open API oficial (v0.5.0, diciembre de 2026)

Hasta la v0.4.1 la integración hablaba con la API interna del panel web,
sacada por ingeniería inversa, con el usuario y la contraseña de un
administrador (§1). Maxi pidió pasarla a la **Open API oficial** del
controlador local (ya se había descartado como plan B en §8), dejando las
entidades y su comportamiento exactamente igual.

### Credencial

Una aplicación de la Open API en modo **Cliente** (client credentials),
creada en el controlador con un rol propio que solo puede modificar la
configuración de red y solo el sitio de casa. HA guarda la URL, el ID de
Omada (omadacId), el Client ID y el Client Secret; nada de usuario y
contraseña. El ID de Omada se tapa en los mensajes de error y en el
diagnóstico.

### Rutas, y cómo se confirmó cada una

Fuentes: la especificación OpenAPI que genera el propio controlador
(publicada en `MiguelTVMS/tplink-omada-mcp/docs/openapi`) y el SDK
`tohaker/omada-go-sdk` (clase `ProfilesAPI`), que coinciden. Después, el
07/12/2026, todo se probó contra el controlador de casa (OC220, 6.3) con la
acción `shell_command.omada_api`. Cada escritura se simuló primero y se
envió con el «sí» de Maxi, sobre un **grupo de prueba creado para la ocasión
y borrado al final**, nunca con los grupos de verdad:

| Operación | Ruta | Comprobado en el real |
|---|---|---|
| Token | `POST /openapi/authorize/token?grant_type=client_credentials`, cuerpo `{omadacId, client_id, client_secret}` | Sí (Maxi, al crear la app) |
| Renovar | `…?grant_type=refresh_token` | No (ver abajo) |
| Site | `GET /openapi/v1/{omadacId}/sites?page=1&pageSize=100` → `result.data[].siteId` | Sí |
| Leer los grupos IP | `GET …/sites/{siteId}/profiles/groups/0` (solo los de tipo 0) | Sí; los `groupId` son los mismos que daba la API interna |
| Crear | `POST …/profiles/groups` → `result.id` | Sí |
| Modificar | `PATCH …/profiles/groups/0/{groupId}` | Sí: **conserva el id**, así que las ACL que usan el grupo siguen funcionando |
| Borrar | `DELETE …/profiles/groups/0/{groupId}` | Sí (la especificación no lista `{groupType}` como parámetro, pero la ruta lo lleva y funciona) |

### Lo que se descubrió con el grupo de prueba

- **El PATCH exige el grupo entero.** Uno parcial (solo nombre y tipo) lo
  rechaza con `errorCode -1001` «The ipList of group should not be empty»
  **con HTTP 200**, sin tocar nada. Así que se sigue haciendo como antes:
  leer el grupo, cambiar la lista y reenviarlo entero, con el candado.
- **Un grupo IP no puede quedar vacío.** Dos consecuencias, decididas con
  Maxi:
  - «Crear grupo» crea el grupo con su primera IP: hay dos campos nuevos en
    el dispositivo del controlador, «IP del nuevo grupo» y «Descripción de
    esa IP» (entidades nuevas, no cambian las que había). Sin IP, avisa. El
    servicio `create_group` exige al menos una IP.
  - Quitar la última IP de un grupo, del todo o temporalmente, se rechaza
    antes de mandar nada con «No se puede dejar un grupo vacío: bórralo o
    añade otra IP antes». En casa le pasaría a «Salida NTP», que tiene una.
- **Una IP sin descripción se acepta** sin el campo `description`. Vacío no
  vale (la especificación pide de 1 a 512 caracteres), así que se omite.
- En la Open API **los grupos IP no tienen descripción propia** (solo los de
  países) ni el campo `key` de cada IP de la API interna. La `description`
  de los servicios `create_group` y `update_group` se acepta y se ignora,
  para no romper automatizaciones.
- El grupo integrado `IPGroup_Any` no se puede editar (-33729). La
  integración sigue creando sus botones (decisión de Maxi, §6): pulsarlos da
  ese error.

### Token

El token dura 2 h. Se renueva 5 min antes de caducar con el refresh token
(de un solo uso, 14 días). La documentación se contradice sobre dónde van
los parámetros de la renovación: dice que en el cuerpo, pero su ejemplo los
pone en la URL, así que van en los dos sitios. **La renovación no está
probada en el real**: si falla, se pide un token nuevo con las credenciales,
que sí lo está. Si una petición vuelve con el token rechazado (-44112,
-44113 o HTTP 401), se pide otro y se repite **una vez**; varias peticiones a
la vez piden un solo token. Credenciales malas (-44106, -44116) al arrancar →
HA pide los datos («Reautenticar») sin reintentar. Controlador caído →
`ConfigEntryNotReady` al arrancar, y en marcha las entidades pasan a «no
disponible» y HA avisa una sola vez, no en cada sondeo.

### La entrada de casa

Los `unique_id` de las entidades llevan el `entry_id`, así que no se puede
borrar la entrada y darla de alta otra vez. La entrada pasa a la versión 2:
`async_migrate_entry` guarda la URL (sacada del host y el puerto), el site y
el SSL, y **borra el usuario y la contraseña**. Al arrancar faltan las
credenciales de la Open API y HA muestra «Reautenticar», con la URL ya
puesta. Simulada la actualización con el código de la v0.4.1 y el de la
v0.5.0 sobre el mismo `.storage`: la misma entrada (mismo `entry_id` y
`unique_id`), las 24 entidades con el mismo `entity_id`, los mismos
dispositivos (id, enlace al controlador, nombre y URL) y, de nuevo, solo los
dos campos de «Crear grupo». Volver a la v0.4.x después no funciona: la
entrada ya es de la versión 2 y no tiene usuario ni contraseña.

### Pruebas

`tests/test_omada_ipgroups.py` imita la Open API al nivel HTTP con todo lo
anterior: token y su caducidad, refresh token de un solo uso, errorCode con
HTTP 200, PATCH parcial y grupo vacío rechazados, descripción vacía
rechazada y grupo «Any» no editable. Así se prueba el cliente real entero.
149 comprobaciones, todas bien con HA 2026.12.0 y 2026.11.0. Incluye la
migración desde una entrada v1 y que el registro de HA nunca muestre el
Client Secret ni el ID de Omada; esto último falló en la primera versión
(los mensajes de error llevaban la ruta con el omadacId) y se corrigió.

## 14. Aviso si una IP no puede volver a su grupo (v0.6.0, diciembre de 2026)

Salió en la auditoría de las integraciones del 22/12/2026. Una IP quitada
temporalmente que no podía volver se reintentaba cada minuto, sin perderse,
pero **solo lo decía el registro**. Con un grupo que corta Internet, el
dispositivo se quedaba con Internet sin que nadie lo supiera. Reproducido de
tres maneras:

- **El grupo se llena mientras está fuera.** Omada admite 16 IPs por grupo; si
  alguien ocupa el hueco, la vuelta se rechaza con `errorCode -33726` («The
  number of Ips has reached the limit of IpGroup»).
- **HA arranca y el controlador no responde.** La integración no llega a
  cargar, y con ella tampoco el registro de IPs fuera: ni siquiera el registro
  de HA nombraba la IP.
- **El controlador deja de aceptar las credenciales.**

### Qué hace ahora

- A los 5 minutos de la hora de volver sale una **notificación en HA** con la
  IP, su grupo, la hora y el motivo. Es una por entrada, con todas las que
  estén así, y se quita sola cuando la última vuelve.
- En **Configurar** (nuevo) se puede elegir una entidad `notify`, p. ej. la de
  Telegram: recibe un mensaje cuando una IP no puede volver y otro cuando
  vuelve.
- El registro se lee **antes** de conectar con el controlador
  (`async_load`), y las vueltas se programan después (`async_start`). Así, si
  la integración no puede arrancar, avisa igual. Con el controlador caído HA
  reintenta el arranque solo y se avisa de las que ya van con retraso; con las
  credenciales rechazadas no hay más intentos hasta que alguien las cambie,
  así que se avisa ya de todas las que tienen hora de volver.
- Si el grupo **ya no existe**, el apunte se olvida como antes (§7), pero
  ahora lo dice una notificación: a esa IP hay que buscarle sitio a mano.

### Decisiones

- **5 minutos de margen.** Un reinicio del controlador dura un par de minutos
  y lo arreglan los reintentos.
- **Notificación y no Reparaciones**, porque es como avisan las otras
  integraciones de Maxi (p. ej. Carga Valle).
- **Solo se vuelve a poner si cambia el texto**: si se descarta, no reaparece
  con cada reintento. Tras reiniciar HA sí sale otra vez, porque HA olvida las
  notificaciones.
- **El mensaje no se repite**: el apunte guarda en disco que ya se mandó
  (`notified`). Solo se marca si ha salido de verdad. HA no da error si la
  entidad no está (al arrancar puede no estar todavía), así que se mira antes.
- Al mensaje se le quitan `_ * ` [ ]`. Telegram los toma por formato y rechaza
  el mensaje entero si uno queda sin pareja, y las descripciones de los equipos
  los suelen llevar (ya pasó en Riego).
- Un fallo del propio aviso no puede impedir que HA reintente el arranque: se
  registra y se sigue.
- De paso, si la integración se recarga con una vuelta a medias, lo que queda
  de la carga anterior ya no se reprograma. Antes solo ensuciaba el registro
  con un error cada minuto hasta reiniciar HA; con el aviso nuevo habría dado
  una falsa alarma.

### Lo que seguía igual (resuelto en la v0.7.0, §15)

- «Añadir IP» puede ocupar el hueco de una IP que tiene que volver: no avisa en
  ese momento, sino cuando no puede volver.
- Si la petición de quitar una IP se aplica pero se pierde la respuesta, el
  apunte se borra (§7) y esa IP no vuelve ni se avisa.

### Pruebas

Un recorrido nuevo en `tests/test_omada_ipgroups.py`, con el controlador
simulado rechazando más de 16 IPs como el de verdad. 176 comprobaciones, todas
bien con HA 2026.12.3 y 2026.11.0. No se ha mandado nada al controlador de casa
ni se ha visto el aviso en real.

## 15. Resto de la auditoría (v0.7.0, diciembre de 2026)

### IPs fuera un rato

- **Se pierde la respuesta al quitar una IP.** Antes se borraba el apunte y, si
  el controlador sí la había quitado, no volvía nunca. Ahora se vuelve a leer el
  grupo: si la IP no está, o no se puede saber, el apunte se queda y la vuelta
  se programa. Es seguro, porque volver a añadirla no duplica. El error que ve
  quien pulsa lo dice.
- **Una lectura sin el grupo no basta para olvidar la IP.** Se reintenta como
  cualquier otro fallo y el botón «Volver a añadir» da error. Solo se da el
  grupo por borrado si salen los demás y pasan 5 minutos de la hora de volver.
- **`remove_ip` cancela la vuelta** de una IP que está fuera, y repetir «Quitar
  temporalmente» (servicio `remove_ip_temporarily`) cambia el plazo.
- **«Añadir IP» no ocupa el hueco** de una IP que tiene hora de volver: da error
  y lo explica. Desde la web de Omada sí se puede; para eso está el aviso (§14).
- «Quitadas temporalmente» sigue visible con el controlador caído: el dato es
  de HA.

### Cambios de grupo

- **Tras un fallo de red en el PATCH se vuelve a leer el grupo** y se rehace el
  cambio, en vez de repetir la lista leída antes: esa podía deshacer un cambio
  hecho en la web entre los dos intentos.
- **La lista se manda ordenada por IP.** Antes, la que volvía quedaba al final.
- **`10.0.0.50/24` se rechaza al añadir**: son las 256 direcciones de la red, no
  un equipo, y en un grupo sin Internet dejaría a todos sin ella. `10.0.0.0/24`
  sigue valiendo. La máscara va de 1 a 32. Al quitar se admite con cualquiera.
- A las descripciones se les quitan los espacios de los extremos.

### Permisos, credenciales y registro

- **Los servicios son solo para administradores.** Las automatizaciones y los
  scripts que lanza HA siguen igual (sus llamadas no llevan usuario). Los
  botones no cambian: los puede pulsar cualquiera que vea el panel.
- **A los tres sondeos seguidos con las credenciales rechazadas, HA las pide.**
  No se lanza `ConfigEntryAuthFailed` porque pararía el sondeo (§8): así, si el
  controlador las vuelve a aceptar, sigue solo.
- El reintento tras un fallo de red se registra en DEBUG: el error del segundo
  intento ya avisa, y con el controlador caído salía una línea por sondeo.
- Las credenciales y los tokens se tapan en los errores y en el registro, no
  solo el ID de Omada: al renovar el token van en la URL.

Probado con el controlador simulado, en HA 2026.12.3 y 2026.11.0. No se ha
mandado nada al controlador de casa.

## 16. «Borrar este grupo» pide confirmación (v0.7.1, diciembre de 2026)

Un botón de HA no puede abrir un diálogo, y pulsarlo sin querer borraba el
grupo en el controlador al instante. Ahora la **primera pulsación solo avisa**
(«Para borrar el grupo «X», pulsa otra vez «Borrar este grupo» antes de
15 s») y no borra nada; la **segunda, dentro de esos 15 s**, lo borra. Pasado
el plazo, vuelve a pedir confirmación.

- El aviso es un error de HA (`HomeAssistantError`): en el panel sale como
  mensaje emergente. Una automatización que pulse el botón se para ahí.
- El plazo vive en memoria (`CONFIRM_DELETE_SECONDS` en `button.py`): un
  reinicio o recargar la integración lo anula, que es lo prudente.
- El servicio `omada_ipgroups.delete_group` no cambia: no pide confirmación
  (es para automatizaciones y scripts, y desde la v0.7.0 solo lo usan
  administradores).

## 17. La sesión de HA se suelta con `detach()` (v0.7.2, diciembre de 2026)

HA avisaba en el registro: «Detected that custom integration 'omada_ipgroups'
closes the Home Assistant aiohttp session». Las sesiones de
`async_create_clientsession` comparten el conector con el resto de HA, así que
HA cambia su `close()` por una función que **solo escribe ese aviso**. Con
`auto_cleanup=False` hay que llamar a `detach()`. Como no se hacía, quedaba una
sesión sin soltar en cada recarga y en cada arranque fallido.

El cliente tiene dos clases de sesión y cada una se suelta a su manera
(`async_close`, en `api.py`):

- **La de HA** (la entrada, con `session_factory`): `detach()`. El conector
  sigue abierto, que es lo que toca: es de HA.
- **La propia** (el formulario, `_new_session`): `close()`. Con `detach()` su
  conector se quedaría abierto.

Las pruebas no lo veían porque el `close()` del doble sí cerraba. Ahora
`SesionDeHA` hace lo que HA (su `close()` no cierra y cuenta las llamadas), el
cliente del formulario usa una sesión propia (`SesionFalsa`), y otra prueba usa
sesiones de verdad: la propia y una con el `close()` cambiado por HA.

El aviso sale **una sola vez por arranque de HA**: que no se repita al recargar
no prueba nada si ya había salido desde el último reinicio.
