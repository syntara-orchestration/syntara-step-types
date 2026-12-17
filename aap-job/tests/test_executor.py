"""Mocked Controller lifecycle and error-mapping tests for the AAP job step."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from threading import Event
from typing import Any

import httpx
import pytest
import respx
from syntara_node_aap_job import AAPJobTemplateStep, executor
from syntara_node_aap_job._models import AAPJobTemplateInput
from syntara_node_aap_job.executor import AAPExecutionError
from syntara_plugin.runtime import ErrorCategory, ErrorCode, StepFailure

BASE = "https://aap.example.com"
API = f"{BASE}/api/controller/v2"
LAUNCH_URL = f"{API}/job_templates/42/launch/"
STATUS_URL = f"{API}/jobs/7/"
CANCEL_URL = f"{API}/jobs/7/cancel/"
RUNTIME_CONTEXT = {"aapEndpoint": BASE}
CREDENTIAL = {"oauth_token": "controller-token"}


def _job(status: str = "successful") -> dict[str, Any]:
    return {
        "id": 7,
        "status": status,
        "artifacts": {"result": "done"},
        "created": "2026-12-01T00:00:00Z",
        "started": "2026-12-01T00:00:01Z",
        "finished": "2026-12-01T00:00:02Z",
    }


def _input(**overrides: Any) -> AAPJobTemplateInput:
    return AAPJobTemplateInput(job_template_id=42, **overrides)


class _Credential:
    def read(self) -> dict[str, str]:
        return CREDENTIAL


class _Context:
    runtime_context = RUNTIME_CONTEXT

    def __init__(self, cancellation: Event | None = None) -> None:
        self.cancellation = cancellation or Event()
        self.partial_results: list[tuple[dict[str, Any], bool]] = []

    @property
    def cancelled(self) -> bool:
        return self.cancellation.is_set()

    def credential(self, name: str) -> _Credential:
        assert name == "syntara.aap.auth"
        return _Credential()

    def report_partial_result(self, data: dict[str, Any], *, is_last: bool = False) -> None:
        self.partial_results.append((data, is_last))


@respx.mock
def test_launch_reports_partial_then_polls_to_success() -> None:
    events: list[str] = []

    def _launch(request: httpx.Request) -> httpx.Response:
        events.append("launch")
        return httpx.Response(201, json={"id": 7})

    def _poll(request: httpx.Request) -> httpx.Response:
        events.append("poll")
        return httpx.Response(200, json=_job())

    respx.post(LAUNCH_URL).mock(side_effect=_launch)
    respx.get(STATUS_URL).mock(side_effect=_poll)
    context = _Context()

    output = AAPJobTemplateStep().run(_input(), context)  # type: ignore[arg-type]

    assert output.job_id == 7
    assert output.job_status == "successful"
    assert events == ["launch", "poll"]
    assert context.partial_results == [
        ({"job_id": 7, "job_url": f"{BASE}/execution/jobs/playbook/7/output"}, True)
    ]


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
@respx.mock
def test_ambiguous_launch_response_is_non_retryable_and_never_reposted(
    status_code: int,
) -> None:
    launch = respx.post(LAUNCH_URL).mock(return_value=httpx.Response(status_code))

    with pytest.raises(StepFailure) as exc_info:
        AAPJobTemplateStep().run(_input(), _Context())  # type: ignore[arg-type]

    assert launch.call_count == 1
    assert exc_info.value.code == ErrorCode.UNKNOWN.value
    assert exc_info.value.category == ErrorCategory.UNKNOWN
    assert exc_info.value.retryable is False


@respx.mock
def test_launch_throttle_remains_retryable() -> None:
    respx.post(LAUNCH_URL).mock(return_value=httpx.Response(429))

    with pytest.raises(StepFailure) as exc_info:
        AAPJobTemplateStep().run(_input(), _Context())  # type: ignore[arg-type]

    assert exc_info.value.code == ErrorCode.DEPENDENCY_FAILED.value
    assert exc_info.value.retryable is True


@pytest.mark.parametrize(
    ("phase", "status_code", "expected_code", "expected_category"),
    [
        ("launch", 401, ErrorCode.AUTHENTICATION_FAILED, ErrorCategory.AUTHENTICATION),
        ("launch", 403, ErrorCode.AUTHORIZATION_FAILED, ErrorCategory.AUTHORIZATION),
        ("poll", 401, ErrorCode.AUTHENTICATION_FAILED, ErrorCategory.AUTHENTICATION),
        ("poll", 403, ErrorCode.AUTHORIZATION_FAILED, ErrorCategory.AUTHORIZATION),
    ],
)
@respx.mock
def test_authentication_and_authorization_failures_keep_their_categories(
    phase: str,
    status_code: int,
    expected_code: ErrorCode,
    expected_category: ErrorCategory,
) -> None:
    if phase == "launch":
        respx.post(LAUNCH_URL).mock(return_value=httpx.Response(status_code))
    else:
        respx.post(LAUNCH_URL).mock(return_value=httpx.Response(201, json={"id": 7}))
        respx.get(STATUS_URL).mock(return_value=httpx.Response(status_code))

    with pytest.raises(StepFailure) as exc_info:
        AAPJobTemplateStep().run(_input(), _Context())  # type: ignore[arg-type]

    assert exc_info.value.code == expected_code.value
    assert exc_info.value.category == expected_category
    assert exc_info.value.retryable is False


@respx.mock
def test_poll_retries_transient_server_error_then_observes_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _skip_wait(
        config: AAPJobTemplateInput, started: float, cancellation: Event | None
    ) -> None:
        return None

    monkeypatch.setattr(executor, "_wait_for_next_poll", _skip_wait)
    respx.post(LAUNCH_URL).mock(return_value=httpx.Response(201, json={"id": 7}))
    poll = respx.get(STATUS_URL).mock(
        side_effect=[httpx.Response(500), httpx.Response(200, json=_job())]
    )

    output = executor.execute_aap_job_template(_input(), RUNTIME_CONTEXT, CREDENTIAL)

    assert output.job_status == "successful"
    assert poll.call_count == 2


@respx.mock
def test_poll_timeout_starts_after_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow_launch(
        client: httpx.AsyncClient,
        config: AAPJobTemplateInput,
        base_url: str,
        headers: dict[str, str],
        basic_auth: httpx.BasicAuth | None,
        cancellation: Event | None = None,
        secret_extra_vars: Mapping[str, Any] | None = None,
    ) -> tuple[int, int]:
        await asyncio.sleep(1.05)
        return 7, 42

    monkeypatch.setattr(executor, "_launch_job", _slow_launch)
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json=_job()))
    output = executor.execute_aap_job_template(
        _input(timeout_seconds=1), RUNTIME_CONTEXT, CREDENTIAL
    )
    assert output.job_status == "successful"


@respx.mock
def test_cancellation_waits_for_controller_to_report_canceled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancellation = Event()

    def _launch(request: httpx.Request) -> httpx.Response:
        cancellation.set()
        return httpx.Response(201, json={"id": 7})

    async def _skip_wait(
        config: AAPJobTemplateInput, started: float, cancellation: Event | None
    ) -> None:
        return None

    monkeypatch.setattr(executor, "_wait_for_next_poll", _skip_wait)
    respx.post(LAUNCH_URL).mock(side_effect=_launch)
    cancel = respx.post(CANCEL_URL).mock(return_value=httpx.Response(202))
    poll = respx.get(STATUS_URL).mock(
        side_effect=[
            httpx.Response(200, json=_job("running")),
            httpx.Response(200, json=_job("canceled")),
        ]
    )

    with pytest.raises(AAPExecutionError) as exc_info:
        executor.execute_aap_job_template(
            _input(),
            RUNTIME_CONTEXT,
            CREDENTIAL,
            cancellation,
        )

    assert isinstance(exc_info.value, executor.AAPCancelledError)
    assert cancel.call_count == 1
    assert poll.call_count == 2


@respx.mock
def test_terminal_controller_failure_fails_the_step() -> None:
    respx.post(LAUNCH_URL).mock(return_value=httpx.Response(201, json={"id": 7}))
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json=_job("failed")))

    with pytest.raises(AAPExecutionError, match="failed with status: failed"):
        executor.execute_aap_job_template(_input(), RUNTIME_CONTEXT, CREDENTIAL)
