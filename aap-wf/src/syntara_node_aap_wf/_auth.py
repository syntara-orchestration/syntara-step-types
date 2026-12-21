"""Compatibility exports for the shared AAP connection helpers."""

from syntara_aap_common._auth import (
    AAP_CA_CERTIFICATE_CONTEXT_KEY,
    AAP_CREDENTIAL_NAME,
    AAP_ENDPOINT_CONTEXT_KEY,
    AAP_VERIFY_SSL_CONTEXT_KEY,
    AapIntegration,
    AapResolvedAuth,
    build_http_verify,
    resolve_aap_auth,
    resolve_aap_connection,
    validate_aap_endpoint,
    validate_aap_integration,
)

__all__ = [
    "AAP_CA_CERTIFICATE_CONTEXT_KEY",
    "AAP_CREDENTIAL_NAME",
    "AAP_ENDPOINT_CONTEXT_KEY",
    "AAP_VERIFY_SSL_CONTEXT_KEY",
    "AapIntegration",
    "AapResolvedAuth",
    "build_http_verify",
    "resolve_aap_auth",
    "resolve_aap_connection",
    "validate_aap_endpoint",
    "validate_aap_integration",
]
