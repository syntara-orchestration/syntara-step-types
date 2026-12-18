"""Shared credential-binding helpers for the AAP step containers (AAP-106325)."""

from .credential_docs import credential_target_docs
from .extra_vars import (
    CANONICAL_UUID_PATTERN,
    EXTRA_VAR_CREDENTIAL_NAME_PATTERN,
    EXTRA_VAR_NAMES_CONTEXT_KEY,
    EXTRA_VAR_RECIPE_PREFIX,
    MAX_EXTRA_VAR_BINDINGS,
    resolve_secret_extra_vars,
    validate_extra_var_credentials,
    validate_no_bound_literal,
)

__all__ = [
    "CANONICAL_UUID_PATTERN",
    "EXTRA_VAR_CREDENTIAL_NAME_PATTERN",
    "EXTRA_VAR_NAMES_CONTEXT_KEY",
    "EXTRA_VAR_RECIPE_PREFIX",
    "MAX_EXTRA_VAR_BINDINGS",
    "credential_target_docs",
    "resolve_secret_extra_vars",
    "validate_extra_var_credentials",
    "validate_no_bound_literal",
]
