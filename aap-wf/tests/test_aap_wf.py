"""Unit tests for the AAP Workflow step (scaffold + Step 2 connection resolution)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from threading import Event, Thread
from typing import Any

import httpx
import pytest
import respx
from syntara_node_aap_wf import AapWfInput, AapWfOutput, AapWfStep
from syntara_node_aap_wf._auth import (
    AAP_CREDENTIAL_NAME,
    resolve_aap_auth,
    resolve_aap_connection,
    validate_aap_endpoint,
    validate_aap_integration,
)
from syntara_node_aap_wf._result import (
    bound_result_size,
    build_workflow_job_url,
)
from syntara_plugin.runtime import (
    ContainerInvocationError,
    ErrorCategory,
    ExecutionContext,
    FailureCode,
    StepFailure,
)
from syntara_plugin.runtime.credential_callback import CallbackCredentialProvider
from syntara_plugin.runtime.protocol import container_pb2

_VALID_RUNTIME_CONTEXT = {
    "aapEndpoint": "https://aap.example.com",
    "aapVerifySsl": True,
}


def _mock_template_details() -> None:
    respx.get(
        "https://aap.example.com/api/controller/v2/workflow_job_templates/42/"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"id": 42, "organization": 1, "ask_variables_on_launch": True},
        )
    )


def _credential_context(
    document: dict[str, Any],
    runtime_context: dict[str, Any] | None = None,
    partial_result_reporter: Callable[[Mapping[str, Any], bool], None] | None = None,
) -> ExecutionContext:
    """Build an ExecutionContext whose syntara.aap.auth resolves to ``document``."""
    provider: CallbackCredentialProvider

    def mock_callback(request: container_pb2.CredentialRequest) -> None:
        response = container_pb2.CredentialResponse(
            invocation_id=request.invocation_id,
            request_id=request.request_id,
            document_json=json.dumps(document).encode(),
        )

        def deliver() -> None:
            provider.receive(response)

        Thread(target=deliver, daemon=True).start()

    provider = CallbackCredentialProvider(
        invocation_id="credential-invocation",
        send=mock_callback,
        cancellation=Event(),
        timeout=5,
    )
    return ExecutionContext(
        invocation_id="credential-invocation",
        runtime_context=runtime_context or _VALID_RUNTIME_CONTEXT,
        credential_provider=provider,
        _partial_result_reporter=partial_result_reporter,
    )._with_credentials((AAP_CREDENTIAL_NAME,))


class TestAapWfInput:
    def test_template_id_alone_is_valid(self) -> None:
        model = AapWfInput(workflow_job_template_id=42)
        assert model.workflow_job_template_id == 42

    def test_template_name_requires_organization(self) -> None:
        with pytest.raises(ValueError, match="organization_id or"):
            AapWfInput(workflow_job_template_name="example-workflow")

    def test_template_name_with_organization_is_valid(self) -> None:
        model = AapWfInput(
            workflow_job_template_name="example-workflow", organization_name="Default"
        )
        assert model.organization_name == "Default"

    def test_template_name_with_organization_id_is_valid(self) -> None:
        model = AapWfInput(workflow_job_template_name="example-workflow", organization_id=3)
        assert model.organization_id == 3

    def test_template_reference_is_required(self) -> None:
        with pytest.raises(ValueError, match="workflow_job_template"):
            AapWfInput()

    def test_inventory_name_requires_organization(self) -> None:
        with pytest.raises(ValueError, match="inventory_name requires organization_id or"):
            AapWfInput(
                workflow_job_template_id=42,
                inventory_name="production",
            )

    def test_inventory_name_with_organization_id_is_valid(self) -> None:
        model = AapWfInput(
            workflow_job_template_id=42, inventory_name="production", organization_id=3
        )
        assert model.inventory_name == "production"

    def test_credential_name_is_not_author_input(self) -> None:
        """Plan Step 2: neither URL nor credential is a free-form step input."""
        with pytest.raises(ValueError):
            AapWfInput(workflow_job_template_id=42, credential_name="nope")  # type: ignore[call-arg]

    def test_unknown_fields_rejected(self) -> None:
        with pytest.raises(ValueError):
            AapWfInput(workflow_job_template_id=42, integration_id="nope")  # type: ignore[call-arg]


class TestAapWfOutput:
    """The output preserves the adapter's discriminated union on status."""

    def test_completed_result_requires_identity_and_timestamps(self) -> None:
        with pytest.raises(ValueError, match="completed result requires"):
            AapWfOutput(status="completed", workflow_job_id=7)

    def test_completed_result_is_valid(self) -> None:
        model = AapWfOutput(
            status="completed",
            workflow_job_id=7,
            created="2026-01-01T00:00:00Z",
            started="2026-01-01T00:00:01Z",
            finished="2026-01-01T00:00:02Z",
        )
        assert model.workflow_job_id == 7
        assert model.error is None

    def test_failed_result_requires_error_and_status(self) -> None:
        with pytest.raises(ValueError, match="failed result requires"):
            AapWfOutput(status="failed", workflow_job_id=7, workflow_job_status="failed")

    def test_failed_result_allows_null_optional_fields(self) -> None:
        model = AapWfOutput(
            status="failed", error="boom", workflow_job_id=7, workflow_job_status="failed"
        )
        assert model.workflow_job_url is None
        assert model.artifacts == {}


class TestWorkflowJobUrl:
    def test_matches_adapter_formula(self) -> None:
        # build_aap_job_url(base_url, job_id, "workflow") in aap_common.py.
        assert (
            build_workflow_job_url("https://aap.example.com", 7)
            == "https://aap.example.com/execution/jobs/workflow/7/output"
        )

    def test_trailing_slash_base_url(self) -> None:
        assert (
            build_workflow_job_url("https://aap.example.com/", 7)
            == "https://aap.example.com/execution/jobs/workflow/7/output"
        )


class TestBoundResultSize:
    def test_small_result_untouched(self) -> None:
        output = AapWfOutput(
            status="completed",
            workflow_job_id=7,
            created="2026-01-01T00:00:00Z",
            started="2026-01-01T00:00:01Z",
            finished="2026-01-01T00:00:02Z",
            artifacts={"small": "x"},
        )
        bounded = bound_result_size(output)
        assert bounded.artifacts == {"small": "x"}

    def test_oversized_result_fails_without_dropping_artifacts(self) -> None:
        big_a = "a" * 600_000
        big_b = "b" * 600_000
        output = AapWfOutput(
            status="completed",
            workflow_job_id=7,
            created="2026-01-01T00:00:00Z",
            started="2026-01-01T00:00:01Z",
            finished="2026-01-01T00:00:02Z",
            artifacts={"big_a": big_a, "big_b": big_b},
        )
        original_artifacts = dict(output.artifacts)
        with pytest.raises(ContainerInvocationError) as exc_info:
            bound_result_size(output)
        assert exc_info.value.code == FailureCode.POLICY_DENIED
        assert exc_info.value.retryable is False
        assert output.workflow_job_id == 7
        assert output.artifacts == original_artifacts

    def test_result_over_limit_without_artifacts_is_terminal(self) -> None:
        output = AapWfOutput(
            status="failed", error="x" * 2_000_000, workflow_job_id=7, workflow_job_status="failed"
        )
        with pytest.raises(ContainerInvocationError) as exc_info:
            bound_result_size(output)
        assert exc_info.value.code == FailureCode.POLICY_DENIED
        assert exc_info.value.retryable is False


class TestValidateAapEndpoint:
    def test_valid_endpoint(self) -> None:
        assert validate_aap_endpoint({"aapEndpoint": "https://aap.example.com"}) == (
            "https://aap.example.com"
        )

    def test_trailing_slash_is_normalized(self) -> None:
        """A bare-origin trailing slash must not double the API path slashes."""
        assert validate_aap_endpoint({"aapEndpoint": "https://aap.example.com/"}) == (
            "https://aap.example.com"
        )

    @pytest.mark.parametrize(
        "runtime_context",
        [
            {},  # missing
            {"aapEndpoint": ""},  # empty
            {"aapEndpoint": None},  # wrong type
            {"aapEndpoint": "http://aap.example.com"},  # not https
            {"aapEndpoint": "https://user:pass@aap.example.com"},  # embedded credentials
            {"aapEndpoint": "https://aap.example.com/prefix"},  # path
            {"aapEndpoint": "https://aap.example.com/?q=1"},  # query
            {"aapEndpoint": "https://aap.example.com/#f"},  # fragment
            {"aapEndpoint": "not a url"},  # malformed
        ],
    )
    def test_invalid_endpoint_is_policy_denied(self, runtime_context: dict) -> None:
        with pytest.raises(ContainerInvocationError) as exc_info:
            validate_aap_endpoint(runtime_context)
        assert exc_info.value.code == FailureCode.POLICY_DENIED
        assert exc_info.value.retryable is False
        assert exc_info.value.safe_message  # user-safe message present


class TestResolveAapAuth:
    def test_token_wins_over_basic(self) -> None:
        headers, basic = resolve_aap_auth({"token": "tok", "username": "u", "password": "p"})
        assert headers == {"Authorization": "Bearer tok"}
        assert basic is None

    def test_basic_auth(self) -> None:
        headers, basic = resolve_aap_auth({"username": "u", "password": "p"})
        assert headers == {}
        assert basic == ("u", "p")

    def test_basic_auth_without_password_is_rejected(self) -> None:
        with pytest.raises(ContainerInvocationError) as exc_info:
            resolve_aap_auth({"username": "u"})
        assert exc_info.value.code == FailureCode.POLICY_DENIED

    def test_empty_credential_is_rejected(self) -> None:
        with pytest.raises(ContainerInvocationError) as exc_info:
            resolve_aap_auth({})
        assert exc_info.value.code == FailureCode.POLICY_DENIED


class TestResolveAapConnection:
    def test_full_connection_token(self) -> None:
        connection = resolve_aap_connection(
            validate_aap_integration(_VALID_RUNTIME_CONTEXT), {"token": "tok"}
        )
        assert connection.base_url == "https://aap.example.com"
        assert connection.auth_headers == {"Authorization": "Bearer tok"}
        assert connection.basic_auth is None
        assert connection.verify_ssl is True
        assert connection.ca_certificate is None

    def test_ca_certificate_carried_from_integration(self) -> None:
        ca = "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n"
        connection = resolve_aap_connection(
            validate_aap_integration({**_VALID_RUNTIME_CONTEXT, "aapCaCertificate": ca}),
            {"token": "tok"},
        )
        assert connection.ca_certificate == ca
        assert connection.verify_ssl is True

    def test_ca_certificate_requires_verification(self) -> None:
        ca = "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n"
        with pytest.raises(ContainerInvocationError) as exc_info:
            resolve_aap_connection(
                validate_aap_integration(
                    {**_VALID_RUNTIME_CONTEXT, "aapVerifySsl": False, "aapCaCertificate": ca}
                ),
                {"token": "tok"},
            )
        assert exc_info.value.code == FailureCode.POLICY_DENIED

    def test_missing_credential_is_policy_denied(self) -> None:
        with pytest.raises(ContainerInvocationError) as exc_info:
            resolve_aap_connection(validate_aap_integration(_VALID_RUNTIME_CONTEXT), None)
        assert exc_info.value.code == FailureCode.POLICY_DENIED

    def test_non_boolean_verify_flag_is_rejected(self) -> None:
        with pytest.raises(ContainerInvocationError):
            resolve_aap_connection(
                validate_aap_integration({**_VALID_RUNTIME_CONTEXT, "aapVerifySsl": "yes"}),
                {"token": "tok"},
            )


class TestAapWfStepRun:
    @respx.mock
    def test_run_reports_partial_result_for_launched_workflow(self) -> None:
        step = AapWfStep()
        partial_results: list[tuple[Mapping[str, object], bool]] = []

        def capture_partial_result(data: Mapping[str, Any], is_last: bool) -> None:
            partial_results.append((data, is_last))

        context = _credential_context(
            {"token": "secret-token"}, partial_result_reporter=capture_partial_result
        )
        _mock_template_details()
        respx.post(
            "https://aap.example.com/api/controller/v2/workflow_job_templates/42/launch/"
        ).mock(return_value=httpx.Response(201, json={"id": 7}))
        respx.get("https://aap.example.com/api/controller/v2/workflow_jobs/7/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 7,
                    "status": "successful",
                    "artifacts": {},
                    "created": "2026-01-01T00:00:00Z",
                    "started": "2026-01-01T00:00:01Z",
                    "finished": "2026-01-01T00:00:02Z",
                },
            )
        )
        output = step.run(AapWfInput(workflow_job_template_id=42), context)
        assert output.status == "completed"
        assert output.workflow_job_id == 7
        assert partial_results == [
            (
                {
                    "status": "running",
                    "workflow_job_id": 7,
                    "workflow_job_url": "https://aap.example.com/execution/jobs/workflow/7/output",
                },
                True,
            )
        ]

    def test_missing_endpoint_fails_before_credential_access(self) -> None:
        step = AapWfStep()
        context = ExecutionContext(invocation_id="no-endpoint")._with_credentials(
            (AAP_CREDENTIAL_NAME,)
        )
        with pytest.raises(StepFailure) as exc_info:
            step.run(AapWfInput(workflow_job_template_id=42), context)
        assert exc_info.value.code == FailureCode.POLICY_DENIED.value
        assert "endpoint" in exc_info.value.status_message.lower()

    @respx.mock
    def test_logs_do_not_contain_credential_values(self, caplog: pytest.LogCaptureFixture) -> None:
        step = AapWfStep()
        token = "super-secret-token-value"
        context = _credential_context({"token": token})
        _mock_template_details()
        respx.post(
            "https://aap.example.com/api/controller/v2/workflow_job_templates/42/launch/"
        ).mock(return_value=httpx.Response(401, json={}))
        with caplog.at_level(logging.DEBUG, logger="syntara_node_aap_wf"):
            with pytest.raises(StepFailure) as exc_info:
                step.run(AapWfInput(workflow_job_template_id=42), context)
        assert exc_info.value.category == ErrorCategory.AUTHENTICATION
        for record in caplog.records:
            assert token not in record.getMessage()


class TestSerializedResultMatchesManifest:
    """The runtime validates model_dump output against the manifest union."""

    @pytest.fixture(scope="class")
    def output_schema(self) -> dict:
        import yaml

        manifest = yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "manifest.yaml").read_text()
        )
        return manifest["spec"]["output"]["value"]

    def test_completed_dump_validates(self, output_schema: dict) -> None:
        from jsonschema import Draft202012Validator

        output = AapWfOutput(
            status="completed",
            workflow_job_id=7,
            created="c",
            started="s",
            finished="f",
        )
        dumped = output.model_dump(mode="json")
        assert "error" not in dumped  # nulls are omitted
        Draft202012Validator(output_schema).validate(dumped)

    def test_failed_dump_validates(self, output_schema: dict) -> None:
        from jsonschema import Draft202012Validator

        output = AapWfOutput(
            status="failed", error="boom", workflow_job_id=8, workflow_job_status="failed"
        )
        dumped = output.model_dump(mode="json")
        assert "created" not in dumped
        Draft202012Validator(output_schema).validate(dumped)

    def test_running_partial_result_validates(self, output_schema: dict) -> None:
        from jsonschema import Draft202012Validator

        partial = {
            "status": "running",
            "workflow_job_id": 7,
            "workflow_job_url": "https://aap.example.com/execution/jobs/workflow/7/output",
        }
        Draft202012Validator(output_schema).validate(partial)
