"""Input validation and launch-merge tests for credential-bound extra_vars."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from syntara_plugin.runtime import ContainerInvocationError
from syntara_node_aap_wf import executor
from syntara_node_aap_wf._auth import AapResolvedAuth
from syntara_node_aap_wf._models import AapWfInput
from syntara_node_aap_wf.executor import execute_aap_wf

BASE = "https://aap.example.com"
PREFIX = f"{BASE}{executor.AAP_API_PREFIX}"
UUID = "01234567-89ab-cdef-0123-456789abcdef"

CONNECTION = AapResolvedAuth(
    base_url=BASE,
    auth_headers={"Authorization": "Bearer tok"},
    basic_auth=None,
    verify_ssl=True,
    ca_certificate=None,
)


def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(executor, "RESOLUTION_BACKOFF_SECONDS", 0.01)


def _job(status: str) -> dict:
    return {
        "id": 7,
        "status": status,
        "artifacts": {"result": "done"},
        "created": "2026-01-01T00:00:00Z",
        "started": "2026-01-01T00:00:01Z",
        "finished": "2026-01-01T00:00:02Z",
    }


def _launch_route(**kwargs: object) -> object:
    return respx.post(f"{PREFIX}/workflow_job_templates/42/launch/").mock(**kwargs)


def _status_route(**kwargs: object) -> object:
    return respx.get(f"{PREFIX}/workflow_jobs/7/").mock(**kwargs)


def _launch_extra_vars(route: Any) -> dict[str, Any]:
    return json.loads(route.calls[0].request.read())["extra_vars"]


# --- Input validation ------------------------------------------------------


def test_binding_map_is_accepted() -> None:
    model = AapWfInput(
        workflow_job_template_id=42, extra_var_credentials={"survey_pw": UUID}
    )
    assert model.extra_var_credentials == {"survey_pw": UUID}


@pytest.mark.parametrize("name", ["", " padded", "padded ", "a\nb"])
def test_binding_name_whitespace_is_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="variable names must be non-empty"):
        AapWfInput(workflow_job_template_id=42, extra_var_credentials={name: UUID})


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-a-uuid",
        "01234567-89AB-CDEF-0123-456789ABCDEF",  # uppercase is not canonical
        "${credential_id}",  # template expressions are never allowed
    ],
)
def test_binding_value_must_be_a_canonical_uuid(value: str) -> None:
    with pytest.raises(ValueError, match="map of variable name to credential UUID"):
        AapWfInput(workflow_job_template_id=42, extra_var_credentials={"v": value})


def test_bound_variable_must_not_carry_a_literal() -> None:
    with pytest.raises(ValueError, match="extra_vars must not define values"):
        AapWfInput(
            workflow_job_template_id=42,
            extra_vars={"survey_pw": "literal"},
            extra_var_credentials={"survey_pw": UUID},
        )


def test_bound_variable_may_not_target_reserved_token_key() -> None:
    with pytest.raises(ValueError, match="reserved key"):
        AapWfInput(
            workflow_job_template_id=42,
            extra_var_credentials={executor.LAUNCH_TOKEN_EXTRA_VAR: UUID},
        )


# --- Launch merge ----------------------------------------------------------


@respx.mock
def test_secret_extra_vars_overlay_literals_and_token_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    route = _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    execute_aap_wf(
        AapWfInput(
            workflow_job_template_id=42,
            extra_vars={"literal": "value", "other": "stale"},
            extra_var_credentials={"survey_pw": UUID},
        ),
        CONNECTION,
        secret_extra_vars={"other": "resolved-secret", "survey_pw": "s3cret"},
    )

    extra_vars = _launch_extra_vars(route)
    assert extra_vars["literal"] == "value"
    assert extra_vars["other"] == "resolved-secret"
    assert extra_vars["survey_pw"] == "s3cret"
    token = extra_vars[executor.LAUNCH_TOKEN_EXTRA_VAR]
    assert len(token) == 32  # correlation token preserved


@respx.mock
def test_secret_extra_vars_may_not_target_reserved_token_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))

    with pytest.raises(ContainerInvocationError, match="reserved key"):
        execute_aap_wf(
            AapWfInput(workflow_job_template_id=42),
            CONNECTION,
            secret_extra_vars={executor.LAUNCH_TOKEN_EXTRA_VAR: "spoof"},
        )


# --- Credential-slot resolution (AAP-106325 wiring) -----------------------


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
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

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
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

    context = _SlotContext(None, {})
    assert resolve_secret_extra_vars({}, context.runtime_context, context.credential) == {}


def test_slot_projection_must_cover_exactly_the_bound_variables() -> None:
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

    context = _SlotContext(["survey_pw"], {"syntara.aap.extra-var-0": {"value": "s"}})
    with pytest.raises(ContainerInvocationError, match="did not reach the step"):
        resolve_secret_extra_vars(
            {"survey_pw": UUID, "other": UUID}, context.runtime_context, context.credential
        )


def test_unavailable_slot_credential_is_denied() -> None:
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

    context = _SlotContext(["survey_pw"], {})  # slot 0 never delivered
    with pytest.raises(ContainerInvocationError, match="unavailable"):
        resolve_secret_extra_vars(
            {"survey_pw": UUID}, context.runtime_context, context.credential
        )


def test_empty_slot_value_is_denied() -> None:
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

    context = _SlotContext(["survey_pw"], {"syntara.aap.extra-var-0": {"value": ""}})
    with pytest.raises(ContainerInvocationError, match="empty or invalid"):
        resolve_secret_extra_vars(
            {"survey_pw": UUID}, context.runtime_context, context.credential
        )


@pytest.mark.parametrize("names", [[""], ["a", "a"], [" padded"], "nope", list(range(20))])
def test_malformed_slot_projection_is_denied(names: Any) -> None:
    from syntara_node_aap_wf._extra_vars import resolve_secret_extra_vars

    context = _SlotContext(names, {})
    with pytest.raises(ContainerInvocationError, match="binding slots are invalid"):
        resolve_secret_extra_vars({"a": UUID}, context.runtime_context, context.credential)
