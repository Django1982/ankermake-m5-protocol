"""Outbound URL validation for the web layer; see libflagship/outbound.py (SEC-03)."""

from libflagship.outbound import (  # noqa: F401
    BlockedURL,
    NoRedirectHandler,
    ValidatingRedirectHandler,
    check_configured_url,
    check_untrusted_url,
)
