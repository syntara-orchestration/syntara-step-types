"""Shared input-validation and credential-slot resolution tests (AAP-106325)."""

from __future__ import annotations

from typing import Any

import pytest
from syntara_aap_common import (
    validate_extra_var_credentials,
    validate_no_bound_literal,
)
from syntara_aap_common.extra_vars import resolve_secret_extra_vars
from syntara_plugin.runtime import ContainerInvocationError

UUID = "01234567-89ab-cdef-0123-456789abcdef"


# --- Binding-map validation ------------------------------------------------


def test_binding_map_is_accepted() -> None:
    assert validate_extra_var_credentials({"survey_pw": UUID}) == {"survey_pw": UUID}


@pytest.mark.parametrize("name", ["", " padded", "padded ", "a\nb"])
def test_binding_name_whitespace_is_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="variable names must be non-empty"):
        validate_extra_var_credentials({name: UUID})


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-a-uuid",
        "01234567-89AB-CDEF-0123-456789ABCDEF",  # uppercase is not canonical
        "${credential_id}",  # template expressions are never allowed
        " 01234567-89ab-cdef-0123-456789abcdef",
    ],
)
def test_binding_value_must_be_a_canonical_uuid(value: str) -> None:
    with pytest.raises(ValueError, match="map of variable name to credential UUID"):
        validate_extra_var_credentials({"v": value})


def test_bound_variable_must_not_carry_a_literal() -> None:
    with pytest.raises(ValueError, match="extra_vars must not define values"):
        validate_no_bound_literal({"survey_pw": "literal"}, {"survey_pw": UUID})


def test_bound_and_literal_variables_may_coexist() -> None:
    validate_no_bound_literal({"keep": "literal"}, {"survey_pw": UUID})


# --- Credential-slot resolution -------------------------------------------


class _SlotCredential:
    def __init__(self, document: dict[str, Any]) -> None:
        self._document = document

    def read(self) -> dict[str, Any]:
        return self._document


class _SlotContext:
    def __init__(self, names: Any, documents: dict[str, dict[str, Any]]) -> None:
        self.runtime_context = {"aapExtraVarNames": names}
        self._documents = documents

    def credential(self, name: str) -> _SlotCredential:
        if name not in self._documents:
            from syntara_plugin.runtime import CredentialAccessError

            raise CredentialAccessError("missing")
        return _SlotCredential(self._documents[name])


def test_slot_resolution_pairs_names_with_indexed_recipes() -> None:
    context = _SlotContext(
        ["api_key", "survey_pw"],
        {
            "syntara.aap.extra-var-0": {"value": "alpha"},
            "syntara.aap.extra-var-1": {"value": "bravo"},
        },
    )
    secrets = resolve_secret_extra_vars(
        {"survey_pw": UUID, "api_key": UUID}, context.runtime_context, context.credential
    )
    assert secrets == {"api_key": "alpha", "survey_pw": "bravo"}


def test_slot_resolution_without_bindings_returns_empty() -> None:
    context = _SlotContext(None, {})
    assert resolve_secret_extra_vars({}, context.runtime_context, context.credential) == {}


def test_slot_projection_must_cover_exactly_the_bound_variables() -> None:
    context = _SlotContext(["survey_pw"], {"syntara.aap.extra-var-0": {"value": "s"}})
    with pytest.raises(ContainerInvocationError, match="did not reach the step"):
        resolve_secret_extra_vars(
            {"survey_pw": UUID, "other": UUID}, context.runtime_context, context.credential
        )


def test_slot_projection_without_bindings_is_denied() -> None:
    context = _SlotContext(["survey_pw"], {"syntara.aap.extra-var-0": {"value": "s"}})
    with pytest.raises(ContainerInvocationError, match="did not reach the step"):
        resolve_secret_extra_vars({}, context.runtime_context, context.credential)


def test_unavailable_slot_credential_is_denied() -> None:
    context = _SlotContext(["survey_pw"], {})  # slot 0 never delivered
    with pytest.raises(ContainerInvocationError, match="unavailable"):
        resolve_secret_extra_vars({"survey_pw": UUID}, context.runtime_context, context.credential)


def test_empty_slot_value_is_denied() -> None:
    context = _SlotContext(["survey_pw"], {"syntara.aap.extra-var-0": {"value": ""}})
    with pytest.raises(ContainerInvocationError, match="empty or invalid"):
        resolve_secret_extra_vars({"survey_pw": UUID}, context.runtime_context, context.credential)


@pytest.mark.parametrize("names", [[""], ["a", "a"], [" padded"], "nope", list(range(20))])
def test_malformed_slot_projection_is_denied(names: Any) -> None:
    context = _SlotContext(names, {})
    with pytest.raises(ContainerInvocationError, match="binding slots are invalid"):
        resolve_secret_extra_vars({"a": UUID}, context.runtime_context, context.credential)
