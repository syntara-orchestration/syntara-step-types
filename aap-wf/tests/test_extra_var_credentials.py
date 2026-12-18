"""Launch-merge and model-wiring tests for credential-bound extra_vars (aap-wf)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from syntara_node_aap_wf import executor
from syntara_node_aap_wf._auth import AapResolvedAuth
from syntara_node_aap_wf._models import AapWfInput
from syntara_node_aap_wf.executor import execute_aap_wf
from syntara_plugin.runtime import ContainerInvocationError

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


# --- Model wiring (shared validators live in syntara-aap-common) ----------


def test_binding_map_is_accepted_by_the_input_model() -> None:
    model = AapWfInput(workflow_job_template_id=42, extra_var_credentials={"survey_pw": UUID})
    assert model.extra_var_credentials == {"survey_pw": UUID}


def test_bound_variable_must_not_carry_a_literal() -> None:
    with pytest.raises(ValueError, match="extra_vars must not define values"):
        AapWfInput(
            workflow_job_template_id=42,
            extra_vars={"survey_pw": "literal"},
            extra_var_credentials={"survey_pw": UUID},
        )


def test_rejected_binding_value_is_not_echoed_in_the_error() -> None:
    """A pasted secret must not surface in the validation error."""
    pasted_secret = "super-secret-password-instead-of-a-uuid"
    with pytest.raises(ValueError, match="extra_var_credentials") as exc_info:
        AapWfInput(
            workflow_job_template_id=42,
            extra_var_credentials={"survey_pw": pasted_secret},
        )
    assert pasted_secret not in str(exc_info.value)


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
