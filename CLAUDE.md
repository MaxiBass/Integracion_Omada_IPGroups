# Integracion_Omada_IPGroups

Repositorio de la integración custom de Home Assistant "Omada IP Groups" de
Maxi: gestión de los grupos IP del controlador Omada local. Es la **fuente
de verdad** del código y la fuente desde la que HACS la instala.

Es **público** a propósito, porque HACS no lee repos privados (ver
`Integracion_Riego/CLAUDE.md`). Por eso:

- **Nunca** subir datos reales de la red de casa: ni las IPs de los grupos,
  ni las descripciones de los dispositivos, ni el ID de Omada (omadacId) ni
  las credenciales de la Open API (Client ID / Client Secret).
  Las pruebas y la documentación usan datos inventados (`10.0.0.x`).
- Las comprobaciones con datos reales se hacen en el scratchpad de la sesión.

## Entorno

- Repo local: `~/Downloads/GitHub/Integracion_Omada_IPGroups`
- HA real por Samba: `/Volumes/config` (si no está montado:
  `osascript -e 'mount volume "smb://192.168.1.9/config"'`).
- Esta sesión puede hacer `git push` directamente (credenciales de `gh`);
  el flujo y las reglas están en `~/.claude/CLAUDE.md`. Crear o borrar el
  repo en GitHub se pregunta antes.

## Estructura

```
custom_components/omada_ipgroups/
  api.py          cliente de la Open API oficial del controlador (sin HA)
  coordinator.py  sondeo de los grupos cada 120 s
  __init__.py     alta de la entrada, dispositivo del controlador, servicios
  temporal.py     IPs quitadas temporalmente: registro en disco, vuelta sola y
                  aviso si no pueden volver
  entity.py       DeviceInfo, clase base de las entidades de un grupo y su alta
  util.py         validación de IPs (IPv4, admite CIDR)
  sensor.py, text.py, select.py, number.py, button.py
  config_flow.py  alta, reconfigurar, volver a pedir las credenciales y
                  Configurar (a quién avisar)
  diagnostics.py  diagnóstico descargable, sin credenciales
  services.yaml, strings.json, translations/
  brand/          icono propio (HA 2026.9 lo lee de aquí)
docs/DECISIONES.md  por qué es así; NO va en custom_components
docs/icono/generar.py  dibuja brand/icon.png e icon@2x.png
tests/test_omada_ipgroups.py
```

## Antes de tocar nada, lee `docs/DECISIONES.md`

En particular:

- El PATCH de un grupo **reemplaza el grupo entero** (IPs y descripción).
  Cualquier cambio parcial tiene que leer el grupo y reenviarlo completo (§1).
- No cambiar ningún `unique_id` ni los identificadores de los dispositivos:
  son los que enlazan con las entidades que ya existen en casa (§3).
- `DeviceInfo` es una dataclass: no tratarlo como diccionario (`**info`,
  `info[...]`, `.get()`…). Para registrar un dispositivo,
  `async_get_or_create_from_info(device_info=…)` (§12).
- Todo cambio de un grupo pasa por el candado del cliente (`_write_lock`), y
  solo se pide otro token y se repite con el token caducado (-44112/-44113 o
  HTTP 401); un rechazo del controlador no se repite, ni un POST tras un
  fallo de red (§11, §13).
- Omada no admite grupos IP vacíos ni de más de 16 IPs, y el PATCH exige el
  grupo entero (§13, §14).
- El registro de IPs quitadas temporalmente se lee **antes** de conectar con
  el controlador: si la integración no arranca, tiene que poder avisar de las
  que se quedan fuera de su grupo (§14).

## Flujo para editar

1. Editar en el repo, dentro de `custom_components/omada_ipgroups/`.
2. Pasar las pruebas (abajo).
3. Commit y push (revisando antes el diff, ver `~/.claude/CLAUDE.md`).
4. Subir la `version` de `manifest.json` cuando esté listo para probar: HACS
   detecta la actualización por ese número.
5. El usuario actualiza desde HACS y reinicia HA.

No copiar directamente en `/Volumes/config/custom_components/omada_ipgroups`
sin editar antes en el repo.

## Pruebas

```bash
python3 -m venv /tmp/hav
/tmp/hav/bin/pip install homeassistant==2026.12.0
/tmp/hav/bin/python tests/test_omada_ipgroups.py
```

Pasarlas con la versión de casa (2026.12.0): los avisos de obsoleto nuevos
solo salen con la versión que los trae. Por compatibilidad, también con la
mínima de `hacs.json` (2026.11.0), en otro venv (p. ej. `/tmp/hav-2026.11`).

El venv de `/tmp` lo borra a medias la limpieza de macOS; si `import
homeassistant` falla, recrearlo con `python3 -m venv --clear /tmp/hav`.

## Credenciales

La integración no guarda credenciales en el código: la URL, el ID de Omada,
el Client ID y el Client Secret de la Open API se introducen en el formulario
de alta y HA los guarda en su propio almacenamiento
(`.storage/core.config_entries`), fuera de este repositorio. El ID de Omada
no sale en los mensajes de error ni en el diagnóstico (se tapa).

## Probar contra el controlador real

En casa hay una acción `shell_command.omada_api` (datos: `metodo`, `ruta`
con `{omadacId}` y `{siteId}`, `cuerpo`, `confirmado`). Las lecturas son
libres. **Toda escritura se simula primero** (sin `confirmado`), se le
enseña a Maxi y solo se envía con su «sí». Las pruebas de escritura, con un
grupo de prueba que se crea y se borra, nunca con «Sin Internet» ni «Salida
NTP». Ver DECISIONES §13.

