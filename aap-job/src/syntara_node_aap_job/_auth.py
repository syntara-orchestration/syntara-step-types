"""Compatibility exports for the shared AAP connection helpers."""

from syntara_aap_common._auth import (
    AapIntegration,
    AapResolvedAuth,
    resolve_aap_connection,
    validate_aap_integration,
)

__all__ = [
    "AapIntegration",
    "AapResolvedAuth",
    "resolve_aap_connection",
    "validate_aap_integration",
]
