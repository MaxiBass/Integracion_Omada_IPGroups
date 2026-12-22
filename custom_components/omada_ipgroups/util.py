"""Validación de las IPs que llegan de servicios y campos de texto."""
from __future__ import annotations

import ipaddress
from typing import Any

import voluptuous as vol

from .const import ATTR_IP, ATTR_MASK


def parse_ipv4(value: Any) -> tuple[str, int | None]:
    """'10.0.0.5' → ('10.0.0.5', None); '10.0.0.0/24' → ('10.0.0.0', 24).

    Los grupos de Omada guardan la IP y la máscara por separado (la lista de
    IPv6 es otra), así que solo se admite IPv4. ValueError si no es válida.
    """
    text = str(value).strip()
    interface = ipaddress.IPv4Interface(text)  # ValueError si no vale
    mask = interface.network.prefixlen if "/" in text else None
    return str(interface.ip), mask


def check_network(ip: str, mask: int) -> None:
    """ValueError si la máscara mete en el grupo más equipos de los que parece.

    «10.0.0.50/24» no es un equipo: son los 256 de su red. Muchos aparatos
    enseñan así su IP, y en un grupo sin Internet dejaría a todos sin ella.
    """
    if mask == 32:
        return
    if not 1 <= mask < 32:
        raise ValueError("la máscara tiene que estar entre 1 y 32")
    network = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
    if str(network.network_address) != ip:
        raise ValueError(
            f"{ip}/{mask} es la red entera ({network.num_addresses} direcciones). Para un solo "
            f"equipo escribe {ip}; para toda la red, {network}"
        )


def parse_new_ipv4(value: Any) -> tuple[str, int]:
    """La IP y la máscara (32 si no trae) de algo que se va a añadir."""
    try:
        ip, mask = parse_ipv4(value)
    except ValueError as err:
        raise ValueError(f"«{value}» no es una IP válida") from err
    mask = 32 if mask is None else mask
    check_network(ip, mask)
    return ip, mask


def ip_only(value: Any) -> str:
    """Validador: una IPv4 (con o sin máscara, que se ignora) → solo la IP."""
    try:
        return parse_ipv4(value)[0]
    except ValueError as err:
        raise vol.Invalid(f"IP no válida: {value!r}") from err


def ip_with_mask(entry: dict[str, Any]) -> dict[str, Any]:
    """Validador de {ip, mask}: separa la máscara si la IP viene en CIDR.

    Sin máscara en ningún sitio, 32 (un solo equipo). Si viene en los dos
    sitios y no coincide, es un error (no se sabe cuál vale).
    """
    try:
        ip, cidr_mask = parse_ipv4(entry[ATTR_IP])
    except ValueError as err:
        raise vol.Invalid(f"IP no válida: {entry[ATTR_IP]!r}", path=[ATTR_IP]) from err
    mask = entry.get(ATTR_MASK)
    if cidr_mask is not None and mask is not None and mask != cidr_mask:
        raise vol.Invalid(
            f"La máscara de {entry[ATTR_IP]} no coincide con mask={mask}", path=[ATTR_MASK]
        )
    if mask is None:
        mask = 32 if cidr_mask is None else cidr_mask
    try:
        check_network(ip, mask)
    except ValueError as err:
        raise vol.Invalid(str(err), path=[ATTR_IP]) from err
    return {**entry, ATTR_IP: ip, ATTR_MASK: mask}
