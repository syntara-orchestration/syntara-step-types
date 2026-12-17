"""Shared extra_vars credential-binding rules for the AAP step containers.

The `aap-job` and `aap-wf` steps accept ``extra_var_credentials`` — a map of
extra_vars variable name (for example a survey password field) to a Secret
Value credential UUID — with the same rules as the in-process activities
(AAP-104204). The orchestrator translates the map into indexed
``credential_bindings`` (``syntara.aap.extra-var-0`` … ``-14``, ordered by
variable name) and projects the slot ordering through the non-secret
``runtime_context`` key ``aapExtraVarNames`` (AAP-106325).

This module holds the input validation and the Execution Plane slot
resolution shared by both steps. Resolved secrets must never be placed on a
pydantic input model, whose validation errors echo input content back.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from syntara_plugin.runtime import (
    ContainerInvocationError,
    CredentialAccessError,
    FailureCode,
)

# Mirrors the AO executor-parameter rules (AAP-104204): a padded variable name
# would bind the secret to a variable the playbook never reads, and binding
# values must be literal canonical credential UUIDs — never template
# expressions — so save-time credential:use checks see every credential a run
# can resolve. Credential IDs are never echoed back in error messages because
# a mistyped value may be a secret pasted into the wrong field.
EXTRA_VAR_CREDENTIAL_NAME_PATTERN = r"^\S(.*\S)?$"
CANONICAL_UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_EXTRA_VAR_CREDENTIAL_NAME = re.compile(EXTRA_VAR_CREDENTIAL_NAME_PATTERN)
_CANONICAL_UUID = re.compile(CANONICAL_UUID_PATTERN)

# Contract shared with the orchestrator: variable names in binding-slot
# order, projected into non-secret runtime_context. Keep in sync with the
# extra-var-credential-<N>.yaml recipes installed by each step.
EXTRA_VAR_RECIPE_PREFIX = "syntara.aap.extra-var-"
EXTRA_VAR_NAMES_CONTEXT_KEY = "aapExtraVarNames"
# 15 secret slots plus syntara.aap.auth fill the 16-entry credentialTypes cap;
# the Execution Plane's per-node credential_bindings limit is 16 as well.
MAX_EXTRA_VAR_BINDINGS = 15
_NAME_PATTERN = re.compile(EXTRA_VAR_CREDENTIAL_NAME_PATTERN)


def validate_extra_var_credentials(value: dict[str, str]) -> dict[str, str]:
    """Validate the extra_vars-to-credential binding map (AO's shared rules)."""
    if not isinstance(value, dict):
        raise ValueError(
            "extra_var_credentials must be a map of variable name to credential UUID; "
            "template expressions are not allowed."
        )
    for name in value:
        if not isinstance(name, str) or not _EXTRA_VAR_CREDENTIAL_NAME.fullmatch(name):
            raise ValueError(
                "extra_var_credentials variable names must be non-empty and must not "
                "have surrounding whitespace."
            )
    for credential_id in value.values():
        if not isinstance(credential_id, str) or not _CANONICAL_UUID.fullmatch(credential_id):
            raise ValueError(
                "extra_var_credentials must be a map of variable name to credential UUID; "
                "template expressions are not allowed."
            )
    return value


def validate_no_bound_literal(
    extra_vars: Mapping[str, Any], extra_var_credentials: Mapping[str, str]
) -> None:
    """Reject variables that carry both a literal value and a binding.

    The bound secret would silently override the literal (or vice versa) at
    launch time. Call from a model validator after both fields are populated.
    """
    overlapping = sorted(set(extra_var_credentials) & set(extra_vars))
    if overlapping:
        raise ValueError(
            "extra_vars must not define values for variables bound to credentials: "
            f"{', '.join(overlapping)}. Remove the literal from extra_vars and store "
            "the value on the credential."
        )


def _denied(message: str) -> ContainerInvocationError:
    return ContainerInvocationError(
        FailureCode.POLICY_DENIED,
        message,
        retryable=False,
        outcome="not_started",
    )


def _slot_names(runtime_context: Mapping[str, Any]) -> list[str]:
    """Read and validate the projected binding-slot ordering (fail closed)."""
    raw = runtime_context.get(EXTRA_VAR_NAMES_CONTEXT_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_EXTRA_VAR_BINDINGS:
        raise _denied("The workflow's extra_vars credential binding slots are invalid.")
    names: list[str] = []
    for item in raw:
        # Same shape as the input model's binding-name rule: non-empty with
        # no surrounding whitespace, and unique across slots.
        if not isinstance(item, str) or not _NAME_PATTERN.fullmatch(item) or item in names:
            raise _denied("The workflow's extra_vars credential binding slots are invalid.")
        names.append(item)
    return names


def resolve_secret_extra_vars(
    bound_variables: Mapping[str, str],
    runtime_context: Mapping[str, Any],
    credential_reader: Any,
) -> dict[str, str]:
    """Return ``{variable name: secret value}`` for every bound variable.

    ``credential_reader`` is the invocation-scoped ``context.credential``
    callable. A binding map with no projected slots, or a projection that does
    not cover exactly the bound variables, is a policy error — never a
    secret-leaking message.
    """
    slot_names = _slot_names(runtime_context)
    if not bound_variables and not slot_names:
        return {}
    # The projected ordering must cover exactly the bound variables: a partial
    # or padded delivery would bind a secret to the wrong variable.
    if set(slot_names) != set(bound_variables):
        raise _denied(
            "The workflow's extra_vars credential bindings did not reach the step "
            "completely; no job was launched."
        )
    secrets: dict[str, str] = {}
    for index, name in enumerate(slot_names):
        try:
            document = credential_reader(f"{EXTRA_VAR_RECIPE_PREFIX}{index}").read()
        except CredentialAccessError as exc:
            raise _denied(
                "A bound extra_vars credential is unavailable; no job was launched."
            ) from exc
        value = document.get("value") if isinstance(document, Mapping) else None
        if not isinstance(value, str) or not value:
            raise _denied("A bound extra_vars credential is empty or invalid; no job was launched.")
        secrets[name] = value
    return secrets
