"""Resolve credential-bound extra_vars through the Execution Plane (AAP-106325).

The step input declares ``extra_var_credentials`` as a map of variable name to
Secret Value credential UUID. The orchestrator translates that map into
indexed ``credential_bindings`` (``syntara.aap.extra-var-0`` … ``-14``,
ordered by variable name) and projects the slot ordering through the
non-secret ``runtime_context`` key ``aapExtraVarNames``.

This module reads the resolved secrets from the SDK credential scope and
returns them as a separate mapping — they must never be placed on the pydantic
input model, whose validation errors echo input content back.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from syntara_plugin.runtime import (
    ContainerInvocationError,
    CredentialAccessError,
    FailureCode,
)

# Contract shared with the orchestrator (aap-wf uses the same keys):
# variable names in binding-slot order, projected into non-secret
# runtime_context. Keep in sync with the extra-var-credential-<N>.yaml recipes.
EXTRA_VAR_RECIPE_PREFIX = "syntara.aap.extra-var-"
EXTRA_VAR_NAMES_CONTEXT_KEY = "aapExtraVarNames"
# 15 secret slots plus syntara.aap.auth fill the 16-entry credentialTypes cap;
# the Execution Plane's per-node credential_bindings limit is 16 as well.
MAX_EXTRA_VAR_BINDINGS = 15
_NAME_PATTERN = re.compile(r"^\S(.*\S)?$")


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
        if (
            not isinstance(item, str)
            or not _NAME_PATTERN.fullmatch(item)
            or item in names
        ):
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
            raise _denied(
                "A bound extra_vars credential is empty or invalid; no job was launched."
            )
        secrets[name] = value
    return secrets
