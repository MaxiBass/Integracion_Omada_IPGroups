"""Constantes para la integración Omada IP Groups."""

DOMAIN = "omada_ipgroups"

CONF_SITE_NAME = "site_name"
CONF_VERIFY_SSL = "verify_ssl"
# Open API (desde la v0.5.0): ID del controlador. La URL, el client id y el
# client secret usan las constantes de HA (CONF_URL, CONF_CLIENT_ID,
# CONF_CLIENT_SECRET).
CONF_OMADAC_ID = "omadac_id"

# Opción (Configurar): por dónde avisar, además de la notificación de HA, si
# una IP quitada temporalmente no puede volver a su grupo.
CONF_NOTIFY_ENTITY = "notify_entity"

DEFAULT_PORT = 443
# Vacío: el único site del controlador (o el primero, si hay varios).
DEFAULT_SITE_NAME = ""
DEFAULT_VERIFY_SSL = False
DEFAULT_SCAN_INTERVAL = 120  # segundos

# Tipo de grupo en la API de Omada. Solo IP (0) está soportado por ahora.
GROUP_TYPE_IP = 0

ATTR_GROUP_ID = "group_id"
ATTR_NAME = "name"
ATTR_IPS = "ips"
ATTR_IP = "ip"
ATTR_MASK = "mask"
ATTR_DESCRIPTION = "description"
ATTR_MINUTES = "minutes"

# Quitar una IP temporalmente: minutos por defecto hasta que vuelve sola al
# grupo (0 = no vuelve sola) y máximo que admite el campo.
DEFAULT_TEMP_MINUTES = 60
MAX_TEMP_MINUTES = 1440

SERVICE_CREATE_GROUP = "create_group"
SERVICE_DELETE_GROUP = "delete_group"
SERVICE_ADD_IP = "add_ip"
SERVICE_REMOVE_IP = "remove_ip"
SERVICE_UPDATE_GROUP = "update_group"
SERVICE_REMOVE_IP_TEMPORARILY = "remove_ip_temporarily"
SERVICE_RESTORE_IPS = "restore_ips"
