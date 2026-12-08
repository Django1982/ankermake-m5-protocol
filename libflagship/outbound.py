"""Outbound URL validation (SEC-03).

Two policies:

- ``check_untrusted_url``: for URLs that come from outside (printer preview images in MQTT
  payloads, Apprise URL attachments).  http(s) only, and every address the host resolves to
  must be public.  Use ``ValidatingRedirectHandler`` so each redirect hop is checked too.
- ``check_configured_url``: for URLs the operator configures (external camera, Home Assistant,
  Apprise server).  LAN and localhost stay allowed, because that is where these services
  normally live, but only the given schemes, and never link-local (cloud metadata),
  multicast, reserved or unspecified addresses written literally.  The host is not resolved,
  so an offline LAN device can still be configured.

Residual risk: the untrusted check resolves the host before the request, and the request
resolves it again, so a DNS-rebinding host could answer differently in between.
"""

import ipaddress
import socket
import urllib.request
from urllib.parse import SplitResult, urlsplit

_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # includes Tailscale addresses


class BlockedURL(ValueError):
    """The URL is not allowed for this kind of outbound request."""


def _always_blocked(ip) -> bool:
    # Python counts ::1 as reserved as well as loopback; loopback is decided by the callers.
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or (ip.is_reserved and not ip.is_loopback)


def _literal_address(host: str):
    """The IP address ``host`` spells, including the forms the C resolver also accepts.

    ``ipaddress`` only knows dotted-quad IPv4, but resolvers turn hex (0xa9fea9fe), decimal
    (2852039166), octal (0251.0376.0251.0376) and short forms (169.254.43518) into the same
    address, so those are parsed with inet_aton, which is local and does no DNS lookup.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def _split(url: str, schemes) -> SplitResult:
    parts = urlsplit(str(url or "").strip())
    if parts.scheme.lower() not in schemes:
        raise BlockedURL(f"scheme {parts.scheme or '(none)'!r} is not allowed")
    if not parts.hostname:
        raise BlockedURL("URL has no host")
    return parts


def check_untrusted_url(url: str, *, schemes=frozenset({"http", "https"})) -> str:
    """Return ``url`` if every address it resolves to is public; raise BlockedURL otherwise."""
    parts = _split(url, schemes)
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port, proto=socket.IPPROTO_TCP)
    except (
        socket.gaierror,
        UnicodeError,
        ValueError,
    ) as exc:  # ValueError: invalid port
        raise BlockedURL(f"cannot resolve {parts.hostname!r}") from exc
    if not infos:
        raise BlockedURL(f"cannot resolve {parts.hostname!r}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if _always_blocked(ip) or ip.is_private or ip.is_loopback or ip in _CGNAT or not ip.is_global:
            raise BlockedURL(f"{parts.hostname!r} resolves to a non-public address")
    return url


def check_configured_url(url: str, *, schemes) -> str:
    """Return ``url`` if its scheme is allowed and a literal host is not a dangerous address."""
    parts = _split(url, {s.lower() for s in schemes})
    ip = _literal_address(parts.hostname)
    if ip is None:
        return url  # a host name: not resolved here (the device may be offline)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if _always_blocked(ip):
        raise BlockedURL(f"address {parts.hostname} is not allowed")
    return url


class ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-check every redirect target with ``check`` before following it."""

    def __init__(self, check):
        super().__init__()
        self._check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects (headers such as Authorization would follow them)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BlockedURL(f"refusing to follow a redirect to {newurl!r}")
