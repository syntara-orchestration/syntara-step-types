"""Shared connection, error, and result policies for AAP steps."""

from ._auth import (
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
from ._errors import to_step_failure
from ._result import ensure_result_size
from .constants import (
    LABEL_NAME_PATTERN,
    LAUNCH_TOKEN_EXTRA_VAR,
    MAX_CONSECUTIVE_POLL_ERRORS,
    MAX_LABEL_LENGTH,
    MAX_LABELS,
    MAX_RESOLUTION_ATTEMPTS,
    MAX_RESULT_BYTES,
    POLL_INTERVAL_SECONDS,
    RESOLUTION_BACKOFF_SECONDS,
)

__all__ = [
    "AAP_CA_CERTIFICATE_CONTEXT_KEY",
    "AAP_CREDENTIAL_NAME",
    "AAP_ENDPOINT_CONTEXT_KEY",
    "AAP_VERIFY_SSL_CONTEXT_KEY",
    "AapIntegration",
    "AapResolvedAuth",
    "LAUNCH_TOKEN_EXTRA_VAR",
    "LABEL_NAME_PATTERN",
    "MAX_CONSECUTIVE_POLL_ERRORS",
    "MAX_LABELS",
    "MAX_LABEL_LENGTH",
    "MAX_RESOLUTION_ATTEMPTS",
    "MAX_RESULT_BYTES",
    "POLL_INTERVAL_SECONDS",
    "RESOLUTION_BACKOFF_SECONDS",
    "build_http_verify",
    "ensure_result_size",
    "resolve_aap_auth",
    "resolve_aap_connection",
    "to_step_failure",
    "validate_aap_endpoint",
    "validate_aap_integration",
]
