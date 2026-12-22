# Integracion_Omada_IPGroups

Integración custom de Home Assistant para gestionar los **grupos IP** de un
controlador **TP-Link Omada local** (probado con un OC220, firmware 6.3): ver
qué IPs tiene cada grupo, y añadir, quitar, crear o borrar grupos desde HA.
Usa la **Open API oficial** del controlador local, con una aplicación en modo
cliente (sin usuario ni contraseña); no usa la nube de TP-Link.

Sirve, por ejemplo, para cortar Internet a un dispositivo desde HA: si una
regla ACL de Omada bloquea un grupo IP, meter o sacar la IP del grupo es
activar o desactivar el bloqueo. Y para lo contrario, darle Internet un rato
(p. ej. para actualizar su firmware): se le saca del grupo temporalmente y
vuelve solo al cabo de los minutos que se elijan.

Historial de decisiones y de la revisión: [`docs/DECISIONES.md`](docs/DECISIONES.md).

## Qué crea

- Un **dispositivo por grupo IP** (colgando del dispositivo del controlador),
  con:
  - un sensor con el número de IPs y la lista como atributo (`ips`, `group_id`),
  - campos de texto «IP a añadir» y «Descripción de la IP a añadir», y el
    botón «Añadir IP»,
  - un desplegable «IP a quitar» (empieza vacío: hay que elegir la IP) y el
    botón «Quitar IP seleccionada»,
  - para quitarla solo un rato: el botón «Quitar temporalmente», el campo
    «Minutos fuera del grupo» (60 por defecto; 0 = no vuelve sola), el botón
    «Volver a añadir» y el sensor «Quitadas temporalmente», con cuándo
    vuelve cada IP,
  - el botón «Borrar este grupo», que pide confirmación: la primera
    pulsación solo avisa y hay que volver a pulsarlo antes de 15 s.
- Una **notificación** si una IP quitada temporalmente no puede volver a su
  hora, con el motivo: el grupo se ha llenado (Omada admite 16 IPs por grupo),
  el controlador no responde... Sale a los 5 minutos y se quita sola cuando la
  IP vuelve; mientras tanto se sigue intentando cada minuto.
- En el dispositivo del controlador: los campos «Nombre del nuevo grupo»,
  «IP del nuevo grupo» y «Descripción de esa IP», y el botón «Crear grupo».
  Omada no admite grupos IP vacíos: un grupo se crea con su primera IP, y la
  última IP de un grupo no se puede quitar (hay que borrar el grupo).
- Servicios `omada_ipgroups.create_group`, `update_group`, `delete_group`,
  `add_ip`, `remove_ip`, `remove_ip_temporarily` y `restore_ips`, para
  automatizaciones (y, a mano, solo para administradores). Las IPs son IPv4 y
  admiten CIDR («10.0.0.0/24»); una IP mal escrita se rechaza antes de llegar al
  controlador, y también «10.0.0.50/24», que es la red entera y no un equipo.

Solo gestiona grupos de tipo IP; los de MAC, puertos o países se ignoran.

Además, en la ficha de la integración (Ajustes → Dispositivos y servicios):

- **Configurar**: por dónde más avisar si una IP no puede volver, p. ej. la
  entidad de notificación de Telegram.
- **Reconfigurar**: cambia la URL, las credenciales de la Open API o el site
  sin borrar la integración ni perder sus entidades.
- Si el controlador deja de aceptar las credenciales, HA avisa y las pide de
  nuevo, sin tener que borrar nada.
- **Descargar diagnóstico**: los grupos tal como los devuelve el controlador,
  sin el ID de Omada ni las credenciales.

## Instalación vía HACS

1. HACS → menú ⋮ → **Repositorios personalizados**.
2. URL: `https://github.com/MaxiBass/Integracion_Omada_IPGroups`, categoría
   **Integración**.
3. Instalar **Omada IP Groups** desde HACS.
4. Reiniciar Home Assistant.
5. En el controlador Omada, crear una aplicación de la Open API en modo
   **Cliente** (client credentials), con un rol que pueda **modificar la
   configuración de red** y acceso al sitio. Anotar el **ID de Omada**
   (omadacId), el **Client ID** y el **Client Secret**.
6. Ajustes → Dispositivos y servicios → Añadir integración → **Omada IP
   Groups**, con:
   - **URL** del controlador, con el puerto 443 (p. ej. `https://10.0.0.2`).
     En los controladores físicos, el 8043 da problemas al pedir el token;
   - **ID de Omada**, **Client ID** y **Client Secret** de la aplicación;
   - **Nombre del site**: el site de Omada cuyos grupos se gestionan. Vacío,
     o si no existe, se usa el primero, y se guarda su nombre real;
   - **Verificar certificado SSL**: desmarcado por defecto, porque el
     controlador usa un certificado autofirmado. Márcalo solo si le has
     puesto uno válido.

**Desde la v0.4.x (usuario y contraseña):** al actualizar, la integración
borra el usuario y la contraseña guardados y HA muestra «Reautenticar» para
pedir los datos de la Open API (URL, ID de Omada, Client ID y Client Secret).
Es la misma entrada, así que se conservan todos los dispositivos y entidades.

Requiere Home Assistant 2026.11 o posterior: el dispositivo del controlador
se registra con `async_get_or_create_from_info`, que está desde 2026.11 (la
versión mínima comprobada; en 2026.9 no existía).

## Instalación manual (sin HACS)

Copia `custom_components/omada_ipgroups` a
`/config/custom_components/omada_ipgroups` en tu HA y reinicia.

## Pruebas

```bash
python3 -m venv /tmp/hav
/tmp/hav/bin/pip install homeassistant==2026.12.0
/tmp/hav/bin/python tests/test_omada_ipgroups.py
```

Arrancan un Home Assistant real con un controlador Omada simulado en memoria.
