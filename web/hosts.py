"""Host-name check for installs without an API key (DNS rebinding)."""

import ipaddress
import os

# Names a public DNS owner cannot point at an arbitrary address.
_LOCAL_SUFFIXES = (
    ".local",
    ".localhost",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".fritz.box",
    ".ts.net",
)


def _hostname(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def is_trusted_host(host_header: str) -> bool:
    """True for IP addresses, local names and names listed in ANKERCTL_ALLOWED_HOSTS.

    A web page on a public name that resolves to this server would otherwise count as
    same-origin and could read and control an install that has no API key.
    """
    host = _hostname(host_header or "")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host or host.endswith(_LOCAL_SUFFIXES):
        return True
    allowed = os.getenv("ANKERCTL_ALLOWED_HOSTS", "")
    return host in {name.strip().lower() for name in allowed.split(",") if name.strip()}
