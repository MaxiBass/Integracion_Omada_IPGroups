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
    return {**entry, ATTR_IP: ip, ATTR_MASK: mask if mask is not None else (cidr_mask or 32)}
