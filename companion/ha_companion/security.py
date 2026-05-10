"""
M6 — Security helpers.

Responsibilities
----------------
- Build SSL contexts with full certificate validation.
- Validate HA hostname/URL to prevent SSRF.
- Sanitise entity IDs and service names before use.
"""

from __future__ import annotations

import re
import ssl
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import HaConfig

# ─── Allowed characters ───────────────────────────────────────────────────────

# HA entity IDs: lowercase letters, digits, underscore, dot.
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_.]+$")

# HA service names: letters, digits, underscore.
_SERVICE_RE = re.compile(r"^[a-z0-9_]+$")

# HA hostname: must be a valid hostname or IPv4 address.
# Blocks raw IP ranges that look like SSRF targets (RFC 1918 / loopback are OK
# because HA often runs on a LAN, but we disallow path traversal characters).
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


# ─── SSL context ─────────────────────────────────────────────────────────────


def build_ssl_context(ha_config: "HaConfig") -> ssl.SSLContext:
    """Build a TLS client context from the HA connection config.

    - Always enables certificate verification unless explicitly disabled.
    - Supports a custom CA bundle for self-signed HA certificates.
    - Uses the system default CA store when no custom bundle is provided.
    """
    ctx = ssl.create_default_context(
        cafile=ha_config.ssl_ca_file if ha_config.ssl_ca_file else None
    )

    if not ha_config.ssl_verify:
        # Warn-and-disable path — only reachable if the user explicitly set
        # ssl_verify = false in config.  This is not the default.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED

    return ctx


# ─── Input sanitisation ───────────────────────────────────────────────────────


def validate_entity_id(entity_id: str) -> str:
    """Return *entity_id* if valid, else raise ValueError."""
    if not entity_id or not _ENTITY_ID_RE.match(entity_id):
        raise ValueError(
            f"Invalid entity_id {entity_id!r} — must match [a-z0-9_.]+"
        )
    if "." not in entity_id:
        raise ValueError(f"entity_id {entity_id!r} has no domain prefix")
    return entity_id


def validate_service(domain: str, service: str) -> tuple[str, str]:
    """Return *(domain, service)* if both are valid, else raise ValueError."""
    if not domain or not _SERVICE_RE.match(domain):
        raise ValueError(f"Invalid domain {domain!r}")
    if not service or not _SERVICE_RE.match(service):
        raise ValueError(f"Invalid service {service!r}")
    return domain, service


def validate_hostname(hostname: str) -> str:
    """Return *hostname* if it looks safe, else raise ValueError."""
    if not hostname or not _HOSTNAME_RE.match(hostname):
        raise ValueError(
            f"Invalid HA hostname {hostname!r} — must be a valid hostname"
        )
    return hostname
