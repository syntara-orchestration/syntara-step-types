"""Verify HTTP errors from the built image are serialized as gRPC Result events."""

from __future__ import annotations

import json

import pytest
from syntara_plugin.runtime import CONTAINER_ABI
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc

from tests.integration.helpers import execute_events, resolved_step_revision_id

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("path", "http_timeout", "expected_code", "expected_category"),
    [
        ("timeout", 1, "TIMEOUT_EXCEEDED", "timeout"),
        ("unavailable", 10, "DEPENDENCY_FAILED", "dependency"),
    ],
)
def test_http_errors_are_serialized_in_result_event(
    http_stub: container_pb2_grpc.ContainerServiceStub,
    test_upstream: str,
    path: str,
    http_timeout: int,
    expected_code: str,
    expected_category: str,
) -> None:
    request = container_pb2.ExecuteRequest(
        invocation_id=f"http-error-{path}",
        step_revision_id=resolved_step_revision_id(http_stub),
        runtime_abi=CONTAINER_ABI,
        inputs_json=json.dumps(
            {"url": f"{test_upstream}/{path}", "timeout_seconds": http_timeout}
        ).encode(),
        runtime_context_json=b"{}",
        timeout_seconds=12,
    )
    events = list(execute_events(http_stub, request, timeout=15))
    results = [event.result for event in events if event.HasField("result")]
    failures = [event.failure for event in events if event.HasField("failure")]

    assert not failures, f"Expected an error Result event, got {failures}"
    assert len(results) == 1
    result = results[0]
    assert result.status_code != 0
    error = json.loads(result.error_result_json)
    assert error["code"] == expected_code
    assert error["category"] == expected_category
    assert error["retryable"] is True
