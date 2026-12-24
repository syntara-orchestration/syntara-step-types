"""Launch-merge and model-wiring tests for credential-bound extra_vars (aap-job)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from syntara_node_aap_job import executor
from syntara_node_aap_job._models import AAPJobTemplateInput

BASE = "https://aap.example.com"
API = f"{BASE}/api/controller/v2"
LAUNCH_URL = f"{API}/job_templates/42/launch/"
STATUS_URL = f"{API}/jobs/7/"
RUNTIME_CONTEXT = {"aapEndpoint": BASE}
CREDENTIAL = {"oauth_token": "controller-token"}
UUID = "01234567-89ab-cdef-0123-456789abcdef"


def _job(status: str = "successful") -> dict[str, Any]:
    return {
        "id": 7,
        "status": status,
        "artifacts": {},
        "created": "2026-12-01T00:00:00Z",
        "started": "2026-12-01T00:00:01Z",
        "finished": "2026-12-01T00:00:02Z",
    }


# --- Model wiring (shared validators live in syntara-aap-common) ----------


def test_binding_map_is_accepted_by_the_input_model() -> None:
    model = AAPJobTemplateInput(job_template_id=42, extra_var_credentials={"survey_pw": UUID})
    assert model.extra_var_credentials == {"survey_pw": UUID}


def test_bound_variable_must_not_carry_a_literal() -> None:
    with pytest.raises(ValueError, match="extra_vars must not define values"):
        AAPJobTemplateInput(
            job_template_id=42,
            extra_vars={"survey_pw": "literal"},
            extra_var_credentials={"survey_pw": UUID},
        )


def test_rejected_binding_value_is_not_echoed_in_the_error() -> None:
    """A pasted secret must not surface in the validation error."""
    pasted_secret = "super-secret-password-instead-of-a-uuid"
    with pytest.raises(ValueError, match="extra_var_credentials") as exc_info:
        AAPJobTemplateInput(
            job_template_id=42,
            extra_var_credentials={"survey_pw": pasted_secret},
        )
    assert pasted_secret not in str(exc_info.value)


# --- Launch merge ----------------------------------------------------------


@respx.mock
def test_secret_extra_vars_overlay_literals_in_launch_body() -> None:
    captured: dict[str, Any] = {}

    def _launch(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"id": 7})

    respx.post(LAUNCH_URL).mock(side_effect=_launch)
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json=_job()))

    executor.execute_aap_job_template(
        AAPJobTemplateInput(
            job_template_id=42,
            extra_vars={"literal": "value", "other": "stale"},
            extra_var_credentials={"survey_pw": UUID},
        ),
        RUNTIME_CONTEXT,
        CREDENTIAL,
        secret_extra_vars={"other": "resolved-secret", "survey_pw": "s3cret"},
    )

    assert captured["extra_vars"] == {
        "literal": "value",
        "other": "resolved-secret",
        "survey_pw": "s3cret",
    }


@respx.mock
def test_launch_body_unchanged_without_secret_extra_vars() -> None:
    captured: dict[str, Any] = {}

    def _launch(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"id": 7})

    respx.post(LAUNCH_URL).mock(side_effect=_launch)
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json=_job()))

    executor.execute_aap_job_template(
        AAPJobTemplateInput(job_template_id=42, extra_vars={"literal": "value"}),
        RUNTIME_CONTEXT,
        CREDENTIAL,
    )

    assert captured["extra_vars"] == {"literal": "value"}
